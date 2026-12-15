"""Run and resume the six RAG benchmark configurations against one corpus revision."""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from statistics import median
from urllib.parse import parse_qsl, urlsplit


ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "data" / "university_evaluation.json"
PRESETS = {
    "baseline": (4, 192, "rank"),
    "top8": (8, 192, "rank"),
    "chunk384": (4, 384, "rank"),
    "alternating": (4, 192, "ends"),
    "chunk384_top8": (8, 384, "rank"),
    "all": (8, 384, "ends"),
}
TOKEN_UNIT = "E5 tokenizer approximation for retrieved evidence"
SCORING = (
    "Answer score uses a human-labeled exact-phrase rubric with explicit rejected phrases and a "
    "simple negation check. Review stored answers for semantic errors and ungrounded extra claims. "
    "A citation pass requires support for every gold fact and no citation outside those facts. "
    "An unavailable call is counted separately from an insufficient response."
)


def load_cases(path=FIXTURES):
    raw = path.read_bytes()
    dataset = json.loads(raw)
    if dataset.get("schema") != 1:
        raise ValueError("지원하지 않는 평가 문항 형식입니다.")
    cases = {split: dataset[split] for split in ("tuning", "final")}
    if [len(cases[split]) for split in cases] != [12, 36]:
        raise ValueError("튜닝 12문항과 최종 36문항이 필요합니다.")
    if sum(case["expected"] == "insufficient" for case in cases["final"]) != 6:
        raise ValueError("최종 평가에 근거 부족 문항 6개가 필요합니다.")
    all_cases = cases["tuning"] + cases["final"]
    if len({case["id"] for case in all_cases}) != len(all_cases):
        raise ValueError("평가 문항 ID가 중복되었습니다.")
    for case in all_cases:
        if case["expected"] not in {"answered", "insufficient"}:
            raise ValueError(f"잘못된 응답 유형: {case['id']}")
        if bool(case["facts"]) != (case["expected"] == "answered"):
            raise ValueError(f"문항의 정답 근거와 응답 유형이 다릅니다: {case['id']}")
        for fact in case["facts"]:
            if not (fact["answer"] and all(fact["answer"]) and fact["sources"]):
                raise ValueError(f"정답 문구 또는 근거가 없습니다: {case['id']}")
            if any(not source["url"].startswith("https://") or not source["terms"]
                   or not all(source["terms"]) for source in fact["sources"]):
                raise ValueError(f"근거 URL 또는 원문 문구가 없습니다: {case['id']}")
    return cases, hashlib.sha256(raw).hexdigest()


def normalize(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold())


def has_phrase(normalized_text, phrase, *, check_negation=False):
    phrase = normalize(phrase)
    boundary_before = r"(?<![\d.])" if phrase[0].isdigit() else ""
    boundary_after = r"(?!\d|\.\d)" if phrase[-1].isdigit() else ""
    for match in re.finditer(boundary_before + re.escape(phrase) + boundary_after, normalized_text):
        tail = normalized_text[match.end():]
        if not check_negation or not re.match(r"(?:이|가|은|는)?(?:아니|아닙|아님|않)", tail):
            return True
    return False


def url_identity(value):
    parsed = urlsplit(value)
    return parsed.scheme, parsed.netloc.lower(), parsed.path, sorted(parse_qsl(parsed.query))


@lru_cache(maxsize=4096)
def evidence_pattern(phrase):
    phrase = normalize(phrase)
    segments = re.findall(r"\d+|[^\d]", phrase)
    body = r"\s*".join(map(re.escape, segments))
    before = r"(?<![\d.,])" if phrase[0].isdigit() else ""
    after = r"(?!\d|[.,]\d)" if phrase[-1].isdigit() else ""
    return re.compile(before + body + after)


def evidence_matches(chunk, source):
    if url_identity(chunk.url) != url_identity(source["url"]):
        return False
    if source.get("page") is not None and chunk.page != source["page"]:
        return False
    text = unicodedata.normalize("NFKC", chunk.text).casefold()
    return all(evidence_pattern(term).search(text) for term in source["terms"])


