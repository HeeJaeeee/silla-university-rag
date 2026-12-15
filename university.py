"""University-wide retrieval and atomic paired FAISS publication."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import numpy as np

from academic_calendar import calendar_evidence, exam_period, remaining_period
from tools.coverage_matrix import source_key

from rag import Chunk, Embedder, INDEX_FILE, MODELS, MODEL_REVISIONS, ROOT, Retriever, admission_years, compact, course_subject, graduation_question, terms
from question_context import named_departments

SCHEMA = 1
SIZES = (192, 384)
OVERLAP = 32
MODEL = MODELS[0]
QUERY_LOCK = threading.RLock()
CREDIT_CELL = re.compile(r'\(\s*\d{1,2}\s*[/／]\s*\d{1,2}\s*\)')
CREDIT_SEPARATOR = re.compile(r'[\n()|,]|\s{2,}')
SEMESTER_YEAR = re.compile(r'(?<!\d)(20\d{2})\s*[-./]\s*[12]\s*학기')
ADMISSIONS = re.compile(r'수시|정시|편입학|입시|입학전형|모집요강|원서접수')
SCHEDULE_EVENT = re.compile(r'개강|종강|수강신청|수강정정|수강철회|중간고사|기말고사|성적열람|계절학기|등록금납부|등록금수납|학위수여식|졸업식|휴학|복학')
TIMING = re.compile(r'언제|일정|기간|날짜|며칠|몇일|이번학기|올해|내년|작년|[12]학기')
TUITION_AMOUNT = re.compile(r'등록금.*(?:얼마|금액|수업료|책정|비용)|(?:얼마|수업료|금액).*등록금')
MONEY_CELL = re.compile(r'(?<!\d)\d{1,3}(?:,\d{3})+(?!\d)')
SERVICE_SOURCES = tuple((re.compile(pattern), code) for pattern, code in (
    (r"(?:등록금|고지서|납부서).*(?:우편|온라인출력)|우편.*(?:고지서|납부서)", "pCode=registration05"),
    (r"(?:수업연한|초과학기).*(?:학점|납부|등록금)", "pCode=registration01"),
    (r"부전공.*(?:몇학점|최소|이수학점)", "pCode=colregister02"),
    (r"(?:대학원.*(?:학과|전공)|일반대학원소개)", "pCode=linkgraduate"),
    (r"김해공항|경전철", "pCode=directions"),
    (r"(?:보건실|의료지원실).*(?:어디|몇시|이용시간|운영시간)", "pCode=medicalspt"),
    (r"(?:직전학기|평점).*(?:수강|이수|최대|몇학점)", "pCode=class0201"),
    (r"(?:사이버강좌|온라인강좌|과목번호).*(?:학점|이수구분)", "pCode=class0204"),
    (r"학생상담센터.*(?:MBTI|유형검사|전화|문의|상담)|mbti", "pCode=stucounsel"),
    (r"장애학생지원센터.*(?:도움|교재|시각장애)", "pCode=disabledstu"),
    (r"생활관.*(?:인실|수용인원|호실)", "pCode=dormitory"),
    (r"(?:등록금|교육비).*(?:납입증명|납부증명|납부확인|영수증)", "pCode=registration05"),
    (r"등록금.*(?:환불|반환|돌려)|(?:환불|반환).*등록금", "idx=32021"),
    (r"등록금.*(?:분납|분할|나누|나눠|초과학기)", "pCode=registration05"),
    (r"학생예비군|예비군.*(?:신고|신청|훈련)", "pCode=military011"),
    (r"(?:교내|학교).*소프트웨어|소프트웨어.*(?:다운|라이선스)", "pCode=schsoftware"),
    (r"교환학생.*(?:파견|선발|지원|자격|학점)|파견.*교환학생", "pCode=stdexchange02_02"),
    (r"국가장학금.*(?:어디|기관|홈페이지|사이트|누리집)", "pCode=scholarship021"),
    (r"도서관.*(?:대출|빌리|빌릴|반납)|(?:대출|반납).*도서관", "pCode=library1"),
    (r"(?:테니스장|운동장|풋살장|체육관).*(?:예약|대관|사용료|빌리|얼마|비용)", "pCode=fcappguide"),
    (r"(?:증명서|제증명).*(?:수수료|발급|얼마|시간)|(?:수수료|발급시간).*(?:증명서|제증명)", "pCode=certificate"),
    (r"장학금?.*(?:평점|학점|성적|신청자격)|(?:평점|학점|성적).*장학금?", "pCode=scholarship021"),
    (r"조기졸업", "pCode=colregister05"),
    (r"졸업유예", "pCode=colregister05"),
    (r"일반휴학|휴학원|군입대휴학|휴학.*(?:신청|서명|예외|증빙)", "pCode=colregister01"),
    (r"수강신청.*(?:학점범위|학점제한|몇학점|복학|승인|삭제)", "pCode=class0201"),
    (r"교환학생", "pCode=stdexchange02_02"),
    (r"외부인.*대관|시설대관|일반강의실.*(?:이용|요금)", "pCode=fcappguide"),
    (r"교내편의시설|인문관.*부산은행|부산은행.*(?:영업|창구|층)", "pCode=otherfact"),
    (r"\d{3,4}차.*이사회|이사회.*\d{3,4}차", "pCode=councilagenda"),
))


def service_source(normalized):
    return next((code for pattern, code in SERVICE_SOURCES if pattern.search(normalized)), None)


def school_history_question(normalized):
    return bool(re.search(r"개교|창학|교명|대학연혁|학교연혁|부산여자대숙|부산여자초급대학|박영학원", normalized)
                or re.search(r"신라(?:대학교|대).*(?:설립|전신|역사|개명)", normalized)) and not bool(
        re.search(r"(?:학과|학부|대학원|연구소|센터|동아리|분교|캠퍼스).*(?:개교|설립|연혁|역사)", normalized)
    )


def has_credit_cell(text, normalized_question):
    for match in CREDIT_CELL.finditer(text):
        before = text[max(0, match.start() - 100):match.start()].rstrip()
        name = compact(CREDIT_SEPARATOR.split(before)[-1])
        if len(name) >= 2 and name in normalized_question:
            return True
    return False


@dataclass(frozen=True)
class Profile:
    top_k: int = 4
    chunk_size: int = 192
    order: str = "rank"

    def __post_init__(self):
        if self.top_k not in (4, 8) or self.chunk_size not in SIZES or self.order not in ("rank", "ends"):
            raise ValueError("지원하지 않는 검색 설정입니다.")


@dataclass(frozen=True)
class SearchResult:
    chunks: list[Chunk]
    revision: str
    profile: Profile
    search_ms: float
    context_tokens: int


def arranged(items, order):
    if order == "rank":
        return list(items)
    if order != "ends":
        raise ValueError("지원하지 않는 근거 배치입니다.")
    return list(items[::2]) + list(reversed(items[1::2]))


def serialized(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def official_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and (host == "silla.ac.kr" or host.endswith(".silla.ac.kr"))
                and not parsed.username and parsed.port in (None, 443))
    except ValueError:
        return False


def chunk_record(record, size, tokenizer):
    # Reserve room for E5's passage prefix and repeat a short source title on continuations.
    prefix = record.title.strip()
    if not record.text.strip():
        return []
    title_offsets = tokenizer(prefix, add_special_tokens=False, return_offsets_mapping=True, verbose=False)["offset_mapping"]
    if len(title_offsets) > 24:
        prefix = prefix[:title_offsets[23][1]]
    overhead = len(tokenizer.encode("passage: " + prefix + "\n", add_special_tokens=True))
    budget = size - overhead - 3
    offsets = tokenizer(record.text, add_special_tokens=False, return_offsets_mapping=True, verbose=False)["offset_mapping"]
    if len(offsets) <= budget:
        return [replace(record, id=f"{record.id}:0", record_id=record.id, text=prefix + "\n" + record.text)]
    output = []
    start = 0
    while start < len(offsets):
        stop = min(start + budget, len(offsets))
        end = offsets[stop - 1][1]
        if stop < len(offsets) and ("\n" in record.text[offsets[start][0]:end]):
            start_char = offsets[stop - OVERLAP - 8][0]
            split = record.text.rfind("\n", start_char, end)
            if split >= start_char:
                while stop > start + OVERLAP and offsets[stop - 1][1] > split:
                    stop -= 1
                end = offsets[stop - 1][1]
        body = record.text[offsets[start][0]:end].strip()
        output.append(replace(record, id=f"{record.id}:{start}", record_id=record.id, text=prefix + "\n" + body))
        if stop == len(offsets):
            break
        start = max(start + 1, stop - OVERLAP)
    return output


@lru_cache(maxsize=1)
def local_embedder():
    return Embedder(MODEL)


CHUNK_FIELDS = {field.name for field in fields(Chunk)}


def chunk_from(values):
    return Chunk(**{key: value for key, value in values.items() if key in CHUNK_FIELDS})


@lru_cache(maxsize=1)
def standing_sources():
    path = ROOT / "data" / "university_catalog.json"
    return {row["url"] for row in json.loads(path.read_bytes()) if row.get("standing")} if path.is_file() else set()


def in_archive_period(item):
    """Use the application year for curricula and the date for other dated material."""
    if ((item.get("id") or "").startswith("archive-") and (item.get("section") or "").startswith("상시 안내 · ")
            and item.get("url") in standing_sources()):
        return True
    year = item.get("academic_year")
    if year is None:
        named_years = admission_years(" ".join((item.get("title") or "", item.get("section") or "")))
        if named_years and max(named_years) < 2021:
            return False
        published = re.match(r"\d{4}", item.get("published") or "")
        year = int(published[0]) if published else None
    return year is None or year >= 2021


class Warehouse:
    def __init__(self, directory=None, *, read_only=False):
        self.directory = Path(directory or os.environ.get("SILLA_DATA_DIR") or ROOT / ".cache" / "university")
        self.database = self.directory / "knowledge.sqlite3"
        self.read_only = read_only
        if read_only:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS knowledge (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    edited INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS revisions (id TEXT PRIMARY KEY, draft INTEGER NOT NULL);
            """)

    @contextmanager
    def connect(self):
        target = self.database.resolve().as_uri() + '?mode=ro' if self.read_only else self.database
        with closing(sqlite3.connect(target, timeout=15, uri=self.read_only)) as db, db:
            yield db

    @staticmethod
    def _meta(db, key, default=None):
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def _put(db, key, value):
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, serialized(value)))

    def _bump(self, db):
        self._put(db, "draft", self._meta(db, "draft", 0) + 1)

    def state(self):
        with self.connect() as db:
            db.execute("BEGIN")
            revision = self._meta(db, "active")
            active = db.execute("SELECT draft FROM revisions WHERE id=?", (revision,)).fetchone()
            draft = self._meta(db, "draft", 0)
            coverage = self._meta(db, "coverage", []) + self._meta(db, "archive_coverage", [])
            return {
                "revision": revision, "previous": self._meta(db, "previous"),
                "profile": self._meta(db, "profile", asdict(Profile())),
                "pending": abs(draft - (active[0] if active else 0)),
                "coverage": len(coverage),
            }

    def records(self, query="", limit=100, offset=0):
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload, deleted FROM knowledge WHERE instr(lower(payload),lower(?)) > 0 "
                "ORDER BY edited DESC,id LIMIT ? OFFSET ?", (query.strip(), limit, offset)
            )
            return [dict(json.loads(payload), deleted=bool(deleted)) for payload, deleted in rows]

    def edit(self, values):
        old_id = values.get("id")
        key = old_id or f"editor-{uuid4().hex}"
        title, text, url = (str(values.get(name) or "").strip() for name in ("title", "text", "url"))
        if not title or not text or not official_url(url):
            raise ValueError("제목, 본문, 신라대학교 공식 HTTPS 출처가 필요합니다.")
        if len(title) > 300 or len(text) > 30000:
            raise ValueError("제목은 300자, 본문은 30,000자 이하여야 합니다.")
        year = int(values["academic_year"]) if values.get("academic_year") else None
        page = int(values["page"]) if values.get("page") else None
        if (year is not None and not 1900 <= year <= 2200) or (page is not None and page < 1):
            raise ValueError("학년도 또는 쪽수를 확인하세요.")
        item = Chunk(key, text, values.get("department") or "신라대학교", year, title, url, page,
                     values.get("published") or None, values.get("section") or "공식 안내")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if old_id and not db.execute("SELECT 1 FROM knowledge WHERE id=?", (key,)).fetchone():
                raise ValueError("원본 지식 항목을 찾을 수 없습니다.")
            db.execute(
                "INSERT INTO knowledge VALUES (?,?,1,0) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,edited=1",
                (key, serialized(asdict(item))),
            )
            self._bump(db)
        return key

    def _set_deleted(self, key, deleted):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("UPDATE knowledge SET deleted=?, edited=1 WHERE id=?", (int(deleted), key)).rowcount:
                raise ValueError("원본 지식 항목을 찾을 수 없습니다.")
            self._bump(db)

    def deactivate(self, key):
        self._set_deleted(key, True)

    def restore(self, key):
        self._set_deleted(key, False)

    def set_profile(self, profile):
        if not isinstance(profile, Profile):
            profile = Profile(**profile)
        with self.connect() as db:
            self._put(db, "profile", asdict(profile))

    @contextmanager
    def writer(self, filename="writer.lock"):
        # A process lock releases even if a worker crashes. SQLite transactions stay short.
        file = (self.directory / filename).open("a+b")
        try:
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    raise RuntimeError("다른 색인 작업이 진행 중입니다.") from error
            else:
                import fcntl
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise RuntimeError("다른 색인 작업이 진행 중입니다.") from error
            yield
        finally:
            file.close()

    def _merge(self, records, coverage, *, seed_signature=None, archive=False):
        incoming = {record.id: serialized(asdict(record)) for record in records}
        refreshed_urls = {record.url.split("#")[0] for record in records}
        if archive:
            unavailable = {"restricted_page", "restricted_redirect", "restricted_attachment",
                           "robots_excluded", "withdrawn", "excluded_personal", "http_401", "http_403"}
            refreshed_urls.update(row["url"] for row in coverage if row["status"] in unavailable)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = dict(db.execute("SELECT id,payload FROM knowledge WHERE edited=0"))
            stale = [
                (key,) for key, payload in existing.items()
                if key.startswith("archive-") == archive and key not in incoming
                and json.loads(payload)["url"].split("#")[0] in refreshed_urls
            ]
            db.executemany("DELETE FROM knowledge WHERE id=? AND edited=0", stale)
            db.executemany(
                "INSERT INTO knowledge (id,payload) VALUES (?,?) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload WHERE knowledge.edited=0",
                incoming.items(),
            )
            self._put(db, "archive_coverage" if archive else "coverage", coverage)
            if seed_signature is not None:
                self._put(db, "archive_signature" if archive else "seed_signature", seed_signature)
            self._bump(db)

    def publish(self, refresh=False, *, archive_path=None, expected=None, verified_revision=None):
        with self.writer():
            if expected is not None:
                with self.connect() as db:
                    if (self._meta(db, "active"), self._meta(db, "draft", 0)) != expected:
                        raise RuntimeError("검증 중 운영 버전이나 편집 자료가 변경되었습니다.")
            seed_bytes = (ROOT / "data/university_corpus.json").read_bytes()
            legacy_bytes = (ROOT / "data/university_legacy.json").read_bytes()
            seed_signature = hashlib.sha256(seed_bytes + legacy_bytes).hexdigest()
            with self.connect() as db:
                imported = self._meta(db, "seed_signature")
            if imported != seed_signature:
                bundle = json.loads(seed_bytes)
                raw = [*json.loads(legacy_bytes), *bundle["records"]]
                self._merge([chunk_from(item) for item in raw], bundle["coverage"], seed_signature=seed_signature)
            if refresh:
                from university_sources import collect_official

                items, coverage = collect_official(self.directory / "source-cache", refresh=True)
                if not items:
                    raise ValueError("공식 자료를 수집하지 못했습니다.")
                self._merge(items, coverage)
            archive_source = Path(archive_path) if archive_path is not None else self.directory / "archive.json"
            archive_bytes = None
            if archive_source.is_file():
                archive_bytes = archive_source.read_bytes()
                archive_signature = hashlib.sha256(archive_bytes).hexdigest()
                with self.connect() as db:
                    archive_imported = self._meta(db, "archive_signature")
                if archive_imported != archive_signature:
                    archive = json.loads(archive_bytes)
                    records = [chunk_from(row) for row in archive["records"]]
                    if any(not row.id.startswith("archive-") or not official_url(row.url) for row in records):
                        raise ValueError("공개 아카이브의 출처 주소를 확인하세요.")
                    self._merge(records, archive["coverage"], seed_signature=archive_signature, archive=True)
            with self.connect() as db:
                db.execute("BEGIN")
                raw = [json.loads(row[0]) for row in db.execute(
                    "SELECT payload FROM knowledge WHERE deleted=0 ORDER BY id"
                )]
                raw = [item for item in raw if in_archive_period(item)]
                coverage = self._meta(db, "coverage", []) + self._meta(db, "archive_coverage", [])
                draft = self._meta(db, "draft", 0)
                active_revision = self._meta(db, "active")
            if not raw:
                raise ValueError("게시할 지식이 없습니다.")
            digest = hashlib.sha256(serialized({"schema": SCHEMA, "rows": raw, "coverage": coverage,
                                                 "model": MODEL, "model_revision": MODEL_REVISIONS[MODEL],
                                                 "sizes": SIZES, "overlap": OVERLAP}).encode()).hexdigest()
            revision = digest[:20]
            if verified_revision is not None and revision != verified_revision:
                raise RuntimeError("운영 자료가 검증한 색인과 일치하지 않습니다.")
            revisions = self.directory / "revisions"
            revisions.mkdir(exist_ok=True)
            target = revisions / revision
            if not target.exists():
                embedder = local_embedder()
                tokenizer = embedder.encoder.tokenizer
                counts = {}
                stage = revisions / (".building-" + revision)
                stage.mkdir(exist_ok=True)
                records = [chunk_from(item) for item in raw]
                fingerprints = {
                    record.id: hashlib.sha256(serialized([record.title.strip(), record.text]).encode()).hexdigest()
                    for record in records
                }
                active = revisions / active_revision if active_revision else None
                prior = json.loads((active / "manifest.json").read_text(encoding="utf-8")) if active else {}
                same_model = prior.get("model_revision") == MODEL_REVISIONS[MODEL]
                prior_fingerprints = (
                    prior.get("chunk_fingerprints", {})
                    if same_model and prior.get("schema") == SCHEMA and prior.get("overlap") == OVERLAP
                    else {}
                )
                for size in SIZES:
                    candidate = stage / str(size)
                    ready = (candidate / INDEX_FILE).is_file()
                    old = (
                        Retriever.load(active / str(size), embedder=embedder)
                        if same_model and str(size) in prior["sizes"] and (not ready or prior_fingerprints)
                        else None
                    )
                    old_chunks = defaultdict(list)
                    if old and prior_fingerprints:
                        for chunk in old.chunks:
                            old_chunks[chunk.record_id].append(chunk)
                    chunks = []
                    for record in records:
                        if old and fingerprints[record.id] == prior_fingerprints.get(record.id):
                            # Use current metadata even when the text needs no new splits.
                            chunks.extend(replace(record, id=chunk.id, record_id=record.id, text=chunk.text)
                                          for chunk in old_chunks[record.id])
                        else:
                            changed = chunk_record(record, size, tokenizer)
                            for chunk in changed:
                                if len(tokenizer.encode("passage: " + chunk.text)) > size:
                                    raise ValueError(f"청크 토큰 한도 초과: {chunk.id}")
                            chunks.extend(changed)
                    if not ready:
                        print(f"Building {size}-token FAISS index ({len(chunks)} chunks)", flush=True)
                        Retriever.build(chunks, embedder, previous=old).save(candidate)
                        if os.name != "nt":
                            (candidate / INDEX_FILE).chmod(0o640)
                    del old, old_chunks
                    verified = Retriever.load(candidate, embedder=embedder)
                    if verified.chunks != chunks:
                        raise ValueError(f"{size}토큰 임시 색인이 현재 게시 자료와 일치하지 않습니다.")
                    counts[str(size)] = len(chunks)
                    del verified
                (stage / "manifest.json").write_text(serialized({
                    "schema": SCHEMA, "revision": revision, "sha256": digest, "model": MODEL,
                    "records": len(raw), "sizes": counts, "model_revision": MODEL_REVISIONS[MODEL],
                    "overlap": OVERLAP, "coverage": coverage, "chunk_fingerprints": fingerprints
                }), encoding="utf-8")
                stage.replace(target)
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if self._meta(db, "draft", 0) != draft:
                    raise RuntimeError("색인 생성 중 지식이 편집되었습니다. 다시 게시하세요.")
                current = self._meta(db, "active")
                if archive_path is not None and archive_bytes is not None:
                    with NamedTemporaryFile(dir=self.directory, delete=False) as staged_archive:
                        staged_archive.write(archive_bytes)
                        staged_path = Path(staged_archive.name)
                    try:
                        if os.name != "nt":
                            staged_path.chmod(0o640)
                        staged_path.replace(self.directory / "archive.json")
                    finally:
                        staged_path.unlink(missing_ok=True)
                if current != revision:
                    self._put(db, "previous", current)
                    self._put(db, "active", revision)
                db.execute("INSERT OR REPLACE INTO revisions VALUES (?,?)", (revision, draft))
        return self.state()

    def rollback(self):
        with self.writer(), self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._meta(db, "previous")
            if not previous:
                raise ValueError("복구할 직전 버전이 없습니다.")
            if not (self.directory / "revisions" / previous / "manifest.json").is_file():
                raise ValueError("직전 색인 파일이 없습니다.")
            self._put(db, "previous", self._meta(db, "active"))
            self._put(db, "active", previous)
        return self.state()


