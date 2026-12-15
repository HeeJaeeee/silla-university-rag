"""Measure public source coverage and held-out retrieval without calling Qwen."""

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from benchmarking import evidence_matches, load_cases, normalize, score_run


FIXTURES = ROOT / "data" / "university_coverage_evaluation.json"
DETAIL_FIXTURES = ROOT / "data" / "university_detail_evaluation.json"
CATALOG = ROOT / "data" / "university_catalog.json"
TOPICS = (
    "학과·교과", "대학원·입학", "학사·졸업", "장학·등록",
    "시설·교통", "도서관·생활관", "학생지원·교류", "공지·행사",
)
EXCLUSIONS = {
    "robots_excluded", "restricted_page", "restricted_attachment", "restricted_redirect", "excluded_personal",
    "http_401", "http_403", "http_404", "http_410", "withdrawn",
}


class CoverageGateError(ValueError):
    def __init__(self, report):
        self.report = report
        failed = ", ".join(name for name, passed in report["checks"].items() if not passed)
        super().__init__(f"후보 색인이 확장 평가를 통과하지 못했습니다. 실패한 항목 {failed}")


def canonical_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "silla.ac.kr":
        host = "www.silla.ac.kr"
    query = dict(parse_qsl(parts.query))
    if query.get("mode") == "list":
        del query["mode"]
    if query.get("pg") == "1" or (query.get("idx") and query.get("mode") in {"view", "fdn"}):
        query.pop("pg", None)
    path = parts.path or "/"
    if path.endswith("/") and "pCode" in query:
        path += "index.php"
    return urlunsplit((parts.scheme, host, path, urlencode(sorted(query.items())), ""))


def load_coverage_cases(path=FIXTURES):
    raw = path.read_bytes()
    dataset = json.loads(raw)
    cases = dataset.get("cases", [])
    if dataset.get("schema") != 1 or Counter(case["topic"] for case in cases) != dict.fromkeys(TOPICS, 8):
        raise ValueError("확장 평가는 지정된 8개 영역에 각 8문항이 필요합니다.")
    if len({case["id"] for case in cases}) != len(cases) or len({
        normalize(case["question"]) for case in cases
    }) != len(cases):
        raise ValueError("확장 평가 문항 또는 ID가 중복되었습니다.")
    for case in cases:
        if case["expected"] != "answered" or not case["facts"] or not case["question"].strip():
            raise ValueError(f"질문과 공개 정답 근거가 필요합니다. {case['id']}")
        for fact in case["facts"]:
            if not fact["answer"] or not all(fact["answer"]) or not fact["sources"]:
                raise ValueError(f"정답과 출처가 필요합니다. {case['id']}")
            for source in fact["sources"]:
                parts = urlsplit(source["url"])
                host = parts.hostname or ""
                if (parts.scheme != "https" or not (host == "silla.ac.kr" or host.endswith(".silla.ac.kr"))
                        or parts.username or not source["terms"] or not all(source["terms"])):
                    raise ValueError(f"정확한 공식 URL과 근거 문구가 필요합니다. {case['id']}")
                source["url"] = canonical_url(source["url"])
    return cases, hashlib.sha256(raw).hexdigest()


