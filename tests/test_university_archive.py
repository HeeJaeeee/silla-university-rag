import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import pymupdf
import httpx
from PIL import Image

from university_archive import MAIN, Fetcher, Task, canonical, crawl, export, historical_versions, inspect_file, inspect_html
from university import has_credit_cell, in_archive_period


class UniversityArchiveTests(unittest.TestCase):
    def test_same_url_preserves_a_distinct_past_period_but_not_a_superseded_correction(self):
        url = MAIN + "?pCode=calendar"
        active = [{"id": "archive-current", "effective_year": 2026, "semester": 2}]
        versions = [
            ("older", "2025-08-01", json.dumps([
                {"id": "archive-old", "effective_year": 2025, "semester": 2, "section": "수업"},
                {"id": "archive-conflict", "effective_year": 2026, "semester": 2, "section": "수업"},
            ])),
            ("same-year", "2025-01-01", json.dumps([
                {"id": "archive-duplicate", "effective_year": 2025, "semester": 2, "section": "수업"},
            ])),
        ]
        saved = list(historical_versions(url, active, versions))
        self.assertEqual([row["id"] for row in saved], ["archive-old-v-older"])
        self.assertIn("2025-08-01", saved[0]["section"])

    def test_balanced_crawl_budget_and_field_rotation(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE queue (url TEXT PRIMARY KEY, priority INT, task TEXT, status TEXT, records TEXT)")
            rows = []
            for lane, count in (("current", 5), ("historical", 6), ("ocr", 3)):
                for i in range(count):
                    year = 2099 if lane == "current" else 2022
                    task = Task(f"https://www.silla.ac.kr/{lane}-{i}.pdf", "file" if lane == "ocr" else "post",
                                f"{year}학년도 안내", area=("학사" if i % 2 == 0 else "캠퍼스"))
                    rows.append((task.url, json.dumps(asdict(task)), "needs_ocr" if lane == "ocr" else None))
            db.executemany("INSERT INTO queue VALUES (?,2,?,?,'[]')", rows)
            with (patch("university_archive.catalog_seeds", return_value=[]),
                  patch("university_archive.historical_seeds", return_value=[]),
                  patch("university_archive.excluded_task",
                        side_effect=lambda task: None if any(f"/{lane}-" in task.url for lane in ("current", "historical", "ocr"))
                        else "fixture_only"),
                  patch.object(Fetcher, "fetch", return_value=([], [], "indexed")) as fetch,
                  redirect_stdout(StringIO())):
                crawl(db, 10, ocr=lambda _: "", balanced=True)
            actual = {"current": [], "historical": [], "ocr": []}
            for call in fetch.call_args_list:
                task = call.args[0]
                actual[task.url.split("/")[-1].split("-")[0]].append(task.area)
            self.assertEqual({k: len(v) for k, v in actual.items()}, {"current": 3, "historical": 5, "ocr": 2})
            self.assertTrue(all(values[0] != values[1] for values in actual.values()))

    def test_balanced_refresh_keeps_checked_routes_until_they_are_rechecked(self):
        checked = Task(MAIN + "?pCode=facility", "page", "캠퍼스 시설", area="캠퍼스")
        new = Task(MAIN + "?pCode=facility2", "page", "캠퍼스 시설 안내", area="캠퍼스")
        rows, _, _ = inspect_html(checked, "<main><div class='cont'><p>캠퍼스 시설 운영 안내</p></div></main>")
        with closing(sqlite3.connect(":memory:")) as db, TemporaryDirectory() as root:
            db.execute("CREATE TABLE queue (url TEXT PRIMARY KEY, priority INT, task TEXT, status TEXT, records TEXT)")
            db.execute("INSERT INTO queue VALUES (?, -1, ?, 'indexed', ?)",
                       (checked.url, json.dumps(asdict(checked)), json.dumps([asdict(row) for row in rows])))
            with (patch("university_archive.catalog_seeds", return_value=[checked, new]),
                  patch("university_archive.historical_seeds", return_value=[]),
                  patch("university_archive.excluded_task",
                        side_effect=lambda task: None if task in (checked, new) else "fixture_only"),
                  patch.object(Fetcher, "fetch", return_value=([], [], "discovered")) as fetch,
                  redirect_stdout(StringIO())):
                crawl(db, 1, balanced=True, refresh_navigation=True)
                self.assertEqual(fetch.call_args.args[0], new)
                target = Path(root) / "archive.json"
                export(db, target)
                saved = json.loads(target.read_bytes())
                db.commit()
                self.assertEqual({row["url"]: row["status"] for row in saved["coverage"]}[checked.url], "indexed")
                self.assertEqual(len(saved["records"]), 1)
                crawl(db, 2, balanced=True, refresh_navigation=True)
                self.assertIn(checked, [call.args[0] for call in fetch.call_args_list[1:]])

    def test_balanced_lane_checks_catalog_gaps_before_unrelated_discoveries(self):
        registered = Task(MAIN + "?pCode=facility", "page", "학교 시설", area="캠퍼스")
        discovered = Task(MAIN + "?pCode=extra", "page", "공개 안내", area="가나다")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE queue (url TEXT PRIMARY KEY, priority INT, task TEXT, status TEXT, records TEXT)")
            db.execute("INSERT INTO queue VALUES (?, 1, ?, NULL, NULL)",
                       (discovered.url, json.dumps(asdict(discovered))))
            with (patch("university_archive.catalog_seeds", return_value=[registered]),
                  patch("university_archive.historical_seeds", return_value=[]),
                  patch("university_archive.excluded_task",
                        side_effect=lambda task: None if task in (registered, discovered) else "fixture_only"),
                  patch.object(Fetcher, "fetch", return_value=([], [], "discovered")) as fetch,
                  redirect_stdout(StringIO())):
                crawl(db, 1, balanced=True, refresh_navigation=True)
            self.assertEqual(fetch.call_args.args[0], registered)

    def test_applied_year_and_publication_are_separate(self):
        markup = """<main><div class="board-view-wrap">
          <div class="board-view-title"><h3>2025년도 등록금 공지</h3></div>
          <time>2025-02-01</time><div class="board-view-contents">
            <h4>2024학년도 2학기 등록금 참고</h4>
            <table><thead><tr><th>구분</th><th>금액</th></tr></thead>
            <tbody><tr><td>수업료</td><td>4,000,000원</td></tr></tbody></table>
          </div></div></main>"""
        rows, _, status = inspect_html(Task(MAIN + "?idx=39&mode=view&pCode=anotice", "post"), markup)
        self.assertEqual(status, 'indexed')
        general, table = rows
        self.assertEqual((general.effective_year, general.published), (None, "2025-02-01"))
        self.assertEqual((table.effective_year, table.semester, table.published), (2024, 2, "2025-02-01"))

    def test_detail_table_keeps_each_price_with_its_column_and_row_labels(self):
        task = Task(MAIN + "?pCode=fees", "page", "시설 사용료")
        html = """<main><div class="cont"><h4>대관료</h4><table>
          <thead><tr><th rowspan="2">시설</th><th colspan="2">요금</th></tr>
          <tr><th>4시간 이내</th><th>4시간 이상</th></tr></thead>
          <tbody><tr><td>테니스장</td><td>10만원</td><td>20만원</td></tr></tbody>
        </table><a href="/Share/filedown.php?f=guide.pdf&amp;fn=이용안내">다운로드</a>
        <img src="/_Data/Editor/notice.png" alt="안내표"></div></main>"""
        rows, attachments, status = inspect_html(task, html)
        self.assertEqual(status, "indexed")
        row = next(item for item in rows if item.section.startswith("공식 표 ·"))
        self.assertIn("시설: 테니스장", row.text)
        self.assertIn("요금 / 4시간 이내: 10만원", row.text)
        self.assertIn("요금 / 4시간 이상: 20만원", row.text)
        self.assertEqual([item.title for item in attachments],
                         ["시설 사용료 · 이용안내", "시설 사용료 · 안내표"])

    def test_ocr_backfill_advances_when_an_attachment_remains_unreadable(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE queue (url TEXT PRIMARY KEY, priority INT, task TEXT, status TEXT, records TEXT)")
            rows = [Task(f"https://www.silla.ac.kr/images/notice-{i}.png", "file") for i in range(3)]
            db.executemany("INSERT INTO queue VALUES (?,2,?,'needs_ocr','[]')",
                           ((task.url, json.dumps(asdict(task))) for task in rows))
            with (patch("university_archive.catalog_seeds", return_value=[]),
                  patch("university_archive.historical_seeds", return_value=[]),
                  patch.object(Fetcher, "fetch", return_value=([], [], "needs_ocr")) as fetch,
                  redirect_stdout(StringIO())):
                crawl(db, 1, ocr=lambda _: "", document_backfill=1)
                crawl(db, 1, ocr=lambda _: "", document_backfill=1)
            self.assertEqual([call.args[0] for call in fetch.call_args_list], rows[:2])
            self.assertEqual(dict(db.execute("SELECT url,status FROM queue WHERE url LIKE '%notice-%.png'")),
                             {task.url: "needs_ocr" for task in rows})

    def test_board_keeps_inline_text_and_uses_the_current_post_heading(self):
        markup = """<main><div class="board-view-wrap">
        <div class="board-view-title"><h3>박람회 행사 안내</h3></div>
        <time>2026-10-29</time>
        <div class="board-view-contents"><p>안내사항</p>장소 <strong>신라대학교</strong> 종합강의동 앞</div>
        <span class="subject">이전 글</span></div></main>"""
        url = MAIN + "?idx=10&mode=view&pCode=gnotice"
        rows, _, status = inspect_html(Task(url, "post"), markup)
        self.assertEqual(status, "indexed")
        self.assertEqual(rows[0].title, "박람회 행사 안내")
        self.assertIn("종합강의동 앞", rows[0].text)

    def test_directory_indexes_text_and_discovers_public_child_pages(self):
        task = Task(MAIN + '?pCode=organization', 'directory', '전체 조직도')
        html = '''<main><div class="cont">
          <h3>대학본부</h3><p>교무처와 학생처가 있습니다.</p>
          <a href="?idx=381&amp;pCode=headquarters">학생처</a>
          <a href="https://educa.silla.ac.kr/">교육학과 홈페이지</a>
          <a href="?pCode=cpslifeqna">대학생활 Q&amp;A</a>
          <a href="https://nsti.silla.ac.kr/">신라넷</a>
        </div></main>'''
        rows, tasks, status = inspect_html(task, html)
        self.assertEqual(status, 'indexed')
        self.assertIn('교무처와 학생처', rows[0].text)
        self.assertEqual([(t.url, t.kind) for t in tasks], [
            (MAIN + '?idx=381&pCode=headquarters', 'directory'),
            ('https://educa.silla.ac.kr/', 'directory'),
        ])

    def test_robots_redirect_does_not_contact_an_external_origin(self):
        seen = []

        def respond(request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={'Location': 'https://example.com/robots.txt'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(Fetcher(client).fetch(Task(MAIN, 'page'))[2], 'robots_excluded')
        self.assertEqual(seen, ['https://www.silla.ac.kr/robots.txt'])

    def test_redirect_to_official_login_is_never_enqueued(self):
        def respond(request):
            if request.url.path == '/robots.txt':
                return httpx.Response(404)
            return httpx.Response(302, headers={'Location': '/ko/index.php?pCode=login'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            result = Fetcher(client).fetch(Task(MAIN + '?pCode=anotice', 'page'))
        self.assertEqual(result, ([], [], 'restricted_redirect'))

    def test_excludes_password_form_rendered_inside_a_post(self):
        html = '''<main><div class="board-view-wrap"><h4>장학 안내</h4>
          <span class="pdate">2026-11-01</span>
          <div id="boardContents"><p>비공개 본문</p>
          <form><input type="password"></form></div>
        </div></main>'''
        result = inspect_html(Task(MAIN + '?idx=4&mode=view&pCode=anotice', 'post'), html)
        self.assertEqual(result, ([], [], 'restricted_page'))

    def test_export_drops_legacy_login_and_private_posts(self):
        tasks = [Task(MAIN + '?pCode=login', 'page', '로그인'),
                 Task(MAIN + '?idx=4&mode=view&pCode=anotice', 'post', '지원금 신청자 명단')]
        with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory() as temporary:
            db.execute('CREATE TABLE queue (url TEXT, task TEXT, status TEXT, records TEXT)')
            db.executemany('INSERT INTO queue VALUES (?, ?, ?, ?)', [
                (t.url, json.dumps(asdict(t)), 'indexed', '[{"id": "private"}]') for t in tasks
            ])
            db.commit()
            path = Path(temporary) / 'result.json'
            with redirect_stdout(StringIO()):
                export(db, path)
            data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['records'], [])
        self.assertEqual({row['status'] for row in data['coverage']}, {'excluded_personal', 'restricted_page'})

    def test_export_preserves_previous_records_during_pending_or_transient_refresh(self):
        urls = [(MAIN + '?pCode=first', None), (MAIN + '?pCode=second', 'http_503')]
        with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory() as temporary:
            db.execute('CREATE TABLE queue (url TEXT, task TEXT, status TEXT, records TEXT)')
            db.executemany('INSERT INTO queue VALUES (?, ?, ?, ?)', [
                (url, json.dumps(asdict(Task(url, 'page'))), status, json.dumps([
                    {'id': url, 'url': url, 'title': '공개 안내'}
                ])) for url, status in urls
            ])
            db.commit()
            path = Path(temporary) / 'result.json'
            with redirect_stdout(StringIO()):
                export(db, path)
            data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual({r['id'] for r in data['records']}, {url for url, _ in urls})
        self.assertEqual({r['status'] for r in data['coverage']}, {'pending_refresh', 'http_503'})
        self.assertEqual(data['queued'], 1)

    def test_export_does_not_keep_records_after_access_is_withdrawn(self):
        urls = [(MAIN + '?pCode=first', 'robots_excluded'), (MAIN + '?pCode=second', 'http_404')]
        with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory() as temporary:
            db.execute('CREATE TABLE queue (url TEXT, task TEXT, status TEXT, records TEXT)')
            db.executemany('INSERT INTO queue VALUES (?, ?, ?, ?)', [
                (url, json.dumps(asdict(Task(url, 'page'))), status, json.dumps([
                    {'id': url, 'url': url, 'title': '지난 안내'}
                ])) for url, status in urls
            ])
            db.commit()
            path = Path(temporary) / 'result.json'
            with redirect_stdout(StringIO()):
                export(db, path)
            data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['records'], [])
        self.assertEqual({item['status'] for item in data['coverage']}, {'robots_excluded', 'http_404'})

    def test_discovers_document_with_fd_download_mode(self):
        html = '''<main><div class="cont"><p>교육과정</p>
            <a href="?fn=file2&amp;idx=33&amp;mode=fd&amp;pCode=SUB2200008">공개 질의 Q&amp;A</a>
        </div></main>'''
        _, attachments, _ = inspect_html(Task(MAIN + '?pCode=SUB2200008', 'page'), html)
        self.assertEqual([(t.url, t.kind) for t in attachments], [
            (MAIN + '?fn=file2&idx=33&mode=fd&pCode=SUB2200008', 'file')
        ])

    def test_catalog_standing_guide_keeps_older_modification_date(self):
        html = '''<main><div class="cont"><p>신청 절차를 안내합니다.</p></div>
        <div class="cont-foot-wrap">최종수정일 2017-06-19</div></main>'''
        task = Task(MAIN + '?pCode=stucounsel', 'page', '학생상담센터')
        self.assertEqual(inspect_html(task, html)[2], 'outside_dates')
        standing = Task(task.url, task.kind, task.title, standing=True)
        rows, _, status = inspect_html(standing, html)
        self.assertEqual(status, 'indexed')
        self.assertEqual(rows[0].published, '2017-06-19')
        self.assertTrue(rows[0].section.startswith('상시 안내 · '))

    def test_publication_filters_older_material_by_its_applicable_year(self):
        self.assertFalse(in_archive_period({'published': '2020-12-31'}))
        self.assertFalse(in_archive_period({'published': '2021-02-01', 'academic_year': 2020}))
        self.assertTrue(in_archive_period({'published': '2020-12-31', 'academic_year': 2021}))
        self.assertTrue(in_archive_period({'published': '2021-01-01'}))
        self.assertTrue(in_archive_period({'published': None}))
        self.assertFalse(in_archive_period({'published': None, 'section': '2015학번 교육과정'}))
    def test_course_credit_cells_are_distinct_from_roadmap_semesters(self):
        query = '2021학년도문예창작비평학과문학입문은몇학점이었나요'
        self.assertTrue(has_credit_cell('문예창작비평학과    문학입문(3/3)    고전읽기(3/3)', query))
        self.assertFalse(has_credit_cell('지정과목    문학입문(1), 고전읽기(2)', query))
        self.assertFalse(has_credit_cell('문예창작비평학과    고전읽기(3/3)', query))

    def test_spreadsheet_keeps_shared_text_and_numeric_values_in_the_same_row(self):
        buffer = BytesIO()
        with ZipFile(buffer, 'w') as workbook:
            workbook.writestr('xl/sharedStrings.xml', '<sst><si><t>장학금</t></si></sst>')
            workbook.writestr('xl/worksheets/sheet1.xml',
                              '<worksheet><sheetData><row><c t="s"><v>0</v></c>'
                              '<c><v>500000</v></c></row></sheetData></worksheet>')
        rows, _, status = inspect_file(Task(MAIN, 'file', '장학.xlsx', '2021-02-01'), buffer.getvalue())
        self.assertEqual(status, 'indexed')
        self.assertTrue(rows[0].text.endswith('장학금 | 500000'))
    def test_archive_filters_dates_and_personal_lists_and_follows_next_page(self):
        html = '''<main><div class="board-wrap"><ol>
        <li class="isNotice"><span class="date">2020-12-01</span><a href="?pCode=a&mode=view&idx=1">지난 공지</a></li>
        <li><span class="date">2021-01-01</span><a href="?pCode=a&mode=view&idx=2&pg=1">학사 공지</a></li>
        <li><span class="date">2022-01-01</span><a href="?pCode=a&mode=view&idx=3">지원금 선발자 명단</a></li>
        </ol></div><a href="?pCode=a&pg=2">2</a></main>'''
        _, tasks, status = inspect_html(Task(MAIN + '?pCode=a', 'page'), html)
        self.assertEqual(status, 'discovered')
        self.assertEqual([(t.kind, t.published) for t in tasks], [('post', '2021-01-01'), ('list', None)])
        self.assertNotIn('pg=', tasks[0].url)
        self.assertEqual(inspect_html(Task(MAIN + '?pCode=a', 'page'), html.replace('2021-01-01', '2020-12-31')
                                      .replace('2022-01-01', '2020-12-31'))[1], [])

    def test_uses_official_attachment_and_page_with_original_date(self):
        html = '''<main><div class="board-view-wrap"><h4>2021학년도 입학자 교육과정</h4>
        <span class="pdate">2021. 03. 19</span><a href="?pCode=a&mode=fdn&idx=1&num=1">교육과정.pdf</a>
        <div id="boardContents"><p>전공 교육과정</p><p>문의 010-1234-5678</p></div></div></main>'''
        rows, files, status = inspect_html(Task(MAIN + '?pCode=a&idx=1&mode=view', 'post'), html)
        self.assertEqual(status, 'indexed')
        self.assertEqual(rows[0].academic_year, 2021)
        self.assertNotIn('1234-5678', rows[0].text)
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), 'Credits requirement for engineering courses')
            doc.new_page()
            pages, _, status = inspect_file(files[0], doc.tobytes())
        self.assertEqual(status, 'partial_text')
        self.assertEqual(pages[0].published, '2021-03-19')
        self.assertTrue(pages[0].url.endswith('#page=1'))
        self.assertEqual(pages[0].page, 1)

    def test_oversized_pdf_poster_is_downscaled_for_ocr(self):
        sizes = []

        def recognize(image):
            with Image.open(BytesIO(image)) as raster:
                sizes.append(raster.size)
            return "신라대학교 성과공유회 공개 행사 장소를 안내합니다. 현장에서 발표와 전시도 함께 진행합니다."

        with pymupdf.open() as doc:
            page = doc.new_page(width=2400, height=3600)
            sample = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32))
            sample.clear_with(255)
            page.insert_image(page.rect, pixmap=sample)
            rows, _, status = inspect_file(Task(MAIN, 'file', '포스터.pdf'), doc.tobytes(), recognize)

        self.assertEqual(status, 'indexed')
        self.assertEqual(len(sizes), 1)
        self.assertLessEqual(max(sizes[0]), 2400)
        self.assertEqual(rows[0].page, 1)
        self.assertIn('OCR', rows[0].section)

    def test_indexes_inline_faq_with_its_public_answer(self):
        html = '''<main><div class="board-wrap"><ul class="board-faq-list"><li>
        <span class="ptit">학생증 재발급에 필요한 서류는?</span>
        <div class="faq-contents"><p>신분증을 준비하세요.</p></div>
        </li></ul></div><a href="?pCode=stufaq&pg=2">2</a></main>'''
        rows, follow, status = inspect_html(Task(MAIN + '?pCode=stufaq', 'page'), html)
        self.assertEqual(status, 'indexed')
        self.assertEqual(rows[0].text, '학생증 재발급에 필요한 서류는?\n신분증을 준비하세요.')
        self.assertIsNone(rows[0].published)
        self.assertEqual(follow[0].url, MAIN + '?pCode=stufaq&pg=2')

    def test_keeps_fetches_inside_official_https_domains(self):
        self.assertIsNone(canonical(MAIN, 'https://silla.ac.kr.example.com/'))
        self.assertIsNone(canonical(MAIN, 'https://attacker@silla.ac.kr/'))
        self.assertEqual(canonical(MAIN, 'http://silla.ac.kr/ko/?pCode=gnotice&pg=1#top'), MAIN + '?pCode=gnotice')

    def test_password_labelled_attachment_is_skipped_before_fetching(self):
        link = MAIN + '?idx=1&mode=fdn&num=1&pCode=notice'
        result = Fetcher(None).fetch(Task(link, 'file', '내부자료(pw 1234).xlsx'))
        self.assertEqual(result, ([], [], 'restricted_attachment'))

    def test_export_omits_previously_saved_password_labelled_attachment(self):
        task = Task(MAIN, 'file', '내부자료(pw 1234).xlsx')
        with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory() as temporary:
            db.execute('CREATE TABLE queue (url TEXT, task TEXT, status TEXT, records TEXT)')
            db.execute('INSERT INTO queue VALUES (?, ?, ?, ?)', (
                task.url, json.dumps(asdict(task)), 'indexed', '[{"id": "private"}]',
            ))
            db.commit()
            path = Path(temporary) / 'result.json'
            with redirect_stdout(StringIO()):
                export(db, path)
            data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['records'], [])
        self.assertEqual(data['coverage'][0]['status'], 'restricted_attachment')
        self.assertNotIn('1234', data['coverage'][0]['entity'])
