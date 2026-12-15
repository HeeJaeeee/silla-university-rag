import unittest

from tools.ocr_review import apply_receipts, evidence_hash


class OcrReviewTests(unittest.TestCase):
    def test_review_applies_only_to_the_exact_text_that_was_reviewed(self):
        rows = [{"id": "one", "text": "등록금 4,000원", "section": "공식 첨부 PDF · OCR",
                 "checked_at": "2026-11-25"}]
        url = "https://www.silla.ac.kr/example.pdf"
        digest = evidence_hash(rows)
        self.assertEqual(digest, evidence_hash([{**rows[0], "checked_at": "2026-11-26"}]))
        cases = [{"url": url, "status": "indexed", "ocr_hash": digest},
                 {"url": url + "2", "status": "indexed", "ocr_hash": digest},
                 {"url": url, "status": "robots_excluded", "ocr_hash": digest}]
        approved = apply_receipts(cases, {url: digest})
        self.assertTrue(approved[0]["ocr_verified"])
        self.assertFalse(approved[1].get("ocr_verified"))
        self.assertFalse(approved[2].get("ocr_verified"))
        self.assertNotEqual(digest, evidence_hash([{**rows[0], "text": "등록금 400원"}]))