@lru_cache(maxsize=4)
def load_retriever(directory, revision, size):
    return Retriever.load(Path(directory) / "revisions" / revision / str(size), embedder=local_embedder())


@lru_cache(maxsize=4)
def load_calendar_chunks(directory, revision, size):
    path = Path(directory) / "revisions" / revision / str(size) / INDEX_FILE
    with ZipFile(path) as archive, archive.open("chunks.jsonl") as metadata:
        return tuple(Chunk(**json.loads(line)) for line in metadata if b"pCode=sillacalendar" in line)


def korea_today():
    return datetime.now(timezone(timedelta(hours=9))).date()


def cohort_key(chunk):
    label = compact(chunk.title + chunk.section)
    if "졸업요건" in label or (chunk.record_id or "").startswith("legacy-graduation-"):
        return chunk.department, "graduation"
    if any(phrase in label for phrase in ("교육과정", "수강편람", "과목목록")):
        return chunk.department, "curriculum"
    return None


@lru_cache(maxsize=8)
def latest_cohorts(directory, revision, size, current_year):
    retriever = load_retriever(directory, revision, size)
    years = {}
    for chunk in retriever.chunks:
        if chunk.academic_year is None or not (key := cohort_key(chunk)):
            continue
        year = chunk.academic_year
        existing = years.get(key)
        if existing is None or (year <= current_year, year) > (existing <= current_year, existing):
            years[key] = year
    return years


