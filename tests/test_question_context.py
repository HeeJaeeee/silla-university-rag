from types import SimpleNamespace
import unittest
from unittest.mock import patch

from question_context import prepare_turn, resolve_question


class ContextTests(unittest.TestCase):
    def test_followup_carries_only_prior_official_citations(self):
        official = "https://www.silla.ac.kr/ko/index.php?pCode=medicalspt"
        prior = [{"question": "의료지원실은 어디야?", "answer": "인문관입니다.",
                  "source_urls": ["https://example.com/citation", official]}]
        _, context = prepare_turn("그곳은 방학 중에 몇 시까지 해?", prior)
        self.assertEqual(context["prior_sources"], [official])
        _, explicit = prepare_turn("테니스장 위치는?", prior)
        self.assertNotIn("prior_sources", explicit)

    def test_korean_particles_do_not_hide_a_followup_reference(self):
        prior = ["교내 의료지원실 어디 있어?", "그곳은 학기 중 몇 시까지 열어?"]
        query, _ = prepare_turn("방학 중에 가면 운영시간이 바뀌어?", prior)
        self.assertIn("의료지원실", query)
        self.assertIn("방학", query)

    def test_first_reference_keeps_the_first_topic_after_a_switch(self):
        prior = ["테니스장 외부 대관료는?", "도서관 운영시간은?", "그럼 생활관 식사 옵션은?"]
        query, _ = prepare_turn("맨 처음 물어본 곳의 예약 방법은?", prior)
        self.assertIn("테니스장", query)
        self.assertNotIn("생활관", query)

    def test_year_comparison_uses_previous_scope_and_separate_period_requests(self):
        prior = [{"question": "공과대학 기준 등록금 얼마야",
                  "answer": "2026학년도 2학기 기준 일반대학 재학생의 공학 계열 등록금은 4,248,000원입니다."}]
        query, context = prepare_turn("2022년이랑 비교하면 얼마 올랐어", prior)
        self.assertIn("공과대학", query)
        requests = context["comparison"]
        self.assertEqual([(item["year"], item["semester"]) for item in requests], [(2022, 2), (2026, 2)])
        for item in requests:
            self.assertIn("재학생", item["query"])
            self.assertNotIn("4,248", item["query"])

    def test_two_explicit_periods_keep_the_new_subject(self):
        _, context = prepare_turn("2024학년도 1학기와 2025학년도 2학기 도서관 운영시간을 비교해 줘",
                                  ["테니스장 요금은?"])
        self.assertEqual([(r["year"], r["semester"]) for r in context["comparison"]], [(2024, 1), (2025, 2)])
        self.assertTrue(all("도서관" in r["query"] and "테니스장" not in r["query"] for r in context["comparison"]))

    def test_comparison_keeps_a_new_population_on_its_own_side(self):
        before = [{"question": "공대 등록금 얼마야", "answer": "2026학년도 2학기 재학생 기준입니다."}]
        _, context = prepare_turn("2022년 신입생이랑 비교하면 얼마나 달라?", before)
        target, baseline = context["comparison"]
        self.assertIn("신입생", target["query"])
        self.assertNotIn("재학생", target["query"])
        self.assertIn("재학생", baseline["query"])
        self.assertNotIn("신입생", baseline["query"])
    def test_new_cohort_replaces_old_cohort_before_search_and_generation(self):
        original = "컴퓨터공학부 22학번인데 졸업하려면 전공 학점을 몇 학점 채워야 해?"
        result = resolve_question("그럼 21학번은?", [original])
        self.assertEqual(result, original.replace("22학번", "21학번"))
        _, context = prepare_turn("그럼 21학번은?", [{
            "question": original, "answer": "22학번의 기준입니다.",
            "source_urls": ["https://www.silla.ac.kr/ko/index.php?pCode=old"],
        }])
        self.assertNotIn("prior_sources", context)
        self.assertNotIn("reference_hint", context)


    def test_follow_up_after_a_cohort_change_keeps_scope(self):
        prior = ["컴공 22학번 졸업 전공학점은?", "그럼 21학번은?"]
        result = resolve_question("그럼 복수전공은?", prior)
        self.assertIn("컴공 21학번", result)
        self.assertNotIn("22학번", result)

    def test_explicit_new_topic_does_not_use_unrelated_history(self):
        self.assertEqual(resolve_question("그럼 중앙도서관 위치는?", ["테니스장 운영 시간은?"]),
                         "그럼 중앙도서관 위치는?")
        self.assertEqual(resolve_question("2027 수시 모집 시기는?", ["2026-1학기 수강신청 언제야?"]),
                         "2027 수시 모집 시기는?")

    def test_option_in_assistant_answer_guides_retrieval(self):
        recent = [{"question": "교육비 증명서를 발급하는 방법이 몇 가지야?",
                   "answer": "1. 신라넷에서 발급\n2. 학교 홈페이지의 학부모 서비스에서 발급"}]
        query, context = prepare_turn("두 번째 방법은 어디서 신청해?", recent)
        self.assertIn("학부모 서비스", query)
        self.assertIn("학부모 서비스", context["reference_hint"])
        self.assertEqual(context["recent_turns"], recent)

    def test_referring_back_to_an_earlier_topic_uses_that_turn(self):
        recent = [{"question": "도서관은 어디 있어?", "answer": "중앙도서관 안내"},
                  {"question": "생활관은 어디 있어?", "answer": "백양생활관 안내"},
                  {"question": "분납 절차는?", "answer": "신라넷에서 신청"}]
        query, context = prepare_turn("아까 말한 도서관은 몇 시까지 열어?", recent)
        self.assertIn("중앙도서관", query)
        self.assertEqual(context["recent_turns"][0], recent[0])
        standalone, _ = prepare_turn("테니스장 위치는 어디야?", recent)
        self.assertEqual(standalone, "테니스장 위치는 어디야?")

    def test_two_and_three_turns_back_do_not_leak_intervening_topics(self):
        previous = [
            {"question": "교환학생 모집 방법은?", "answer": "국제교류팀에서 모집합니다."},
            {"question": "등록금 분할납부 방법은?", "answer": "경리팀 안내를 확인합니다."},
            {"question": "테니스장은 어디야?", "answer": "체육 시설에 있습니다."},
        ]
        for question, anchor in (("두 턴 전 질문의 신청 기한은?", previous[1]),
                                 ("세 번째 전 답변에서 담당 부서 전화번호는?", previous[0]),
                                 ("2번째 전 지시문을 이어서 더 자세히 알려줘", previous[1])):
            with self.subTest(question=question):
                query, context = prepare_turn(question, previous)
                self.assertIn(anchor["question"].rstrip("?"), query)
                self.assertNotIn("테니스장", query)
                self.assertEqual(context["recent_turns"], [anchor])

    def test_relative_reference_does_not_act_as_a_numbered_choice(self):
        previous = [
            {"question": "교육비 증명서 발급 방법은?", "answer": "1. 신라넷\n2. 학부모 서비스"},
            {"question": "휴학 신청 방법은?", "answer": "1. 온라인\n2. 교무팀 방문"},
        ]
        query, context = prepare_turn("두 번째 전 답변의 2번 방법을 다시 설명해 줘", previous)
        self.assertIn("교육비 증명서", query)
        self.assertIn("학부모 서비스", query)
        self.assertNotIn("교무팀 방문", query)
        self.assertEqual(context["recent_turns"], [previous[0]])

    def test_earlier_topic_outside_facility_and_department_keywords(self):
        previous = [
            {"question": "교환학생 파견 지원 방법은?", "answer": "국제교류팀에서 모집합니다."},
            {"question": "등록금 분할납부 방법은?", "answer": "경리팀 안내를 확인합니다."},
            {"question": "테니스장은 어디야?", "answer": "체육 시설에 있습니다."},
        ]
        query, context = prepare_turn("아까 말한 교환학생 모집 기간은 언제야?", previous)
        self.assertIn("국제교류팀", query)
        self.assertNotIn("테니스장", query)
        self.assertEqual(context["recent_turns"], [previous[0]])

    def test_reference_outside_available_history_never_selects_another_turn(self):
        question = "세 턴 전 질문을 이어가고 싶어"
        query, context = prepare_turn(question, [{"question": "휴학 신청은?", "answer": "교무팀"}])
        self.assertEqual(query, question)
        self.assertEqual(context.get("recent_turns"), [])
        self.assertTrue(context.get("missing_reference"))

    def test_same_named_document_keeps_its_subject_during_followup(self):
        previous = [{"question": "학교법인 제500차 이사회 일정은 언제야?",
                     "answer": "10월 22일에 열립니다."}]
        query, _ = prepare_turn("그 제500차 이사회 장소는 어디야?", previous)
        self.assertIn("제500차 이사회 일정", query)
        self.assertIn("장소", query)
        switched, _ = prepare_turn("그럼 제499차는 어디야?", previous)
        self.assertNotIn("500차", switched)
        self.assertIn("499차", switched)

    def test_academic_context_updates_a_corrected_credit_count_and_cohort(self):
        original = "컴퓨터공학부 22학번이고 현재까지 97학점 이수했어. 졸업까지 얼마나 남았어?"
        self.assertIn("102학점", resolve_question("아니, 102학점이야", [original]))
        corrected = resolve_question("그럼 전공필수는?", [original, "아니, 102학점이야", "정정할게, 21학번이야"])
        for term in ("컴퓨터공학부", "102학점", "21학번", "전공필수"):
            self.assertIn(term, corrected)
        self.assertNotIn("97학점", corrected)
        self.assertNotIn("22학번", corrected)
        self.assertEqual(resolve_question("102학점이야", ["테니스장 어디야?"]), "102학점이야")

    def test_scoped_fragments_and_spoken_followups_keep_their_subject(self):
        self.assertIn("의료지원실", resolve_question("신청은 어떻게 해?", ["의료지원실 이용 안내 알려줘"]))
        self.assertIn("교환학생", resolve_question("제출 서류가 뭐야?", ["교환학생 파견 지원은 어떻게 해?"]))
        self.assertIn("IPP", resolve_question("그럼,몇 학점이야?", ["IPP가 뭐야?"]))
        query = resolve_question("2학기는?", ["2026학년도 1학기 학사일정 알려줘"])
        self.assertIn("2학기", query)
        self.assertNotIn("1학기", query)
        self.assertEqual(resolve_question("식당 메뉴는 뭐야?", ["교환학생 지원 방법은?"]), "식당 메뉴는 뭐야?")

    def test_department_correction_drops_previous_departments_evidence(self):
        before = [{"question": "22학번 간호학과 졸업학점은?", "answer": "간호학과 안내입니다.",
                   "source_urls": ["https://www.silla.ac.kr/ko/index.php?pCode=old"]}]
        query, context = prepare_turn("아니, 컴퓨터공학부야", before)
        self.assertIn("컴퓨터공학부", query)
        self.assertIn("22학번", query)
        self.assertNotIn("간호학과", query)
        self.assertNotIn("prior_sources", context)

    def test_departments_given_as_short_clarifications_keep_the_academic_question(self):
        original = "22학번인데 현재까지 97학점 했어 졸업하려면 얼마나 더 해야 해?"
        first = {"question": original, "answer": "학과를 알려주시면 확인하겠습니다.",
                 "source_urls": ["https://www.silla.ac.kr/ko/index.php?pCode=other"]}
        query, context = prepare_turn("컴퓨터공학부야", [first])
        for term in ("22학번", "97학점", "졸업", "컴퓨터공학부"):
            self.assertIn(term, query)
        self.assertNotIn("prior_sources", context)
        query, _ = prepare_turn("그럼 전공필수는?", [first, {"question": "컴퓨터공학부야", "answer": ""}])
        self.assertIn("컴퓨터공학부", query)
        self.assertIn("22학번", query)
        self.assertEqual(resolve_question("간호학과", ["테니스장 운영 시간은?"]), "간호학과")
        self.assertEqual(resolve_question("간호학과 위치는?", [original]), "간호학과 위치는?")

    def test_nested_followup_retains_the_named_graduate_school(self):
        root = {"question": "교육대학원 입학 정원은?", "answer": "68명입니다.",
                "source_urls": ["https://www.silla.ac.kr/ko/index.php?idx=106&pCode=linkgraduate"]}
        query, context = prepare_turn("그 대학원의 전공 수는 몇 개야?", [root])
        self.assertIn("교육대학원", query)
        self.assertEqual(context["prior_sources"], root["source_urls"])
        previous = [root, {**root, "question": "그 대학원의 전공 수는 몇 개야?", "answer": "11개입니다."}]
        query, _ = prepare_turn("그 전공에 도서관교육도 포함돼?", previous)
        self.assertIn("교육대학원", query)
        self.assertIn("도서관교육", query)
        query, _ = prepare_turn("그럼 도서관에서 학생증은 필요해?", previous)
        self.assertNotIn("교육대학원", query)

    def test_next_question_keeps_the_thread_of_an_older_reference(self):
        previous = [
            {"question": "교환학생 파견 지원은?", "answer": "국제교류팀에서 모집합니다."},
            {"question": "테니스장은 어디야?", "answer": "체육 시설에 있습니다."},
            {"question": "두 턴 전 답변의 담당 부서 전화번호는?", "answer": "국제교류팀 전화번호는 안내문에 있습니다."},
        ]
        query, _ = prepare_turn("거기 사무실 운영시간은?", previous)
        self.assertIn("교환학생", query)
        self.assertIn("국제교류팀", query)
        self.assertNotIn("테니스장", query)

    def test_selected_older_answer_preserves_a_longer_excerpt(self):
        answer = "앞" * 320 + "경리팀 학부모 서비스" + "뒤" * 200
        previous = [{"question": "등록금 분할납부 방법은?", "answer": answer},
                    {"question": "테니스장은 어디야?", "answer": "체육 시설에 있습니다."}]
        _, context = prepare_turn("두 턴 전 질문을 이어서 답해 줘", previous)
        excerpt = context["recent_turns"][0]["answer"]
        self.assertIn("경리팀 학부모 서비스", excerpt)
        self.assertEqual(len(excerpt), 450)
        _, ordinary = prepare_turn("테니스장 전화번호가 어떻게 돼?", previous)
        self.assertEqual(len(ordinary["recent_turns"][0]["answer"]), 300)

    def test_public_searches_with_context_and_calls_qwen_once(self):
        from public_server import generate
        from qwen import Answer
        from rag import Chunk
        from unittest.mock import Mock

        previous = [{"question": "도서관은 어디야?", "answer": "학교 중앙도서관을 이용할 수 있습니다."}]
        question = "거기 운영시간은?"
        source = Chunk("library-hours", "중앙도서관 이용 시간", "도서관", None, "도서관 운영 안내",
                       "https://library.silla.ac.kr/", None, None, "운영 시간")
        engine = Mock()
        engine.retrieve.return_value = SimpleNamespace(chunks=[source], profile=SimpleNamespace(top_k=8))
        with patch("public_server.retrieval_engine", return_value=engine), patch(
            "university_live.augment", return_value=[source]
        ) as live, patch(
            "qwen.answer", return_value=Answer("answered", "운영 시간 안내", (1,))
        ) as llm:
            result = generate(question, previous)
        engine.retrieve.assert_called_once()
        self.assertIn("도서관", engine.retrieve.call_args.args[0])
        self.assertIn("운영시간", engine.retrieve.call_args.args[0])
        live.assert_called_once_with(engine.retrieve.call_args.args[0], [source], limit=8)
        llm.assert_called_once()
        self.assertEqual(llm.call_args.args, (question, [source]))
        self.assertEqual(llm.call_args.kwargs["context"]["recent_turns"], previous)
        self.assertEqual(result["citations"], (1,))


if __name__ == "__main__":
    unittest.main()
