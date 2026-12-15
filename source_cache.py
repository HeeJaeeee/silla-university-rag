"""학교 공식 사이트 수집 제한과 활성 자료 스냅샷."""

import tempfile
from pathlib import Path

import httpx

from rag import ROOT

CACHE_ROOT = ROOT / ".cache"
SNAPSHOTS = CACHE_ROOT / "official-sources"
ACTIVE = CACHE_ROOT / "official-source-cache.txt"


def official_request(request: httpx.Request):
    url = request.url
    host = url.host.lower().rstrip(".")
    school_host = host == "silla.ac.kr" or host.endswith(".silla.ac.kr")
    if url.scheme != "https" or not school_host or url.port not in (None, 443):
        raise ValueError(f"신라대학교 공식 HTTPS 자료 URL만 수집합니다: {url}")


def source_dir(*, refresh: bool):
    if refresh:
        SNAPSHOTS.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(dir=SNAPSHOTS, prefix="crawl-"))
    if ACTIVE.is_file():
        name = ACTIVE.read_text(encoding="utf-8").strip()
        candidate = SNAPSHOTS / name
        if candidate.parent == SNAPSHOTS and name.startswith("crawl-") and candidate.is_dir():
            return candidate
    return CACHE_ROOT


def activate(cache: Path):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=CACHE_ROOT, prefix="sources-", delete=False
    ) as file:
        pending = Path(file.name)
        file.write(cache.name + "\n")
    pending.replace(ACTIVE)
