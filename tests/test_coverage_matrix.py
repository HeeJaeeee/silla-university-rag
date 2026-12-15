import unittest

from tools.coverage_matrix import measure_coverage


URL = "https://www.silla.ac.kr/ko/index.php?pCode=source"
BOARD = "https://www.silla.ac.kr/ko/index.php?pCode=board"
POST = BOARD + "&mode=view&idx=202"
FILE = BOARD + "&mode=fdn&idx=202&num=1"


class CoverageMatrixTests(unittest.TestCase):
    def setUp(self):
        self.catalog = [{"area": "학사", "title": "공식 안내", "kind": "page", "url": URL}]
        self.common = {"area": "학사", "topic": "교육과정", "audience": "재학생", "facet": "기본 기준"}

    def measure(self, cells, events, chunks):
        plan = {"areas": ["학사"], "cells": [self.common | cell for cell in cells]}
        return measure_coverage(events, chunks, catalog=self.catalog, plan=plan)

    def test_publication_year_is_not_the_applicable_year(self):
        report = self.measure(
            [{"year": 2022, "sources": [URL], "terms": ["수강신청"]}],
            [{"url": URL, "status": "indexed", "published": "2022-04-04"}],
            [{"url": URL, "title": "2023학년도 교육과정", "published": "2022-04-04",
              "text": "수강신청", "section": ""}],
        )
        self.assertEqual(report["cells"][0]["status"], "wrong_scope")
        self.assertFalse(report["checks"]["required_material"])
        self.assertTrue(report["checks"]["route_processing"])

    def test_semester_and_subject_terms_must_match_on_one_witness(self):
        report = self.measure(
            [{"year": 2022, "semester": 2, "sources": [URL], "terms": ["공학", "재학생"]}],
            [{"url": URL, "status": "indexed"}],
            [{"url": URL, "title": "2022학년도 1학기", "text": "공학 재학생"},
             {"url": URL, "title": "2022학년도 2학기", "text": "공학 신입생"},
             {"url": URL, "title": "2022학년도 2학기", "text": "인문 재학생"}],
        )
        self.assertEqual(report["cells"][0]["status"], "wrong_scope")

    def test_blocked_sources_are_processed_but_stale_evidence_is_not_ready(self):
        report = self.measure(
            [{"sources": [URL], "terms": ["수강신청"]}],
            [{"url": URL, "status": "indexed"}, {"url": URL, "status": "robots_excluded"}],
            [{"url": URL, "title": "수강신청", "text": "수강신청"}],
        )
        self.assertEqual(report["cells"][0]["status"], "restricted")
        self.assertEqual(report["routes"]["restricted"], 1)
        self.assertTrue(report["checks"]["route_processing"])
        self.assertFalse(report["checks"]["required_material"])

    def test_board_match_reuses_official_attachments_but_needs_verified_ocr(self):
        cell = {"year": 2024, "sources": [{"url": BOARD, "board": True}], "terms": ["면접 안내"]}
        events = [{"url": URL, "status": "indexed"}, {"url": BOARD, "status": "discovered"},
                  {"url": POST, "status": "indexed", "parent": BOARD},
                  {"url": FILE, "status": "indexed", "parent": POST, "period_year": 2024}]
        unreviewed = {"url": FILE + "#page=2", "title": "입학 안내", "text": "면접 안내",
                      "section": "공식 첨부 PDF · OCR"}
        report = self.measure([cell], events, [unreviewed])
        self.assertEqual(report["cells"][0]["status"], "needs_review")
        events[-1]["ocr_verified"] = True
        report = self.measure([cell], events, [unreviewed])
        self.assertEqual(report["cells"][0]["status"], "verified")
        self.assertEqual(report["cells"][0]["matched_urls"], [FILE + "#page=2"])

    def test_retryable_failure_and_waiting_route_do_not_count_as_processed(self):
        for status in ("pending_refresh", "fetch_or_parse_error", "http_429", "http_503"):
            with self.subTest(status=status):
                report = self.measure([{"sources": [URL], "terms": ["수강신청"]}],
                                      [{"url": URL, "status": status}], [])
                self.assertEqual(report["routes"]["processed"], 0)
                self.assertFalse(report["checks"]["route_processing"])

    def test_an_equivalent_source_can_use_different_official_terminology(self):
        report = self.measure(
            [{"sources": [{"url": URL, "terms": ["학습컨설팅", "신청 방법"]}], "terms": ["프로그램", "신청"]}],
            [{"url": URL, "status": "indexed"}],
            [{"url": URL, "title": "학습컨설팅", "text": "학습컨설팅 신청 방법"}],
        )
        self.assertEqual(report["cells"][0]["status"], "verified")

    def test_year_old_board_backlog_does_not_become_current_ocr_status(self):
        report = self.measure(
            [{"year": 2022, "sources": [{"url": BOARD, "board": True}], "terms": ["면접 안내"]}],
            [{"url": BOARD, "status": "discovered"},
             {"url": FILE, "status": "needs_ocr", "period_year": 2024, "parent": BOARD}],
            [],
        )
        self.assertEqual(report["cells"][0]["status"], "missing")


if __name__ == "__main__":
    unittest.main()