def answer_scopes(text, facts):
    mentions = []
    for index, fact in enumerate(facts):
        for subject in fact.get("subject", ()):
            mentions.extend(
                (match.start(), -match.end(), index)
                for match in re.finditer(re.escape(normalize(subject)), text)
            )
    ordered = []
    for start, reverse_end, index in sorted(mentions):
        if not ordered or start >= ordered[-1][1]:
            ordered.append((start, -reverse_end, index))
    scopes = [[text] if not fact.get("subject") else [] for fact in facts]
    for offset, (_, end, index) in enumerate(ordered):
        next_start = ordered[offset + 1][0] if offset + 1 < len(ordered) else len(text)
        scopes[index].append(text[end:next_start])
    return scopes


def score_run(case, chunks, response):
    facts = case["facts"]
    matches = [
        [
            number for number, chunk in enumerate(chunks, 1)
            if any(evidence_matches(chunk, source) for source in fact["sources"])
        ]
        for fact in facts
    ]
    score = {
        "expected": case["expected"],
        "retrieval_hit": any(matches) if facts else None,
        "retrieval_complete": all(matches) if facts else None,
        "gold_facts_retrieved": sum(bool(ids) for ids in matches),
        "gold_fact_count": len(facts),
        "evidence_by_fact": matches,
        "answer_correct": None,
        "citations_correct": None,
        "missing_answer_facts": [],
        "rejected_answer_phrases": [],
        "error_type": None,
    }
    if response is None:
        return score
    if response.status == "unavailable":
        if "시간이 초과" in response.text:
            score["error_type"] = "timeout"
        elif status := re.search(r"HTTP (\d{3})", response.text):
            score["error_type"] = f"http_{status[1]}"
        elif "연결할 수 없습니다" in response.text:
            score["error_type"] = "connection"
        elif "확인할 수 있는 형식" in response.text:
            score["error_type"] = "invalid_response"
        else:
            score["error_type"] = "unavailable"
        return score
    if case["expected"] == "insufficient":
        score["answer_correct"] = response.status == "insufficient"
        return score
    if response.status != "answered":
        score["answer_correct"] = score["citations_correct"] = False
        score["missing_answer_facts"] = list(range(1, len(facts) + 1))
        return score

    text = normalize(response.text)
    score["missing_answer_facts"] = [
        number for number, (fact, scopes) in enumerate(zip(facts, answer_scopes(text, facts)), 1)
        if not any(has_phrase(scope, phrase, check_negation=True) for scope in scopes for phrase in fact["answer"])
    ]
    score["rejected_answer_phrases"] = [
        phrase for phrase in case.get("reject", []) if has_phrase(text, phrase, check_negation=True)
    ]
    score["answer_correct"] = not (score["missing_answer_facts"] or score["rejected_answer_phrases"])
    cited = set(response.citations)
    score["citations_correct"] = (
        bool(cited) and all(cited.intersection(ids) for ids in matches)
        and cited.issubset({number for ids in matches for number in ids})
    )
    return score


def serialize_evidence(chunks):
    return [
        {
            "citation": number, "chunk_id": chunk.id, "record_id": getattr(chunk, "record_id", None),
            "url": chunk.url, "page": chunk.page, "title": chunk.title, "text": chunk.text,
        }
        for number, chunk in enumerate(chunks, 1)
    ]


