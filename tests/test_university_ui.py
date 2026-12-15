import hashlib
from ipaddress import IPv4Address
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import call, patch

from streamlit.testing.v1 import AppTest

from qwen import Answer
from rag import ROOT, Chunk


def run_admin():
    from admin_ui import main

    main()


class VisitorTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"SILLA_DATA_DIR": str(self.data)}))

    def test_request_limits_use_a_shared_window_and_release_slots(self):
        from visitor_ui import RequestGate

        now = 1000.0
        gate = RequestGate(self.data / "rate.sqlite3", clock=lambda: now)
        with gate.admit(str(IPv4Address(1))) as first, gate.admit(str(IPv4Address(2))) as second:
            self.assertTrue(first and second)
            with gate.admit(str(IPv4Address(3))) as third:
                self.assertFalse(third)

        for address in range(1, 6):
            for _ in range(5 if address < 3 else 6):
                with gate.admit(str(IPv4Address(address))) as admitted:
                    self.assertTrue(admitted)
            with gate.admit(str(IPv4Address(address))) as admitted:
                self.assertFalse(admitted)

        other_worker = RequestGate(self.data / "rate.sqlite3", clock=lambda: now)
        with other_worker.admit(str(IPv4Address(10))) as admitted:
            self.assertFalse(admitted)
        now += 60
        with other_worker.admit(str(IPv4Address(10))) as admitted:
            self.assertTrue(admitted)

    def test_proxy_header_requires_explicit_trust_and_a_single_ip(self):
        from visitor_ui import client_ip

        self.assertEqual(client_ip(str(IPv4Address(2)), str(IPv4Address(1)), False), str(IPv4Address(1)))
        self.assertEqual(client_ip(str(IPv4Address(2)), str(IPv4Address(1)), True), str(IPv4Address(2)))
        self.assertEqual(client_ip(f"{IPv4Address(2)}, {IPv4Address(3)}", str(IPv4Address(1)), True), "anonymous")

    def test_conversations_are_isolated_and_citations_are_visible(self):
        chunk = Chunk("course", "알고리즘 공식 과목 설명", "컴퓨터공학과", None, "과목 개요",
                      "https://example.org/course", None, None, "알고리즘")
        engine = SimpleNamespace(retrieve=lambda question: SimpleNamespace(chunks=[chunk], profile=SimpleNamespace(top_k=8)))
        results = [Answer("answered", "자료 기반 답변", (1,)), Answer("unavailable", "서버 내부 메시지")]
        rate_dir = self.data / "visitor"

        with (
            patch.dict(os.environ, {"SILLA_RATE_DIR": str(rate_dir), "SILLA_READ_ONLY": "1", "SILLA_LOCAL_CHAT": "1"}),
            patch("university.Warehouse") as warehouse,
            patch("university.Engine", return_value=engine),
            patch("university_live.augment", return_value=[chunk]),
            patch("qwen.answer", side_effect=results) as answer,
        ):
            first = AppTest.from_file(str(ROOT / "visitor_ui.py")).run()
            second = AppTest.from_file(str(ROOT / "visitor_ui.py")).run()
            first.chat_input[0].set_value("알고리즘이 궁금해요").run()
            self.assertFalse(first.exception)
            self.assertIn("자료 기반 답변", [item.value for item in first.text])
            self.assertIn(chunk.text, [item.value for item in first.text])
            self.assertEqual(first.get("link_button")[0].proto.url, chunk.url)
            second.run()
            self.assertFalse(second.chat_message)
            first.chat_input[0].set_value("다른 질문").run()
            answer.assert_called_with("다른 질문", [chunk])
            self.assertNotIn("서버 내부 메시지", first.warning[0].value)
            fallback = first.chat_message[-1]
            self.assertIn("검색된 공식 자료", [item.value for item in fallback.caption])
            self.assertEqual(fallback.get("link_button")[0].proto.url, chunk.url)
            warehouse.assert_called_once_with(self.data.resolve(), read_only=True)
        self.assertTrue((rate_dir / "visitor_rate.sqlite3").exists())
        self.assertFalse((self.data / "chat_history.sqlite3").exists())

    def test_windows_mode_reads_and_saves_the_local_chat_history(self):
        from chat_store import ChatStore

        path = self.data / "chat_history.sqlite3"
        store = ChatStore(path)
        existing = store.create_chat()
        store.append_turn(existing, "예전 질문", Answer("insufficient", "예전 답변"), [])
        chunk = Chunk("facility", "테니스장 공식 안내", "신라대학교", None, "시설 안내",
                      "https://www.silla.ac.kr/", None, None, "체육시설")
        engine = SimpleNamespace(retrieve=lambda _: SimpleNamespace(chunks=[chunk], profile=SimpleNamespace(top_k=8)))
        with (
            patch.dict(os.environ, {"SILLA_LOCAL_CHAT": "1", "SILLA_READ_ONLY": ""}),
            patch("university.Engine", return_value=engine),
            patch("university_live.augment", return_value=[chunk]),
            patch("qwen.answer", side_effect=[Answer("answered", "새 답변", (1,)),
                                               Answer("unavailable", "답변 서버의 응답 시간이 초과되었습니다.")]),
        ):
            app = AppTest.from_file(str(ROOT / "visitor_ui.py")).run()
            self.assertIn("예전 답변", [item.value for item in app.info])
            app.button(key="new_chat").click().run()
            app.chat_input[0].set_value("학교 테니스장은 어디인가요?").run()
            self.assertFalse(app.exception)
            fresh = AppTest.from_file(str(ROOT / "visitor_ui.py")).run()
            self.assertIn("새 답변", [item.value for item in fresh.text])
            self.assertEqual(fresh.get("link_button")[0].proto.url, chunk.url)
            fresh.chat_input[0].set_value("테니스장 위치를 다시 알려 주세요").run()
            self.assertIn("응답 시간이 초과", fresh.warning[0].value)
            self.assertEqual(fresh.get("link_button")[-1].proto.url, chunk.url)
        self.assertEqual(len(store.list_chats()), 2)


