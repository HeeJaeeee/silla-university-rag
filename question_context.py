"""Build bounded search context from prior user and assistant turns."""

import re
from datetime import datetime, timedelta, timezone

HISTORY_SIZE = 8
FOLLOWUP = re.compile(r"^(?:그럼|그러면|그렇다면|그리고|거긴|그건|같은|그(?=\s+제?\s*\d{2,4}\s*차)|"
                      r"(?:그\s*(?:곳|때|거|과목|학과|대학원|기관|센터|기준|신청|은행|부서|선발|파견|전공|파트|회의|이사회|조건|비용)"
                      r"|거기)(?:에서는|에서|으로|에도|에|의|은|는|이|가|도)?)(?:\s+|[,，]\s*)")
FIRST_REFERENCE = re.compile(r"(?:맨\s*)?처음\s*(?:에\s*)?(?:말한|물어본|봤던|본|질문(?:에서|의)?)")
FOLLOWUP_CONDITION = re.compile(
    r"^(?:방학\s*중|학기\s*중|직전\s*학기|신청(?:한)?\s*(?:후|다음)|지원(?:한)?\s*후|"
    r"학점\s*조건|대리인(?:이라면|이면)|비용은|그\s*사유|기숙사\s*배정에서는|"
    r"시험을\s*치를\s*때도|잃어버려서|면접을\s*준비)"
)
SERIAL = re.compile(r"제?\s*(\d{2,4})\s*차")
ORDINAL_WORDS = ("첫", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉")
ORDINAL = re.compile(r"([1-9])\s*번(?:째|은|는)?(?=\s|[?!.,]|$)|(" + "|".join(ORDINAL_WORDS) + r")\s*번째")
TURN_UNITS = r"질문|답변|응답|지시문?|메시지|대화|턴|차례|번(?:\s*째)?"
TURN_NAMES = {"한": 1, **{word: index for index, word in enumerate(ORDINAL_WORDS, 1)}}
TURN_REFERENCE = re.compile(
    rf"(?<![가-힣A-Za-z0-9])(?:(\d{{1,2}}|{'|'.join(TURN_NAMES)})\s*(?:{TURN_UNITS})\s*"
    rf"(?:이전|전)(?=\s|[에의이은는과보처하랑,?？.]|$)|(?:바로\s*전|직전|이전)\s*(?={TURN_UNITS}))"
    rf"(?:에서|에|의)?\s*(?:(?:{TURN_UNITS})(?:에서|에는|에|의|은|는|을|를|과|하고)?)?"
)
REFERENCE = re.compile(
                       r"(?:앞서|아까|방금|전에|앞에서)\s*(?:말한|얘기한|언급한|추천한)|"
                       r"(?:^|\s)(?:그때|아까|앞서)(?=\s)|"
                       r"그중|그 중|그 답|그 방법|그 시설|그 비용|그 내용|그 조건|그 과목|그 학과|그 기관|"
                       r"더 자세히|좀 더 자세히|다시 설명|요약해|표로 정리")
NUMBERED_LINE = re.compile(r"(?m)^\s*\**\s*(?:(\d{1,2})[.)]|([①-⑨]))\s*(.+)$")
YEAR = re.compile(r"(?<!\d)(?:20\d{2}\s*(?:학년도|년도|년|학번)|\d{2}\s*학번|20\d{2}(?=\s*[-./]\s*[12]\s*학기))")
YEAR_ONLY = re.compile(rf"({YEAR.pattern}|올해|내년|작년)(?:\s*(?:은|는|도|의 경우|이야|야|입니다|이에요|예요))?\s*[?？.]?")
CORRECTION = re.compile(r"^(?:아니(?:요)?|정정할게(?:요)?|잘못\s*말했어(?:요)?)(?:[,.，]\s*|\s+)")
SCOPE_ENDING = r"\s*(?:은|는|도|이야|야|입니다|이에요|예요|의 경우)?\s*[?？.!]?"
SEMESTER = re.compile(r"(?<!\d)[12]\s*학기")
SEMESTER_REPLY = re.compile(r"([12]\s*학기)" + SCOPE_ENDING)
CREDIT_REPLY = re.compile(r"(\d{1,3}\s*학점)(?:\s*(?:이수했어(?:요)?|들었어(?:요)?|했어(?:요)?))?" + SCOPE_ENDING)
EARNED_CREDIT = re.compile(r"(?:현재까지|지금까지|현재)\s*(\d{1,3}\s*학점)|"
                           r"(\d{1,3}\s*학점)\s*(?:이수했|들었|취득했|했어)")
PERIOD = re.compile(r"(?<!\d)(20\d{2})\s*(?:학년도|년도|년|[-./](?=\s*[12]\s*학기))"
                    r"(?:\s*([12])\s*학기)?")
COMPARISON = re.compile(r"비교|차이|증감|얼마\s*(?:올랐|내렸|인상|인하)|달라졌|다르")
AUDIENCES = ("일반대학", "학부", "재학생", "신입생", "편입생", "외국인", "유학생", "대학원생", "초과학기생")
RELATIVE_YEARS = {"재작년": -2, "작년": -1, "지난해": -1, "올해": 0, "내년": 1}
ATTRIBUTE = re.compile(r"(?:운영\s*시간|이용\s*시간|전화(?:번호)?|위치|신청\s*(?:기간|방법)|"
                       r"(?:복수|부|다)전공|전공필수|교양(?:학점)?|학점|비용|요금|자격|시기|"
                       r"신청\s*기한|필요\s*서류|제출처|유효\s*기간|환불\s*(?:기준|방법)|"
                       r"예약\s*(?:방법|기간)|문의처|신청|접수|제출\s*서류|담당\s*부서|얼마(?:야)?)(?:은|는|이|가|도)?(?:\s*(?:어떻게\s*(?:해요?|하나요)|뭐(?:야|예요)|언제(?:야|예요)|어디(?:야|예요)|알려\s*줘))?\s*[?？.]?")
SUBJECT = re.compile(r"[가-힣A-Za-z0-9·]+(?:학과|학부|대학원|과학대학|지원센터|관리팀)|"
                     r"(?:도서관|운동장|테니스장|체육관|캠퍼스|식당|기숙사|생활관|편의점)"
                     r"(?=(?:에서는|에서|으로|에게|에도|에|은|는|이|가|을|를|과|와|의|도)?(?:[^가-힣]|$))")
DEPARTMENT_REPLY = re.compile(
    r"(?:(?:저는|나는|전|난|소속은)\s+)?([가-힣A-Za-z0-9·ㆍ& ]{1,40}?(?:학과|학부|전공))"
    r"\s*(?:이야|야|입니다|이에요|예요|요|기준으로)?[.!。]?\s*"
)
ACADEMIC_SCOPE = re.compile(r"졸업|학점|교육과정|교과목|전공필수|수강")
TOPIC_WORD = re.compile(r"[가-힣]{3,}|[A-Za-z0-9]{3,}")
PARTICLE = re.compile(r"(?:에서는|으로는|에서도|에는|에서|으로|이나|이랑|에게|은|는|이|가|을|를|과|와|의|도)$")
GENERIC_WORDS = {
    "관련", "내용", "설명", "안내", "방법", "비용", "기간", "절차", "신청", "위치", "운영", "문의", "담당",
    "말한", "얘기한", "언급한", "추천한", "알려줘", "기억해", "다시", "자세히", "정리해", "언제야", "어디야",
}


def relative_offsets(question):
    return list(dict.fromkeys(
        int(match[1]) if match[1] and match[1].isascii() else TURN_NAMES.get(match[1], 1)
        for match in TURN_REFERENCE.finditer(question)
    ))


def resolve_question(question, previous=()):
    context = ""
    scopes = []
    for item in [*previous[-HISTORY_SIZE:], question]:
        item = item.strip()
        offsets = relative_offsets(item)
        if offsets:
            context = scopes[-offsets[0]] if 1 <= offsets[0] <= len(scopes) else ""
            item = TURN_REFERENCE.sub(" ", item).strip(" ,.")
        first = FIRST_REFERENCE.search(item)
        if first and scopes:
            context = scopes[0]
        marker = FOLLOWUP.match(item)
        detail = item[marker.end():].strip() if marker else item
        base = context.split("\n후속 질문: ", 1)[0].rstrip("?？. ")[:280]
        correction = CORRECTION.match(detail)
        if correction:
            detail = detail[correction.end():].strip()
        replacement = YEAR_ONLY.fullmatch(detail)
        department = DEPARTMENT_REPLY.fullmatch(detail)
        prior_department = SUBJECT.search(base)
        credits = CREDIT_REPLY.fullmatch(detail)
        earned = list(EARNED_CREDIT.finditer(base)) if credits else []
        semester = SEMESTER_REPLY.fullmatch(detail)
        terms = list(SEMESTER.finditer(base)) if semester else []
        if department and ACADEMIC_SCOPE.search(base) and (not prior_department or correction):
            name = department[1].strip()
            context = (base[:prior_department.start()] + name + base[prior_department.end():]
                       if prior_department else name + " " + base)
        elif credits and len(earned) == 1 and ACADEMIC_SCOPE.search(base):
            match = earned[0]
            start, end = match.span(1 if match[1] else 2)
            context = base[:start] + credits[1] + base[end:]
        elif semester and len(terms) == 1:
            start, end = terms[0].span()
            context = base[:start] + semester[1] + base[end:]
        elif base and replacement:
            target = replacement[1]
            matches = list(YEAR.finditer(base))
            if len({match[0] for match in matches}) > 1:
                context = item
            elif matches:
                context = YEAR.sub(lambda _: target, base) + "?"
            else:
                context = base + " " + target + "?"
        elif base and (not SUBJECT.search(detail) or first or FOLLOWUP_CONDITION.search(detail)) and (
                offsets or first or marker or REFERENCE.search(detail) or ORDINAL.search(detail)
                or ATTRIBUTE.fullmatch(detail) or FOLLOWUP_CONDITION.search(detail)):
            current_year = YEAR.search(detail)
            if current_year:
                base = (YEAR.sub(lambda _: current_year[0], base)
                        if YEAR.search(base) else base + " " + current_year[0])
            if (serials := set(SERIAL.findall(detail))) and not serials.issubset(SERIAL.findall(base)):
                base = SERIAL.sub("", base)
            context = base + "\n후속 질문: " + detail
        else:
            context = item
        scopes.append(context)
    return context


def valid_history(items):
    return isinstance(items, list) and len(items) <= HISTORY_SIZE and all(
        isinstance(item, str) and len(item) <= 1000
        or isinstance(item, dict) and isinstance(item.get("question"), str)
        and isinstance(item.get("answer", ""), str)
        and len(item["question"]) <= 1000 and len(item.get("answer", "")) <= 1200
        and isinstance(item.get("source_urls", []), list) and len(item.get("source_urls", [])) <= 3
        and all(isinstance(url, str) and 0 < len(url) <= 360 and not re.search(r"[\ud800-\udfff]", url)
                for url in item.get("source_urls", []))
        for item in items
    )


def topic_words(text):
    words = set()
    for match in TOPIC_WORD.finditer(text.lower()):
        word = PARTICLE.sub("", match[0])
        if len(word) >= 3 and word not in GENERIC_WORDS:
            words.add(word)
    return words


def named_anchor(question, turns):
    named = set(SUBJECT.findall(question))
    words = topic_words(question) - named
    scored = []
    for index, turn in enumerate(turns):
        key, reply = turn["question"], turn["answer"]
        score = sum(8 for name in named if name in key or name in reply)
        score += sum(3 if word in key.lower() else 1 for word in words
                     if word in key.lower() or word in reply.lower())
        scored.append((score, index))
    score, index = max(scored)
    return index if score >= 3 else None


def anchored_query(detail, indices, turns):
    """Use the referenced turns and their own antecedents for retrieval."""
    questions = [turn["question"] for turn in turns]
    subjects = []
    for index in indices:
        subject = resolve_question(questions[index], questions[:index])
        subject = subject.split("\n후속 질문: ", 1)[0].rstrip("?？. ")[:220]
        if subject not in subjects:
            subjects.append(subject)
    if len(subjects) == 1 and YEAR_ONLY.fullmatch(detail):
        return resolve_question(detail, subjects)
    if YEAR.search(detail):
        subjects = [YEAR.sub("", subject) for subject in subjects]
    if not detail:
        return "\n".join(subjects)
    return "\n".join([*subjects, f"후속 질문: {detail}"])


def answer_option(answer, number):
    return next((text.strip("* ") for n, symbol, text in NUMBERED_LINE.findall(answer)
                 if (int(n) if n else ord(symbol) - ord("①") + 1) == number), "")


def comparison_requests(question, turns, indices):
    if not COMPARISON.search(question):
        return []
    current_year = datetime.now(timezone(timedelta(hours=9))).year
    dated = re.sub("|".join(RELATIVE_YEARS), lambda match: f"{current_year + RELATIVE_YEARS[match[0]]}년", question)
    periods = [(int(year), int(term) if term else None) for year, term in PERIOD.findall(dated)]
    if len(periods) not in (1, 2):
        return []
    anchor = turns[indices[0]] if indices else turns[-1] if turns else None
    target = TURN_REFERENCE.sub(" ", PERIOD.sub(" ", dated))
    subjects = [target, target]
    if anchor and (len(periods) == 1 or not (SUBJECT.search(target) or topic_words(target) & {
        "등록금", "장학금", "수업료", "수강", "학점", "졸업", "대관료", "운영시간",
    })):
        history_index = indices[0] if indices else len(turns) - 1
        scope = resolve_question(anchor["question"], [turn["question"] for turn in turns[:history_index]])
        prior_subject = PERIOD.sub(" ", scope.split("\n후속 질문: ", 1)[0])
        inherited = []
        requested = []
        if any(word in scope for word in ("등록금", "수업료", "학비")):
            inherited = [word for word in AUDIENCES if word in scope or word in anchor["answer"][:200]]
            requested = [word for word in AUDIENCES if word in target]
        new_population = bool(requested and not set(requested).issubset(inherited))
        if len(periods) == 1:
            base_dates = PERIOD.findall(scope) or PERIOD.findall(anchor["answer"][:300])
            distinct = list(dict.fromkeys(base_dates))
            if len(distinct) > 1:
                return []
            base_year, base_term = distinct[0] if distinct else (current_year, "")
            year, term = periods[0]
            baseline_term = int(base_term) if base_term else None
            periods = [(year, term or (None if new_population else baseline_term)), (int(base_year), baseline_term)]
        described = target if SUBJECT.search(target) else prior_subject
        if new_population and described == prior_subject:
            described = re.sub("|".join(AUDIENCES), "", described)
        subjects = [f"{described} {' '.join(requested or inherited)}",
                    f"{prior_subject} {' '.join(inherited)}"]
    if len(periods) != 2 or periods[0] == periods[1]:
        return []
    return [{"year": year, "semester": term,
             "query": f"{year}학년도" + (f" {term}학기" if term else "")
             + " " + " ".join(subject.split()).strip("?？., ")}
            for (year, term), subject in zip(periods, subjects, strict=True)]


def prepare_turn(question, previous):
    turns = [
        {"question": (item if isinstance(item, str) else item["question"]).strip(),
         "answer": "" if isinstance(item, str) else item.get("answer", "").strip(),
         "source_urls": [] if isinstance(item, str) else item.get("source_urls", [])}
        for item in previous[-HISTORY_SIZE:]
    ]
    turns = [turn for turn in turns if turn["question"]]
    offsets = relative_offsets(question)
    if any(not 1 <= offset <= len(turns) for offset in offsets) or len(offsets) > 2:
        return (question, {"recent_turns": [], "missing_reference": True}) if offsets else (question, ())
    if not turns:
        comparison = comparison_requests(question, (), ())
        return (question, {"comparison": comparison}) if comparison else (question, ())

    detail = TURN_REFERENCE.sub(" ", question).strip(" ,.") if offsets else question
    ordinal = ORDINAL.search(detail)
    indices = [len(turns) - offset for offset in offsets]
    if not indices and FIRST_REFERENCE.search(detail):
        indices = [0]
    named = named_anchor(detail, turns) if not indices and REFERENCE.search(detail) else None
    if named is not None:
        indices = [named]
    resolved = (anchored_query(detail, indices, turns) if indices else
                resolve_question(detail, [turn["question"] for turn in turns]))
    contextual = bool(indices or resolved != question or ordinal or REFERENCE.search(detail))
    revised_detail = CORRECTION.sub("", FOLLOWUP.sub("", detail)).strip()
    scope_changed = resolved != question and (
        DEPARTMENT_REPLY.fullmatch(revised_detail) or YEAR_ONLY.fullmatch(revised_detail)
        or SEMESTER_REPLY.fullmatch(revised_detail) or CREDIT_REPLY.fullmatch(revised_detail)
    )

    anchor = turns[indices[0]] if indices else turns[-1]
    hint = ""
    if ordinal:
        number = int(ordinal[1]) if ordinal[1] else ORDINAL_WORDS.index(ordinal[2]) + 1
        candidates = indices or range(len(turns) - 1, -1, -1)
        for index in candidates:
            anchor = turns[index]
            hint = answer_option(anchor["answer"], number)
            if hint:
                if not indices and not SUBJECT.search(detail):
                    indices = [index]
                    resolved = anchored_query(detail, indices, turns)
                break
    elif contextual and not scope_changed and not YEAR.search(detail) and (
        not (serials := set(SERIAL.findall(detail))) or serials.issubset(SERIAL.findall(anchor["question"]))
    ):
        hint = YEAR.sub("", anchor["answer"].split("\n", 1)[0])
    recent = [turns[index] for index in indices] if indices else turns[-2:]
    answer_limit = 450 if indices else 300
    context = {
        "recent_turns": [{"question": turn["question"][:220], "answer": turn["answer"][:answer_limit]} for turn in recent],
    }
    if indices:
        context["referenced_turns_ago"] = [len(turns) - index for index in indices]
    if contextual and not scope_changed:
        from university import official_url

        urls = [url for turn in (recent if indices else [anchor]) for url in turn["source_urls"] if official_url(url)]
        if urls:
            context["prior_sources"] = list(dict.fromkeys(urls))[:3]
    if comparison := comparison_requests(question, turns, indices):
        context["comparison"] = comparison
        resolved = "\n".join(item["query"] for item in comparison)
    if resolved != question:
        context["search_scope"] = resolved[:380]
    if hint:
        context["reference_hint"] = hint[:160]
        resolved += "\n" + hint[:120]
    return resolved, context


def named_departments(normalized):
    from rag import DEPARTMENTS, DEPARTMENT_ALIASES

    return [department for department, aliases in zip(DEPARTMENTS, DEPARTMENT_ALIASES)
            if any(alias in normalized for alias in aliases)]
