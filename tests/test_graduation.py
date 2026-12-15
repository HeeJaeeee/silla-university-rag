import unittest

import httpx

from graduation import graduation_chunks
from rag import DEPARTMENTS, ROOT


class GraduationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cache = ROOT / ".cache"
        pdf_names = [*(f"curriculum-{year}.pdf" for year in range(2021, 2026)), "curriculum.pdf"]
        if not all((cache / name).is_file() for name in pdf_names):
            raise unittest.SkipTest("공식 교육과정 자료를 먼저 수집해야 합니다.")

        def no_network(request):
            raise AssertionError(f"졸업학점 표는 캐시된 편람에서 읽어야 합니다: {request.url}")

        with httpx.Client(transport=httpx.MockTransport(no_network)) as client:
            cls.chunks = graduation_chunks(client, cache)

    def test_2021_computer_graduation_uses_verified_merged_cells(self):
        answer = next(chunk for chunk in self.chunks if chunk.id == "graduation-2021-HF")
        self.assertEqual(answer.page, 31)
        for fact in ("컴퓨터소프트웨어공학부", "132학점 이상", "78학점", "66학점", "32학점", "36학점"):
            self.assertIn(fact, answer.text)
        required = next(chunk for chunk in self.chunks if chunk.id == "graduation-2021-HF-required")
        self.assertEqual(required.page, 17)
        self.assertIn("58학점", required.text)

    def test_2022_computer_degree_minima(self):
        answer = next(chunk for chunk in self.chunks if chunk.id == "graduation-2022-HF")
        self.assertEqual(answer.department, "컴퓨터공학과")
        self.assertEqual(answer.academic_year, 2022)
        self.assertEqual(answer.page, 29)
        for fact in ("컴퓨터공학부", "125학점 이상", "74학점", "62학점", "27학점", "32학점", "38학점"):
            self.assertIn(fact, answer.text)

    def test_2024_automotive_programs_keep_distinct_affiliations(self):
        programs = {chunk.id: chunk.text for chunk in self.chunks if chunk.academic_year == 2024}
        self.assertIn("국제대학", programs["graduation-2024-CD"])
        self.assertIn("120학점 이상", programs["graduation-2024-CD"])
        self.assertIn("배터리·자동차공학부", programs["graduation-2024-DD"])
        self.assertIn("125학점 이상", programs["graduation-2024-DD"])

    def test_2026_uses_college_specific_graduation_credit_table(self):
        answers = [chunk for chunk in self.chunks if chunk.academic_year == 2026 and chunk.page == 25]
        self.assertCountEqual([answer.department for answer in answers], DEPARTMENTS)
        for answer in answers:
            self.assertIn("120학점 이상", answer.text)
            self.assertIn("62학점", answer.text)
            self.assertIn("30학점", answer.text)

    def test_2022_transfer_rule_has_its_own_source_page(self):
        answer = next(chunk for chunk in self.chunks if chunk.id == "graduation-2022-HF-transfer")
        self.assertEqual(answer.page, 14)
        self.assertIn("3학년 편입", answer.text)
        self.assertIn("전공필수 15학점", answer.text)

    def test_second_major_credits_are_distinct_from_first_major(self):
        answer = next(chunk for chunk in self.chunks if chunk.id == "graduation-2022-HF-double-major")
        self.assertEqual(answer.page, 17)
        self.assertIn("제1전공 취득학점 62학점", answer.text)
        self.assertIn("복수전공 이수학점 54학점", answer.text)

    def test_course_equivalents_keep_bulletin_term_and_eligible_cohort(self):
        answer = next(chunk for chunk in self.chunks if chunk.id == "graduation-2022-HF-equivalents")
        self.assertEqual(answer.academic_year, 2022)
        self.assertIn("2026-2학기", answer.text)
        self.assertIn("공학적 글쓰기(10306) → AI와 비판적 리터러시(11053·11054)", answer.text)
        self.assertTrue(all(chunk.academic_year <= 2023 for chunk in self.chunks if chunk.id.endswith("-equivalents")))


if __name__ == "__main__":
    unittest.main()
