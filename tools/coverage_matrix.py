"""Measure fixed material requirements against the actual indexed evidence."""

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
PLAN = DATA_DIR / "university_coverage_matrix.json"
CATALOG = DATA_DIR / "university_catalog.json"
RESTRICTED = {
    "robots_excluded", "restricted_page", "restricted_attachment", "restricted_redirect",
    "excluded_personal", "http_401", "http_403",
}
WITHDRAWN = {"http_404", "http_410", "withdrawn"}
REVIEW = {"needs_ocr", "needs_review", "ocr_review_required", "conflict"}
EXTRACTION_FAILED = {"no_text", "no_public_body", "unsupported_attachment", "too_large",
                     "attachment_parse_error", "attachment_timeout", "fetch_or_parse_error"}
PROCESSED = RESTRICTED | WITHDRAWN | (EXTRACTION_FAILED - {"fetch_or_parse_error", "attachment_timeout"}) | {
    "indexed", "discovered", "redirect", "no_navigation", "empty_list", "outside_dates", "partial_text",
} | REVIEW
PERIOD = re.compile(r"(?<![0-9])(20\d{2})(?:(?:\s*학년도|\s*년)(?:\s*([12])\s*학기)?|\s*[-/.]\s*([12])\s*학기)")
YEAR_HEADING = re.compile(r"^\s*(20\d{2})\s*$", re.MULTILINE)


def source_key(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
            or not (host == "silla.ac.kr" or host.endswith(".silla.ac.kr"))):
        raise ValueError("공식 HTTPS 출처가 필요합니다.")
    if host == "silla.ac.kr":
        host = "www.silla.ac.kr"
    parameters = dict(parse_qsl(parsed.query))
    if parameters.get("mode") == "list":
        del parameters["mode"]
    if parameters.get("pg") == "1" or parameters.get("mode") in {"view", "fd", "fdn"}:
        parameters.pop("pg", None)
    path = parsed.path or "/"
    if path.endswith("/") and "pCode" in parameters:
        path += "index.php"
    return urlunsplit(("https", host, path, urlencode(sorted(parameters.items())), ""))


def source_board(key):
    parsed = urlsplit(key)
    query = dict(parse_qsl(parsed.query))
    if query.get("mode") not in {"view", "fd", "fdn"} or not query.get("idx"):
        return None
    for field in ("mode", "idx", "num"):
        query.pop(field, None)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(sorted(query.items())), ""))