@lru_cache(maxsize=1)
def source_names():
    path = ROOT / "data" / "university_catalog.json"
    if not path.is_file():
        return ()
    suffix = r"[가-힣A-Za-z]{2,}(?:학과|학부|대학원|센터|도서관|생활관|교육원|연구소)|도서관|생활관"
    return tuple(dict.fromkeys(compact(name) for item in json.loads(path.read_bytes())
                               for name in re.findall(suffix, item["title"])))


@lru_cache(maxsize=1)
def topic_sources():
    from tools.coverage_matrix import load_plan

    groups = {}
    for item in load_plan()[0]["cells"]:
        name = compact(item["topic"])
        if len(name) >= 4:
            urls = groups.setdefault(name, set())
            urls.update(source_key(source if isinstance(source, str) else source["url"])
                        for source in item["sources"])
    return groups


@lru_cache(maxsize=4)
def topic_index(directory, revision, size):
    indexes = {}
    for i, chunk in enumerate(load_retriever(directory, revision, size).chunks):
        if official_url(chunk.url):
            indexes.setdefault(source_key(chunk.url), []).append(i)
    return indexes


class Engine:
    def __init__(self, store):
        self.store = store

    def retrieve(self, question, profile=None, *, revision=None, prior_sources=()):
        start = perf_counter()
        state = self.store.state()
        revision = revision or state["revision"]
        profile = profile or Profile(**state["profile"])
        if not revision:
            raise ValueError("게시된 검색 색인이 없습니다.")
        normalized = compact(question)
        history = school_history_question(normalized)
        requested_years = admission_years(question) | {int(value) for value in SEMESTER_YEAR.findall(question)}
        years = {year for year in requested_years if year >= 2021}
        if requested_years and not (years or history):
            return SearchResult([], revision, profile, (perf_counter() - start) * 1000, 0)
        period = None
        if "학사일정" in normalized:
            period = remaining_period(normalized, korea_today(), years)
        if period is None and re.search(r"기말고사|중간고사", normalized):
            period = exam_period(normalized, korea_today(), years)
        if period:
            selected = calendar_evidence(load_calendar_chunks(str(self.store.directory), revision, profile.chunk_size),
                                         *period)
            return SearchResult(selected, revision, profile, (perf_counter() - start) * 1000, 0)
        retriever = load_retriever(str(self.store.directory), revision, profile.chunk_size)
        calendar = "학사일정" in normalized or bool(SCHEDULE_EVENT.search(normalized) and TIMING.search(normalized))
        calendar_years = years
        if calendar and not calendar_years:
            relative = 1 if "내년" in normalized else -1 if "작년" in normalized else 0
            calendar_years = {date.today().year + relative}
        admissions = ADMISSIONS.search(normalized)
        track = next((keyword for keyword in ("수시", "정시", "편입") if keyword in normalized), "")
        cycle = None
        if admissions and not years:
            cycle = max((chunk.academic_year for chunk in retriever.chunks
                         if chunk.academic_year and chunk.url.startswith("https://ipsi.silla.ac.kr/")
                         and track in compact(chunk.title)), default=None)
        current_year = korea_today().year
        cohorts = {} if years else latest_cohorts(str(self.store.directory), revision, profile.chunk_size, current_year)
        routed_source = service_source(normalized)
        course_pages = "교육과정" in normalized and bool(re.search(r"몇쪽|페이지|쪽부터|목차", normalized))
        if course_pages:
            routed_source = "pCode=class0102"
        degree_choices = bool(re.search(r"학부.*(?:어떤전공|전공이있|소속전공|세부전공)", normalized))
        if degree_choices and len(years) <= 1:
            routed_source = f"pCode=univ{next(iter(years), current_year)}"
        if routed_source == "idx=32021" and years and 2026 not in years:
            routed_source = None
        query = question + (" 학사일정" if calendar else "")
        tuition_amount = bool(TUITION_AMOUNT.search(normalized))
        engineering_tuition = tuition_amount and bool(re.search(r"공과대|공학계열|컴퓨터공학|전기전자공학|기계공학", normalized))
        if engineering_tuition:
            query += " 등록금액 공학 예능 계열"
        if routed_source == "idx=32021":
            query += " 자퇴 등록금 반환 금액"
        if routed_source == "pCode=registration05" and re.search(r"고지서|납부서", normalized):
            query += " 등록금 납부서 고지서 온라인 출력"
        lexical = retriever.bm25.get_scores(terms(retriever.kiwi, query))
        focus = question.partition("\n후속 질문: ")[2].split("\n", 1)[0]
        if focus:
            focused = retriever.bm25.get_scores(terms(retriever.kiwi, focus))
            if focused.max() > 0 and lexical.max() > 0:
                lexical = focused / focused.max() * 0.64 + lexical / lexical.max() * 0.36
        with QUERY_LOCK:
            vector = retriever.embedder.encode([query], query=True)
        # On an explicit year query, rank the matching cohort before truncating dense candidates.
        candidates = len(retriever.chunks) if years or calendar or cycle else min(80, len(retriever.chunks))
        _, dense = retriever.index.search(np.ascontiguousarray(vector), candidates)
        cohort_query = bool(re.search(r"\d{2,4}\s*학번|입학자", question))
        def eligible(i):
            chunk = retriever.chunks[i]
            if "pCode=sillacalendar" in chunk.url and chunk.academic_year is not None:
                return calendar and chunk.academic_year in calendar_years
            if years and chunk.effective_year is not None and not cohort_query:
                return chunk.effective_year in years
            if years and chunk.admission_year is not None and cohort_query:
                return chunk.admission_year in years
            if chunk.academic_year is not None:
                if cycle and chunk.url.startswith("https://ipsi.silla.ac.kr/"):
                    return chunk.academic_year == cycle
                if years:
                    return chunk.academic_year in years
                return chunk.academic_year == cohorts.get(cohort_key(chunk), current_year)
            if years and (chunk.record_id or "").startswith("archive-") and chunk.published:
                return any(str(year) == chunk.published[:4] or str(year) in chunk.title or str(year) in chunk.text
                           for year in years)
            return True
        lexical_order = np.argsort(-lexical, kind="stable")
        sparse = [int(i) for i in lexical_order if lexical[i] > 0 and eligible(i)][:40]
        dense = [int(i) for i in dense[0] if i >= 0 and eligible(i)][:40]
        scores = {}
        for ranking, weight in ((sparse, 0.4), (dense, 0.6)):
            for rank, i in enumerate(ranking, 1):
                scores[i] = scores.get(i, 0.0) + weight / (20 + rank)
        routed_sources = [routed_source] if routed_source else []
        if routed_source == "idx=32021":
            routed_sources.append("pCode=registration02")
        if routed_source == "pCode=registration05" and "교육비납입증명서" in normalized:
            routed_sources.append("pCode=registration03")
        count_requested = bool(re.search(r"몇(?:번|회)|횟수", normalized))
        credit_range = re.search(r"(?<!\d)(\d{1,2})\s*(?:[~∼–-]|학점부터)\s*(\d{1,2})\s*학점", question)
        credit_phrase = (re.compile(rf"(?<!\d){credit_range[1]}\s*(?:학점부터|[~∼–-])\s*"
                                    rf"{credit_range[2]}\s*(?:학점|이하|이내)?(?!\d)") if credit_range else None)
        for position, source in enumerate(routed_sources):
            routed = [int(i) for i in lexical_order if lexical[i] > 0 and source in retriever.chunks[i].url
                      and eligible(i) and (not course_pages or "mode=view" in retriever.chunks[i].url)]
            if source == "pCode=linkgraduate":
                routed.sort(key=lambda i: "idx=" in retriever.chunks[i].url)
            if source == "pCode=directions":
                anchors = [word for word in ("공항", "경전철", "사상역", "통학버스") if word in normalized]
                routed.sort(key=lambda i: -sum(word in compact(retriever.chunks[i].text) for word in anchors))
            if source == "pCode=councilagenda":
                serial = re.findall(r"\d{3,4}차", compact(focus or question))
                if not serial:
                    serial = re.findall(r"\d{3,4}차", normalized)
                if serial:
                    routed = [i for i in routed if serial[-1] in compact(retriever.chunks[i].title)]
            if count_requested:
                routed.sort(key=lambda i: not bool(re.search(r"(?:최대|횟수).{0,40}\d+\s*회",
                                                             retriever.chunks[i].text)))
            if credit_phrase and source == "pCode=registration01":
                routed.sort(key=lambda i: not bool(credit_phrase.search(retriever.chunks[i].text)))
            for rank, i in enumerate(routed[:2]):
                scores[i] = max(scores.get(i, 0.0), 0.06 - 0.003 * position - 0.006 * rank)
        topics = [name for name in topic_sources() if name in normalized]
        ipp_definition = re.search(r"(?<![A-Za-z])IPP(?![A-Za-z])", question, re.I) and (
            not years or years == {2024}
        ) and re.search(r"뭐|무엇|정의|의미|뜻|학점|기간|몇주|차이", compact(focus or question))
        if topics or prior_sources or ipp_definition:
            indexes = topic_index(str(self.store.directory), revision, profile.chunk_size)
            if ipp_definition:
                regulation = "https://japedu.silla.ac.kr/japedu/index.php?idx=3667&mode=fdn&num=4&pCode=SUB5000001"
                for i in indexes.get(regulation, ()):
                    row = retriever.chunks[i]
                    text = compact(row.text)
                    if row.page == 1 and eligible(i) and all(term in text for term in ("ipp", "12주", "16학점")):
                        scores[i] = max(scores.get(i, 0.0), 0.080)
            for name in sorted(topics, key=len, reverse=True)[:2]:
                exact = [i for url in topic_sources()[name] for i in indexes.get(url, ())
                         if i < len(lexical) and lexical[i] > 0 and eligible(i)]
                exact.sort(key=lambda i: (-lexical[i], i))
                for rank, i in enumerate(exact[:2]):
                    scores[i] = max(scores.get(i, 0.0), 0.054 - 0.004 * rank)
            if prior_sources:
                prefer = [i for url in set(prior_sources) if official_url(url)
                          for i in indexes.get(source_key(url), ()) if lexical[i] > 0 and eligible(i)]
                prefer.sort(key=lambda i: (-lexical[i], i))
                for rank, i in enumerate(prefer[:2]):
                    scores[i] = max(scores.get(i, 0.0), 0.066 - 0.004 * rank)
        if tuition_amount and not re.search(r"대학원|외국인|유학생|신입생|환불|반환|분납", normalized):
            extra = bool(re.search(r"초과학기|수업연한", normalized))
            tables = []
            for i in lexical_order:
                row = retriever.chunks[i]
                if ("공식 표 ·" not in row.section or "등록금" not in row.title
                        or not eligible(i) or not MONEY_CELL.search(row.text)):
                    continue
                text = compact(row.text)
                if ("수강학점" in text) != extra:
                    continue
                if engineering_tuition and (
                    "공학예능" not in text or re.search(r"신입생|대학원|외국인|유학생", row.title)
                ):
                    continue
                if not (engineering_tuition or "공학" in text or "인문" in text):
                    continue
                tables.append(int(i))
            tables.sort(key=lambda i: retriever.chunks[i].published or "", reverse=True)
            if engineering_tuition and not extra and not years and tables and not re.search(
                r"작년|지난해|이전|과거|전년도|비교|[12]학기|신입|편입|입학", normalized
            ):
                latest_source = source_key(retriever.chunks[tables[0]].url)
                tables = [i for i in tables if source_key(retriever.chunks[i].url) == latest_source]
                scores = {i: score for i, score in scores.items()
                          if source_key(retriever.chunks[i].url) == latest_source}
            for rank, i in enumerate(tables[:2]):
                scores[i] = max(scores.get(i, 0.0), 0.072 - 0.004 * rank)
        if admissions and re.search(r"면접|입실|문서등록|실기", normalized):
            anchors = [word for word in ("면접", "입실", "문서등록", "실기") if word in normalized]
            direct = [int(i) for i in lexical_order if lexical[i] > 0 and eligible(i)
                      and retriever.chunks[i].url.startswith("https://ipsi.silla.ac.kr/")
                      and "mode=" not in retriever.chunks[i].url]
            def evidence_priority(i):
                text = retriever.chunks[i].text
                body = compact(text)
                if "입실" in anchors and re.search(r"(?:\d{1,2}:\d{2}|\d{1,2}시)\s*까지\s*입실", text):
                    return 10
                if "면접" in anchors and "학과" in normalized:
                    return 3 * body.count("면접고사실시학과") + sum(word in body for word in anchors)
                return sum(word in body for word in anchors)
            direct.sort(key=evidence_priority, reverse=True)
            for rank, i in enumerate(direct[:2]):
                if any(word in compact(retriever.chunks[i].text) for word in anchors):
                    scores[i] = max(scores.get(i, 0.0), 0.052 - 0.004 * rank)
        if history:
            for i, chunk in enumerate(retriever.chunks):
                if chunk.section.startswith("대학 연혁 ·"):
                    scores[i] = max(scores.get(i, 0.0), 0.065)
        graduation = graduation_question(normalized)
        if graduation and years:
            departments = named_departments(normalized)
            qualifiers = ("복수전공", "전공필수", "편입", "교양", "조기졸업", "대체")
            for i in scores:
                chunk = retriever.chunks[i]
                if ((chunk.record_id or "").startswith("legacy-graduation-")
                        and chunk.department in departments and chunk.academic_year in years):
                    section = compact(chunk.section)
                    scores[i] += 0.05 if any(q in normalized and q in section for q in qualifiers) else 0.02
        if "학점" in normalized and not (graduation or routed_source):
            for i, chunk in enumerate(retriever.chunks):
                if ((chunk.record_id or "").startswith("archive-") and eligible(i)
                        and has_credit_cell(chunk.text, normalized)):
                    scores[i] = scores.get(i, 0.0) + 0.05
        if not graduation and re.search(r"공부|배우|배워|뭐배|뭘배|교과목개요|수업내용|강의내용|학습내용", normalized):
            departments = named_departments(normalized)
            for i, chunk in enumerate(retriever.chunks):
                if not chunk.section.startswith("교과목 개요 · ") or not eligible(i):
                    continue
                subject = course_subject(chunk)
                if len(subject) >= 3 and subject in normalized and (not departments or chunk.department in departments):
                    scores[i] = max(scores.get(i, 0.0), 0.055)
        names = {name for name in source_names() if name in normalized}
        names = {name for name in names if not any(name != other and name in other for other in names)}
        anchors = {}
        if names:
            for i in scores:
                chunk = retriever.chunks[i]
                label = compact(chunk.title + chunk.department + chunk.section)
                matches = {name for name in names if name in label}
                if matches:
                    anchors[i] = matches
                    scores[i] += 0.012
        if admissions:
            for i in scores:
                if urlsplit(retriever.chunks[i].url).hostname == "ipsi.silla.ac.kr":
                    scores[i] += 0.009
        ranked, deferred = [], []
        seen = set()
        counts = Counter()
        for i in sorted(scores, key=lambda i: (-scores[i], retriever.chunks[i].id)):
            chunk = retriever.chunks[i]
            key = compact(chunk.text)
            if key in seen:
                continue
            seen.add(key)
            url = source_key(chunk.url) if official_url(chunk.url) else chunk.url.split("#")[0]
            source = (url, chunk.page, chunk.section)
            counts[source] += 1
            if counts[source] <= 2:
                ranked.append(i)
            else:
                deferred.append(i)
        if len(names) > 1:
            covered, preferred = set(), []
            for i in ranked:
                if matches := anchors.get(i, set()) - covered:
                    preferred.append(i)
                    covered.update(matches)
            ranked = list(dict.fromkeys(preferred + ranked))
        positions = (ranked + deferred if len(counts) == 1 else ranked)[:profile.top_k]
        selected = [retriever.chunks[i] for i in positions]
        selected = arranged(selected, profile.order)
        token_count = sum(len(retriever.embedder.encoder.tokenizer.encode(c.text, add_special_tokens=False))
                          for c in selected)
        return SearchResult(selected, revision, profile, (perf_counter() - start) * 1000, token_count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("publish", "refresh", "state"))
    command = parser.parse_args().action
    warehouse = Warehouse()
    state = warehouse.state()
    if command == "state":
        result = state
    elif state["revision"]:
        from tools.refresh_university import publish_checked

        result = publish_checked(warehouse, collect=command == "refresh")
    else:
        result = warehouse.publish(refresh=command == "refresh")
    print(serialized(result))
