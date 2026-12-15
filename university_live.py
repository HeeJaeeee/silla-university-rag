"""Bounded query-time retrieval from public Silla University catalog routes."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic, sleep
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from question_context import GENERIC_WORDS, PARTICLE
from rag import ROOT, Chunk, admission_years, compact
from source_cache import official_request
from university import official_url
from university_archive import AGENT, FORMS, PRIVATE, PROTECTED_ATTACHMENT, Task, find_date, inspect_html, record

CATALOG = ROOT / "data" / "university_catalog.json"
BUDGET = 4.0
PAGE_LIMIT = 3
TTL = 15 * 60
FRESH_DAYS = 30
MAX_HTML_BYTES = 1024 * 1024
STOP = GENERIC_WORDS | {
    "신라대", "신라대학교", "이번", "현재", "최근", "최신", "변경", "올해", "내년", "작년",
    "질문", "언제", "며칠", "마감", "접수", "모집", "공식", "게시물", "새로운",
    "무엇", "어떻게", "있나요", "있어", "인가요", "인가", "하나요", "하나", "까지",
    "학년도", "학번", "년도", "마감일", "신청기간", "접수기간", "모집기간", "개최일", "시작일", "종료일",
    "주세요", "뭔가요", "정확히", "기준", "할수", "가능한가요", "할까요", "목록", "보여줘",
}
TIME_QUERY = re.compile(r"언제|며칠|몇일|마감|시작일|종료일|(?:신청|접수|모집)기간|개최일")
DATE_VALUE = re.compile(
    r"(?<!\d)(?:(20\d{2})\s*[-./년]\s*)?"
    r"(0?[1-9]|1[0-2])\s*(?:[-./]\s*(\d{1,2})(?!\d|\s*학기)|월\s*(\d{1,2})\s*일)"
)
YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
RECENT = re.compile(r"최신|최근|현재|금일|오늘|이번주|이번달|새로올라")
DETAIL_QUERY = re.compile(r"본문|내용|조건|요건|기간|마감|방법|신청|접수|금액|비용|시간|장소|요약")
RESTRICTED_URL = re.compile(r"login|logout|sign.?in|password|member|/admin\b|mode=(?!view\b)", re.I)
ROUTES = {
    "anotice": re.compile(r"학사|수강|졸업|학적|학점|개강|종강|시험|이수|등록금"),
    "snotice": re.compile(r"장학|학자금"),
    "scnotice": re.compile(r"학과|학부|전공"),
    "jobnotice": re.compile(r"취업|채용|현장실습|인턴"),
    "volnotice": re.compile(r"봉사"),
    "gnotice": re.compile(r"공지|행사|경진대회|공모전|성과공유회|박람회|특강|설명회|신청|모집"),
}
BOARD_TOPIC = {
    "anotice": "학사공지", "snotice": "장학공지", "scnotice": "학과공지",
    "jobnotice": "취업공지", "volnotice": "봉사활동 공지", "gnotice": "일반공지",
}


def korea_today():
    return datetime.now(timezone(timedelta(hours=9))).date()


def _subject_words(question):
    words = re.findall(r"[가-힣]{2,}|[A-Za-z]{2,}[A-Za-z0-9]*", question.lower().replace("공지사항", "공지"))
    terms = [word if word in STOP else PARTICLE.sub("", word) for word in words]
    topics = tuple(dict.fromkeys(
        word for word in terms if len(word) >= 2 and word not in STOP
        and not word.startswith(("언제", "알려", "있나", "어디", "어떤", "무슨", "며칠"))
        and not word.endswith(("인가요", "인가", "하나요", "해줘", "했어", "되나요"))
    ))
    return tuple(word for word in topics if word != "공지") or topics


def _parameters(url):
    return dict(parse_qsl(urlsplit(url).query))


def _board_topic(url):
    source = urlsplit(url)
    code = _parameters(url).get("pCode")
    if source.hostname == "grad.silla.ac.kr" and code == "notice":
        return "일반대학원 공지"
    return BOARD_TOPIC.get(code, "")


def _detail_url(board, href):
    try:
        url = urljoin(board, href)
    except ValueError:
        return None
    if not official_url(url) or urlsplit(url).password is not None:
        return None
    source, target = urlsplit(board), urlsplit(url)
    pairs = parse_qsl(target.query, keep_blank_values=True)
    params = dict(pairs)
    if (
        source.netloc != target.netloc or source.path != target.path
        or len(pairs) != len(params) or set(params) - {"pCode", "mode", "idx", "pg"}
        or params.get("pCode") != _parameters(board).get("pCode")
        or not re.fullmatch(r"[A-Za-z0-9_]+", params.get("pCode", ""))
        or params.get("mode") != "view" or not re.fullmatch(r"[0-9]{1,12}", params.get("idx", ""))
    ):
        return None
    params.pop("pg", None)
    return urlunsplit((target.scheme, target.netloc, target.path, urlencode(sorted(params.items())), ""))


def _date_body(text):
    # The publication stamp is source metadata rather than an event date.
    lines = text.splitlines()
    return "\n".join(line for line in lines if not line.startswith("게시일 "))


def _dates(text):
    return {(int(year) if year else None, int(month), int(day or korean_day))
            for year, month, day, korean_day in DATE_VALUE.findall(text)}


class _Query:
    def __init__(self, question, today):
        self.normalized = compact(question)
        self.words = _subject_words(question.replace("후속 질문:", " "))
        self.years = set(map(int, YEAR.findall(question))) | admission_years(question)
        self.dates = _dates(question)
        if not self.years:
            for relative, year in (("올해", today.year), ("내년", today.year + 1), ("작년", today.year - 1)):
                if relative in self.normalized:
                    self.years.add(year)
        self.latest = bool(RECENT.search(self.normalized))
        self.list_only = self.latest and not DETAIL_QUERY.search(self.normalized) and any(
            self.topic_match(label) for label in (*BOARD_TOPIC.values(), "일반대학원 공지")
        )
        self.timing = bool(TIME_QUERY.search(self.normalized))
        self.fresh_since = (today - timedelta(days=FRESH_DAYS)).isoformat()
        self.today = today.isoformat()

    def years_match(self, title, published, year=None, text=""):
        if not self.years:
            return True
        dates = ({year} if year else set()) | set(map(int, YEAR.findall(title)))
        if not dates:
            dates = set(map(int, YEAR.findall(text))) or set(map(int, YEAR.findall(published or "")))
        return self.years <= dates

    def topic_match(self, text):
        body = compact(text)
        if self.words == ("공지",):
            return "공지" in body or "공식게시물" in body
        return bool(self.words) and all(word in body for word in self.words)

    def score(self, text):
        body = compact(text)
        return sum(min(len(word), 10) for word in self.words if word in body)

    def matches(self, chunk, *, local=False):
        if chunk.section.endswith("게시물 제목·게시일") and not self.list_only:
            return False
        body = _date_body(chunk.text)
        label = _board_topic(chunk.url)
        if not self.topic_match(" ".join((chunk.department, chunk.title, chunk.section, label, body))):
            return False
        if not self.years_match(chunk.title, chunk.published, chunk.academic_year, body):
            return False
        dates = _dates(body) if self.timing or self.dates else set()
        if self.timing and not dates:
            return False
        if self.dates and any(
            not any((month, day) == (event_month, event_day) and (not year or not event_year or event_year == year)
                    for event_year, event_month, event_day in dates)
            for year, month, day in self.dates
        ):
            return False
        return not local or not self.latest or self.fresh_since <= (chunk.published or "") <= self.today


class LiveOfficial:
    def __init__(self, *, sources=None, transport=None, budget=BUDGET, clock=monotonic, today=korea_today):
        self.sources = sources
        self.transport = transport
        self.budget = min(budget, BUDGET)
        self.clock = clock
        self.today = today
        self.cache = {}
        self.host_slots = {}
        self.lock = Lock()
        self.workers = BoundedSemaphore(2)

    def _catalog(self, query):
        try:
            sources = self.sources if self.sources is not None else json.loads(CATALOG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        candidates = {}
        for item in sources:
            url = item["url"]
            if (item["kind"] not in {"page", "directory"} or not official_url(url)
                    or urlsplit(url).password is not None or RESTRICTED_URL.search(url)):
                continue
            code = _parameters(url).get("pCode")
            title = item["title"]
            score = (3 * query.score(title) + query.score(item["area"]))
            if code in ROUTES and ROUTES[code].search(query.normalized):
                score += 5
            # The general notices board is a fallback when a named activity has no direct route.
            if code == "gnotice":
                score += 1
            if YEAR.search(title) and not query.years_match(title, None):
                continue
            if score:
                candidates[url] = (score, Task(url, "page", title))
        return [task for _, task in sorted(candidates.values(), key=lambda item: -item[0])[:PAGE_LIMIT]]

    def _cached(self, url, loader, deadline):
        now = self.clock()
        with self.lock:
            entry = self.cache.get(url)
        if entry and now - entry[0] < TTL:
            return entry[1]
        try:
            value = loader()
        except (httpx.HTTPError, OSError, ValueError):
            value = None
        if monotonic() < deadline:
            with self.lock:
                if len(self.cache) >= 256:
                    expired = [key for key, entry in self.cache.items() if now - entry[0] >= TTL]
                    for key in expired:
                        self.cache.pop(key, None)
                    if len(self.cache) >= 256:
                        self.cache.pop(next(iter(self.cache)))
                self.cache[url] = (self.clock(), value)
        return value

    @staticmethod
    def _read(client, url, deadline, *, robots=False):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return None
        with client.stream("GET", url, timeout=remaining) as response:
            if robots and response.status_code in (404, 410):
                return b""
            if response.is_redirect:
                return None
            response.raise_for_status()
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if mime and mime not in ({"text/plain"} if robots else {"text/html", "application/xhtml+xml", "text/plain"}):
                return None
            data = bytearray()
            for block in response.iter_bytes():
                if monotonic() >= deadline or len(data) + len(block) > MAX_HTML_BYTES:
                    return None
                data.extend(block)
        return bytes(data)

    def _robots(self, client, origin, deadline):
        url = origin + "/robots.txt"

        def load():
            content = self._read(client, url, deadline, robots=True)
            if content is None or content.lstrip().startswith(b"<"):
                return None
            parser = RobotFileParser()
            parser.parse(content.decode("utf-8-sig", errors="replace").splitlines())
            return parser

        return self._cached(url, load, deadline)

    def _page(self, client, task, deadline):
        def load():
            source = urlsplit(task.url)
            origin = f"{source.scheme}://{source.netloc}"
            policy = self._robots(client, origin, deadline)
            if not policy or not policy.can_fetch(AGENT, task.url):
                return None
            rate = policy.request_rate(AGENT)
            interval = max(policy.crawl_delay(AGENT) or 0, rate.seconds / rate.requests if rate and rate.requests else 0)
            with self.lock:
                now = monotonic()
                slot = max(now, self.host_slots.get(origin, now))
                if slot >= deadline:
                    return None
                self.host_slots[origin] = slot + interval
            if slot > now:
                sleep(slot - now)
            return self._read(client, task.url, deadline)

        return self._cached(task.url, load, deadline)

    @staticmethod
    def _details(task, html, discovered, query):
        raw_links = BeautifulSoup(html, "html.parser").select(".board-wrap a[href]")
        verified = {_detail_url(task.url, anchor["href"]) for anchor in raw_links}
        board = _board_topic(task.url)
        return sorted(
            (entry for entry in discovered if entry.kind == "post" and entry.url in verified
             and not FORMS.search(entry.title)
             and (query.words == ("공지",) or query.score(entry.title) or query.topic_match(board))
             and (not entry.published or query.years_match(entry.title, entry.published))),
            key=lambda entry: (query.topic_match(entry.title + " " + board), query.score(entry.title), entry.published or ""),
            reverse=True,
        )

    @staticmethod
    def _notice_metadata(task, html):
        page = BeautifulSoup(html, "html.parser").select_one(".board-view-wrap")
        if page is None:
            return []
        heading = page.select_one("h4, .subject, .ptit")
        stamp = page.select_one(".pdate, .date, time")
        title = (heading.get_text(" ", strip=True) if heading else "") or task.title
        published = (find_date(stamp.get_text(" ", strip=True)) if stamp else None) or task.published
        if not title or not published or PRIVATE.search(title) or FORMS.search(title):
            return []
        return [record(task, title, "본문 텍스트를 확인할 수 없습니다.", published, "공식 게시물 제목·게시일")]

    def _find(self, query, deadline):
        if monotonic() >= deadline:
            return []
        queue, result, visited = self._catalog(query), [], set()
        with httpx.Client(
            follow_redirects=False, trust_env=False, headers={"User-Agent": AGENT},
            event_hooks={"request": [official_request]}, transport=self.transport,
        ) as client:
            while queue and len(visited) < PAGE_LIMIT and monotonic() < deadline:
                task = queue.pop(0)
                if task.url in visited:
                    continue
                visited.add(task.url)
                html = self._page(client, task, deadline)
                if not html or monotonic() >= deadline:
                    continue
                try:
                    rows, discovered, status = inspect_html(task, html)
                    if query.list_only and task.kind == "post" and status == "no_text":
                        rows = self._notice_metadata(task, html)
                    details = self._details(task, html, discovered, query) if discovered and task.kind == "page" else []
                except (ValueError, TypeError, RuntimeError, RecursionError):
                    continue
                result.extend(row for row in rows if not PROTECTED_ATTACHMENT.search(row.text) and query.matches(row))
                # Prefer a matching board detail over a second catalog route.
                queue[:0] = details[:PAGE_LIMIT - len(visited)]
                if result and not query.latest:
                    break
        def rank(chunk):
            published = chunk.published or ""
            return published if query.latest else "", query.score(chunk.title), published

        return sorted(result, key=rank, reverse=True)

    def augment(self, question, chunks, limit=8) -> list[Chunk]:
        deadline = monotonic() + self.budget
        query = _Query(question, self.today())
        if not query.words or limit <= 0 or (query.years and max(query.years) < 2021):
            return chunks
        if not query.list_only and any(query.matches(chunk, local=True) for chunk in chunks[:4]):
            return chunks
        if not self.workers.acquire(blocking=False):
            return chunks
        found = []

        def work():
            try:
                found.extend(self._find(query, deadline))
            except (httpx.HTTPError, OSError, ValueError, TypeError, RuntimeError, RecursionError):
                pass
            finally:
                self.workers.release()

        worker = Thread(target=work, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self.workers.release()
            return chunks
        worker.join(max(0, deadline - monotonic()))
        if monotonic() >= deadline or worker.is_alive() or not found:
            return chunks
        if query.latest and not query.list_only:
            newest_local = max((row.published or "" for row in chunks if query.matches(row)), default="")
            found = [row for row in found if (row.published or "") >= newest_local]
            if not found:
                return chunks
        augmented = []
        seen = set()
        for row in (*found, *chunks):
            identity = (row.url, compact(row.text))
            if identity in seen:
                continue
            seen.add(identity)
            if row in found:
                text = row.title + "\n" + row.text[:1800]
                key = "live-" + sha256((row.id + "\0" + text).encode()).hexdigest()[:24]
                row = replace(row, id=key, text=text, record_id=key,
                              section=f"실시간 공식 자료 · 확인일 {query.today} · {row.section}")
            augmented.append(row)
            if len(augmented) == limit:
                break
        return augmented


_live = LiveOfficial()


def augment(question, chunks, limit=8) -> list[Chunk]:
    return _live.augment(question, chunks, limit)


def notice_listing(question, chunks, today=None):
    today = today or korea_today()
    query = _Query(question, today)
    if not query.list_only:
        return None
    items = []
    seen = set()
    for number, chunk in enumerate(chunks, 1):
        if (chunk.url not in seen and _parameters(chunk.url).get("mode") == "view"
                and query.topic_match(_board_topic(chunk.url)) and query.matches(chunk, local=True)):
            items.append((number, chunk))
            seen.add(chunk.url)
    if not items:
        return None
    live_items = [item for item in items if item[1].id.startswith("live-")]
    if live_items:
        items = live_items
        lines = [f"**공식 게시판에서 확인한 공지** (확인일 {today.isoformat()})"]
    else:
        lines = ["**수집 자료에서 확인한 최근 공지**"]
    items.sort(key=lambda item: item[1].published, reverse=True)
    for _, chunk in items:
        lines.append(f"- {chunk.published} | {chunk.title}")
    if any(chunk.section.endswith("게시물 제목·게시일") for _, chunk in items):
        lines.append("\n일부 게시물은 제목과 게시일을 확인했습니다. 본문은 각 원문에서 확인할 수 있습니다.")
    return "\n".join(lines), tuple(number for number, _ in items)
