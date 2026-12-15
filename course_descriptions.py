"""공개 학과별 교과목 안내에서 과목명과 학습 내용 수집."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from rag import DEPARTMENTS, Chunk

AUTOMOTIVE, MATERIALS, COMPUTER, ELECTRICAL, _ = DEPARTMENTS
SOURCES = (
    ("automotive", AUTOMOTIVE, "자동차공학과 전공 교과목안내",
     "https://car.silla.ac.kr/car2016/index.php?pCode=SUB2000002"),
    ("materials", MATERIALS, "신소재반도체공학과 교과목 안내",
     "https://bsecar.silla.ac.kr/bsecar/index.php?pCode=SUB2000003"),
    *((f"computer{grade}", COMPUTER, "컴퓨터공학전공 교과목안내",
       f"https://computer.silla.ac.kr/computer2016/index.php?pCode=SUB231000{grade}")
      for grade in range(1, 5)),
    *((f"electron{grade}", ELECTRICAL, "전기전자공학과 교과목안내",
       f"https://web.silla.ac.kr/electron/index.php?pCode=SUB230000{grade}")
      for grade in range(1, 5)),
)
HTML_HEADERS = (["교과명", "과정설명"], ["과목명", "교과목해설"])
ENGLISH_TITLE = re.compile(r"\s*\([A-Za-z][^()]*\)\s*$")
JSON_STRING = r'"(?:[^"\\]|\\.)*"'
MATERIALS_ROW = rf'\[\s*{JSON_STRING}\s*,\s*"\d+(?:\.\d+)?"\s*,\s*{JSON_STRING}\s*\]'
MATERIALS_ROWS = re.compile(rf"\bcourses\s*:\s*\[\s*((?:{MATERIALS_ROW}\s*,?\s*)+)\]")


def _computer_courses(content):
    courses = []
    for heading in content.select("h5.c-tit03"):
        paragraphs = []
        for sibling in heading.next_siblings:
            if sibling.name in ("h4", "h5"):
                break
            if sibling.name in ("p", "div", "ul", "ol"):
                paragraphs.append(sibling.get_text(" ", strip=True))
        body = " ".join(" ".join(paragraphs).split())
        courses.append((heading.get_text(" ", strip=True), body))

    os_body = next((body for name, body in courses if name.startswith("운영체제(")), None)
    for name, body in courses:
        # 게시 페이지의 모바일클라우드앱 항목에 복사된 운영체제 해설은 제외한다.
        if name.startswith("모바일클라우드앱(") and body == os_body:
            continue
        yield name, body


def _table_courses(content):
    for table in content.select("table"):
        rows = [
            [cell.get_text(" ", strip=True) for cell in row.find_all(("th", "td"), recursive=False)]
            for row in table.find_all("tr")
        ]
        if rows and rows[0] in HTML_HEADERS:
            yield from (tuple(row) for row in rows[1:] if len(row) == 2)


def _materials_courses(content):
    # 화면의 표를 만드는 인라인 데이터에서 배열 리터럴만 JSON으로 읽는다.
    for script in content.find_all("script"):
        source = script.string or ""
        match = re.search(r"\bvar\s+curriculum\s*=\s*\[([\s\S]*?)\]\s*;", source)
        if match:
            for semester in MATERIALS_ROWS.finditer(match[1]):
                for row in re.finditer(MATERIALS_ROW, semester[1]):
                    name, _, text = json.loads(row[0])
                    yield name, text


def description_chunks(client: httpx.Client, cache: Path) -> list[Chunk]:
    # ingest.collect에서도 이 모듈을 가져오므로 수집 시 기존 도구를 불러온다.
    from ingest import cached_get, clean, split_section

    chunks = []
    seen = set()
    for source_id, department, title, url in SOURCES:
        html = cached_get(client, url, cache / f"description-{source_id}.html")
        content = BeautifulSoup(html, "html.parser").select_one("#contents .contOutput")
        if content is None:
            raise ValueError(f"교과목 안내 본문을 찾지 못했습니다: {url}")
        if department == MATERIALS:
            courses = _materials_courses(content)
        elif department == COMPUTER:
            courses = _computer_courses(content)
        else:
            courses = _table_courses(content)
        found = False
        for original_name, original_text in courses:
            name = ENGLISH_TITLE.sub("", " ".join(unicodedata.normalize("NFKC", original_name).split()))
            body = " ".join(clean(original_text).split())
            if not name or not body:
                continue
            found = True
            identity = (department, name, body)
            if identity in seen:
                continue
            seen.add(identity)
            key = hashlib.sha256("\0".join(identity).encode("utf-8")).hexdigest()[:16]
            chunks.extend(split_section(Chunk(
                f"description-{key}", body, department, None, f"신라대학교 {title}",
                url, None, None, f"교과목 개요 · {name}",
            )))
        if not found:
            raise ValueError(f"수집된 교과목 설명이 없습니다: {url}")
    return chunks
