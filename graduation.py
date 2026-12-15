"""입학연도별 신라대학교 졸업학점 기준표를 학과 단위로 수집한다."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path

import httpx
import pymupdf

from rag import COLLEGE, Chunk, ROOT


CURRICULUM_URL = "https://www.silla.ac.kr/ko/index.php?idx={post}&mode=fdn&num=1&pCode=class0102"
SOURCE_MANIFEST = ROOT / "data" / "graduation_sources.json"
COLLEGE_RULES_URL = "https://sgc.silla.ac.kr/sgc/index.php?pCode=SUB3000003"
EARLY_GRADUATION_URL = "https://www.silla.ac.kr/ko/index.php?idx=25329&mode=view&pCode=anotice"
MICT_SUBSTITUTIONS_URL = "https://web.silla.ac.kr/archi/index.php?idx=6043&mode=view&pCode=SUB5000001&pg=4"


def table_programs(page: pymupdf.Page) -> dict:
    programs = {}
    for table in page.find_tables().tables:
        college = ""
        for row in table.extract():
            if len(row) < 12 or not row[-10]:
                continue
            code = "".join(row[-10].split())
            if not re.fullmatch(r"[A-Z][A-Z0-9]", code):
                continue
            if row[0]:
                college = "".join(row[0].split())
            label = unicodedata.normalize("NFKC", row[-11]).replace("ᆞ", "·")
            programs[code] = (college, label.strip(), row[-6:])
    return programs


def credit_text(cells: list[str | None], *, msc: bool, includes_teaching: bool) -> str:
    general, single, multi, minor, _, total = cells
    total_match = re.fullmatch(r"(\d+)\s*(?:이상)?", total or "")
    general_match = re.fullmatch(r"(\d+)(?:\s*[~-]\s*(\d+))?", unicodedata.normalize("NFKC", general or ""))
    if not total_match or not general_match or not all(value and value.isdecimal() for value in (single, multi, minor)):
        raise ValueError(f"졸업학점 기준표의 학점 열을 해석할 수 없습니다: {cells}")
    general_min, general_max = general_match.groups()
    general_label = "교양(MSC)" if msc else "교양"
    general_limit = f" 이상, 졸업 인정 최대 {general_max}학점" if general_max else " (기준표 기재값)"
    minor_label = "부전공·교직과정 이수" if includes_teaching else "부전공 이수"
    return (
        f"졸업 총학점: {total_match[1]}학점 이상.\n"
        f"{general_label}: {general_min}학점{general_limit}.\n"
        f"제1전공 취득학점: 제1전공만 이수 {single}학점, "
        f"다전공 이수 {multi}학점, {minor_label} {minor}학점."
    )


def supplementary_chunks(year, program_id, department, college, name, url, published):
    key = f"graduation-{year}-{program_id}"
    subject = f"{year}학년도 입학자({year % 100}학번) · {college} {name}"
    title = f"{year}학년도 입학자 교육과정_전공"
    if year == 2021:
        yield Chunk(
            f"{key}-required", f"{subject} 전공필수 졸업학점\n"
            "2021학년도 입학자 교육과정 편람의 졸업요건은 MICT융합공과대학 전공필수 58학점을 "
            "포함하여 학사규정 별표 2·별표 2의 1에 따른 전공학점을 취득하도록 안내합니다.",
            department, year, title, f"{url}#page=17", 17, published, "졸업요건 · 전공필수",
        )
        yield Chunk(
            f"{key}-double-major", f"{subject} 복수전공 졸업학점\n"
            "MICT융합공과대학 다전공 이수자의 제1전공 취득학점은 66학점입니다. "
            "MICT융합공과대학 전공을 제2전공으로 이수할 때의 복수전공 이수학점은 54학점입니다. "
            "교직과정 이수자의 복수전공 기준은 교원자격검정령을 따릅니다.",
            department, year, title, f"{url}#page=18", 18, published, "졸업요건 및 복수전공 이수 학점표",
        )
        return
    if year <= 2024 and college != "국제대학":
        page = 16 if year == 2022 else 17
        semesters = "일반 졸업은 8학기 이상 등록해야 합니다. " if year == 2022 else ""
        yield Chunk(
            f"{key}-rules", f"{subject} 일반 졸업요건\n{semesters}"
            "전체 평점평균 1.5/4.5 이상, 진로지도 과정 이수 및 해당 학과(전공)가 지정한 졸업요건 통과가 필요합니다. "
            "다전공 이수자의 졸업논문 요건은 제1전공을 따릅니다.",
            department, year, title, f"{url}#page={page}", page, published, "졸업요건 (학사규정 제70조)",
        )
    if college == "MICT융합공과대학":
        transfer_page = 14 if year == 2022 else 17
        double_major_page = 17 if year == 2022 else 18
        yield Chunk(
            f"{key}-transfer", f"{subject} 3학년 편입 졸업요건\n"
            "MICT융합공과대학에 3학년으로 편입한 학생은 학사규정 별표 2의 학점과 전공필수 15학점을 취득해야 합니다.",
            department, year, title, f"{url}#page={transfer_page}", transfer_page, published, "3학년 편입생 전공필수",
        )
        yield Chunk(
            f"{key}-double-major", f"{subject} 복수전공 졸업학점\n"
            "학사규정 별표 2의 MICT융합공과대학 기준에서 다전공 이수자의 제1전공 취득학점 62학점과 "
            "MICT융합공과대학 전공을 제2전공으로 이수할 때의 복수전공 이수학점 54학점은 각각의 요건입니다. "
            "교직과정 이수자의 복수전공 졸업학점은 교원자격검정령을 따릅니다.",
            department, year, title, f"{url}#page={double_major_page}", double_major_page, published,
            "학사규정 별표 2 졸업요건 및 복수전공 이수 학점표",
        )
        notice = "2026-2학기 교양과목 수강신청 주의사항 안내"
        eligible = "2026-2학기 공지 기준, MICT융합공과대학 2023학년도 이전 입학자 적용."
        yield Chunk(
            f"{key}-equivalents", f"{subject} 졸업 교양 동일·대체과목\n{eligible}\n"
            "동일과목 지정: 공학적 글쓰기(10306) → AI와 비판적 리터러시(11053·11054), "
            "화랑인문강좌(10308) → 의사소통과 공감(10320·10321), "
            "기초수학(21354) → 기초수학(21750), 글로벌직업탐구(21355) → 글로벌직업탐구(사이버 21848·21849), "
            "공학계열 비판·창의적사고(10309) → 독서와 토론(10327·10328). "
            "동일·대체과목 수강 후 교양 영역 변경 신청이 필요한 경우가 있습니다.",
            department, year, notice, MICT_SUBSTITUTIONS_URL, None, "2026-07-22", "MICT 졸업 교양 동일·대체과목",
        )
        yield Chunk(
            f"{key}-substitutes", f"{subject} 졸업 교양 대체과목\n{eligible}\n"
            "기술트렌드 세미나 또는 고전 속의 과학 → 기술트렌드 세미나(21843), "
            "사회트렌드 세미나(10307) → 4차산업혁명시대 일의 변화(21403), "
            "공학영어 또는 토익 → 초급토익(21205)·중급토익(21211)·고급토익(사이버 21839·21838) 중 이수, "
            "테크노경영학 또는 테크노인간학 → 지식·정보사회의 이해(21850). "
            "동일·대체과목 수강 후 교양 영역 변경 신청이 필요한 경우가 있습니다.",
            department, year, notice, MICT_SUBSTITUTIONS_URL, None, "2026-07-22", "MICT 졸업 교양 대체과목",
        )
    if year == 2022 and college == "MICT융합공과대학":
        yield Chunk(
            f"{key}-general-education", f"{subject} 교양 졸업 이수요건\n"
            "기초필수는 세계화(외국어 Ⅰ·Ⅱ) 6학점, 실용화(공학적 글쓰기·사회트렌드 세미나) 4학점, "
            "인간화 6학점(화랑인문강좌 2학점과 진로지도 4학점)입니다. "
            "선택교양은 기초영역 4학점(1학년 기초수학·글로벌직업탐구 중 택1, 2학년 공학영어·토익 중 택1), "
            "일반영역 8학점, 3학년 융합영역 4학점(1학기 기술트렌드 세미나·고전속의 과학 중 택1, "
            "2학기 테크노경영학·테크노인간학 중 택1)으로 교양 합계 32학점입니다.",
            department, year, title, f"{url}#page=19", 19, published, "MICT융합공과대학 교양교육과정의 구성",
        )
    if college == COLLEGE:
        yield Chunk(
            f"{key}-language", f"{subject} 한국어 능력 졸업요건(단과대학 공개 안내)\n"
            "글로벌공과대학은 TOPIK 4급 이상, 교내 한국어능력평가 과목 이수, "
            "법무부 사회통합프로그램 4단계 이수 또는 사전평가 81점 이상, 세종학당 중급2 이상 중 한 가지를 안내합니다. "
            "영어트랙 학과는 이 요건에서 제외됩니다.",
            department, year, "국제대학·글로벌공과대학 졸업요건", COLLEGE_RULES_URL,
            None, None, "한국어 능력 자격 이수",
        )
    yield Chunk(
        f"{key}-early", f"{subject} 대학 공통 조기졸업 기준\n"
        "학적관리팀의 개정 안내에 따라 2025년 8월 졸업예정자부터 6학기 이상 등록, "
        "해당 졸업학점 취득 및 평점평균 4.3/4.5 이상이 필요합니다. "
        "2025년 2월 졸업예정자에게는 당시의 4.2/4.5 기준이 유지됐습니다.",
        department, year, "신라대학교 학적관리팀 조기졸업 요건 변경 안내", EARLY_GRADUATION_URL,
        None, "2024-11-25", "조기졸업 요건 변경 및 적용시기",
    )


def graduation_chunks(client: httpx.Client, cache: Path) -> list[Chunk]:
    from ingest import cached_get

    sources = json.loads(SOURCE_MANIFEST.read_text(encoding="utf-8"))
    chunks = []
    for cohort, source in sources.items():
        year = int(cohort)
        page = source["page"]
        url = CURRICULUM_URL.format(post=source["post"])
        cache_name = "curriculum.pdf" if year == 2026 else f"curriculum-{year}.pdf"
        if year == 2026:
            url += "&pg=1"
        pdf = cached_get(client, url, cache / cache_name)
        if hashlib.sha256(pdf).hexdigest() != source["sha256"]:
            raise ValueError(f"{year}학년도 교육과정 PDF가 달라졌습니다. 졸업학점 기준표를 다시 검수하세요.")
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            programs = table_programs(document[page - 1])

        for program_id, scope in source["programs"].items():
            codes = scope.get("codes", [program_id])
            college, label, cells = programs[codes[0]]
            shared = scope.get("shared_credits_from")
            if shared:
                shared_college, _, shared_cells = programs[shared]
                if shared_college != college or any(cell is not None for cell in cells):
                    raise ValueError(f"{year}학년도 {program_id}의 병합된 졸업학점 열을 확인하세요.")
                cells = shared_cells
            if len(codes) > 1:
                if any(programs[code][0] != college or programs[code][2] != cells for code in codes[1:]):
                    raise ValueError(f"{year}학년도 {program_id}의 전공별 졸업학점이 다릅니다.")
                label = "\n".join(programs[code][1] for code in codes)
            display, *tracks = label.splitlines()
            name = scope.get("name", display).replace("ㆍ", "·")
            if program_id == "HF" and year == 2022:
                name += f" (기준표의 {display}, 학부 코드 HF)"
            elif len(codes) > 1:
                tracks = label.splitlines()
            header = f"{year}학년도 입학자({year % 100}학번) · {college} {name} 졸업학점"
            text = header + "\n" + credit_text(cells, msc=year <= 2023, includes_teaching=year <= 2025)
            if "required_major" in scope:
                text += f" 전공필수 {scope['required_major']}학점 포함(신입학 기준)."
            if tracks:
                text += "\n해당 전공: " + ", ".join(track.strip(" -") for track in tracks) + "."
            chunks.append(Chunk(
                f"graduation-{year}-{program_id}", text, scope["department"], year,
                f"{year}학년도 입학자 교육과정_전공", f"{url}#page={page}", page,
                source["published"], "전공과정 편성학점 및 졸업학점 기준표",
            ))
            chunks.extend(supplementary_chunks(year, program_id, scope["department"], college, name, url, source["published"]))
        if year == 2026:
            chunks.append(Chunk(
                "graduation-2026-college", "2026학년도(26학번) 글로벌공과대학 졸업학점 기준은 총 120학점 이상입니다. "
                "단과대학 공개 안내에는 전공 62학점 이상, 교양 30학점 이상으로 안내되어 있습니다.",
                COLLEGE, year, "국제대학·글로벌공과대학 졸업요건", COLLEGE_RULES_URL,
                None, None, "글로벌공과대학 졸업학점",
            ))
    return chunks
