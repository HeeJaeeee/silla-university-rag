import tempfile
import unittest
from pathlib import Path

import httpx

from course_descriptions import description_chunks


class CourseDescriptionsTests(unittest.TestCase):
    def test_collector_retains_source_scope_and_course_boundaries(self):
        operating_system = (
            "<h5 class='c-tit03'>운영체제(Operating System)</h5>"
            "<p>일괄 처리, 시분할, 실시간 시스템을 배운다.</p>"
            "<p>시스템 자원 관리와 운영체제 설계를 학습한다.</p>"
        )

        def school_page(request):
            if request.url.host == "computer.silla.ac.kr":
                content = (
                    "<h4>2학년 2학기</h4>" + operating_system
                    + "<h5 class='c-tit03'>자료구조</h5><p>리스트와 트리를 학습한다.</p>"
                    + "<h5 class='c-tit03'>시스템보안</h5><p>&nbsp;</p>"
                )
                if request.url.params["pCode"] == "SUB2310004":
                    content += (
                        "<h5 class='c-tit03'>모바일클라우드앱(Mobile Cloud App)</h5>"
                        "<p>앱 배포를 학습한다.</p>"
                    )
                if request.url.params["pCode"] == "SUB2310003":
                    content += operating_system.replace(
                        "운영체제(Operating System)", "모바일클라우드앱(Mobile Cloud App)"
                    )
            elif request.url.host == "bsecar.silla.ac.kr":
                content = """
                    <script>
                    var curriculum = [{semesters: [{courses: [
                        ["반도체공정", "3", "증착 및 식각 원리를 익힌다."]
                    ]}]}];
                    var other = [["광고", "3", "광고 본문"]];
                    </script>
                """
            else:
                content = """
                    <table><thead><tr><th>과목명</th><th>교과목해설</th></tr></thead>
                    <tbody><tr><td>회로이론</td><td>전자 회로를 해석한다.</td></tr></tbody></table>
                """
            return httpx.Response(
                200, headers={"content-type": "text/html; charset=utf-8"},
                text=f"<meta charset='utf-8'><div id='contents'><div class='contOutput'>{content}</div></div>",
            )

        with tempfile.TemporaryDirectory() as directory:
            with httpx.Client(transport=httpx.MockTransport(school_page)) as client:
                chunks = description_chunks(client, Path(directory))

            def unexpected_request(request):
                self.fail(f"Cached run requested {request.url}")

            with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
                self.assertEqual(description_chunks(client, Path(directory)), chunks)

        os_chunks = [chunk for chunk in chunks if chunk.section == "교과목 개요 · 운영체제"]
        self.assertEqual(len(os_chunks), 1)
        result = os_chunks[0]
        self.assertEqual(result.department, "컴퓨터공학과")
        self.assertIsNone(result.academic_year)
        self.assertIn("computer.silla.ac.kr", result.url)
        self.assertIn("일괄 처리, 시분할, 실시간 시스템", result.text)
        self.assertNotIn("리스트", result.text)
        self.assertNotIn("2학년", result.text)
        self.assertFalse(any("시스템보안" in chunk.section for chunk in chunks))
        self.assertFalse(any("광고" in chunk.section for chunk in chunks))
        mobile = [chunk for chunk in chunks if chunk.section == "교과목 개요 · 모바일클라우드앱"]
        self.assertEqual(len(mobile), 1)
        self.assertIn("앱 배포", mobile[0].text)

        material = next(chunk for chunk in chunks if chunk.section == "교과목 개요 · 반도체공정")
        self.assertIn("증착 및 식각", material.text)
        self.assertNotIn("3학점", material.text)
        self.assertEqual(len({chunk.id for chunk in chunks}), len(chunks))


if __name__ == "__main__":
    unittest.main()
