import unittest

from benchmarking import evidence_matches
from rag import Chunk
from tools.check_dialogue import AREAS, load_dialogues, summarize


class DialogueCoverageTests(unittest.TestCase):
    def test_fixture_covers_full_conversations_and_each_area(self):
        rows, unsupported, digest = load_dialogues()
        self.assertEqual(len(rows), 48)
        self.assertEqual(sum(len(row["turns"]) for row in rows), 192)
        self.assertEqual({row["area"] for row in rows}, set(AREAS))
        self.assertEqual(len(unsupported), len(AREAS))
        self.assertEqual(len(digest), 64)
        self.assertTrue(all(sum(row["live"] for row in rows if row["area"] == area) == 1 for area in AREAS))

    def test_first_turn_success_does_not_mask_failed_continuations(self):
        rows = [
            dict(area=area, turn=i, state=("hit" if i == 1 or area != AREAS[0] else "source_missing"))
            for area in AREAS for i in range(1, 5) for _ in range(4)
        ]
        report = summarize(rows)
        self.assertFalse(report["passed"])
        self.assertEqual(report["first_turn"]["hit"], 48)
        self.assertEqual(report["by_area"][AREAS[0]]["rate"], 0)
        self.assertEqual(report["followups"]["total"], 144)

    def test_numbered_next_line_does_not_extend_the_previous_fact(self):
        url = "https://www.silla.ac.kr/ko/index.php?idx=32525&mode=view&pCode=councilagenda"
        chunk = Chunk("board", "1. 회의일시 : 2026. 10. 22(목) 14:00\n2. 회의장소 : 평생교육관",
                      "신라대학교", None, "이사회 일정", url, None, None, "공식 게시물")
        self.assertTrue(evidence_matches(chunk, {"url": url, "terms": ["회의일시: 2026. 10. 22(목) 14:00"]}))
        self.assertFalse(evidence_matches(chunk, {"url": url, "terms": ["회의일시: 2026. 10. 22(목) 14:0"]}))

    def test_gate_checks_each_domain_even_when_overall_passes(self):
        rows = [
            dict(area=area, turn=2, state=("ranking_miss" if area == AREAS[0] and i < 3 else "hit"))
            for area in AREAS for i in range(12)
        ]
        report = summarize(rows)
        self.assertGreater(report["followups"]["rate"], 0.9)
        self.assertFalse(report["passed"])
