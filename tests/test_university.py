import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from academic_calendar import remaining_period
from university import Engine, Profile, Warehouse, arranged, chunk_record, latest_cohorts
from qwen import answer
from rag import Chunk, MODELS, Retriever


class UniversityTests(unittest.TestCase):
    def test_undated_admissions_question_can_retrieve_the_new_cycle(self):
        admission = Chunk("admissions", "2027학년도 정시 모집 일정", "정시 모집 일정", 2027,
                          "정시 모집 일정", "https://ipsi.silla.ac.kr/ipsi/index.php?pCode=1696467175",
                          None, None, "모집 일정")
        curriculum = Chunk("curriculum", "2027학년도 학과 편제", "학과 편제", 2027,
                           "학과 편제", "https://www.silla.ac.kr/ko/index.php?pCode=univ2027",
                           None, None, "대학·학과 편제")
        self.assertEqual(self.retrieve_fixture("정시 원서접수는 언제야?", [admission, curriculum]), [admission])

    def test_semester_shorthand_targets_that_year_in_calendar(self):
        first = Chunk("cal-2026", "2026년 학사일정 개강 2026-09-01", "2026년 학사일정", 2026,
                      "2026년 학사일정", "https://www.silla.ac.kr/ko/index.php?pCode=sillacalendar&y=2026",
                      None, None, "개강")
        second = Chunk("cal-2027", "2027년 학사일정 개강 2027-09-01", "2027년 학사일정", 2027,
                       "2027년 학사일정", "https://www.silla.ac.kr/ko/index.php?pCode=sillacalendar&y=2027",
                       None, None, "개강")
        self.assertEqual(self.retrieve_fixture("2027-2학기 개강이 언제야?", [first, second]), [second])
        with patch("university.date") as today:
            today.today.return_value = date(2027, 2, 1)
            self.assertEqual(self.retrieve_fixture("올해 개강은 언제야?", [first, second]), [second])

    def test_undated_engineering_tuition_uses_latest_regular_fee_table(self):
        entries = [
            Chunk(str(year), f"공학 예능 등록금 {amount}", "신라대학교", None,
                  f"{year}학년도 2학기 {audience} 등록금 안내",
                  f"https://www.silla.ac.kr/ko/index.php?pCode=notice&idx={year}",
                  None, f"{year}-08-01", "공식 표 · 등록금액", f"archive-{year}")
            for year, audience, amount in (
                (2022, "재학생", "3,893,000"),
                (2026, "재학생", "4,248,000"),
                (2027, "신입생", "4,400,000"),
            )
        ]
        self.assertEqual(self.retrieve_fixture("공과대학 기준 등록금 얼마야?", entries), entries[1:2])
        self.assertIn(entries[0], self.retrieve_fixture("2022년 공과대학 등록금 얼마야?", entries))

    def retrieve_fixture(self, question, chunks):
        retriever = SimpleNamespace(
            chunks=chunks, kiwi=None,
            bm25=SimpleNamespace(get_scores=lambda _: np.ones(len(chunks))),
            index=SimpleNamespace(search=lambda vector, count: (None, [list(range(count))])),
            embedder=SimpleNamespace(encode=lambda texts, query: np.array([[1.0]], dtype=np.float32),
                                     encoder=SimpleNamespace(tokenizer=SimpleNamespace(encode=lambda *args, **kw: []))),
        )
        store = SimpleNamespace(state=lambda: {"revision": "rev", "profile": {}}, directory="fixture")
        with (patch("university.load_retriever", return_value=retriever),
              patch("university.load_calendar_chunks", return_value=chunks), patch("university.terms", return_value=[])):
            with patch("university.latest_cohorts", wraps=latest_cohorts.__wrapped__):
                return Engine(store).retrieve(question).chunks

    def test_undated_curriculum_uses_latest_available_year_for_department(self):
        source = "https://www.silla.ac.kr/ko/index.php?pCode=class0102"
        entries = [
            Chunk(str(year), f"{year}학년도 간호학과 교육과정", "간호학과", year, "교육과정", source,
                  None, None, "교육과정표")
            for year in (2024, 2025)
        ]
        self.assertEqual(self.retrieve_fixture("간호학과 교육과정 알려줘", entries), entries[1:])
        self.assertEqual(self.retrieve_fixture("2024학년도 간호학과 교육과정 알려줘", entries), entries[:1])

    def test_overlapping_chunks_leave_room_for_other_documents(self):
        first = "https://www.silla.ac.kr/ko/index.php?pCode=board&idx=10&mode=view"
        second = "https://www.silla.ac.kr/ko/index.php?pCode=board&idx=11&mode=view"
        entries = [Chunk(str(i), f"중앙도서관 안내 {i}", "신라대학교", None, "도서 대출", first,
                         None, None, "공식 게시물", "first") for i in range(4)]
        entries.append(Chunk("z", "대학 생활관 운영", "신라대학교", None, "생활관", second,
                             None, None, "공식 게시물", "second"))
        result = self.retrieve_fixture("도서관과 생활관 안내", entries)
        self.assertIn(entries[-1], result)
        self.assertLessEqual(sum(chunk.url == first for chunk in result), 2)

    def test_equivalent_board_urls_share_one_section_limit(self):
        root = "https://www.silla.ac.kr/ko/index.php"
        urls = (
            root + "?pCode=notice&idx=10&mode=view",
            root + "?mode=view&pCode=notice&idx=10&pg=2",
            root + "?idx=10&mode=view&pCode=notice",
            root + "?idx=11&mode=view&pCode=notice",
        )
        chunks = [Chunk(str(i), f"도서관 공지 내용 {i}", "신라대학교", None, "시설 안내",
                        url, None, None, "공식 게시물", "archive-" + str(i)) for i, url in enumerate(urls)]
        result = self.retrieve_fixture("도서관 공지 알려줘", chunks)
        self.assertIn(chunks[-1], result)
        self.assertEqual(sum(chunk.url in urls[:3] for chunk in result), 2)

    def test_live_notice_list_uses_verified_titles_without_generation(self):
        chunk = Chunk("live-notice", "본문 텍스트를 확인할 수 없습니다.", "신라대학교", None, "공개 행사 신청",
                      "https://www.silla.ac.kr/ko/index.php?idx=1&mode=view&pCode=gnotice",
                      None, "2026-11-25", "실시간 공식 자료 · 공식 게시물 제목·게시일")
        with patch.dict("os.environ", {"SILLA_QWEN_API_KEY": ""}):
            result = answer("신라대 최신 공지 목록 보여줘", [chunk])
        self.assertEqual(result.status, "answered")
        self.assertIn("2026-11-25 | 공개 행사 신청", result.text)
        self.assertEqual(result.citations, (1,))

    def test_remaining_calendar_answers_all_matching_events_in_date_order(self):
        url = "https://www.silla.ac.kr/ko/index.php?mode=list.year&pCode=sillacalendar&y=2026"
        blocks = [
            ("지나간 일정", "2026-11-20"),
            ("동계계절학기", "2026-12-23 ~ 2027-01-14"),
            ("진행 중 행사", "2026-11-24 ~ 2026-11-25"),
            ("다음 해 행사", "2027-01-10"),
            *((f"신청 {day}번", f"2026-12-{day:02}") for day in range(1, 7)),
        ]
        chunks = [Chunk(str(i), f"2026년 학사일정\n일정: {dates}", "신라대학교", 2026,
                        "2026년 학사일정", url, None, None, title)
                  for i, (title, dates) in enumerate(blocks + [blocks[1]])]
        with patch("university.korea_today", create=True, return_value=date(2026, 11, 25)):
            selected = self.retrieve_fixture("오늘 기준으로 올 해 남은 학사일정은 뭐가 있지?", chunks)
        result = answer("", selected)
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.citations, (1,))
        self.assertEqual(selected[0].url, url)
        self.assertIn("2026-11-25", result.text)
        self.assertIn("신청 6번", result.text)
        self.assertLess(result.text.index("진행 중 행사"), result.text.index("신청 1번"))
        self.assertEqual(result.text.count("동계계절학기"), 1)
        self.assertIn("2027-01-14", result.text)
        self.assertNotIn("다음 해 행사", result.text)
        self.assertNotIn("지나간 일정", result.text)

    def test_relative_calendar_ranges_use_inclusive_dates(self):
        today = date(2026, 12, 30)
        self.assertEqual(remaining_period("이번달남은학사일정", today, set()),
                         (today, date(2026, 12, 31)))
        self.assertEqual(remaining_period("다음달학사일정", today, set()),
                         (date(2027, 1, 1), date(2027, 1, 31)))
        self.assertEqual(remaining_period("이번주남은학사일정", today, set()),
                         (today, date(2027, 1, 3)))
        self.assertIsNone(remaining_period("내년학사일정중개강", today, set()))

    def test_explicit_semester_exam_selects_only_its_dates(self):
        url = "https://www.silla.ac.kr/ko/index.php?pCode=sillacalendar&y=2026"
        chunks = [Chunk(str(i), f"2026년 학사일정\n일정: {dates}", "신라대학교", 2026,
                        "2026년 학사일정", url, None, None, title)
                  for i, (title, dates) in enumerate([
                      ("기말고사", "2026-06-16 ~ 2026-06-22"),
                      ("기말고사", "2026-12-15 ~ 2026-12-21"),
                      ("중간고사", "2026-10-20 ~ 2026-10-26"),
                  ])]
        selected = self.retrieve_fixture("2026년 2학기 기말고사는 언제야?", chunks)
        result = answer("", selected)
        self.assertEqual(result.status, "answered")
        self.assertIn("2026-12-15 ~ 2026-12-21", result.text)
        self.assertNotIn("2026-06-16", result.text)
        self.assertNotIn("2026-10-20", result.text)

    def test_order_keeps_the_same_chunk_set(self):
        self.assertEqual(arranged(list(range(1, 9)), 'ends'), [1, 3, 5, 7, 8, 6, 4, 2])
        self.assertEqual(arranged([1, 2, 3, 4], 'ends'), [1, 3, 4, 2])

    def test_profile_choices(self):
        Profile(8, 384, 'ends')
        with self.assertRaises(ValueError):
            Profile(6, 384, 'ends')

    def test_manual_edit_tombstone_and_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Warehouse(Path(temp))
            row_id = store.edit({'title': '테니스장', 'text': '중앙도서관 앞', 'url': 'https://silla.ac.kr/map'})
            self.assertEqual(store.records('테니스장')[0]['text'], '중앙도서관 앞')
            store.deactivate(row_id)
            self.assertTrue(store.records('테니스장')[0]['deleted'])
            store.restore(row_id)
            self.assertFalse(store.records('테니스장')[0]['deleted'])
            with self.assertRaises(ValueError):
                store.edit({'title': '외부', 'text': '본문', 'url': 'https://example.com'})

    def test_verified_publication_rejects_changed_draft_before_import(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Warehouse(temp)
            active_archive = Path(temp) / "archive.json"
            active_archive.write_text("old", encoding="utf-8")
            candidate = Path(temp) / "candidate.json"
            candidate.write_text("new", encoding="utf-8")
            store.edit({"title": "테니스장", "text": "시설 안내", "url": "https://silla.ac.kr/map"})
            with self.assertRaisesRegex(RuntimeError, "편집 자료가 변경"):
                store.publish(archive_path=candidate, expected=(None, 0), verified_revision="checked")
            self.assertEqual(active_archive.read_text(encoding="utf-8"), "old")

    def test_pair_publication_failure_and_rollback(self):
        class Tokenizer:
            def __call__(self, text, **kwargs):
                return {"offset_mapping": [m.span() for m in re.finditer(r"\S+", text)]}

            def encode(self, text, **kwargs):
                return self(text)["offset_mapping"]

        class Encoder:
            model = MODELS[0]
            encoder = SimpleNamespace(tokenizer=Tokenizer())

            def encode(self, texts):
                return np.array([[0.0, 1.0] for _ in texts], dtype=np.float32)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data").mkdir()
            (root / "data/university_corpus.json").write_text('{"records":[],"coverage":[]}', encoding="utf-8")
            (root / "data/university_legacy.json").write_text("[]", encoding="utf-8")
            store = Warehouse(root / "store")
            row = {"title": "테니스장", "text": "정보 원문", "url": "https://silla.ac.kr/map"}
            key = store.edit(row)
            stable = store.edit(dict(row, title="도서관"))
            deleted = store.edit(dict(row, title="학생회관"))
            with patch("university.ROOT", root), patch("university.local_embedder", return_value=Encoder()):
                old = store.publish()["revision"]
                store.edit(dict(row, id=key, text="새 정보"))
                store.edit(dict(row, id=stable, title="도서관", url="https://silla.ac.kr/library"))
                store.deactivate(deleted)
                build = Retriever.build

                def fail_larger(chunks, embedder, **kwargs):
                    if fail_larger.calls:
                        raise RuntimeError("second build failed")
                    fail_larger.calls += 1
                    return build(chunks, embedder, **kwargs)

                fail_larger.calls = 0
                with patch("university.Retriever.build", side_effect=fail_larger):
                    with self.assertRaises(RuntimeError):
                        store.publish()
                self.assertEqual(store.state()["revision"], old)
                with patch("university.chunk_record", wraps=chunk_record) as rechunk:
                    new = store.publish()["revision"]
                self.assertEqual([(c.args[0].id, c.args[1]) for c in rechunk.call_args_list],
                                 [(key, 192), (key, 384)])
                self.assertNotEqual(new, old)
                manifest = json.loads((store.directory / "revisions" / new / "manifest.json").read_text())
                self.assertEqual(manifest["sizes"], {"192": 2, "384": 2})
                for size in ("192", "384"):
                    index = Retriever.load(store.directory / "revisions" / new / size, embedder=Encoder())
                    self.assertEqual({c.record_id for c in index.chunks}, {key, stable})
                    self.assertTrue(any(c.record_id == stable and c.url.endswith("/library") for c in index.chunks))
                    self.assertTrue(any(c.record_id == key and c.text.endswith("새 정보") for c in index.chunks))
                self.assertEqual(Warehouse(store.directory, read_only=True).state()["revision"], new)
                self.assertEqual(store.rollback()["revision"], old)
