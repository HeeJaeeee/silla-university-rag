"""2026학년도 공식 자료 수집 및 페이지·소제목 단위 분할."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import replace

import httpx
import pymupdf
from bs4 import BeautifulSoup
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from historical_courses import URL as HISTORICAL_COURSE_URL, historical_chunks
from rag import COLLEGE, DEPARTMENTS, ROOT, Chunk
from source_cache import official_request, source_dir
SOURCE_BASE = "https://www.silla.ac.kr/ko/index.php"
INTRO_URL = SOURCE_BASE + "?idx=116&pCode=linkuniv"
PDF_URL = SOURCE_BASE + "?idx=31311&mode=fdn&num=1&pCode=class0102&pg=1"
PDF_TITLE = "2026학년도 입학자 교육과정_전공"
PDF_SHA256 = "f1d8cf9e400a41206164061c3278fb9238c8883a9a664f8314a15278367cd200"
PDF_DATE = "2026-10-29"
HTML_SOURCES = dict(zip(
    (COLLEGE, *DEPARTMENTS),
    [INTRO_URL, *(f"{INTRO_URL}&sidx={sidx}" for sidx in (261, 406, 237, 238, 417))],
))
TABLE_PAGES = dict(zip(range(131, 140, 2), DEPARTMENTS))
DEPARTMENT_LIST_URL = SOURCE_BASE + "?pCode=univ2026"
AUTOMOTIVE_MAJORS_URL = SOURCE_BASE + "?pCode=uni1401"
SECTION_SEPARATORS = ["\n\n", "\n", ". ", "? ", "! ", " ", ""]


def clean(text):
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[\u200b-\u200d\uf000\ufeff]", "", text)
    return "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()


def split_section(chunk):
    heading = chunk.section.strip()
    width = 500 - len(heading) - 1
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=width, chunk_overlap=min(100, width - 1),
        separators=SECTION_SEPARATORS,
    )
    document = Document(page_content=chunk.text, metadata={"source_id": chunk.id})
    return [
        replace(chunk, id=f"{part.metadata['source_id']}-{i}", text=f"{heading}\n{part.page_content}")
        for i, part in enumerate(splitter.split_documents([document]), 1)
    ]


def course_chunk(row, published=PDF_DATE):
    page = row["page"]
    department = TABLE_PAGES[page]
    term = f"{row['year']}학년 {row['semester']}학기"
    credits = f"{row['credits']:g}학점"
    code = f" (과목코드 {row['code']})" if row["code"] else ""
    text = (
        f"2026학년도 입학자 · {department} · {term}\n"
        f"{row['name']}{code} | {row['category']} | {credits}"
    )
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return Chunk(
        f"course-{page}-{key}", text, department, 2026,
        PDF_TITLE, f"{PDF_URL}#page={page}", page, published, "교육과정표",
    )


def course_groups(rows):
    groups = defaultdict(list)
    for row in rows:
        kind = "전공" if row["category"].startswith("전공") else "교양·기초"
        groups[row["page"], row["year"], row["semester"], kind].append(row)
    for (page, year, semester, kind), group in groups.items():
        department = TABLE_PAGES[page]
        section = f"{department} {year}학년 {semester}학기 {kind} 과목 목록"
        entries = [
            f"{row['name']} ({row['category']}, {row['credits']:g}학점)"
            for row in group
        ]
        yield Chunk(
            f"list-{page}-{year}-{semester}-{kind}", section + "\n" + "; ".join(entries),
            department, 2026, PDF_TITLE, f"{PDF_URL}#page={page}", page, PDF_DATE, section,
        )


def read_html(html, department, url, source_id):
    soup = BeautifulSoup(html, "html.parser")
    content = soup.select_one("#contents")
    if content is None:
        raise ValueError(f"본문을 찾지 못했습니다: {department}")
    modified = content.select_one(".cont-foot-wrap .ico-time")
    date = None
    if modified and modified.find_parent("dt"):
        value = modified.find_parent("dt").find_next_sibling("dd")
        if value:
            date = value.get_text(strip=True)
    for i, unit in enumerate(content.select(".prgr-tit-cont1"), 1):
        heading = unit.select_one(".p-tit")
        body = unit.select_one(".p-cont-wrap")
        if not heading or not body:
            continue
        section = heading.get_text(" ", strip=True)
        if section not in ("개요", "교육목표"):
            continue
        for irrelevant in body.select("script, style"):
            irrelevant.decompose()
        text = clean(body.get_text("\n", strip=True))
        if text:
            prefix = f"{department} {section}"
            yield from split_section(Chunk(
                f"intro-{source_id}-{i}", text, department, 2026, f"신라대학교 {department} 소개",
                url, None, date, prefix,
            ))


def pdf_text_chunks(pdf):
    with pymupdf.open(pdf) as document:
        for page_number in (130, 132, 134, 136, 138, 140):
            page = document[page_number - 1]
            department = TABLE_PAGES.get(page_number - 1, COLLEGE)
            section = "단과대학 교육목표" if page_number == 130 else "교육과정 안내"
            sections = []
            pending = []
            roadmap_y = None
            for block in page.get_text("blocks", sort=True):
                if len(block) < 7 or block[6] != 0 or block[1] >= page.rect.height - 42:
                    continue
                value = clean(block[4])
                if value.startswith(("2026 SILLA UNIVERSITY", "www.silla.ac.kr", "Silla University")):
                    continue
                if not value or re.fullmatch(r"[-\s\d]+", value):
                    continue
                marker = re.sub(r"\s+", "", value).lstrip("■")
                if marker.startswith("교육과정이수로드맵"):
                    if pending:
                        sections.append((section, "\n".join(pending)))
                        pending = []
                    roadmap_y = block[3]
                    break
                if value.startswith("■"):
                    if pending:
                        sections.append((section, "\n".join(pending)))
                    title, _, remaining = value.partition("\n")
                    section = title.lstrip("■ ").strip() or section
                    pending = [remaining] if remaining else []
                else:
                    pending.append(value)
            if pending:
                sections.append((section, "\n".join(pending)))
            if roadmap_y is not None:
                tables = [table for table in page.find_tables().tables if table.bbox[1] >= roadmap_y - 2]
                if tables:
                    lines = [
                        " | ".join(clean(cell).replace("\n", " ") for cell in row if cell and clean(cell))
                        for table in tables
                        for row in table.extract()
                    ]
                    roadmap = "\n".join(line for line in lines if line)
                else:
                    bounds = (0, roadmap_y, page.rect.width, page.rect.height - 42)
                    roadmap = clean(page.get_text(clip=bounds, sort=True))
                if roadmap:
                    sections.append(("교육과정 이수 로드맵", roadmap))
            for i, (section, body) in enumerate(sections, 1):
                yield from split_section(Chunk(
                    f"pdf-{page_number}-{i}", body, department, 2026, PDF_TITLE,
                    f"{PDF_URL}#page={page_number}", page_number, PDF_DATE,
                    f"{department} {section}",
                ))


def cached_get(client, url, path):
    if not path.is_file():
        response = client.get(url)
        response.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
    return path.read_bytes()


def collect(cache=None):
    from campus_info import campus_chunks
    from course_descriptions import description_chunks
    from graduation import graduation_chunks

    cache = cache or source_dir(refresh=False)
    pdf = cache / "curriculum.pdf"
    chunks = []
    with httpx.Client(
        follow_redirects=True, max_redirects=5, timeout=35, trust_env=False,
        event_hooks={"request": [official_request]},
    ) as client:
        cached_get(client, PDF_URL, pdf)
        for i, (department, url) in enumerate(HTML_SOURCES.items()):
            html = cached_get(client, url, cache / f"intro-{i}.html")
            found = list(read_html(html, department, url, i))
            if not found:
                raise ValueError(f"수집된 학과 소개가 없습니다: {department}")
            chunks.extend(found)
        listing = cached_get(client, DEPARTMENT_LIST_URL, cache / "departments-2026.html")
        name_list = BeautifulSoup(listing, "html.parser").select_one("#contents")
        if name_list is None or not all(name in name_list.get_text(" ", strip=True) for name in DEPARTMENTS):
            raise ValueError("공식 2026학년도 조직과 자료 목록이 일치하지 않습니다.")
        majors = ("자동차공학전공", "기계공학전공")
        if not all(name in name_list.get_text(" ", strip=True) for name in majors):
            raise ValueError("공식 2026학년도 자료에서 자동차·기계공학과의 전공을 확인할 수 없습니다.")
        old_html = cached_get(client, HISTORICAL_COURSE_URL, cache / "computer-curriculum-2022.html")
        chunks.extend(historical_chunks(old_html))
        chunks.extend(graduation_chunks(client, cache))
        chunks.extend(description_chunks(client, cache))
        chunks.extend(campus_chunks(client, cache, (cache / 'intro-0.html').read_bytes(), INTRO_URL))
    if hashlib.sha256(pdf.read_bytes()).hexdigest() != PDF_SHA256:
        raise ValueError("교육과정 PDF가 달라졌습니다. 페이지와 검수한 과목표를 대조하세요.")
    chunks.append(Chunk(
        "college-departments", "2026학년도 글로벌공과대학 소속 학과: " + ", ".join(DEPARTMENTS)
        + ". 자동차·기계공학과에는 자동차공학전공과 기계공학전공이 있습니다.",
        COLLEGE, 2026, "신라대학교 2026학년도 대학 안내", DEPARTMENT_LIST_URL,
        None, None, "글로벌공과대학 소속 학과 및 전공",
    ))
    chunks.append(Chunk(
        "majors-automotive", "자동차·기계공학과 전공 구성\n자동차공학전공, 기계공학전공",
        DEPARTMENTS[0], 2026, "신라대학교 자동차·기계공학과 전공 안내",
        AUTOMOTIVE_MAJORS_URL, None, None, "전공 구성",
    ))
    chunks.extend(pdf_text_chunks(pdf))
    rows_path = ROOT / "data" / "course_rows.json"
    rows = json.loads(rows_path.read_text(encoding="utf-8"))
    if {row["page"] for row in rows} != set(TABLE_PAGES):
        raise ValueError("교육과정표 5쪽의 검수 데이터가 필요합니다.")
    for i, row in enumerate(rows, 1):
        chunk = course_chunk(row)
        chunks.append(replace(chunk, id=f"{chunk.id}-{i}"))
    chunks.extend(course_groups(rows))
    return chunks
