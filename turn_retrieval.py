"""Find period-specific evidence and compare verified numeric values."""

from dataclasses import replace
from decimal import Decimal
import re
from urllib.parse import parse_qs, urlsplit

from academic_calendar import EVENT_DATES
from question_context import PERIOD
from rag import compact
from university import official_url


CHANGE_AMOUNT = re.compile(r"얼마|차액|증감|올랐|올라|내렸|인상|인하|몇\s*(?:원|학점|시간|명|회|일|점)|증가|감소")
AUDIENCE = re.compile(r"초과학기생|대학원생|신입생|편입생|재학생|외국인|유학생")
FEES = re.compile(r"등록금|수업료|학비")
FEE_COLUMN = re.compile(r"(공학\s*[·∙ㆍ/]\s*예능|인문\s*[·∙ㆍ/]\s*사회|"
                        r"이학\s*[·∙ㆍ/]\s*체육|간호\s*[·∙ㆍ/]\s*보건|공학\s*\((?:정비|운항)\))"
                        r"\s*:\s*(\d[\d,]*)")
NUMBER_WITH_UNIT = re.compile(r"\s*(-?\d[\d,]*(?:\.\d+)?)\s*(만원|원|학점|분|시간|일|점|명|회|식)\s*$")
TOPICS = ("등록금", "수업료", "장학금", "대관료", "운영시간", "이용시간", "대출", "졸업", "교육과정", "생활관", "교환학생")


def matches_period(chunk, year, semester):
    dates = PERIOD.findall(chunk.title)
    if chunk.effective_year is not None:
        dates = [(str(chunk.effective_year), str(chunk.semester or ""))]
    elif chunk.academic_year is not None:
        if not dates:
            dates = [(str(chunk.academic_year), "")]
        if (semester in (1, 2) and dates == [(str(year), "")] and chunk.academic_year == year
                and parse_qs(urlsplit(chunk.url).query).get("pCode") == ["sillacalendar"]
                and (stamp := EVENT_DATES.search(chunk.text))):
            first, last = ("03-01", "08-31") if semester == 1 else ("09-01", "12-31")
            return all(f"{year}-{first}" <= day <= f"{year}-{last}" for day in (stamp[1], stamp[2] or stamp[1]))
    return any(int(found) == year and (semester is None or term == str(semester)) for found, term in dates)


def retrieve_turn(engine, query, context, *, profile=None, revision=None):
    options = {}
    if profile is not None:
        options["profile"] = profile
    if revision is not None:
        options["revision"] = revision
    requests = context.get("comparison") if isinstance(context, dict) else None
    if not requests:
        if isinstance(context, dict) and context.get("prior_sources"):
            options["prior_sources"] = context["prior_sources"]
        return engine.retrieve(query, **options)
    groups = []
    related = []
    results = []
    for request in requests:
        found = engine.retrieve(request["query"], **options)
        options["revision"] = found.revision
        options["profile"] = found.profile
        terms = [topic for topic in TOPICS if topic in compact(request["query"])]
        if FEES.search(request["query"]):
            terms = ["등록금", "수업료"]
        same_topic = [row for row in found.chunks if official_url(row.url)
                      and (not terms or any(topic in compact(row.title + row.section + row.text)
                                            for topic in terms))]
        exact = [row for row in same_topic if matches_period(row, request["year"], request["semester"])]
        groups.append(exact)
        related.append([row for row in same_topic if matches_period(row, request["year"], None)])
        results.append(found)
    chunks = []
    citations = []
    allowance = results[0].profile.top_k
    alternatives = []
    for group, candidates in zip(groups, related, strict=True):
        selected = group[:allowance // len(groups)] or candidates[:1]
        numbers = tuple(range(len(chunks) + 1, len(chunks) + len(selected) + 1))
        citations.append(numbers if group else ())
        alternatives.append(numbers if not group else ())
        chunks.extend(selected)
    context["comparison_evidence"] = citations
    context["comparison_related"] = alternatives
    return replace(results[0], chunks=chunks, search_ms=sum(result.search_ms for result in results),
                   context_tokens=sum(result.context_tokens for result in results))


def fee_columns(chunk, query):
    if not FEES.search(chunk.title) or "공식 표 ·" not in chunk.section:
        return []
    engineering = bool(re.search(r"공과대|공대|공학|자동차|컴퓨터공학|전기전자", query))
    standard = "초과학기" not in query and "수업연한" not in query
    if standard and "수강학점" in chunk.text:
        return []
    audience = tuple(sorted(set(AUDIENCE.findall(chunk.title))))
    if not audience:
        return []
    condition = re.search(r"(?:구분|수강학점)\s*:\s*([^|\n]+)", chunk.text)
    if not condition:
        return []
    for label, value in FEE_COLUMN.findall(chunk.text):
        category = compact(label)
        if engineering and category != "공학예능":
            continue
        yield ("등록금", category, audience, compact(condition[1])), Decimal(value.replace(",", "")), "원"


def quantities(chunk, query):
    if FEES.search(query):
        yield from fee_columns(chunk, query)
        return
    if "공식 표 ·" not in chunk.section:
        return
    for line in chunk.text.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) < 2:
            continue
        subject, separator, identity = cells[0].partition(":")
        name = compact(identity.split("(", 1)[0])
        if not separator or len(name) < 2 or name not in compact(query):
            continue
        for cell in cells[1:]:
            label, separator, raw = cell.partition(":")
            match = NUMBER_WITH_UNIT.fullmatch(raw) if separator else None
            if not match:
                continue
            number, unit = match.groups()
            value = Decimal(number.replace(",", ""))
            if unit == "만원":
                value, unit = value * 10000, "원"
            conditions = tuple(compact(other) for other in cells[1:]
                               if other != cell and not NUMBER_WITH_UNIT.fullmatch(other.partition(":")[2]))
            yield (compact(subject), compact(identity), compact(label), conditions), value, unit