def source_coverage(catalog, manifest_coverage, indexed_urls):
    statuses = defaultdict(set)
    for item in manifest_coverage:
        statuses[canonical_url(item["url"])].add(item["status"])
    seeded = {}
    for item in catalog:
        if item["kind"] in {"page", "directory"}:
            seeded[canonical_url(item["url"])] = item
    indexed = {canonical_url(url) for url in indexed_urls}
    board_routes = set()
    for url in indexed:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        if query.get("mode") == "view" and "idx" in query:
            del query["mode"], query["idx"]
            board_routes.add(urlunsplit((parts.scheme, parts.netloc, parts.path,
                                         urlencode(sorted(query.items())), "")))
        if query.get("mode") == "list.year" and "y" in query:
            del query["mode"], query["y"]
            board_routes.add(urlunsplit((parts.scheme, parts.netloc, parts.path,
                                         urlencode(sorted(query.items())), "")))
    counts = Counter()
    exclusions = Counter()
    sources = []
    for url, item in seeded.items():
        observed = statuses[url]
        if url in indexed or (url in board_routes and "discovered" in observed):
            state = "indexed"
        elif observed and observed <= EXCLUSIONS:
            state = "excluded"
            exclusions.update(observed)
        else:
            state = "missing"
        counts[state] += 1
        sources.append({"url": url, "area": item["area"], "title": item["title"], "state": state,
                        "statuses": sorted(observed)})
    eligible = counts["indexed"] + counts["missing"]
    return {"indexed": counts["indexed"], "eligible": eligible, "excluded": counts["excluded"],
            "coverage": counts["indexed"] / eligible if eligible else 0.0,
            "exclusion_reasons": dict(exclusions), "sources": sources}


def evaluate(store, revision, *, source_report=None, live_dialogue=False):
    from tools.check_dialogue import evaluate_dialogue
    from tools.coverage_matrix import measure_coverage
    from university import Engine, Profile, load_retriever

    if not re.fullmatch(r"[0-9a-f]{20}", revision or ""):
        raise ValueError("평가할 게시 또는 후보 색인 리비전이 필요합니다.")
    engine = Engine(store)
    size = store.state()["profile"]["chunk_size"]
    profile = Profile(8, size, "rank")
    chunks = load_retriever(str(store.directory), revision, size).chunks
    index = defaultdict(list)
    for chunk in chunks:
        url = canonical_url(chunk.url)
        index[url].append(replace(chunk, url=url))
    manifest = store.directory / "revisions" / revision / "manifest.json"
    manifest_coverage = json.loads(manifest.read_bytes())["coverage"]
    if source_report is None:
        source_report = source_coverage(json.loads(CATALOG.read_bytes()), manifest_coverage, index)

    cases, coverage_hash = load_coverage_cases()
    groups = defaultdict(list)
    for case in cases:
        result = engine.retrieve(case["question"], profile, revision=revision)
        ranked = [replace(chunk, url=canonical_url(chunk.url)) for chunk in result.chunks[:5]]
        score = score_run(case, ranked, None)
        available = all(any(evidence_matches(chunk, source) for source in fact["sources"]
                            for chunk in index[source["url"]]) for fact in case["facts"])
        groups[case["topic"]].append({
            "id": case["id"], "question": case["question"], "available": available,
            "retrieval_hit": score["retrieval_hit"], "retrieval_complete": score["retrieval_complete"],
            "evidence_by_fact": score["evidence_by_fact"], "retrieved_urls": [chunk.url for chunk in ranked],
        })

    def summarize(rows):
        count = len(rows)
        complete = sum(row["retrieval_complete"] for row in rows)
        return {"count": count, "complete": complete, "hit": sum(row["retrieval_hit"] for row in rows),
                "available": sum(row["available"] for row in rows), "recall_at_5": complete / count}

    by_topic = {topic: summarize(groups[topic]) for topic in TOPICS}
    overall = summarize([row for group in groups.values() for row in group])
    old_cases, fixture_hash = load_cases()
    baseline_cases = [case for case in old_cases["final"] if case["expected"] == "answered"]
    old_profile = Profile(8, 192, "rank")
    baseline = {}
    for case in baseline_cases:
        result = engine.retrieve(case["question"], old_profile, revision=revision)
        baseline[case["id"]] = score_run(case, result.chunks[:8], None)["retrieval_complete"]
    baseline_complete = sum(baseline.values())
    details = detail_results(engine, profile, revision)
    checks = {"coverage": source_report["coverage"] >= 0.90,
              "overall": overall["complete"] >= 61,
              "topics": all(row["recall_at_5"] >= 0.75 for row in by_topic.values()),
              "baseline": baseline_complete >= 27,
              "details": details["complete"] == 7}
    census = measure_coverage(manifest_coverage, chunks)
    checks.update(census["checks"])
    dialogue = {str(size): evaluate_dialogue(store, revision, Profile(8, size, "rank"))
                for size in (192, 384)}
    checks["dialogue"] = all(result["passed"] for result in dialogue.values())
    live = None
    if live_dialogue:
        if all(checks.values()) and os.environ.get("SILLA_QWEN_API_KEY", "").strip():
            live = evaluate_dialogue(store, revision, profile, live=True)["live"]
        checks["live_dialogue"] = bool(live and live["passed"])
    review = {item["url"]: {**item, "excerpts": []} for item in manifest_coverage if item.get("ocr_hash")
              and not item.get("ocr_verified") and item["status"] in {"indexed", "partial_text"}}
    for chunk in chunks:
        if "OCR" in chunk.section and (item := review.get(chunk.url.split("#")[0])):
            item["excerpts"].append({"page": chunk.page, "text": chunk.text})
    return {"revision": revision, "fixture_sha256": coverage_hash,
            "chunk_size": size, "source_coverage": source_report,
            "overall": overall, "by_topic": by_topic, "cases": [row for group in groups.values() for row in group],
            "baseline": {"count": len(baseline_cases), "complete_at_8": baseline_complete,
                         "minimum_at_8": 27, "fixture_sha256": fixture_hash, "cases": baseline},
            "details": details, "coverage_matrix": census, "dialogue": dialogue,
            "ocr_review": list(review.values()), "live_dialogue": live, "checks": checks, "passed": all(checks.values())}


