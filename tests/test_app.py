import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from streamlit.testing.v1 import AppTest

from qwen import Answer
from rag import INDEX_FILE, ROOT, Chunk


class ChatTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = root / INDEX_FILE
        self.archive.touch()
        self.enterContext(patch("rag.ROOT", root))
        self.enterContext(patch("rag.INDEX_DIR", root))

    def open_app(self):
        return AppTest.from_file(str(ROOT / "app.py")).run()

    def test_timeout_keeps_the_retrieved_pdf_evidence_visible(self):
        source = Chunk(
            "course-135", "컴퓨터공학과 3학년 1학기 알고리즘 | 3학점", "컴퓨터공학과",
            2026, "2026학년도 교육과정", "https://example.org/curriculum.pdf#page=135",
            135, None, "교육과정표",
        )
        retriever = SimpleNamespace(search=lambda _: [source])

        def timeout(request):
            raise httpx.ReadTimeout("simulated upstream timeout", request=request)

        client = httpx.Client(transport=httpx.MockTransport(timeout))
        with (
            patch.dict(os.environ, {"SILLA_QWEN_API_KEY": "test-key", "SILLA_QWEN_BASE_URL": "https://mock.invalid/v1"}),
            patch("rag.Retriever.load", return_value=retriever),
            patch("qwen.httpx.Client", return_value=client),
        ):
            app = self.open_app()
            app.chat_input[0].set_value("알고리즘은 몇 학점인가요?").run()

        self.assertFalse(app.exception)
        reopened = self.open_app()
        for view in (app, reopened):
            self.assertIn("응답 시간이 초과", view.warning[0].value)
            self.assertIn(source.text, [item.value for item in view.text])
            self.assertEqual(view.get("link_button")[0].proto.url, source.url)

    def test_manage_chats_and_restore_cited_answers_in_a_new_session(self):
        source = Chunk(
            "course", "알고리즘은 문제 해결 절차를 다룹니다.", "컴퓨터공학과",
            None, "교과목 개요", "https://example.org/courses", None, None, "알고리즘",
        )
        retriever = SimpleNamespace(search=lambda _: [source])
        with (
            patch("rag.Retriever.load", return_value=retriever),
            patch("qwen.answer", side_effect=lambda question, chunks: Answer("answered", f"답변: {question}", (1,))),
        ):
            app = self.open_app()
            app.chat_input[0].set_value("알고리즘 개요").run()
            app.chat_input[0].set_value("알고리즘 후속 질문").run()
            app.sidebar.button(key="new_chat").click().run()
            self.assertFalse(app.chat_message)
            app.chat_input[0].set_value("두 번째 채팅 질문").run()

        app.sidebar.selectbox[0].select_index(1).run()
        self.assertFalse(app.exception)
        self.assertIn("답변: 알고리즘 개요", [item.value for item in app.text])
        self.assertIn("답변: 알고리즘 후속 질문", [item.value for item in app.text])
        self.assertNotIn("두 번째 채팅 질문", [item.value for item in app.text])
        self.assertTrue(any("적용 학번 미표기" in item.value for item in app.caption))

        app.sidebar.text_input[0].set_value("알고리즘 참고 자료")
        next(button for button in app.sidebar.button if button.label == "이름 저장").click().run()
        app = self.open_app()
        self.assertEqual(app.sidebar.selectbox[0].options, ["두 번째 채팅 질문", "알고리즘 참고 자료"])
        app.sidebar.selectbox[0].select_index(1).run()
        self.assertEqual(app.get("link_button")[0].proto.url, source.url)

        delete = next(button for button in app.sidebar.button if button.label == "채팅 삭제")
        self.assertTrue(delete.proto.disabled)
        app.sidebar.checkbox[0].check().run()
        delete = next(button for button in app.sidebar.button if button.label == "채팅 삭제")
        self.assertFalse(delete.proto.disabled)
        delete.click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.sidebar.selectbox[0].options, ["두 번째 채팅 질문"])
        self.assertIn("답변: 두 번째 채팅 질문", [item.value for item in app.text])
        self.assertEqual(self.open_app().sidebar.selectbox[0].options, ["두 번째 채팅 질문"])

    def test_chats_with_identical_names_can_be_selected_individually(self):
        app = self.open_app()
        app.sidebar.button(key="new_chat").click().run()
        first_chat = app.sidebar.selectbox[0].value
        app.sidebar.button(key="new_chat").click().run()
        second_chat = app.sidebar.selectbox[0].value

        self.assertNotEqual(first_chat, second_chat)
        self.assertEqual(len(set(app.sidebar.selectbox[0].options)), 2)
        app.sidebar.selectbox[0].select_index(1).run()
        self.assertEqual(app.sidebar.selectbox[0].value, first_chat)

    def test_refresh_reports_success_and_keeps_previous_index_on_failure(self):
        with patch(
            "build_index.rebuild", side_effect=[True, False, httpx.ConnectError("simulated")]
        ) as rebuild:
            app = self.open_app()
            app.sidebar.button(key="refresh_sources").click().run()
            self.assertIn("검색 색인을 갱신했습니다", app.sidebar.success[0].value)

            for _ in range(2):
                app.sidebar.button(key="refresh_sources").click().run()
                self.assertFalse(app.exception)
                self.assertIn("기존 검색 색인", app.sidebar.warning[0].value)

        self.assertEqual(rebuild.call_count, 3)
        rebuild.assert_called_with(refresh=True)

    def test_replacing_the_index_refreshes_search_and_missing_index_warns(self):
        def retriever(text):
            chunk = Chunk("course", text, "컴퓨터공학과", 2026, "제목", "https://example.org", None, None, None)
            return SimpleNamespace(search=lambda _: [chunk])

        with (
            patch("rag.Retriever.load", side_effect=[retriever("이전 근거"), retriever("갱신된 근거")]),
            patch("qwen.answer", return_value=Answer("answered", "검색 답변", (1,))),
        ):
            app = self.open_app()
            app.chat_input[0].set_value("첫 번째 검색").run()
            timestamp = self.archive.stat().st_mtime_ns + 1_000_000_000
            os.utime(self.archive, ns=(timestamp, timestamp))
            app.chat_input[0].set_value("두 번째 검색").run()
            self.archive.unlink()
            app.chat_input[0].set_value("세 번째 검색").run()

        self.assertFalse(app.exception)
        self.assertIn("갱신된 근거", [item.value for item in app.text])
        self.assertIn("검색 색인", app.warning[0].value)