class AdminTests(unittest.TestCase):
    def login(self, app):
        app.text_input(key="admin_pin").set_value("2468")
        return app.button(key="admin_login").click().run()

    def test_member_approval_and_suspension_use_private_admin(self):
        from public_accounts import Accounts, Rejected

        digest = hashlib.sha256(b"2468").hexdigest()
        with TemporaryDirectory() as directory:
            db = Path(directory) / "accounts.sqlite3"
            store = Accounts(db)
            store.signup(str(IPv4Address(12)), "applicant", "temporary test password")
            with patch.dict(os.environ, {"SILLA_ADMIN_HASH": digest, "SILLA_DATA_DIR": directory,
                                         "SILLA_ACCOUNTS_DB": str(db)}):
                app = AppTest.from_file(str(ROOT / "admin_ui.py")).run()
                self.assertEqual(len(app.sidebar.radio), 0)
                self.login(app)
                app.sidebar.radio[0].set_value("회원 관리").run()
                self.assertFalse(app.exception)
                self.assertEqual(app.selectbox[0].value, "all")
                self.assertIn("applicant · 승인 대기", app.selectbox[1].options)
                next(button for button in app.button if button.label == "가입 승인").click().run()
                self.assertIn("applicant · 이용 중", app.selectbox[1].options)
                self.assertEqual(store.list_members()[0]["status"], "approved")
                _, session = store.login(str(IPv4Address(12)), "applicant", "temporary test password")
                app.selectbox[0].select("approved").run()
                next(button for button in app.button if button.label == "이용 정지").click().run()
                self.assertIsNone(store.session(session))
                with self.assertRaises(Rejected):
                    store.login(str(IPv4Address(12)), "applicant", "temporary test password")
                app.selectbox[0].select("disabled").run()
                next(button for button in app.button if button.label == "정지 해제").click().run()
                self.assertFalse(store.list_members()[0]["disabled"])

    def test_login_requires_hash_and_backs_off_across_attempts(self):
        from admin_ui import LoginGate

        gate = LoginGate()
        digest = hashlib.sha256(b"2468").hexdigest()
        self.assertEqual(gate.check("2469", digest, now=100), (False, 2))
        self.assertEqual(gate.check("2468", digest, now=101), (False, 1))
        self.assertEqual(gate.check("2468", digest, now=102), (True, 0))

    def test_admin_records_are_protected_by_login_and_logout(self):
        digest = hashlib.sha256(b"2468").hexdigest()
        with (
            patch.dict(os.environ, {"SILLA_ADMIN_HASH": digest}),
            patch("university.Warehouse") as warehouse,
            patch("tools.refresh_university.publish_checked", create=True) as publish,
        ):
            store = warehouse.return_value
            store.state.return_value = {
                "revision": "r1", "previous": "r0",
                "profile": {"top_k": 4, "chunk_size": 192, "order": "rank"}, "pending": 0,
            }
            store.records.return_value = []
            app = AppTest.from_file(str(ROOT / "admin_ui.py")).run()
            warehouse.assert_not_called()
            self.login(app)
            self.assertFalse(app.exception)
            self.assertIn("r1", " ".join(item.value for item in app.caption))
            app.text_input(key="record_query").set_value("알고리즘").run()
            store.records.assert_called_with("알고리즘", limit=26, offset=0)
            for label in ("변경 사항 게시", "공식 자료 다시 수집 및 게시", "이전 버전으로 복원"):
                next(button for button in app.button if button.label == label).click().run()
                self.assertFalse(app.exception)
            self.assertEqual(publish.call_args_list, [call(store), call(store, collect=True)])
            store.publish.assert_not_called()
            store.rollback.assert_called_once_with()

            app.session_state["admin_until"] = 0.0
            app.run()
            self.assertEqual(app.text_input(key="admin_pin").value, "")
            self.login(app)
            app.button(key="admin_logout").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.text_input(key="admin_pin").value, "")
            self.assertNotIn("r1", " ".join(item.value for item in app.caption))

    def test_coverage_table_is_visible_only_after_login_and_shows_gaps(self):
        digest = hashlib.sha256(b"2468").hexdigest()
        report = {
            "areas": {"학사": {"required": 1, "verified": 0, "coverage": 0.0, "passed": False}},
            "routes": {"count": 1, "processed": 1, "restricted": 1, "entries": []},
            "cells": [{"area": "학사", "topic": "수강", "audience": "재학생", "facet": "기준",
                       "year": 2022, "status": "restricted", "sources": ["https://www.silla.ac.kr/"],
                       "matched_urls": []}],
        }
        with (
            patch.dict(os.environ, {"SILLA_ADMIN_HASH": digest}),
            patch("university.Warehouse") as warehouse,
            patch("admin_ui.published_census", create=True, return_value=report) as census,
            TemporaryDirectory() as directory,
        ):
            store = warehouse.return_value
            store.directory = Path(directory)
            store.state.return_value = {"revision": "r1", "previous": None,
                                        "profile": {"top_k": 4, "chunk_size": 192, "order": "rank"}, "pending": 0}
            store.records.return_value = []
            app = AppTest.from_function(run_admin).run()
            census.assert_not_called()
            self.login(app)
            next(box for box in app.checkbox if box.label == "공식 출처 수집 현황 표시").check().run(timeout=15)
            self.assertFalse(app.exception)
            self.assertTrue(any("접근 제한 1곳" in item.value for item in app.caption))
            self.assertTrue(any("접근 제한" in table.value.to_string() for table in app.dataframe))

    def test_admin_edits_and_restores_records_and_applies_presets(self):
        from university import Profile, Warehouse

        digest = hashlib.sha256(b"2468").hexdigest()
        with (
            TemporaryDirectory() as data,
            patch.dict(os.environ, {"SILLA_ADMIN_HASH": digest, "SILLA_DATA_DIR": data}),
        ):
            app = self.login(AppTest.from_file(str(ROOT / "admin_ui.py")).run())
            next(item for item in app.text_input if item.label == "제목").set_value("편집 예시")
            next(item for item in app.text_input if item.label == "공식 원문 주소").set_value("https://www.silla.ac.kr/")
            app.text_area[0].set_value("검증할 공식 자료의 본문")
            next(item for item in app.button if item.label == "자료 저장").click().run()
            self.assertFalse(app.exception)
            store = Warehouse()
            record = store.records("편집 예시")[0]
            self.assertEqual(record["text"], "검증할 공식 자료의 본문")

            app.selectbox[0].select(record["id"]).run()
            next(item for item in app.text_input if item.label == "제목").set_value("편집한 예시")
            next(item for item in app.button if item.label == "자료 저장").click().run()
            self.assertEqual(store.records("편집한 예시")[0]["id"], record["id"])

            app.button(key=f"deactivate_{record['id']}").click().run()
            self.assertTrue(store.records()[0]["deleted"])
            self.assertEqual(app.selectbox[0].value, record["id"])
            app.button(key=f"restore_{record['id']}").click().run()
            self.assertFalse(store.records()[0]["deleted"])

            self.assertEqual(len(app.selectbox[1].options), 8)
            app.selectbox[1].select(Profile(8, 384, "ends"))
            next(item for item in app.button if item.label == "프리셋 저장").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(store.state()["profile"], {"top_k": 8, "chunk_size": 384, "order": "ends"})
