import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from qwen import answer

import httpx


SOURCE = SimpleNamespace(
    id="computer-2026-1",
    text="자료구조는 2학년 1학기에 개설한다.",
    department="컴퓨터공학부",
    academic_year=2026,
    title="2026학년도 교육과정",
    url="https://example.org/curriculum.pdf#page=1",
    page=1,
    published=None,
    section="전공 교육과정",
)
QUESTION = "자료구조는 언제 배우나요?"


def completion(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


class QwenAnswerTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, {"SILLA_QWEN_API_KEY": "test-key", "SILLA_QWEN_BASE_URL": "https://mock.invalid/v1"}, clear=True)
        config.start()
        self.addCleanup(config.stop)

    def test_no_request_without_local_endpoint(self):
        del os.environ["SILLA_QWEN_BASE_URL"]
        with patch("qwen.httpx.Client") as client:
            self.assertEqual(answer(QUESTION, [SOURCE]).status, "unavailable")
            client.assert_not_called()

    def request(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch("qwen.httpx.Client", return_value=client):
            return answer(QUESTION, [SOURCE])

    def test_local_chat_waits_longer_and_reports_an_inference_timeout(self):
        os.environ["SILLA_LOCAL_CHAT"] = "1"

        def timeout(request):
            raise httpx.ReadTimeout("internal detail", request=request)

        client = httpx.Client(transport=httpx.MockTransport(timeout))
        with patch("qwen.httpx.Client", return_value=client) as create:
            result = answer(QUESTION, [SOURCE])

        self.assertEqual(create.call_args.kwargs["timeout"].read, 120)
        self.assertEqual(create.call_args.kwargs["timeout"].connect, 5)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("응답 시간이 초과", result.text)

    def test_posts_current_question_and_numbered_evidence_to_openai_compatible_api(self):
        os.environ["SILLA_QWEN_BASE_URL"] = "https://alternate.invalid/v1/"

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://alternate.invalid/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "Qwen3.8-27B")
            self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
            self.assertIs(payload["stream"], False)
            messages = payload["messages"]
            self.assertEqual([message["role"] for message in messages], ["system", "user"])
            data = json.loads(messages[1]["content"])
            self.assertEqual(data["question"], QUESTION)
            self.assertEqual(data["evidence"][0]["id"], 1)
            self.assertEqual(data["evidence"][0]["academic_year"], 2026)
            self.assertEqual(data["evidence"][0]["text"], SOURCE.text)
            return httpx.Response(200, json=completion(
                '{"status":"answered","text":"2학년 1학기입니다.","citations":[1]}'
            ))

        result = self.request(respond)
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.text, "2학년 1학기입니다.")
        self.assertEqual(result.citations, (1,))

    def test_reports_an_answer_cut_off_by_the_output_limit(self):
        def respond(request):
            self.assertEqual(json.loads(request.content)["max_tokens"], 3072)
            payload = completion('{"status":"answered","text":"')
            payload["choices"][0]["finish_reason"] = "length"
            return httpx.Response(200, json=payload)

        result = self.request(respond)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("출력 한도", result.text)
        self.assertEqual(result.citations, ())

    def test_abstains_without_contacting_api_when_no_evidence_exists(self):
        with patch("qwen.httpx.Client", side_effect=AssertionError("unexpected API call")):
            result = answer(QUESTION, [])
        self.assertEqual(result.status, "insufficient")
        self.assertEqual(result.citations, ())

    def test_reports_model_abstention_without_echoing_uncited_model_text(self):
        result = self.request(lambda _: httpx.Response(200, json=completion(
            '{"status":"insufficient","text":"추측한 과목 정보","citations":[]}'
        )))
        self.assertEqual(result.status, "insufficient")
        self.assertNotIn("추측한 과목 정보", result.text)
        self.assertEqual(result.citations, ())

    def test_accepts_complete_json_code_fence(self):
        result = self.request(lambda _: httpx.Response(200, json=completion(
            '```json\n{"status":"answered","text":"2학년 1학기입니다.","citations":[1]}\n```'
        )))
        self.assertEqual(result.status, "answered")

    def test_retries_foreign_prose_and_preserves_a_cited_acronym(self):
        os.environ["SILLA_QWEN_MODEL"] = "Qwen4-35B-A3B"
        texts = iter(("IPP는 설명회에 出现过됩니다 so 확인하세요.", "IPP는 학기제 장기현장실습에 포함됩니다."))
        requests = []
        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=completion(json.dumps(
                {"status": "answered", "text": next(texts), "citations": [1]}
            )))

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch("qwen.httpx.Client", return_value=client):
            result = answer("IPP가 뭐야?", [SOURCE])
        self.assertEqual(result.text, "IPP는 학기제 장기현장실습에 포함됩니다.")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["model"], "Qwen4-35B-A3B")
        self.assertIn("다시 작성", requests[1]["messages"][0]["content"])

    def test_does_not_return_foreign_prose_after_a_failed_rewrite(self):
        text = '{"status":"answered","text":"설명회에 出现过됩니다.","citations":[1]}'
        result = self.request(lambda _: httpx.Response(200, json=completion(text)))
        self.assertEqual(result.status, "unavailable")
        self.assertNotIn("出现过", result.text)

    def test_rejects_invalid_model_response(self):
        for response in (
            completion("plain text"),
            completion("null"),
            completion('{"status":"answered","text":"답변","citations":[2]}'),
            completion('{"status":"answered","text":"답변","citations":[true]}'),
            completion('{"status":"answered","text":"답변","citations":[]}'),
            completion('{"status":"answered","text":"  ","citations":[1]}'),
            completion('{"status":"insufficient","text":"답변","citations":[1]}'),
            {"choices": []},
        ):
            with self.subTest(response=response):
                result = self.request(lambda _: httpx.Response(200, json=response))
                self.assertEqual(result.status, "unavailable")
                self.assertEqual(result.citations, ())

    def test_reports_api_http_error_without_including_response_body(self):
        def respond(request):
            self.assertEqual(str(request.url), "https://mock.invalid/v1/chat/completions")
            return httpx.Response(401, text="test-key must stay private")

        result = self.request(respond)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("401", result.text)
        self.assertNotIn("test-key", result.text)

    def test_reports_connection_failure_without_including_exception_content(self):
        def fail(request):
            raise httpx.ConnectError("test-key must stay private", request=request)

        result = self.request(fail)
        self.assertEqual(result.status, "unavailable")
        self.assertNotIn("test-key", result.text)

    def test_reports_missing_api_key_without_contacting_api(self):
        del os.environ["SILLA_QWEN_API_KEY"]
        with patch("qwen.httpx.Client", side_effect=AssertionError("unexpected API call")):
            result = answer(QUESTION, [SOURCE])
        self.assertEqual(result.status, "unavailable")
        self.assertIn("API 키", result.text)


if __name__ == "__main__":
    unittest.main()
