import unittest

from university_sources import parse_source


class UniversitySourcesTests(unittest.TestCase):
    def test_history_preserves_distinct_opening_and_foundation_dates(self):
        source = {"entity": "역사관 대학 연혁", "category": "대학 역사", "format": "history",
                  "selector": ".history-list-wr",
                  "url": "https://web.silla.ac.kr/history/index.php?pCode=SUB1000002"}
        groups = "".join(
            f'<div class="history-list"><div class="year">{year}</div><ul class="history">'
            f'<li><span class="day">{day}</span><span class="txt">{event}</span></li></ul></div>'
            for year, day, event in (
                (1954, "11.08", "재단법인 박영학원 설립인가"),
                (1955, "04.10", "부산여자대숙 개교"),
                (1964, "03.10", "부산여자초급대학 개교 및 입학식(개교 기념일)"),
                (1997, "09.04", "남녀공학 전환 신라대학교로 교명 변경"),
            )
        )
        records, _ = parse_source(source, f'<div class="history-list-wr">{groups}</div>'.encode())
        self.assertEqual(len(records), 1)
        self.assertIn("1955년: 부산여자대숙 개교", records[0].text)
        self.assertIn("1964년 3월 10일", records[0].text)
        self.assertIn("1997년 9월 4일", records[0].text)

    def test_yearly_calendar_keeps_whole_events_without_grid_labels(self):
        source = {
            "entity": "2026년 학사일정", "category": "학사일정", "format": "calendar",
            "academic_year": 2026, "selector": "#contents .cont",
            "url": "https://www.silla.ac.kr/ko/index.php?mode=list.year&pCode=sillacalendar&y=2026",
        }
        row = """
        <div class="data-in-wrap">
          <p class="pdate"><strong class="pdate-box"><span class="mtxt">2025.12</span>
            <span class="dtxt">23</span></strong> ~ <strong class="pdate-box"><span class="mtxt">2026.01</span>
            <span class="dtxt">14</span></strong></p>
          <div class="pcont"><strong class="ptit">동계계절학기</strong><p class="ptxt">일정 변경 가능</p></div>
        </div>
        """
        html = f"""
        <div id="contents"><div class="cont"><table><tr><td>일정있음</td></tr></table>
          <div class="sch-datalist">{row}{row}</div>
        </div></div>
        """.encode()
        records, _ = parse_source(source, html)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].academic_year, 2026)
        self.assertEqual(records[0].section, "동계계절학기")
        self.assertIn("2025-12-23 ~ 2026-01-14", records[0].text)
        self.assertIn("일정 변경 가능", records[0].text)
        self.assertNotIn("일정있음", records[0].text)
        self.assertEqual(records[0].url, source["url"])

    def test_convenience_rows_keep_building_and_term(self):
        source = {
            "entity": "기타편의시설", "category": "캠퍼스 편의시설",
            "url": "https://www.silla.ac.kr/ko/index.php?pCode=otherfact",
            "format": "convenience",
        }
        html = """
        <div id="contents"><div class="contOutput">
        <table><thead><tr><th>건물</th><th>위치</th><th>시설명</th>
        <th>가맹점명</th><th>전화번호</th><th>취급내용</th>
        <th>평일</th><th>토/일/공휴일</th></tr></thead><tbody>
        <tr><td rowspan="2">인문관</td><td>1층</td><td>카페</td><td>-</td>
        <td>-</td><td>음료</td><td>09:00~18:00</td><td>휴무</td></tr>
        <tr><td>2층</td><td>서점</td><td>-</td><td>-</td><td>도서</td>
        <td>09:00~17:00</td><td>휴무</td></tr></tbody></table>
        </div></div>
        """.encode()
        records, _ = parse_source(source, html)
        bookshop = next(record for record in records if record.department == "서점")
        self.assertIn("인문관 2층", bookshop.text)
        self.assertIn("학기 중", bookshop.section)
        self.assertIn("09:00~17:00", bookshop.text)
        self.assertNotIn("카페", bookshop.text)
        self.assertEqual(parse_source(source, html)[0], records)

    def test_directory_crawl_follows_only_official_public_entities(self):
        source = {
            "entity": "신라대학교", "category": "대학 조직",
            "url": "https://www.silla.ac.kr/ko/index.php?pCode=organization",
            "format": "organization",
        }
        html = """
        <div id="contents"><div class="cont"><h4>대학본부</h4>
        <table><tbody><tr><th><a href="?pCode=headquarters&amp;idx=381">학생처</a></th>
        <td><a href="?pCode=headquarters&amp;idx=381&amp;sidx=386">학생팀</a>
        <a href="https://example.org">외부 기관</a>
        <a href="?pCode=login">로그인</a></td></tr></tbody></table>
        </div></div>
        """.encode()
        records, links = parse_source(source, html)
        roster = next(record for record in records if record.department == "학생처")
        self.assertIn("학생팀", roster.text)
        self.assertEqual({link["entity"] for link in links}, {"학생처", "학생팀"})
        self.assertTrue(all(link["url"].startswith("https://www.silla.ac.kr/") for link in links))
