from http.client import HTTPConnection
from ipaddress import IPv4Address
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from public_accounts import Accounts
from public_server import PublicServer, generate

VISITOR = "a" * 32


class PublicServerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Accounts(Path(temp.name) / "accounts.sqlite3")
        self.server = PublicServer(0, self.store, "https://service.invalid",
                                   lambda *_: {"status": "insufficient", "text": "", "citations": [], "sources": []})
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, *, ip=str(IPv4Address(4)), cookie="", origin="https://service.invalid"):
        service = HTTPConnection("localhost", self.server.server_port, timeout=5)
        headers = {"Host": "service.invalid", "Origin": origin, "X-Silla-Client-IP": ip,
                   "Content-Type": "application/json", "Cookie": cookie}
        try:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
            service.request("GET" if data is None else "POST", path, body, headers)
            response = service.getresponse()
            return response.status, json.loads(response.read()), response.getheader("Set-Cookie")
        finally:
            service.close()

    def test_production_start_rejects_missing_origin_before_opening_storage(self):
        import os
        import public_server
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("sys.argv", ["public_server.py"]),
            patch("sys.stderr"),
            patch.object(public_server, "Accounts") as accounts,
            patch.object(public_server, "PublicServer") as server,
        ):
            with self.assertRaises(SystemExit) as error:
                public_server.main()
            self.assertEqual(error.exception.code, 2)
            accounts.assert_not_called()
            server.assert_not_called()

    def test_sixth_question_cannot_reach_generator_after_cookies_deleted(self):
        consumed = []
        self.server.generate = lambda question, *_: consumed.append(question) or {}
        for _ in range(5):
            status, _, cookie = self.request("/api/ask", {"question": "도서관", "visitorId": VISITOR})
            self.assertEqual(status, 200)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)
        status, body, _ = self.request("/api/ask", {"question": "도서관", "visitorId": VISITOR})
        self.assertEqual((status, body["code"], body["remaining"]), (429, "guest_limit", 0))
        self.assertEqual(len(consumed), 5)
        self.assertEqual(self.request("/api/quota", {"visitorId": "b" * 32})[1]["remaining"], 5)

    def test_approval_required_and_administration_not_exposed(self):
        self.assertEqual(self.request("/api/admin/members")[0], 404)
        self.assertEqual(self.request("/api/ask", {"question": "도서관"}, origin="https://evil.example")[0], 403)
        status, body, cookie = self.request("/api/signup", {"username": "student", "password": "user school secret", "role": "admin"})
        self.assertEqual((status, body["status"], cookie), (202, "pending", None))
        credentials = {"username": "student", "password": "user school secret"}
        status, body, cookie = self.request("/api/login", credentials)
        self.assertEqual((status, body["code"], cookie), (403, "application_pending", None))
        key = self.store.list_members()[0]["id"]
        self.store.review_member(key, True)
        status, body, cookie = self.request("/api/login", credentials)
        self.assertEqual((status, body["account"]["role"]), (200, "member"))
        user_cookie = cookie.split(";")[0]
        self.assertEqual(self.request("/api/admin/members", cookie=user_cookie)[0], 404)
        self.assertEqual(self.request("/api/admin/members", {"id": key, "disabled": True}, cookie=user_cookie)[0], 404)
        self.assertEqual(self.request("/api/ask", {"question": "테니스장"}, cookie=user_cookie)[0], 200)
        self.store.set_disabled(key, True)
        self.assertEqual(self.request("/api/session", cookie=user_cookie)[1]["account"], None)
        self.assertEqual(self.request("/api/ask", {"question": "테니스장"}, cookie=user_cookie)[0], 401)

    def test_bad_fingerprint_ip_and_invalid_question_leave_quota_intact(self):
        self.assertEqual(self.request("/api/ask", {"question": "도서관"})[0], 400)
        self.assertEqual(self.request("/api/ask", {"question": " ", "visitorId": VISITOR})[0], 400)
        self.assertEqual(self.request("/api/ask", {"question": "도서관", "visitorId": VISITOR}, ip="garbage")[0], 403)
        self.assertEqual(self.request("/api/quota", {"visitorId": VISITOR})[1]["remaining"], 5)

    def test_missing_older_turn_does_not_retrieve_or_generate(self):
        with patch("public_server.retrieval_engine") as retrieval, patch("qwen.answer") as answer:
            result = generate("세 질문 전 답변을 다시 알려줘", ["도서관은 어딨어?"])
        self.assertEqual(result["status"], "insufficient")
        self.assertIn("이 대화에서", result["text"])
        self.assertEqual(result["sources"], [])
        retrieval.assert_not_called()
        answer.assert_not_called()

    def test_public_ask_preserves_eight_korean_history_turns(self):
        history = [{"question": "문" * 140, "answer": "답" * (600 if index >= 5 else 120)}
                   for index in range(8)]
        request = {"question": "질" * 1000, "visitorId": VISITOR, "history": history}
        self.assertGreater(len(json.dumps(request, ensure_ascii=False).encode("utf-8")), 8192)
        with patch.object(self.server, "generate", return_value={}) as generator:
            self.assertEqual(self.request("/api/ask", request)[0], 200)
        generator.assert_called_once_with(request["question"], history)


if __name__ == "__main__":
    unittest.main()
