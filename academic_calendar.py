"""Date range queries over the indexed official academic calendar."""

import re
from calendar import monthrange
from dataclasses import replace
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit


PERIOD_PREFIX = "calendar-period-"
EVENT_DATES = re.compile(r"^일정: (\d{4}-\d{2}-\d{2})(?: ~ (\d{4}-\d{2}-\d{2}))?$", re.MULTILINE)


def remaining_period(question, today, years):
    remaining = re.search(r"남은|남아|이후|앞으로|연말까지", question)
    if ("학사일정" not in question or not (remaining or re.search(r"이번달|다음달|이번주|다음주", question))
            or re.search(r"학사일정중|포함여부|내년|작년|내일|어제", question)
            or years - {today.year}):
        return None
    if "다음달" in question:
        start = today.replace(day=monthrange(today.year, today.month)[1]) + timedelta(days=1)
        end = start.replace(day=monthrange(start.year, start.month)[1])
        return start, end
    if "이번달" in question:
        start = today if remaining else today.replace(day=1)
        return start, today.replace(day=monthrange(today.year, today.month)[1])
    if "다음주" in question:
        start = today + timedelta(days=7 - today.weekday())
        return start, start + timedelta(days=6)
    if "이번주" in question:
        monday = today - timedelta(days=today.weekday())
        return today if remaining else monday, monday + timedelta(days=6)
    return today, today.replace(month=12, day=31)


def exam_period(question, today, years):
    exam = re.search(r"기말고사|중간고사", question)
    semester = re.search(r"([12])학기", question)
    if not (exam and semester and re.search(r"언제|기간|일정|날짜|며칠|몇월", question)) or len(years) > 1:
        return None
    year = next(iter(years), today.year + ("내년" in question) - ("작년" in question))
    if semester[1] == "1":
        return date(year, 3, 1), date(year, 8, 31), exam[0]
    return date(year, 9, 1), date(year, 12, 31), exam[0]


def calendar_evidence(chunks, start, end, event=None):
    documents = {}
    for chunk in chunks:
        if not start.year - 1 <= (chunk.academic_year or 0) <= end.year:
            continue
        url = urlsplit(chunk.url)
        params = parse_qs(url.query)
        if (url.scheme != "https" or url.netloc != "www.silla.ac.kr"
                or params.get("pCode") != ["sillacalendar"]):
            continue
        stamp = EVENT_DATES.search(chunk.text)
        if not stamp:
            continue
        try:
            first, last = (date.fromisoformat(value) for value in (stamp[1], stamp[2] or stamp[1]))
        except ValueError:
            continue
        if chunk.url not in documents:
            documents[chunk.url] = (chunk, set())
        if first <= last and first <= end and last >= start and (event is None or event in chunk.section):
            documents[chunk.url][1].add((first, last, chunk.section))

    current = [(chunk, items) for chunk, items in documents.values() if chunk.academic_year == end.year]
    if not current:
        return []
    source = current[0][0]
    events = set().union(*(items for _, items in current))
    available = [(source, events)]
    for chunk, items in documents.values():
        if chunk.academic_year != end.year and (extra := items - events):
            available.append((chunk, extra))
            events.update(extra)
    ordered = sorted(events)
    lines = [f"**{start.isoformat()} ~ {end.isoformat()} 학사일정** (한국 시간)" if event is None
             else f"**{start.year}학년도 {'1' if start.month == 3 else '2'}학기 {event}**"]
    lines.extend(f"- {first.isoformat()}{f' ~ {last.isoformat()}' if first != last else ''} | {title}"
                 for first, last, title in ordered)
    if not ordered:
        lines.append("공식 달력에서 이 기간에 해당하는 일정이 확인되지 않습니다.")
    return [replace(chunk, id=PERIOD_PREFIX + str(i), text="\n".join(lines) if i == 0 else
                    "\n".join(f"{first.isoformat()} ~ {last.isoformat()} | {title}"
                              for first, last, title in sorted(items)),
                    section="기간별 학사일정")
            for i, (chunk, items) in enumerate(available)]
