"""로컬 임베딩, FAISS 색인, 한국어 혼합 검색."""

import json
import os
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import faiss
import numpy as np
from kiwipiepy import Kiwi
from rank_bm25 import BM25Okapi

ROOT = Path(__file__).resolve().parent
INDEX_DIR = ROOT / "index"
MODELS = ("intfloat/multilingual-e5-small", "BAAI/bge-m3")
MODEL_REVISIONS = {
    MODELS[0]: "614241f622f53c4eeff9890bdc4f31cfecc418b3",
    MODELS[1]: "5617a9f61b028005a4858fdac845db406aefb181",
}
COLLEGE = "글로벌공과대학"
DEPARTMENTS = (
    "자동차·기계공학과",
    "신소재반도체공학과",
    "컴퓨터공학과",
    "전기전자공학과",
    "융합기술공학과",
)
DEPARTMENT_ALIASES = (
    ("자동차기계", "자동차공학", "기계공학", "자동차과"),
    ("신소재반도체", "신소재공학", "반도체공학과", "신소재과"),
    ("컴퓨터공학", "컴퓨터소프트웨어공학", "컴공"),
    ("전기전자", "전기공학과", "전자공학과"),
    ("융합기술",),
)
INDEX_FILE = "engineering.zip"
INDEX_FORMAT = 1


@dataclass(frozen=True)
class Chunk:
    id: str
    text: str
    department: str
    academic_year: int | None
    title: str
    url: str
    page: int | None
    published: str | None
    section: str
    record_id: str | None = None
    effective_year: int | None = None
    semester: int | None = None
    admission_year: int | None = None
    checked_at: str | None = None


class Embedder:
    def __init__(self, model: str):
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(min(6, os.cpu_count() or 1))
        self.model = model
        cache = Path(os.environ.get("SILLA_MODEL_CACHE") or ROOT / ".cache" / "models")
        revision = MODEL_REVISIONS[model]
        snapshot = cache / ("models--" + model.replace("/", "--")) / "snapshots" / revision
        weights = "model.safetensors" if model == MODELS[0] else "pytorch_model.bin"
        local_files = ("config.json", "modules.json", "1_Pooling/config.json", "tokenizer.json", weights)
        model_path = str(snapshot) if all((snapshot / file).is_file() for file in local_files) else model
        self.encoder = SentenceTransformer(
            model_path, device="cpu", revision=revision if model_path == model else None,
            model_kwargs={"use_safetensors": model == MODELS[0]}, cache_folder=str(cache),
        )

    def encode(self, texts, *, query=False):
        if self.model == MODELS[0]:
            prefix = "query: " if query else "passage: "
            texts = [prefix + text for text in texts]
        return self.encoder.encode(
            texts, batch_size=12, normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=False,
        ).astype(np.float32, copy=False)


def compact(text):
    return re.sub(r"[^가-힣a-z0-9]", "", unicodedata.normalize("NFKC", text).lower())


def admission_years(question):
    years = {int(year) for year in re.findall(
        r"(?<!\d)(20\d{2})\s*(?:학년도|년(?:도)?|학번|입학)", question
    )}
    years.update(2000 + int(year) for year in re.findall(r"(?<!\d)(\d{2})\s*학번", question))
    return years


def graduation_question(normalized):
    return (
        "졸업" in normalized and any(
            term in normalized for term in ("학점", "요건", "조건", "기준", "이수", "졸업하려", "필요")
        )
    ) or any(term in normalized for term in ("제1전공", "졸업인정", "대체과목", "대체이수", "교과목대체")) or (
        "과목" not in normalized and "강의" not in normalized
        and bool(re.search(r"(?:전공필수|전공이수|교양)(?:은|는|이|가|를)?(?:최소|총)?(?:몇|이수)?학점", normalized))
    )


def course_subject(chunk):
    if chunk.section.startswith("교과목 개요 · "):
        return compact(chunk.section.removeprefix("교과목 개요 · "))
    if chunk.section == "교육과정표" and "\n" in chunk.text:
        row = chunk.text.splitlines()[1].partition(" | ")[0]
        return compact(row.partition(" (과목코드 ")[0])
    return ""


def terms(kiwi, text):
    text = unicodedata.normalize("NFKC", text).lower()
    return [
        token.form for token in kiwi.tokenize(text)
        if token.tag.startswith(("N", "V", "SL", "SN", "XR"))
    ]


