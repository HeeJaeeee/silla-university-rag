"""Index public engineering administration and student-life information."""

from bs4 import BeautifulSoup

from rag import COLLEGE, DEPARTMENTS, Chunk

MAP_URL = "https://www.silla.ac.kr/ko/index.php?pCode=campusmap"
CONTENT_SELECTORS = {
    0: "#contents .map-info",
    3: "#contents #boardContents",
    4: "#contents .pg-submn-list",
    6: "#contents .history-list-wr",
    8: "#contents .history-list-wr",
}
PAGES = (
    (COLLEGE, "찾아오시는 길", "https://sgc.silla.ac.kr/sgc/index.php?pCode=SUB1000005"),
    (DEPARTMENTS[0], "자동차공학전공 자격증 안내", "https://car.silla.ac.kr/car2016/index.php?pCode=SUB4000003"),
    (DEPARTMENTS[0], "기계공학전공 취업분야", "https://ame.silla.ac.kr/ame/index.php?pCode=SUB4000002"),
    (DEPARTMENTS[0], "2026-2학기 이수구분 변경 및 동일·대체과목 조회 안내", "https://ame.silla.ac.kr/ame/?idx=897&mode=view&pCode=SUB5000001"),
    (DEPARTMENTS[1], "자격증 안내", "https://bsecar.silla.ac.kr/bsecar/index.php?pCode=SUB4000004"),
    (DEPARTMENTS[1], "졸업 후 진로", "https://bsecar.silla.ac.kr/bsecar/index.php?pCode=SUB4000003"),
    (DEPARTMENTS[2], "학과 연혁", "https://computer.silla.ac.kr/computer2016/index.php?pCode=SUB1000002"),
    (DEPARTMENTS[3], "학과 소개 및 현장실습·취업 지원", "https://electron.silla.ac.kr/electron/index.php?pCode=SUB1000001"),
    (DEPARTMENTS[4], "학과 연혁", "https://cte.silla.ac.kr/cte/index.php?pCode=SUB1000002"),
)


def directory_chunks(html, url):
    soup = BeautifulSoup(html, "html.parser")
    for row in soup.select("#contents .dpt-sbox3 .dpt-scont"):
        title = row.select_one(".pinfo-tit")
        if title is None or (department := title.get_text(" ", strip=True)) not in DEPARTMENTS:
            continue
        fields = []
        for label, selector in (("학과 사무실 위치", ".ploc"), ("학과 사무실 전화번호", ".ptel")):
            node = row.select_one(selector)
            if node and (value := node.get_text(" ", strip=True)):
                fields.append(f"{label}: {value}")
        homepage = row.select_one(".pinfo-btn a[href]")
        if homepage:
            fields.append(f"학과 홈페이지: {homepage['href']}")
        if fields:
            yield Chunk(
                f"campus-contact-{DEPARTMENTS.index(department)}", department + "\n" + "\n".join(fields),
                department, None, "신라대학교 글로벌공과대학 소속 학과 안내", url, None, None, "학과 위치·연락처",
            )


def campus_chunks(client, cache, college_html, directory_url):
    from ingest import cached_get, split_section

    contacts = list(directory_chunks(college_html, directory_url))
    if {chunk.department for chunk in contacts} != set(DEPARTMENTS):
        raise ValueError("공식 학과 연락처 목록의 5개 학과를 확인할 수 없습니다.")
    yield from contacts

    html = cached_get(client, MAP_URL, cache / "campus-engineering-map.html")
    soup = BeautifulSoup(html, "html.parser")
    for number, label in enumerate(("공학관", "국제교육관"), 1):
        for term in soup.select("#contents dl > dt"):
            if term.get_text(" ", strip=True) != label:
                continue
            description = term.find_next_sibling("dd")
            if description:
                yield Chunk(
                    f"campus-building-{number}", label + " 시설 안내\n" + description.get_text(" ", strip=True),
                    COLLEGE, None, "신라대학교 캠퍼스맵", MAP_URL, None, None, label + " 시설 안내",
                )
                break

    for i, (department, section, url) in enumerate(PAGES):
        payload = cached_get(client, url, cache / f"campus-info-{i}.html")
        soup = BeautifulSoup(payload, "html.parser")
        main = soup.select_one(CONTENT_SELECTORS.get(i, "#contents .contOutput"))
        if main is None:
            continue
        for irrelevant in main.select("script, style, iframe, form"):
            irrelevant.decompose()
        lines = [" ".join(line.split()) for line in main.stripped_strings]
        body = "\n".join(line for line in lines if line)
        if body:
            title = f"신라대학교 {department} {section}"
            yield from split_section(Chunk(
                f"campus-info-{i}", body, department, None, title, url,
                None, None, f"{department} {section}",
            ))
