import threading
import time
import unittest
from datetime import date
from urllib.parse import parse_qs

import httpx

from rag import Chunk
from university_live import LiveOfficial, notice_listing

BOARD = "https://www.silla.ac.kr/ko/index.php?pCode=gnotice"
QUERY = "2026년 창의융합경진대회 신청 마감은 언제야?"
TITLE = "2026년 창의융합경진대회 신청 안내"
DETAIL = """<main><div class="board-view-wrap">
<h4>2026년 창의융합경진대회 신청 안내</h4><time>2026-11-23</time>
<div id="boardContents"><p>신청 마감은 2026년 12월 1일 17시입니다.</p></div>
</div></main>"""


def catalog():
    return [
        {"area": "대학 공지", "title": "일반공지", "url": BOARD, "kind": "page"},
        {"area": "기타", "title": "창의융합경진대회", "url": "https://unrelated.example?pCode=gnotice", "kind": "page"},
    ]


def listing(extra=""):
    return f"""<main><div class="board-wrap"><ol>
    {extra}
    <li><time>2026-11-23</time>
    <a href="?pCode=gnotice&amp;mode=view&amp;idx=14">{TITLE}</a></li>
    </ol></div></main>"""


class LiveOfficialTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.clock = 100.0

    def service(self, handler, **options):
        def request(req):
            self.calls.append(req)
            return handler(req)

        return LiveOfficial(
            sources=catalog(),
            transport=httpx.MockTransport(request),
            clock=lambda: self.clock,
            today=lambda: date(2026, 11, 25),
            **options,
        )

    def test_official_detail_is_cached_by_url_and_question_stays_local(self):
        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nDisallow:")
            if req.url.params.get("idx"):
                return httpx.Response(200, text=DETAIL)
            return httpx.Response(200, text=listing())

        service = self.service(respond)
        result = service.augment(QUERY, [])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].published, "2026-11-23")
        self.assertIn("12월 1일 17시", result[0].text)
        self.assertEqual(parse_qs(httpx.URL(result[0].url).query.decode()),
                         {"pCode": ["gnotice"], "mode": ["view"], "idx": ["14"]})
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(service.augment("창의융합경진대회 신청 마감은 언제야?", []), result)
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(request.content == b"" and request.url.host == "www.silla.ac.kr"
                            for request in self.calls))
        self.clock += 901
        self.assertEqual(service.augment(QUERY, []), result)
        self.assertEqual(len(self.calls), 6)

    def test_skips_with_adequate_local_evidence_and_rechecks_stale_latest(self):
        local = Chunk(
            "local", TITLE + "\n신청 마감은 2026년 12월 1일 17시입니다.",
            "신라대학교", 2026, TITLE, BOARD, None, "2026-11-01", "공식 게시물",
        )
        service = self.service(lambda request: httpx.Response(404))
        self.assertEqual(service.augment(QUERY, [local]), [local])
        self.assertEqual(service.augment("최신 창의융합경진대회 신청 마감 알려줘", [local]), [local])
        self.assertEqual(self.calls, [])
        stale = Chunk(
            "stale", local.text, local.department, 2026, TITLE, BOARD, None, "2026-08-01", local.section,
        )
        self.assertEqual(service.augment("최신 창의융합경진대회 신청 마감 알려줘", [stale]), [stale])
        self.assertTrue(self.calls)

    def test_rejects_cross_board_or_parameter_and_obeys_robots(self):
        invalid = f"""<li><a href="?pCode=private&amp;mode=view&amp;idx=1">{TITLE}</a></li>
        <li><a href="https://grad.silla.ac.kr/ko/index.php?pCode=gnotice&amp;mode=view&amp;idx=2">{TITLE}</a></li>
        <li><a href="?pCode=gnotice&amp;mode=view&amp;idx=3&amp;search=secret">{TITLE}</a></li>
        <li><a href="?pCode=gnotice&amp;mode=fdn&amp;idx=4">{TITLE}</a></li>"""

        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nDisallow: /ko/index.php?idx=14")
            if not req.url.params.get("idx"):
                return httpx.Response(200, text=listing(invalid))
            self.fail(f"Unexpected request: {req.url}")

        self.assertEqual(self.service(respond).augment(QUERY, []), [])
        self.assertEqual(len(self.calls), 2)

    def test_wall_clock_deadline_and_no_followup_fetch_after_timeout(self):
        entered, stopped = threading.Event(), threading.Event()

        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            entered.set()
            stopped.wait(1)
            return httpx.Response(200, text=listing())

        service = self.service(respond, budget=0.1)
        start = time.monotonic()
        try:
            result = service.augment(QUERY, [])
            self.assertEqual(result, [])
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - start, 0.45)
        finally:
            stopped.set()
        self.assertTrue(service.workers.acquire(timeout=1))
        self.assertTrue(service.workers.acquire(timeout=1))
        self.assertEqual(len(self.calls), 2)

    def test_exact_event_date_is_required_and_latest_uses_newest_matching_post(self):
        earlier = DETAIL.replace("2026-11-23", "2026-11-20").replace("12월 1일", "12월 2일")
        extra = f'<li><time>2026-11-20</time><a href="?pCode=gnotice&amp;mode=view&amp;idx=15">{TITLE}</a></li>'

        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            if idx := req.url.params.get("idx"):
                return httpx.Response(200, text=DETAIL if idx == "14" else earlier)
            return httpx.Response(200, text=listing(extra))

        service = self.service(respond)
        latest = service.augment("최신 창의융합경진대회 신청 마감은 언제야?", [])
        self.assertEqual([row.published for row in latest], ["2026-11-23", "2026-11-20"])
        self.assertEqual(len([req for req in self.calls if req.url.path != "/robots.txt"]), 3)
        dated = service.augment("2026년 12월 2일 창의융합경진대회 신청 마감 공지 알려줘", [])
        self.assertEqual([row.published for row in dated], ["2026-11-20"])

    def test_board_name_can_scope_latest_without_appearing_in_the_article(self):
        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, text=DETAIL if req.url.params.get("idx") else listing())

        result = self.service(respond).augment("신라대학교 최신 일반 공지사항 알려줘", [])
        self.assertEqual([row.title for row in result], [TITLE])

    def test_title_and_date_are_available_for_latest_list_when_body_has_no_text(self):
        image_notice = DETAIL.replace("<p>신청 마감은 2026년 12월 1일 17시입니다.</p>", '<img src="poster.png">')

        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, text=image_notice if req.url.params.get("idx") else listing())

        service = self.service(respond)
        listed = service.augment("최신 일반공지 목록 보여줘", [])
        self.assertEqual([(r.title, r.published) for r in listed], [(TITLE, "2026-11-23")])
        self.assertIn("본문 텍스트를 확인할 수 없습니다", listed[0].text)
        self.assertNotIn("12월 1일", listed[0].text)
        self.assertEqual(service.augment("최신 일반공지 본문 내용 알려줘", []), [])
        self.assertEqual(service.augment(QUERY, []), [])

    def test_latest_board_still_checks_live_when_an_indexed_notice_is_fresh(self):
        def respond(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, text=DETAIL if req.url.params.get("idx") else listing())

        question = "최신 일반공지 목록 보여줘"
        service = self.service(respond)
        indexed = Chunk("stored", "공식 게시물", "신라대학교", None, "다른 일반공지",
                        BOARD + "&mode=view&idx=15", None, "2026-11-24", "공식 게시물")
        result = service.augment(question, [indexed])
        self.assertTrue(result[0].id.startswith("live-"))
        self.assertIn(TITLE, notice_listing(question, result, service.today())[0])
        text, citations = notice_listing(question, [indexed], service.today())
        self.assertIn("수집 자료", text)
        self.assertEqual(citations, (1,))


if __name__ == "__main__":
    unittest.main()
