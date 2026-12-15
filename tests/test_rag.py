import tempfile
import unittest
from pathlib import Path
from dataclasses import replace

import numpy as np

from ingest import course_chunk, course_groups, split_section
from rag import Chunk, Retriever


class TinyEmbedder:
    def __init__(self, model="test/model"):
        self.model = model

    def encode(self, texts, *, query=False):
        return np.array(
            [[0.0, 1.0] if "전기" in text else [1.0, 0.0] for text in texts],
            dtype=np.float32,
        )


def chunk(chunk_id, text, department="컴퓨터공학과", section="전공 교육과정"):
    return Chunk(chunk_id, text, department, 2026, "원본", "https://example.org/", 135, None, section)


class RagTests(unittest.TestCase):
    def test_split_retains_heading_and_metadata(self):
        original = chunk("test", "첫 번째 문단입니다. " * 140)
        parts = split_section(original)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(part.text.startswith(original.section + "\n") for part in parts))
        self.assertTrue(all(part.page == 135 and part.department == original.department for part in parts))
        self.assertTrue(all(len(part.text) <= 500 for part in parts))
        self.assertEqual(len({part.id for part in parts}), len(parts))

    def test_course_row_retains_term_code_and_credits(self):
        result = course_chunk({
            "page": 135, "year": 2, "semester": 1, "category": "전공선택",
            "code": "51515", "name": "컴퓨터구조", "credits": 3
        }, published="2026-10-29")
        for word in ("컴퓨터공학과", "2학년", "1학기", "전공선택", "51515", "컴퓨터구조", "3학점"):
            self.assertIn(word, result.text)
        self.assertTrue(result.url.endswith("#page=135"))

    def test_term_evidence_preserves_distinct_duplicated_requirements(self):
        row = {
            "page": 139, "year": 2, "semester": 1, "category": "일반영역",
            "code": "", "name": "일반영역 과목 중 택1", "credits": 3,
        }
        grouped = list(course_groups([row, row]))
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0].text.count("일반영역 과목 중 택1"), 2)
        self.assertTrue(grouped[0].url.endswith("#page=139"))

    def test_department_membership_question_keeps_official_college_evidence(self):
        retriever = Retriever.build([
            chunk("dept", "컴퓨터공학과 소개"),
            chunk("college", "글로벌공과대학 소속 학과: 컴퓨터공학과, 전기전자공학과", "글로벌공과대학"),
        ], TinyEmbedder())
        hits = retriever.search("컴퓨터공학과는 글로벌공과대학 소속인가요?")
        self.assertIn("college", {hit.id for hit in hits})

    def test_short_admission_year_selects_only_matching_graduation_rules(self):
        chunks = [
            chunk("course-26", "2026학년도 컴퓨터공학과 교육과정 편성 120학점"),
            replace(chunk("graduation-22", "2022학번 총 졸업 이수학점 125학점"), academic_year=2022),
            chunk("graduation-26", "2026학번 총 졸업 이수학점 120학점"),
            replace(chunk("description-course", "운영체제 수업 설명", section="교과목 개요 · 운영체제"), academic_year=None),
        ]
        retriever = Retriever.build(chunks, TinyEmbedder())
        hits = retriever.search("컴퓨터공학부 22학번의 졸업 학점은 몇 점인가?")
        self.assertEqual([hit.id for hit in hits], ["graduation-22"])
        self.assertEqual(retriever.search("컴공 27학번의 졸업요건"), [])
        self.assertEqual([hit.id for hit in retriever.search("22학번 컴공 전공필수 몇 학점이야?")], ["graduation-22"])

    def test_combined_question_keeps_credit_and_description(self):
        rows = [
            chunk("course-1", "2026학년도 컴퓨터공학과 2학년 2학기\n운영체제 (과목코드 5J520) | 전공선택 | 3학점", section="교육과정표"),
            replace(chunk("description-2", "일괄 처리·시분할·실시간 시스템", section="교과목 개요 · 운영체제"), academic_year=None),
            chunk("course-3", "컴퓨터공학과 운영체제 진로 안내", section="교육과정 이수 로드맵"),
        ]
        retriever = Retriever.build(rows, TinyEmbedder())
        question = "컴퓨터공학부 운영체제 강의는 몇 학점이고 뭘 공부하나?"
        self.assertEqual({item.id for item in retriever.search(question, limit=2)}, {"course-1", "description-2"})

    def test_index_round_trip_and_search_scope(self):
        chunks = [
            chunk("comp", "컴퓨터공학과에서 컴퓨터구조를 배웁니다."),
            chunk("elec", "전기전자공학과에서 전기 회로를 배웁니다.", "전기전자공학과"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            retriever = Retriever.build(chunks, TinyEmbedder())
            retriever.save(Path(temp))
            restarted = Retriever.load(Path(temp), embedder=TinyEmbedder())
            self.assertEqual(restarted.search("전기전자공학과의 전기 과목")[0].id, "elec")
            self.assertEqual(restarted.search("컴퓨터구조")[0].id, "comp")
            self.assertEqual(restarted.search("2027학년도 컴퓨터공학과 과목은?"), [])
            self.assertEqual(restarted.search(" "), [])
            with self.assertRaises(ValueError):
                Retriever.load(Path(temp), embedder=TinyEmbedder(model="wrong"))
