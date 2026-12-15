"""학과 공식 2022학번 교육과정 HTML의 병합 표를 과목 단위로 복원한다."""

import re

from bs4 import BeautifulSoup

from rag import Chunk

URL = "https://computer.silla.ac.kr/computer2016/index.php?pCode=SUB2200008"
TITLE = "신라대학교 컴퓨터공학부 2022학번 교육과정"


def table_rows(table):
    occupied = {}
    for row_number, tr in enumerate(table.find_all("tr")):
        position = 0
        for cell in tr.find_all(("th", "td"), recursive=False):
            while (row_number, position) in occupied:
                position += 1
            width = int(cell.get("colspan", 1))
            height = int(cell.get("rowspan", 1))
            value = " ".join(cell.get_text(" ", strip=True).split())
            for row in range(row_number, row_number + height):
                for column in range(position, position + width):
                    occupied[row, column] = value
            position += width
        yield [occupied.get((row_number, column), "") for column in range(18)]


def historical_chunks(html):
    page = BeautifulSoup(html, "html.parser")
    table = page.select_one("#contents table.tbl-type01")
    if table is None or "2022학번 교육과정" not in page.get_text(" ", strip=True):
        raise ValueError("컴퓨터공학부 2022학번 교육과정 표를 확인할 수 없습니다.")
    chunks = []
    for row_number, row in enumerate(table_rows(table)):
        if row[0] not in ("1", "2", "3", "4"):
            continue
        category = " · ".join(dict.fromkeys(cell for cell in row[1:4] if cell))
        for semester, offset in ((1, 4), (2, 11)):
            code, name, note, credits, theory, practice, design = row[offset:offset + 7]
            if not name or "학점 계" in name or not re.fullmatch(r"\d+(?:\.\d+)?", credits):
                continue
            code_note = f" (과목코드 {code})" if code else ""
            class_note = f" | 이론 {theory or '미표기'} · 실습 {practice or '미표기'} · 설계 {design or '미표기'} 시수"
            if note == "★":
                class_note += " | 교직과정 기본이수과목"
            elif note and note != name:
                class_note += f" | {note}"
            chunks.append(Chunk(
                f"historical-course-2022-{row_number}-{semester}",
                f"2022학번 · 컴퓨터공학부 · {row[0]}학년 {semester}학기\n"
                f"{name}{code_note} | {category} | {credits}학점{class_note}",
                "컴퓨터공학과", 2022, TITLE, URL, None, None, "교육과정표",
            ))
    if not chunks:
        raise ValueError("2022학번 교육과정에서 과목 행을 찾지 못했습니다.")
    return chunks
