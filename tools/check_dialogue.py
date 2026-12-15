"""Evaluate fixed public-source conversations on a candidate index."""

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from benchmarking import checkpoint, evidence_matches, normalize
from question_context import prepare_turn
from tools.check_coverage import canonical_url

FIXTURE = ROOT / "data" / "university_dialogue_evaluation.json"
AREAS = (
    "학사", "학생지원", "입학·대학원", "대학·학과", "장학·등록", "대학 조직",
    "진로·취창업", "대학 공지·공시", "도서관·생활관", "캠퍼스", "정보·학습지원", "국제교류",
)


def load_dialogues(path=FIXTURE):
    from university import official_url

    raw = path.read_bytes()
    dataset = json.loads(raw)
    sources = dataset["sources"]
    scenarios = dataset["scenarios"]
    unsupported = dataset["unsupported"]
    if dataset["schema"] != 1 or Counter(row["area"] for row in scenarios) != dict.fromkeys(AREAS, 4):
        raise ValueError("후속 대화 평가에는 12개 분야별 네 시나리오가 필요합니다.")
    if Counter(row["area"] for row in unsupported) != dict.fromkeys(AREAS, 1):
        raise ValueError("미확인 질문은 12개 분야별 하나가 필요합니다.")
    if Counter(row["area"] for row in scenarios if row["live"]) != dict.fromkeys(AREAS, 1):
        raise ValueError("실제 답변 표본은 12개 분야별 하나가 필요합니다.")
    if any(not official_url(url) for url in sources.values()):
        raise ValueError("후속 대화 평가에는 학교 공개 출처만 사용할 수 있습니다.")
    ids = [row["id"] for row in (*scenarios, *unsupported)]
    if len(set(ids)) != len(ids):
        raise ValueError("시나리오 ID가 중복되었습니다.")
    for row in scenarios:
        if len(row["turns"]) != 4:
            raise ValueError(f"네 턴이 필요합니다. {row['id']}")
        for turn in row["turns"]:
            if not turn["question"].strip() or not turn["answer"].strip() or not turn["values"] or not turn["facts"]:
                raise ValueError(f"질문과 공개 정답 근거가 필요합니다. {row['id']}")
            if not all(value.strip() for value in turn["values"]):
                raise ValueError(f"정답 검증 문구를 확인하세요. {row['id']}")
            for fact in turn["facts"]:
                if not fact["terms"] or not all(term.strip() for term in fact["terms"]):
                    raise ValueError(f"공개 자료의 근거 문구를 확인하세요. {row['id']}")
                fact["url"] = canonical_url(sources[fact.pop("source")])
    return scenarios, unsupported, hashlib.sha256(raw).hexdigest()


def summarize(rows):
    def counts(items):
        status = Counter(item["state"] for item in items)
        total = sum(status.values())
        hit = status["hit"]
        return {"total": total, "hit": hit, "rate": hit / total if total else 0.0,
                "states": dict(status)}

    followups = [row for row in rows if row["turn"] > 1]
    overall = counts(followups)
    by_area = {area: counts(row for row in followups if row["area"] == area) for area in AREAS}
    return {"first_turn": counts(row for row in rows if row["turn"] == 1),
            "followups": overall, "by_area": by_area,
            "passed": overall["rate"] >= 0.90 and all(row["rate"] >= 0.80 for row in by_area.values())}


def indexed_evidence(chunks):
    by_url = defaultdict(list)
    for chunk in chunks:
        url = canonical_url(chunk.url)
        by_url[url].append(replace(chunk, url=url))
    return by_url


def classify_turn(turn, query, top, by_url):
    if all(any(evidence_matches(chunk, fact) for chunk in top) for fact in turn["facts"]):
        return "hit"
    if any(not by_url.get(fact["url"]) for fact in turn["facts"]):
        return "source_missing"
    if not all(any(evidence_matches(chunk, fact) for chunk in by_url[fact["url"]]) for fact in turn["facts"]):
        return "extraction_miss"
    if any(normalize(term) not in normalize(query) for term in turn.get("scope", ())):
        return "context_miss"
    return "ranking_miss"


