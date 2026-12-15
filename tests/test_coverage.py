import unittest

from tools.check_coverage import TOPICS, canonical_url, load_coverage_cases, source_coverage


class CoverageTests(unittest.TestCase):
    def test_coverage_fixture_contains_64_distinct_questions(self):
        cases, digest = load_coverage_cases()
        self.assertEqual(len(cases), 64)
        self.assertEqual({case["topic"] for case in cases}, set(TOPICS))
        self.assertEqual(len(digest), 64)

    def test_board_post_alias_preserves_semantic_parameters(self):
        self.assertEqual(
            canonical_url("https://silla.ac.kr/ko/?idx=101&pCode=gnotice&pg=5&mode=view#note"),
            "https://www.silla.ac.kr/ko/index.php?idx=101&mode=view&pCode=gnotice",
        )
        dorm = "https://dorm.silla.ac.kr/loadPage.do?jspPage=%2FPORTAL%2FSTUD&menuId=00092"
        self.assertEqual(canonical_url(dorm), dorm)
        self.assertNotEqual(canonical_url(dorm), canonical_url(dorm.replace("00092", "00094")))

    def test_coverage_requires_indexed_content_and_separates_exclusions(self):
        def route(code):
            return f"https://www.silla.ac.kr/ko/index.php?pCode={code}"

        direct, board, blocked, missing, uncrawled, sitemap = map(
            route, ("certificate", "gnotice", "blocked", "missing", "uncrawled", "sitemap"),
        )
        catalog = [{"url": url, "title": url, "area": "학사", "kind": "page"}
                   for url in (direct, board, blocked, missing, uncrawled)]
        catalog.append({"url": sitemap, "title": sitemap, "area": "학사", "kind": "map"})
        manifest = [{"url": url, "status": status} for url, status in (
            (direct, "indexed"), (board, "discovered"), (blocked, "robots_excluded"),
            (missing, "indexed"),
        )]
        report = source_coverage(catalog, manifest, [direct + "#details", board + "&mode=view&idx=101"])
        self.assertEqual(report["coverage"], 0.5)
        self.assertEqual(report["exclusion_reasons"], {"robots_excluded": 1})
        self.assertEqual({row["url"] for row in report["sources"] if row["state"] == "missing"},
                         {missing, uncrawled})


if __name__ == "__main__":
    unittest.main()
