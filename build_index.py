"""공식 자료를 수집하고 검색 품질을 확인한 새 로컬 색인을 게시한다."""

import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from ingest import collect
from rag import INDEX_DIR, INDEX_FILE, MODELS, ROOT, Embedder, Retriever, compact
from source_cache import activate, source_dir


def evaluation_cases():
    return json.loads((ROOT / "data" / "evaluation.json").read_text(encoding="utf-8"))


def matches(chunk, spec):
    return (
        (spec.get("department") is None or spec["department"] == chunk.department)
        and (spec.get("page") is None or spec["page"] == chunk.page)
        and (spec.get("academic_year") is None or spec["academic_year"] == chunk.academic_year)
        and chunk.id.startswith(spec.get("id_prefix") or "")
        and all(compact(term) in compact(chunk.text) for term in spec["terms"])
    )


def covered(chunks, case):
    return all(any(matches(chunk, spec) for chunk in chunks) for spec in case.get("evidence", [case]))


def evaluate(retriever):
    cases = evaluation_cases()["answerable"]
    counts = {"bm25": 0, "dense": 0, "hybrid": 0}
    required_ok = True
    for case in cases:
        if not covered(retriever.chunks, case):
            raise ValueError(f"질문의 기준 근거가 색인에 없습니다: {case['question']}")
        ranks = retriever.search_modes(case["question"], limit=5)
        for mode, hits in ranks.items():
            if covered(hits, case):
                counts[mode] += 1
            elif mode == "hybrid":
                print(f"  혼합 검색 미적중: {case['question']}", flush=True)
                required_ok = required_ok and not case.get("required", False)
    print(f"{retriever.embedder.model} | 상위 5개 적중 / {len(cases)}: {counts}", flush=True)
    return counts, required_ok and counts["hybrid"] >= len(cases) - 2


def check_generation():
    from qwen import answer

    retriever = Retriever.load()
    cases = evaluation_cases()
    positives = [cases["answerable"][10], *(case for case in cases["answerable"] if case.get("required"))]
    success = True
    for case in positives:
        question = case["question"]
        chunks = retriever.search(question)
        result = answer(question, chunks)
        print(f"{result.status} (기대 answered) | {question} | {result.text}", flush=True)
        cited = [chunks[i - 1] for i in result.citations]
        answer_ok = all(compact(term) in compact(result.text) for term in case.get("answer_terms", []))
        success = result.status == "answered" and covered(cited, case) and answer_ok and success
    for question in cases["unanswerable"]:
        result = answer(question, retriever.search(question))
        print(f"{result.status} (기대 insufficient) | {question} | {result.text}", flush=True)
        success = result.status == "insufficient" and success
    return 0 if success else 1


def rebuild(*, refresh=False, compare=False, model=None):
    cache = source_dir(refresh=refresh)
    chunks = collect(cache)
    print(f"출처 {len({chunk.url.split('#')[0] for chunk in chunks})}개 · 문서 조각 {len(chunks)}개", flush=True)
    print(dict(Counter(chunk.department for chunk in chunks)), flush=True)
    models = MODELS if compare else (model or MODELS[0],)
    best_score = -1
    selected_model = None
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=INDEX_DIR) as candidate:
        for model in models:
            retriever = Retriever.build(chunks, Embedder(model))
            counts, passed = evaluate(retriever)
            if passed and counts["hybrid"] > best_score:
                retriever.save(candidate)
                selected_model, best_score = model, counts["hybrid"]
            del retriever
        if selected_model is None:
            print("필수 검색 검증에 실패했습니다. 기존 색인을 유지합니다.", flush=True)
            return False
        if refresh:
            activate(cache)
        (Path(candidate) / INDEX_FILE).replace(INDEX_DIR / INDEX_FILE)
    print(f"저장한 색인 임베딩: {selected_model}", flush=True)
    return True



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", action="store_true", help="두 임베딩 모델의 검색 품질 비교")
    parser.add_argument("--check", action="store_true", help="이미 저장된 색인의 검색 품질 확인")
    parser.add_argument("--model", choices=MODELS, help="색인에 사용할 임베딩 모델")
    parser.add_argument("--live-check", action="store_true", help="실제 학교 Qwen 답변과 근거 확인")
    parser.add_argument("--refresh", action="store_true", help="학교 공식 사이트에서 자료를 새로 수집")
    options = parser.parse_args()
    if sum((options.compare, options.check, options.live_check, options.model is not None)) > 1:
        parser.error("--compare, --check, --live-check, --model 중 하나만 지정하세요.")
    if options.refresh and (options.check or options.live_check):
        parser.error("--refresh는 색인 생성과 함께 사용하세요.")
    if options.live_check:
        return check_generation()
    if options.check:
        _, passed = evaluate(Retriever.load())
        return 0 if passed else 1

    return 0 if rebuild(refresh=options.refresh, compare=options.compare, model=options.model) else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
