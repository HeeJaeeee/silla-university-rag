from dataclasses import replace
from types import SimpleNamespace
import unittest

from question_context import prepare_turn
from qwen import answer
from rag import Chunk
from turn_retrieval import matches_period, retrieve_turn
from university import Profile, SearchResult


def tuition(year, amount, audience="재학생"):
    return Chunk(str(year), f"구분: 1년 | 공학 · 예능: {amount:,}", "신라대학교", None,
                 f"{year}학년도 2학기 {audience} 등록금 수납 안내",
                 f"https://www.silla.ac.kr/{year}", None, f"{year}-08-01", "공식 표 · 1-1")


class ComparisonTests(unittest.TestCase):
    def check_case(self, old):
        current = tuition(2026, 4_248_000)
        requests = []

        def retrieve(query, **kwargs):
            requests.append(query)
            return SearchResult([old, current] if "2022" in query else [current, old],
                                "candidate", Profile(), 10, 24)

        turn = {"question": "공과대학 기준 등록금 얼마야",
                "answer": "2026학년도 2학기 재학생 공학계열 등록금은 99원입니다."}
        question = "2022년이랑 비교하면 얼마 올랐어"
        query, context = prepare_turn(question, [turn])
        result = retrieve_turn(SimpleNamespace(retrieve=retrieve), query, context)
        self.assertEqual(len(requests), 2)
        self.assertTrue(all("공과대학" in request and "99원" not in request for request in requests))
        return answer(question, result.chunks, context=context)

    def test_academic_calendar_event_uses_its_official_date_to_match_a_semester(self):
        chunk = Chunk("first", "1학기 개강\n일정: 2026-03-02", "신라대학교", 2026,
                      "신라대학교 2026년 학사일정",
                      "https://www.silla.ac.kr/ko/index.php?mode=list.year&pCode=sillacalendar&y=2026",
                      None, None, "개강")
        self.assertTrue(matches_period(chunk, 2026, 1))
        self.assertFalse(matches_period(chunk, 2026, 2))
        self.assertFalse(matches_period(chunk, 2025, 1))
        self.assertFalse(matches_period(replace(chunk, url="https://www.silla.ac.kr/"), 2026, 1))

    def test_code_calculates_two_comparable_amounts(self):
        result = self.check_case(tuition(2022, 3_980_000))
        self.assertEqual(result.status, "answered")
        self.assertIn("268,000원", result.text)
        self.assertEqual(result.citations, (1, 2))

    def test_admission_audience_does_not_become_a_current_student_comparison(self):
        result = self.check_case(tuition(2022, 3_980_000, "신입생"))
        self.assertEqual(result.status, "insufficient")
        self.assertIn("신입생", result.text)
        self.assertIn("재학생", result.text)
        self.assertNotIn("268,000원", result.text)

    def test_missing_period_keeps_the_supported_citation(self):
        result = self.check_case(replace(tuition(2021, 3_980_000), published="2022-01-15"))
        self.assertEqual(result.status, "insufficient")
        self.assertIn("2022", result.text)
        self.assertIn("4,248,000원", result.text)
        self.assertEqual(result.citations, (1,))

    def test_different_columns_do_not_mix_when_two_facility_rates_change(self):
        query = "2022년과 2026년 테니스장 대관료가 얼마 달라졌어?"
        rows = [Chunk(str(year), f"시설: 테니스장 (중앙도서관 앞) | 4시간 이내: {short}만원 | 4시간 이상: {long}만원",
                      "신라대학교", None, f"{year}학년도 대관료 안내", f"https://www.silla.ac.kr/{year}",
                      None, None, "공식 표 · 1-1")
                for year, short, long in ((2022, 7, 14), (2026, 10, 20))]
        resolved, context = prepare_turn(query, [])
        engine = SimpleNamespace(retrieve=lambda *_args, **_kw: SearchResult(rows, "next", Profile(), 0, 0))
        found = retrieve_turn(engine, resolved, context)
        result = answer(query, found.chunks, context=context)
        self.assertEqual(result.status, "answered")
        self.assertIn("30,000원", result.text)
        self.assertIn("60,000원", result.text)
        self.assertEqual(result.citations, (1, 2))
