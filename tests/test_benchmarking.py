import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from benchmarking import PRESETS, load_cases, run_experiment, score_run


SOURCE = "https://www.silla.ac.kr/ko/index.php?pCode=test"
CASE = {
    "id": "T01",
    "topic": "교과목",
    "question": "교과목의 학점은?",
    "expected": "answered",
    "facts": [
        {"answer": ["3학점", "세 학점"], "sources": [{"url": SOURCE, "page": 135, "terms": ["예시", "3학점"]}]},
    ],
}
CHUNK = SimpleNamespace(
    id="small-1", record_id="course-a", url=SOURCE + "#page=135", page=135,
    title="교육과정", text="예시 3학점",
)


def answer(status, text, *citations):
    return SimpleNamespace(status=status, text=text, citations=citations)


class BenchmarkTests(unittest.TestCase):
    def test_gold_anchor_keeps_page_and_fact_and_accepts_alternate_answer(self):
        other = SimpleNamespace(**{**vars(CHUNK), "page": 137, "id": "other"})
        scored = score_run(CASE, [CHUNK, other], answer("answered", "세 학점입니다.", 1))
        self.assertTrue(scored["retrieval_complete"])
        self.assertTrue(scored["answer_correct"])
        self.assertTrue(scored["citations_correct"])
        self.assertFalse(score_run(CASE, [other], answer("answered", "3학점입니다.", 1))["citations_correct"])
        self.assertFalse(score_run(CASE, [CHUNK, other], answer(
            "answered", "3학점입니다.", 1, 2,
        ))["citations_correct"])

    def test_numeric_substring_and_explicit_negation_do_not_pass(self):
        for text in ("13학점입니다.", "3학점이 아닙니다."):
            with self.subTest(text=text):
                self.assertFalse(score_run(CASE, [CHUNK], answer("answered", text, 1))["answer_correct"])

    def test_api_failure_is_not_successful_abstention(self):
        case = {**CASE, "expected": "insufficient", "facts": []}
        unavailable = score_run(case, [CHUNK], answer("unavailable", "응답 시간이 초과되었습니다."))
        self.assertIsNone(unavailable["answer_correct"])
        self.assertEqual(unavailable["error_type"], "timeout")
        self.assertTrue(score_run(case, [], answer("insufficient", "근거가 없습니다."))["answer_correct"])

    def test_related_answers_must_bind_each_value_to_its_subject(self):
        source = CASE["facts"][0]["sources"]
        case = {**CASE, "facts": [
            {"answer": ["1학기"], "subject": ["반도체공정"], "sources": source},
            {"answer": ["2학기"], "subject": ["반도체공정실험"], "sources": source},
        ]}
        self.assertTrue(score_run(case, [CHUNK], answer(
            "answered", "반도체공정은 1학기, 반도체공정실험은 2학기입니다.", 1,
        ))["answer_correct"])
        self.assertFalse(score_run(case, [CHUNK], answer(
            "answered", "반도체공정실험은 1학기, 반도체공정은 2학기입니다.", 1,
        ))["answer_correct"])

    def test_final_and_tuning_fixture_counts(self):
        cases, _ = load_cases()
        self.assertEqual((len(cases["tuning"]), len(cases["final"])), (12, 36))
        self.assertEqual(sum(case["expected"] == "insufficient" for case in cases["final"]), 6)

    def test_presets_construct_real_retrieval_profiles(self):
        from university import Profile

        self.assertEqual(len({Profile(*values) for values in PRESETS.values()}), 6)

    def test_resume_skips_checkpointed_dry_runs_and_keeps_original_revision(self):
        class Engine:
            def __init__(self):
                self.calls = []
                self.fail = True

            def retrieve(self, question, profile, *, revision):
                self.calls.append((question, profile, revision))
                if self.fail and len(self.calls) == 3:
                    raise KeyboardInterrupt
                return SimpleNamespace(
                    revision=revision, chunks=[CHUNK], search_ms=10, context_tokens=12,
                )

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "dry.json"
            engine = Engine()
            options = {
                "cases": [CASE], "fixture_sha256": "fixed", "split": "tuning",
                "output": path, "engine": engine, "profile_factory": lambda *values: values,
            }
            with self.assertRaises(KeyboardInterrupt):
                run_experiment(**options, active_revision="original")
            engine.fail = False
            result = run_experiment(**options, active_revision="new")
            self.assertEqual(len(result["runs"]), 6)
            self.assertEqual(len(engine.calls), 7)
            self.assertTrue(all(call[2] == "original" for call in engine.calls))
            self.assertEqual(result["summary"]["selection"], None)


if __name__ == "__main__":
    unittest.main()