def checkpoint(output, artifact):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=output.parent, encoding="utf-8", delete=False) as file:
        path = Path(file.name)
        try:
            json.dump(artifact, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.close()
            path.replace(output)
        finally:
            path.unlink(missing_ok=True)


def median_or_none(values):
    return round(median(values), 2) if values else None


def summarize(runs, *, mode, split, case_count, tuning_selection):
    profiles = {}
    for preset in PRESETS:
        group = [run for run in runs.values() if run["preset"] == preset]
        known = [run for run in group if run["score"]["expected"] == "answered"]
        unsupported = [run for run in group if run["score"]["expected"] == "insufficient"]
        responses = [run for run in group if run["response_status"] in {"answered", "insufficient"}]
        problems = {}
        for run in group:
            if kind := run["score"]["error_type"]:
                problems[kind] = problems.get(kind, 0) + 1
        profiles[preset] = {
            "runs": len(group),
            "supported_cases": len(known),
            "unsupported_cases": len(unsupported),
            "retrieval_hit": sum(run["score"]["retrieval_hit"] is True for run in known),
            "retrieval_complete": sum(run["score"]["retrieval_complete"] is True for run in known),
            "gold_facts_retrieved": sum(run["score"]["gold_facts_retrieved"] for run in known),
            "gold_fact_count": sum(run["score"]["gold_fact_count"] for run in known),
            "answer_correct": sum(run["score"]["answer_correct"] is True for run in known),
            "citations_correct": sum(run["score"]["citations_correct"] is True for run in known),
            "abstention_correct": sum(run["score"]["answer_correct"] is True for run in unsupported),
            "unavailable": sum(problems.values()),
            "prior_unavailable_attempts": sum(len(run["previous_errors"]) for run in group),
            "errors": problems,
            "median_search_ms": median_or_none([run["search_ms"] for run in group]),
            "median_end_to_end_ms": median_or_none([run["end_to_end_ms"] for run in responses]),
            "p95_end_to_end_ms": (round(sorted(run["end_to_end_ms"] for run in responses)[math.ceil(len(responses) * .95) - 1], 2) if responses else None),
            "median_evidence_tokens_approx": median_or_none([run["context_tokens"] for run in group]),
            "median_prompt_tokens_api": median_or_none([
                run["prompt_tokens_api"] for run in responses if run["prompt_tokens_api"] is not None
            ]),
            "median_completion_tokens_api": median_or_none([
                run["completion_tokens_api"] for run in responses if run["completion_tokens_api"] is not None
            ]),
        }
    selection = tuning_selection if split == "final" else None
    if split == "tuning" and mode == "live" and all(
        row["runs"] == case_count and not row["unavailable"] for row in profiles.values()
    ):
        selection = min(profiles, key=lambda name: (
            -(profiles[name]["answer_correct"] + profiles[name]["abstention_correct"]),
            -profiles[name]["citations_correct"],
            profiles[name]["median_end_to_end_ms"],
        ))
    return {"profiles": profiles, "selection": selection}


def run_experiment(
    *, cases, fixture_sha256, split, output, engine, profile_factory, active_revision,
    generate=None, generation_fingerprint=None, tuning_selection=None, tuning_sha256=None,
    progress=None,
):
    mode = "dry-search" if generate is None else "live"
    identity = {
        "schema": 1, "split": split, "mode": mode, "fixture_sha256": fixture_sha256,
        "presets": {name: list(profile) for name, profile in PRESETS.items()},
        "generation_fingerprint": generation_fingerprint, "tuning_sha256": tuning_sha256,
    }
    if output.exists():
        artifact = json.loads(output.read_text(encoding="utf-8"))
        if any(artifact.get(name) != value for name, value in identity.items()):
            raise ValueError("체크포인트의 문항·평가 모드·설정이 다릅니다. 다른 출력 경로를 지정하세요.")
    else:
        artifact = {
            **identity, "revision": active_revision, "context_token_unit": TOKEN_UNIT,
            "scoring": SCORING, "selection_rule": "tuning only: answers and abstentions, citations, median latency",
            "comparison_limit": "Six prespecified profiles of eight possible profiles; other interactions are unmeasured.",
            "cases": cases, "runs": {}, "summary": None,
        }
        checkpoint(output, artifact)
    revision = artifact["revision"]
    runs = artifact["runs"]
    names = tuple(PRESETS)
    for index, case in enumerate(cases):
        offset = index % len(names)
        for name in names[offset:] + names[:offset]:
            key = f"{case['id']}/{name}"
            previous = runs.get(key)
            if previous and previous["response_status"] != "unavailable":
                continue
            if progress:
                progress(key)
            started = time.perf_counter()
            found = engine.retrieve(case["question"], profile_factory(*PRESETS[name]), revision=revision)
            if found.revision != revision:
                raise ValueError("검색 결과의 자료 버전이 고정한 평가 버전과 다릅니다.")
            before_generation = time.perf_counter()
            response = generate(case["question"], found.chunks) if generate is not None else None
            elapsed = time.perf_counter()
            score = score_run(case, found.chunks, response)
            prior_errors = list(previous["previous_errors"]) if previous else []
            if previous:
                prior_errors.append(previous["score"]["error_type"])
            runs[key] = {
                "case_id": case["id"], "preset": name, "search_ms": found.search_ms,
                "context_tokens": found.context_tokens,
                "prompt_tokens_api": getattr(response, "prompt_tokens", None),
                "completion_tokens_api": getattr(response, "completion_tokens", None),
                "generation_ms": round((elapsed - before_generation) * 1000, 2) if response is not None else None,
                "end_to_end_ms": round((elapsed - started) * 1000, 2),
                "response_status": response.status if response is not None else "dry_search",
                "response_text": response.text if response is not None else None,
                "citations": list(response.citations) if response is not None else [],
                "audit_candidate": response is not None and response.status == "answered",
                "evidence": serialize_evidence(found.chunks), "score": score,
                "previous_errors": prior_errors,
            }
            artifact["summary"] = None
            checkpoint(output, artifact)
    artifact["summary"] = summarize(
        runs, mode=mode, split=split, case_count=len(cases), tuning_selection=tuning_selection,
    )
    checkpoint(output, artifact)
    return artifact


def load_tuning(path, *, fixture_sha256, generation_fingerprint):
    raw = path.read_bytes()
    tuning = json.loads(raw)
    selection = (tuning.get("summary") or {}).get("selection")
    if (
        tuning.get("split") != "tuning" or tuning.get("mode") != "live" or not selection
        or tuning.get("fixture_sha256") != fixture_sha256
        or tuning.get("generation_fingerprint") != generation_fingerprint
        or tuning.get("presets") != {name: list(profile) for name, profile in PRESETS.items()}
        or selection not in PRESETS
    ):
        raise ValueError("같은 문항·설정으로 완료한 실제 튜닝 결과가 필요합니다.")
    return tuning["revision"], selection, hashlib.sha256(raw).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("tuning", "final"), required=True)
    parser.add_argument("--dry-search", action="store_true", help="Qwen 호출 없이 검색 근거만 평가")
    parser.add_argument("--output", type=Path, help="JSON 결과와 재개용 체크포인트 경로")
    parser.add_argument("--tuning-results", type=Path, help="최종 평가에서 참조할 실제 튜닝 결과 JSON")
    args = parser.parse_args()
    if args.tuning_results and (args.dry_search or args.split != "final"):
        parser.error("--tuning-results는 실제 최종 평가에서 사용합니다.")

    output = args.output or (ROOT / "benchmark_results" / (
        args.split + (".dry.json" if args.dry_search else ".json")
    ))
    try:
        cases, fixture_sha256 = load_cases()
        from university import Engine, Profile, Warehouse

        warehouse = Warehouse()
        revision = warehouse.state()["revision"]
        if revision is None:
            raise ValueError("게시된 대학 자료 색인이 필요합니다.")
        generate, fingerprint, selection, tuning_sha256 = None, None, None, None
        if not args.dry_search:
            import qwen

            if not os.environ.get("SILLA_QWEN_API_KEY", "").strip():
                raise ValueError("실제 평가는 SILLA_QWEN_API_KEY 설정이 필요합니다.")
            generate = qwen.answer
            endpoint = os.environ.get("SILLA_QWEN_BASE_URL", "").strip()
            if not endpoint:
                raise ValueError("실제 평가는 SILLA_QWEN_BASE_URL 설정이 필요합니다.")
            fingerprint = hashlib.sha256(
                Path(qwen.__file__).read_bytes() + b"\0" + endpoint.rstrip("/").encode(),
            ).hexdigest()
            if args.split == "final":
                revision, selection, tuning_sha256 = load_tuning(
                    args.tuning_results or output.with_name("tuning.json"),
                    fixture_sha256=fixture_sha256, generation_fingerprint=fingerprint,
                )
        engine = Engine(warehouse)
        for size in (192, 384):
            engine.retrieve("신라대학교 공식 자료 안내", Profile(4, size, "rank"), revision=revision)
        artifact = run_experiment(
            cases=cases[args.split], fixture_sha256=fixture_sha256, split=args.split,
            output=output, engine=engine, profile_factory=Profile, active_revision=revision,
            generate=generate, generation_fingerprint=fingerprint, tuning_selection=selection,
            tuning_sha256=tuning_sha256, progress=lambda key: print(key, flush=True),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(artifact["summary"], ensure_ascii=False, indent=2))
    return int(any(row["unavailable"] for row in artifact["summary"]["profiles"].values()))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