def comparison_answer(question, chunks, context):
    """Return a deterministic response for unsupported or numeric comparisons."""
    from qwen import Answer

    requests = context["comparison"]
    groups = context.get("comparison_evidence", ((), ()))
    labels = [f'{item["year"]}학년도' + (f' {item["semester"]}학기' if item["semester"] else "")
              for item in requests]
    if all(groups) and not (CHANGE_AMOUNT.search(question) or all(FEES.search(item["query"]) for item in requests)):
        return None
    values = []
    for request, group in zip(requests, groups, strict=True):
        options = {}
        for number in group:
            for scope, value, unit in quantities(chunks[number - 1], request["query"]):
                options.setdefault((scope, unit), {}).setdefault(value, number)
        values.append(options)
    compared, citations = [], []
    for key in sorted(values[0].keys() & values[1].keys()):
        if len(values[0][key]) != 1 or len(values[1][key]) != 1:
            continue
        (previous, first), (current, second) = (next(iter(options[key].items())) for options in values)
        scope, unit = key
        delta = current - previous
        amount = f"{abs(delta):,}{unit}"
        conclusion = ("같습니다." if not delta else
                      f"{labels[1]} 기준이 {amount} {'높습니다' if delta > 0 else '낮습니다'}.")
        name = "공학·예능 계열 등록금" if scope[:2] == ("등록금", "공학예능") else "비교 기준"
        if len(values[0].keys() & values[1].keys()) > 1 and scope[0] == "등록금":
            name += f" ({scope[-1]})"
        compared.append(f"{name}은 {labels[0]} {previous:,}{unit}, "
                        f"{labels[1]} {current:,}{unit}으로 확인됩니다. {conclusion}")
        citations.extend((first, second))
    if compared:
        return Answer("answered", "\n".join(compared), tuple(dict.fromkeys(citations)))
    lines, citations = [], []
    related = context.get("comparison_related", ((), ()))
    for label, options, group, other in zip(labels, values, groups, related, strict=True):
        if not group:
            lines.append(f"{label}에 해당하는 공식 근거를 확인하지 못했습니다.")
            if other:
                lines.append(f"같은 해의 관련 자료는 확인했습니다. {chunks[other[0] - 1].title}")
                citations.append(other[0])
        elif options:
            ((scope, unit), alternatives) = next(iter(options.items()))
            value, number = next(iter(alternatives.items()))
            audience = f"({'·'.join(scope[2])})" if scope[0] == "등록금" else ""
            lines.append(f"{label}{audience} 자료에서 {value:,}{unit}을 확인했습니다.")
            citations.append(number)
        else:
            lines.append(f"{label}에 해당하는 공식 자료를 첨부했습니다.")
            citations.append(group[0])
    return Answer("insufficient", "\n".join(lines + ["같은 대상과 조건의 값을 확인하면 차이를 계산할 수 있습니다."]),
                  tuple(citations))