def _answer_verified(generated, turn, chunks):
    if generated.status != "answered" or not generated.citations:
        return False
    cited = [
        replace(chunks[i - 1], url=canonical_url(chunks[i - 1].url))
        for i in generated.citations if 1 <= i <= len(chunks)
    ]
    answer_text = normalize(generated.text).replace(",", "")
    return (all(normalize(term).replace(",", "") in answer_text for term in turn["values"])
            and all(any(evidence_matches(chunk, fact) for chunk in cited) for fact in turn["facts"]))


def evaluate_dialogue(store, revision, profile=None, *, live=False):
    from university import Engine, Profile, load_retriever
    from turn_retrieval import retrieve_turn

    if profile is None:
        profile = Profile(8, store.state()["profile"]["chunk_size"], "rank")
    engine = Engine(store)
    by_url = indexed_evidence(load_retriever(str(store.directory), revision, profile.chunk_size).chunks)
    scenarios, unsupported, fixture_sha256 = load_dialogues()
    turns = []
    generated_turns = []
    unknowns = []
    if live:
        from qwen import answer

    for scenario in scenarios:
        previous = []
        live_previous = []
        for number, turn in enumerate(scenario["turns"], 1):
            query, context = prepare_turn(turn["question"], previous)
            found = retrieve_turn(engine, query, context, profile=profile, revision=revision)
            top = [replace(chunk, url=canonical_url(chunk.url)) for chunk in found.chunks[:5]]
            state = classify_turn(turn, query, top, by_url)
            turns.append({"id": scenario["id"], "area": scenario["area"], "turn": number, "state": state,
                          "sources": [chunk.url for chunk in top],
                          "expected_sources": list(dict.fromkeys(fact["url"] for fact in turn["facts"]))})
            previous.append({"question": turn["question"], "answer": turn["answer"],
                             "source_urls": list(dict.fromkeys(fact["url"] for fact in turn["facts"]))[:3]})

            if live and scenario["live"]:
                live_query, live_context = prepare_turn(turn["question"], live_previous)
                live_found = retrieve_turn(engine, live_query, live_context, profile=profile, revision=revision)
                generated = answer(turn["question"], live_found.chunks, context=live_context)
                passed = _answer_verified(generated, turn, live_found.chunks)
                generated_turns.append({"id": scenario["id"], "area": scenario["area"], "turn": number,
                                        "status": generated.status, "passed": passed})
                live_previous.append({"question": turn["question"], "answer": generated.text[:1200],
                                      "source_urls": [live_found.chunks[i - 1].url for i in generated.citations[:3]]
                                      if generated.status == "answered" else []})

    if live:
        for case in unsupported:
            query, context = prepare_turn(case["question"], case.get("previous", []))
            found = retrieve_turn(engine, query, context, profile=profile, revision=revision)
            generated = answer(case["question"], found.chunks, context=context)
            unknowns.append({"id": case["id"], "status": generated.status,
                             "passed": generated.status == "insufficient" and not generated.citations})
    report = summarize(turns)
    live_passed = (bool(generated_turns) and all(row["passed"] for row in generated_turns)
                   and bool(unknowns) and all(row["passed"] for row in unknowns)) if live else None
    return {**report, "revision": revision, "chunk_size": profile.chunk_size, "fixture_sha256": fixture_sha256,
            "turns": turns, "live": {"tested": live, "passed": live_passed, "turns": generated_turns,
                                     "unsupported": unknowns}}


def main():
    from university import Profile, Warehouse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--chunk-size", type=int, default=192, choices=(192, 384))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    store = Warehouse(args.data, read_only=True)
    revision = args.revision or store.state()["revision"]
    report = evaluate_dialogue(store, revision, Profile(8, args.chunk_size, "rank"), live=args.live)
    if args.output:
        checkpoint(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != "turns"},
                     ensure_ascii=False, indent=2))
    return int(not report["passed"] or (args.live and not report["live"]["passed"]))


if __name__ == "__main__":
    raise SystemExit(main())