def detail_results(engine, profile, revision):
    raw = DETAIL_FIXTURES.read_bytes()
    cases = []
    for item in json.loads(raw):
        source = {"url": canonical_url(item["url"]), "terms": item["terms"]}
        found = engine.retrieve(item["question"], profile, revision=revision)
        chunks = [replace(chunk, url=canonical_url(chunk.url)) for chunk in found.chunks[:5]]
        cases.append({"id": item["id"], "hit": any(evidence_matches(chunk, source) for chunk in chunks),
                      "retrieved_urls": [chunk.url for chunk in chunks]})
    return {"fixture_sha256": hashlib.sha256(raw).hexdigest(), "count": len(cases),
            "complete": sum(item["hit"] for item in cases), "cases": cases}


def require_candidate(store, revision, *, source_report=None):
    result = evaluate(store, revision, source_report=source_report)
    if not result["passed"]:
        raise CoverageGateError(result)
    return result


def main():
    from benchmarking import checkpoint
    from university import Warehouse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="지식 DB와 리비전이 있는 경로")
    parser.add_argument("--revision", help="평가할 리비전. 생략하면 현재 게시 리비전")
    parser.add_argument("--output", type=Path, help="문항별 진단을 포함하는 JSON 출력 경로")
    parser.add_argument("--live-dialogue", action="store_true", help="대표 다중 턴을 학교 Qwen으로 검증합니다.")
    args = parser.parse_args()
    try:
        store = Warehouse(args.data_dir, read_only=True)
        report = evaluate(store, args.revision or store.state()["revision"], live_dialogue=args.live_dialogue)
        if args.output:
            checkpoint(args.output, report)
        summary = {key: report[key] for key in ("revision", "fixture_sha256", "chunk_size", "overall",
                                               "by_topic", "checks", "passed")}
        summary["baseline_complete_at_8"] = report["baseline"]["complete_at_8"]
        summary["baseline_count"] = report["baseline"]["count"]
        summary["details"] = {key: report["details"][key] for key in ("count", "complete")}
        summary["source_coverage"] = {key: value for key, value in report["source_coverage"].items()
                                      if key != "sources"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return int(not report["passed"])
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