class Retriever:
    def __init__(self, chunks, index, embedder, token_rows=None):
        if not chunks or index.ntotal != len(chunks):
            raise ValueError("색인의 벡터 개수와 문서 조각 개수가 일치해야 합니다.")
        if len({chunk.id for chunk in chunks}) != len(chunks):
            raise ValueError("문서 조각 ID가 중복되었습니다.")
        self.chunks = chunks
        self.index = index
        self.embedder = embedder
        self.kiwi = Kiwi(num_workers=1)
        self.token_rows = token_rows if token_rows is not None else [terms(self.kiwi, chunk.text) for chunk in chunks]
        if len(self.token_rows) != len(chunks):
            raise ValueError("키워드 색인과 문서 조각 개수가 일치하지 않습니다.")
        self.bm25 = BM25Okapi(self.token_rows)

    @classmethod
    def build(cls, chunks, embedder, *, previous=None):
        token_rows = None
        if previous is None:
            vectors = embedder.encode([chunk.text for chunk in chunks])
        else:
            known = {chunk.text: i for i, chunk in enumerate(previous.chunks)}
            old_vectors = previous.index.reconstruct_n(0, len(previous.chunks))
            vectors = np.empty((len(chunks), previous.index.d), dtype=np.float32)
            pending = []
            for i, chunk in enumerate(chunks):
                if chunk.text in known:
                    vectors[i] = old_vectors[known[chunk.text]]
                else:
                    pending.append(i)
            if pending:
                vectors[pending] = embedder.encode([chunks[i].text for i in pending])
            token_rows = [previous.token_rows[known[chunk.text]] if chunk.text in known else terms(previous.kiwi, chunk.text)
                          for chunk in chunks]
        index = faiss.IndexFlatIP(vectors.shape[1])
        index.add(np.ascontiguousarray(vectors, dtype=np.float32))
        return cls(chunks, index, embedder, token_rows)

    def save(self, directory=INDEX_DIR):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as temp:
            staged = Path(temp.name)
        try:
            with ZipFile(staged, "w") as bundle:
                bundle.writestr("manifest.json", json.dumps({
                    "format": INDEX_FORMAT, "embedding_model": self.embedder.model,
                }))
                bundle.writestr("chunks.jsonl", "\n".join(
                    json.dumps(asdict(chunk), ensure_ascii=False) for chunk in self.chunks
                ) + "\n")
                bundle.writestr("vectors.faiss", faiss.serialize_index(self.index).tobytes())
                bundle.writestr("tokens.json", json.dumps(self.token_rows, ensure_ascii=False, separators=(",", ":")),
                                compress_type=ZIP_DEFLATED)
            staged.replace(directory / INDEX_FILE)
        finally:
            staged.unlink(missing_ok=True)

    @classmethod
    def load(cls, directory=INDEX_DIR, *, embedder=None):
        with ZipFile(Path(directory) / INDEX_FILE) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            if manifest["format"] != INDEX_FORMAT:
                raise ValueError("현재 코드에서 읽을 수 없는 색인입니다. 색인을 다시 생성하세요.")
            model = manifest["embedding_model"]
            if embedder is not None and embedder.model != model:
                raise ValueError("색인을 만든 임베딩 모델과 검색 모델이 다릅니다.")
            chunks = [Chunk(**json.loads(line)) for line in bundle.read("chunks.jsonl").splitlines()]
            index = faiss.deserialize_index(np.frombuffer(bundle.read("vectors.faiss"), dtype=np.uint8))
            token_rows = json.loads(bundle.read("tokens.json")) if "tokens.json" in bundle.namelist() else None
        return cls(chunks, index, embedder or Embedder(model), token_rows)

    def _candidates(self, question):
        normalized = compact(question)
        named = {
            department for department, aliases in zip(DEPARTMENTS, DEPARTMENT_ALIASES)
            if any(alias in normalized for alias in aliases)
        }
        if not named:
            return set(range(len(self.chunks)))
        if COLLEGE in normalized or "소속" in normalized:
            named.add(COLLEGE)
        return {i for i, chunk in enumerate(self.chunks) if chunk.department in named}

    def search_modes(self, question: str, limit: int = 6):
        result = {"bm25": [], "dense": [], "hybrid": []}
        question = question.strip()
        if not question or limit <= 0:
            return result
        normalized = compact(question)
        years = admission_years(question)
        candidates = self._candidates(question)
        graduation = graduation_question(normalized)
        candidates = {
            i for i in candidates if self.chunks[i].id.startswith("graduation-") == graduation
        }
        if years and not years.issubset({self.chunks[i].academic_year for i in candidates}):
            return result
        applicable_years = years or {2026}
        if not graduation:
            applicable_years.add(None)
        candidates = {i for i in candidates if self.chunks[i].academic_year in applicable_years}
        if not candidates:
            return result
        lexical = self.bm25.get_scores(terms(self.kiwi, question))
        sparse = sorted((i for i in candidates if lexical[i] > 0), key=lambda i: (-lexical[i], i))
        query_vector = self.embedder.encode([question], query=True)
        _, ranked = self.index.search(np.ascontiguousarray(query_vector), len(self.chunks))
        dense = [int(i) for i in ranked[0] if i in candidates]
        scores = {}
        for ranking, weight in ((sparse[:24], 0.4), (dense[:24], 0.6)):
            for rank, i in enumerate(ranking, 1):
                scores[i] = scores.get(i, 0.0) + weight / (20 + rank)
        hybrid = sorted(scores, key=lambda i: (-scores[i], i))
        combined = not graduation and any(
            phrase in normalized for phrase in (
                "뭘공부", "무엇을공부", "뭘배", "무엇을배", "뭐배", "수업내용",
                "강의내용", "교과목개요", "어떤내용", "학습내용", "학습주제", "설명",
            )
        )
        if combined:
            preferred = {}
            for i in dict.fromkeys([*hybrid, *dense]):
                chunk = self.chunks[i]
                subject = course_subject(chunk)
                if len(subject) >= 2 and subject in normalized:
                    kind = "overview" if chunk.section.startswith("교과목 개요") else "curriculum"
                    preferred.setdefault((subject, kind, chunk.academic_year), i)
            hybrid = list(dict.fromkeys([*preferred.values(), *hybrid]))
        for mode, ranking in (("bm25", sparse), ("dense", dense), ("hybrid", hybrid)):
            seen = set()
            for i in ranking:
                chunk = self.chunks[i]
                key = (chunk.department, compact(chunk.text))
                if key in seen:
                    continue
                result[mode].append(chunk)
                seen.add(key)
                if len(result[mode]) == limit:
                    break
        return result

    def search(self, question: str, limit: int = 6):
        return self.search_modes(question, limit)["hybrid"]
