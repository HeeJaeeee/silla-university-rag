"""신라대학교 공개 사이트의 시설, 조직, 학사 및 지원 안내 수집."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString

from rag import ROOT, Chunk
from source_cache import official_request

MAIN = "https://www.silla.ac.kr/ko/index.php?pCode="
SEEDS = ROOT / "data" / "university_sources.json"
FROZEN = ROOT / "data" / "university_corpus.json"
ORG_FAMILIES = {
    "headquarters", "linkuniv", "linkgraduate", "appendage",
    "affiliatedorgn", "research", "cooperation", "etc",
}
IGNORE = (
    "script, style, iframe, form, nav, .cont-top, .cont-foot-wrap, .c-tab01, .c-tab02-n,"
    " .PDFData-fileview-top, .PDFData-file-down"
)
PERSONNEL = re.compile(r"교직원\s*소개|직원\s*현황|교수진\s*소개|구성원\s*소개|담당자\s*현황")
MOBILE_PHONE = re.compile(r"\b01[016789]\s*[-. ]\s*\d{3,4}\s*[-. ]\s*\d{4}\b")
HEADINGS = {"h2", "h3", "h4", "h5", "h6"}


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def _table_grid(table):
    cells = {}
    result = []
    for i, tr in enumerate(table.find_all("tr")):
        j = 0
        for cell in tr.find_all(("td", "th"), recursive=False):
            while (i, j) in cells:
                j += 1
            height = int(cell.get("rowspan", 1))
            width = int(cell.get("colspan", 1))
            value = _text(cell)
            for y in range(i, i + height):
                for x in range(j, j + width):
                    cells[y, x] = value
            j += width
        row = {x: value for (y, x), value in cells.items() if y == i}
        if row:
            result.append([row.get(x, "") for x in range(max(row) + 1)])
    return result


def _body(node):
    if node.name == "table":
        return "\n".join(" | ".join(row) for row in _table_grid(node) if any(row))
    if node.name in ("ul", "ol"):
        return "\n".join(_text(item) for item in node.find_all("li", recursive=False) if _text(item))
    if node.find(["table", "ul", "ol", "p", *HEADINGS]):
        lines = (_body(child) if child.name else " ".join(str(child).split())
                 for child in node.children if not isinstance(child, Comment)
                 and (child.name or isinstance(child, NavigableString)))
        return "\n".join(filter(None, lines))
    return _text(node)


def _sections(container, default):
    heading = default
    content = []
    for child in container.find_all(recursive=False):
        if child.name in HEADINGS:
            if content and not PERSONNEL.search(heading):
                yield heading, "\n".join(content)
            heading, content = _text(child), []
        elif value := _body(child):
            content.append(value)
    if content and not PERSONNEL.search(heading):
        yield heading, "\n".join(content)
    if not container.find(recursive=False) and (value := _text(container)):
        yield default, value


def _org_links(container, base):
    entities = []
    for link in container.select("table a[href]"):
        raw = urlsplit(urljoin(base, link["href"]))
        params = parse_qs(raw.query)
        family = params.get("pCode", [""])[0]
        if (
            raw.hostname != "www.silla.ac.kr" or raw.scheme != "https"
            or raw.path != "/ko/index.php" or family not in ORG_FAMILIES
            or set(params) - {"pCode", "idx", "sidx"} or not params.get("idx")
        ):
            continue
        entities.append({
            "entity": _text(link), "url": raw.geturl(), "category": "대학 조직",
            "format": "entity",
        })
    return entities


def _organization(container):
    for table in container.select(":scope > table"):
        group = _text(table.find_previous_sibling("h4"))
        members = []
        for tr in table.select("tbody > tr"):
            parent = _text(tr.find("th", recursive=False))
            children = [_text(link) for link in tr.select("td a[href]")]
            if parent and children:
                yield parent, f"{group} · 소속 기관", ", ".join(children), ""
                members.append(parent)
            else:
                members.extend(children)
        if members:
            yield group, "대학 조직 · 기관 목록", ", ".join(dict.fromkeys(members)), ""


def _directory(container):
    for card in container.select(".unidpt-mlist"):
        college = _text(card.select_one(".unidpt-tit .txt"))
        if not college:
            continue
        departments = []
        for row in card.select(".unidpt-sublist .sublist > ul > li"):
            department = _text(row.select_one(".dpt1"))
            if not department:
                continue
            departments.append(department)
            tracks = [_text(link).lstrip("- ") for link in row.select(".dpt-slist li")]
            details = [f"소속: {college}"]
            if tracks:
                details.append("전공·트랙: " + ", ".join(tracks))
            yield department, "대학·학과 편제", "\n".join(details), ""
        if departments:
            yield college, "대학·학과 편제 · 소속 학과", ", ".join(departments), ""


def _map(container):
    for panel in container.select(".smap-cont[id]"):
        entity = _text(panel.select_one(".pcont dt"))
        details = panel.select_one(".pcont dd")
        if not entity or not details:
            continue
        if entity == "다판다25":
            label = panel.select_one("img[alt]")
            entity = label["alt"] if label else entity
        panel_id = panel["id"]
        section = "캠퍼스맵 · 건물"
        if panel_id.startswith("map2_"):
            section = "캠퍼스맵 · 편의시설"
        yield entity, section, _body(details), panel_id


def _sports(container):
    for table in container.select("table"):
        rows = {row[0]: row[1:] for row in _table_grid(table) if row}
        locations = rows.get("위치", [])
        for i, entity in enumerate(rows.get("시설명", [])[:len(locations)]):
            if not entity or not locations[i]:
                continue
            if entity in ("제1풋살장", "제2풋살장"):
                entity = f"{entity} (비정규 풋살경기장)"
            fields = [
                f"{key}: {row[i]}" for key in ("위치", "이용시간", "이용방법", "문의처")
                if (row := rows.get(key, [])) and i < len(row) and row[i] not in ("", "-")
            ]
            yield entity, "체육시설 · 위치와 이용방법", "\n".join(fields), ""


def _convenience(container):
    for i, table in enumerate(container.select("table")):
        term = ("학기 중", "방학 중")[min(i, 1)]
        for row in _table_grid(table):
            if len(row) != 8 or row[0] == "건물" or not row[2]:
                continue
            building, floor, entity, _, phone, service, weekday, holiday = row
            fields = [f"위치: {building} {floor}", f"취급내용: {service}",
                      f"평일: {weekday}", f"토·일·공휴일: {holiday}"]
            if phone != "-":
                fields.append(f"전화번호: {phone}")
            yield entity, f"편의시설 운영 · {term}", "\n".join(fields), ""


def _rental(container):
    for table in container.select("table"):
        rows = _table_grid(table)
        if not rows or rows[0][0] != "시설명":
            continue
        for row in rows[2:]:
            if len(row) != 7 or not row[0]:
                continue
            entity, purpose, first, second, light, heating, _ = row
            fields = [
                f"용도: {purpose}", f"{rows[1][2]}: {first}", f"{rows[1][3]}: {second}",
            ]
            if light and light != '"':
                fields.append(f"시간당 조명 사용료: {light}")
            if heating and heating != '"':
                fields.append(f"시간당 냉·난방비: {heating}")
            yield entity, "외부인 시설 대관 · 사용료", "\n".join(fields), ""


def _dorm(container):
    for facility in container.select(".infoList > div"):
        heading = facility.select_one(":scope > p.tit")
        if heading and (room := _text(heading)):
            yield f"생활관 {room}", "생활관 공용시설 이용", _body(facility), ""


def _calendar(container, entity):
    for event in container.select(".sch-datalist .data-in-wrap"):
        heading = _text(event.select_one(".ptit"))
        dates = []
        for stamp in event.select(".pdate-box"):
            year_month = _text(stamp.select_one(".mtxt")).split(".")
            day = _text(stamp.select_one(".dtxt"))
            try:
                dates.append(date(*map(int, [*year_month, day])).isoformat())
            except (TypeError, ValueError):
                dates = []
                break
        if heading and 1 <= len(dates) <= 2:
            detail = _text(event.select_one(".ptxt"))
            body = "일정: " + " ~ ".join(dates)
            yield entity, heading, body + ("\n" + detail if detail else ""), ""


def _history_milestones(container, entity):
    events = []
    for group in container.select(".history-list"):
        year = _text(group.select_one(".year"))
        if not re.fullmatch(r"\d{4}", year):
            continue
        for row in group.select(".history > li"):
            event = _text(row.select_one(".txt"))
            normalized = re.sub(r"\s+", "", event)
            if not any(phrase in normalized for phrase in (
                "박영학원설립인가", "부산여자대숙개교", "부산여자초급대학개교", "신라대학교로교명변경",
            )):
                continue
            stamp = _text(row.select_one(".day"))
            label = f"{year}년"
            # Official sources differ on the day of the predecessor's opening.
            if "부산여자대숙개교" not in normalized and re.fullmatch(r"\d{2}\.\d{2}", stamp):
                month, day = map(int, stamp.split("."))
                label += f" {month}월 {day}일"
            events.append((year, f"{label}: {event}"))
    if events:
        yield entity, "대학 연혁 · 창학·전신 개교·개교기념일·교명 변경", "\n".join(
            event for _, event in sorted(events)
        ), ""


def _generic(container, entity):
    if units := container.select(".prgr-tit-cont1"):
        for unit in units:
            name = _text(unit.select_one(".p-tit"))
            content = unit.select_one(".p-cont-wrap")
            if content and name and PERSONNEL.search(name):
                for table in content.select("table.prgr-dpt-memlist"):
                    rows = _table_grid(table)
                    if rows and rows[0] == ["직위/담당업무", "내선"]:
                        body = "\n".join(f"{role}: {phone}" for role, phone in rows[1:] if role and phone)
                        yield entity, "공개 부서 업무·내선", body, ""
            elif content and name:
                yield entity, name, _body(content), ""
        for row in container.select(".dpt-scont"):
            name = _text(row.select_one(".pinfo-tit"))
            fields = [_text(item) for item in row.select(".ploc, .ptel")]
            if name and fields:
                yield name, "위치·연락처", " | ".join(fields), ""
    else:
        for section, body in _sections(container, entity):
            yield entity, section, body, ""


def parse_source(source, html):
    soup = BeautifulSoup(html, "html.parser")
    page = soup.select_one("#contents") or soup.select_one("#content") or soup
    modified = re.search(r"최종수정일\s*:\s*(\d{4}-\d{2}-\d{2})", _text(page.select_one(".cont-foot-wrap")))
    data_format = source.get("format", "generic")
    entity, url = source["entity"], source["url"]
    selector = source.get("selector")
    if selector:
        content = soup.select_one(selector)
    elif data_format in {"entity", "organization", "directory"}:
        content = page.select_one(".cont")
    else:
        content = page.select_one(".contOutput")
    if content is None:
        return [], []
    links = _org_links(content, url) if data_format == "organization" else []
    for unwanted in content.select(IGNORE):
        unwanted.decompose()
    parsers = {
        "organization": _organization, "directory": _directory, "map": _map,
        "sports": _sports, "convenience": _convenience, "rental": _rental, "dorm": _dorm,
    }
    if data_format == "calendar":
        units = _calendar(content, entity)
    elif data_format == "history":
        units = _history_milestones(content, entity)
    else:
        units = parsers[data_format](content) if data_format in parsers else _generic(content, entity)
    records = {}
    for name, section, body, fragment in units:
        body = MOBILE_PHONE.sub("[휴대전화 생략]", body).strip()
        if not body or not name or not section or not re.search(r"[가-힣A-Za-z0-9]", body):
            continue
        href = url + ("#" + fragment if fragment else "")
        if data_format == "rental" and source.get("notes"):
            body = body + "\n" + source["notes"]
        academic_year = source.get("academic_year")
        context = f"{academic_year}학년도 · " if academic_year else ""
        heading = f"{context}{name} · {section}" if name != section else context + name
        identity = "\0".join((href, name, section, body))
        key = "university-" + sha256(identity.encode()).hexdigest()[:24]
        records[key] = Chunk(
            key, heading + "\n" + body, name, academic_year, f"신라대학교 {entity}",
            href, None, modified[1] if modified else None, section,
        )
    return list(records.values()), links


def collect_official(cache: Path, *, refresh: bool = False, sources=None) -> tuple[list[Chunk], list[dict]]:
    seeds = json.loads(SEEDS.read_text(encoding="utf-8")) if sources is None else sources
    storage = cache / "university-public"
    storage.mkdir(parents=True, exist_ok=True)
    records = {}
    coverage = []
    visited = set()

    with httpx.Client(follow_redirects=True, timeout=18, trust_env=False,
                      event_hooks={"request": [official_request]}) as client:
        def fetch(source):
            url = source["url"]
            key = sha256(url.encode()).hexdigest()[:24]
            target = storage / f"{key}.html"
            try:
                if target.is_file() and not refresh:
                    html = target.read_bytes()
                else:
                    response = client.get(url)
                    response.raise_for_status()
                    html = response.content
                    target.write_bytes(html)
                rows, discovered = parse_source(source, html)
            except (httpx.HTTPError, ValueError, OSError) as error:
                return source, [], [], type(error).__name__
            return source, rows, discovered, None

        with ThreadPoolExecutor(max_workers=8) as executor:
            queue = seeds
            for _ in range(2):
                batch = []
                for source in queue:
                    url = source["url"]
                    if url not in visited:
                        visited.add(url)
                        batch.append(source)
                queue = []
                for source, rows, discovered, error in executor.map(fetch, batch):
                    for row in rows:
                        records[row.id] = row
                    queue.extend(discovered)
                    if error:
                        status, note = "error", error
                    elif rows:
                        status, note = "indexed", source.get("notes")
                    else:
                        status, note = "no_text", source.get("notes", "수집 대상 HTML 본문을 확인할 수 없음")
                    entry = {k: source[k] for k in ("entity", "url", "category")}
                    entry.update(status=status, records=len(rows))
                    entity_names = list(dict.fromkeys(row.department for row in rows))
                    if entity_names and entity_names != [source["entity"]]:
                        entry["indexed_entities"] = entity_names
                    if note:
                        entry["notes"] = note
                    coverage.append(entry)
    return list(records.values()), coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / ".cache")
    parser.add_argument("--output", type=Path, default=FROZEN)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    records, coverage = collect_official(args.cache, refresh=args.refresh)
    if not records:
        raise RuntimeError("신라대학교 공식 자료 수집 결과가 비어 있습니다.")
    payload = {"records": [asdict(record) for record in records], "coverage": coverage}
    staging = args.output.with_suffix(".tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staging.replace(args.output)
    print(f"{len(records)} records / {len(coverage)} source pages")


if __name__ == "__main__":
    main()