def normalize(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("ㆍ", "·")
    return re.sub(r"\s+", "", text)


def relevant_period(chunk, event, url, cell):
    year, semester = cell.get("year"), cell.get("semester")
    if year is None:
        return True
    if cell.get("period_kind") == "published":
        return str(chunk.get("published") or event.get("published") or "").startswith(f"{year}-")
    parameters = dict(parse_qsl(urlsplit(url).query))
    url_year = parameters.get("y")
    title = chunk.get("title") or ""
    section = chunk.get("section") or ""
    if cell.get("period_kind") == "reference":
        body = chunk.get("text") or ""
        # An explicitly cited reference year may differ from the title's admission cycle.
        text = title + "\n" + section + "\n" + body
        return any(int(match[1]) == year for expression in (PERIOD, YEAR_HEADING)
                   for match in expression.finditer(text))
    if chunk.get("effective_year") is not None:
        return (chunk["effective_year"] == year
                and (semester is None or chunk.get("semester") == semester))
    periods = {(int(m[1]), int(m[2] or m[3]) if m[2] or m[3] else None)
               for m in PERIOD.finditer(title + "\n" + section)}
    if event.get("period_year") is not None:
        parsed_semester = event.get("academic_term")
        term = int(parsed_semester) if str(parsed_semester) in {"1", "2"} else None
        periods.add((int(event["period_year"]), term))
    if not periods:
        fallback = chunk.get("academic_year") or (url_year if url_year and url_year.isdigit() else None)
        if fallback:
            periods.add((int(fallback), None))
    period_years = {y for y, _ in periods}
    return period_years == {year} and (semester is None or {s for _, s in periods if s is not None} == {semester})


def load_plan(path=PLAN):
    raw = path.read_bytes()
    plan = json.loads(raw)
    if plan.get("schema") != 1:
        raise ValueError("자료 범위표 버전을 확인하세요.")
    areas = plan["areas"]
    cells = plan["cells"]
    identifiers = set()
    if len(areas) != 12 or len(set(areas)) != 12 or {cell.get("area") for cell in cells} != set(areas):
        raise ValueError("자료 범위표에 학교 전체 12개 분야가 필요합니다.")
    for cell in cells:
        identity = tuple(cell.get(field) for field in ("area", "topic", "audience", "facet", "year", "semester", "period_kind"))
        if identity in identifiers or not all(identity[:4]) or not cell.get("sources") or not cell.get("terms"):
            raise ValueError("자료 범위표의 필수 항목, 출처 및 근거 문구를 확인하세요.")
        if not all(isinstance(term, str) and term.strip() for term in cell["terms"]):
            raise ValueError("자료 범위표의 근거 문구를 확인하세요.")
        if cell.get("semester") is not None and (cell["semester"] not in (1, 2) or cell.get("year") is None):
            raise ValueError("학기에는 적용 학년도가 필요합니다.")
        if cell.get("period_kind") not in (None, "published", "reference"):
            raise ValueError("자료 범위표의 기간 유형을 확인하세요.")
        for source in cell["sources"]:
            source_key(source if isinstance(source, str) else source["url"])
            if isinstance(source, dict) and "terms" in source and (
                    not source["terms"] or not all(isinstance(term, str) and term.strip() for term in source["terms"])
            ):
                raise ValueError("대체 출처의 근거 문구를 확인하세요.")
        identifiers.add(identity)
    return plan, hashlib.sha256(raw).hexdigest()


def fields(chunk):
    if isinstance(chunk, dict):
        return chunk
    return {name: getattr(chunk, name, None) for name in ("url", "title", "section", "text", "academic_year",
                                                          "published", "effective_year", "semester")}


def coverage_events(rows):
    events = {}
    for row in rows:
        try:
            events[source_key(row["url"])] = row
        except ValueError:
            continue
    return events


def aliases(events, key):
    """Use recorded link ancestry as well as mode=view/fdn board aliases."""
    seen = set()
    while key and key not in seen and len(seen) < 5:
        seen.add(key)
        yield key
        if board := source_board(key):
            yield board
        parent = events.get(key, {}).get("parent")
        try:
            key = source_key(parent) if parent else None
        except ValueError:
            return


def witness_patterns(terms):
    return tuple(re.compile((r"(?<![\d.,])" if term[0].isdigit() else "") + re.escape(term)
                            + (r"(?!\d|[.,]\d)" if term[-1].isdigit() else ""))
                 for term in map(normalize, terms))


def cell_result(cell, events, records, boards, board_events):
    found, statuses, sources = defaultdict(list), set(), []
    for source in cell["sources"]:
        is_board = isinstance(source, dict) and source.get("board") is True
        key = source_key(source if isinstance(source, str) else source["url"])
        terms = source.get("terms", cell["terms"]) if isinstance(source, dict) else cell["terms"]
        patterns = witness_patterns(terms)
        sources.append(key)
        event = events.get(key, {})
        if status := event.get("status"):
            statuses.add(status)
        if is_board:
            statuses.update(candidate["status"] for child, candidate in board_events.get(key, ())
                            if relevant_period({"title": candidate.get("entity")}, candidate, child, cell))
        for position, chunk in (boards if is_board else records).get(key, {}).items():
            found[position].append((chunk, patterns))
    matched = []
    scoped_out, unverified, live_evidence = False, False, False
    for options in found.values():
        chunk = options[0][0]
        key = source_key(chunk["url"])
        event = events.get(key, {})
        if event.get("status") in RESTRICTED | WITHDRAWN:
            statuses.add(event["status"])
            continue
        live_evidence = True
        text = normalize(chunk.get("text") or "")
        if (not relevant_period(chunk, event, key, cell)
                or not any(all(pattern.search(text) for pattern in patterns) for _, patterns in options)):
            scoped_out = True
            continue
        if (event.get("status") in REVIEW
                or ("OCR" in (chunk.get("section") or "") and not event.get("ocr_verified"))):
            unverified = True
            continue
        matched.append(chunk["url"])

    if matched:
        status = "verified"
    elif unverified or statuses & REVIEW:
        status = "needs_review"
    elif scoped_out:
        status = "wrong_scope"
    elif not live_evidence and statuses & RESTRICTED:
        status = "restricted"
    elif statuses & EXTRACTION_FAILED:
        status = "extract_failed"
    elif statuses & {"pending", "queued", "pending_refresh"}:
        status = "queued"
    else:
        status = "missing"
    return {**cell, "status": status, "sources": sources, "matched_urls": sorted(set(matched)),
            "collector_statuses": sorted(statuses)}


def measure_coverage(manifest_coverage, chunks, *, catalog=None, plan=None):
    if catalog is None:
        catalog = json.loads(CATALOG.read_bytes())
    plan, digest = load_plan() if plan is None else (plan, hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest())
    events = coverage_events(manifest_coverage)
    route_rows = {}
    for item in catalog:
        key = source_key(item["url"])
        status = events.get(key, {}).get("status", "queued")
        route_rows[key] = {"url": key, "title": item["title"], "area": item["area"], "status": status,
                           "processed": status in PROCESSED, "restricted": status in RESTRICTED}
    routes = list(route_rows.values())
    processed = sum(route["processed"] for route in routes)

    records, boards = defaultdict(dict), defaultdict(dict)
    board_events = defaultdict(list)
    watch_boards = {source_key(source["url"]) for cell in plan["cells"] for source in cell["sources"]
                    if isinstance(source, dict) and source.get("board")}
    for key, event in events.items():
        for parent in watch_boards.intersection(aliases(events, key)):
            board_events[parent].append((key, event))
    ancestry = {}
    for position, row in enumerate(chunks):
        chunk = fields(row)
        try:
            key = source_key(chunk["url"])
        except ValueError:
            continue
        records[key][position] = chunk
        if key not in ancestry:
            ancestry[key] = watch_boards.intersection(aliases(events, key))
        for parent in ancestry[key]:
            boards[parent][position] = chunk

    cells = [cell_result(cell, events, records, boards, board_events) for cell in plan["cells"]]
    areas = {}
    for name in plan["areas"]:
        counts = Counter(cell["status"] for cell in cells if cell["area"] == name)
        required, verified = sum(counts.values()), counts["verified"]
        areas[name] = {"required": required, "verified": verified, "counts": dict(counts),
                       "coverage": verified / required if required else 0.0,
                       "passed": required > 0 and verified * 100 >= required * 90}
    return {"plan_sha256": digest, "areas": areas, "cells": cells,
            "routes": {"count": len(routes), "processed": processed,
                       "restricted": sum(row["restricted"] for row in routes),
                       "coverage": processed / len(routes) if routes else 0.0, "entries": routes},
            "checks": {"route_processing": bool(routes) and processed * 100 >= len(routes) * 95,
                       "required_material": bool(areas) and all(area["passed"] for area in areas.values())}}
