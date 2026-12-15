"""Public chat with session-local history and a shared request budget."""

import hashlib
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from threading import BoundedSemaphore

import streamlit as st

from qwen import Answer, answer
from rag import ROOT, Chunk
from silla_ui import MARK, heading

UNAVAILABLE = Answer("unavailable", "지금 답변을 준비할 수 없습니다. 잠시 후 다시 시도해 주세요.")
GENERATION_UNAVAILABLE = Answer("unavailable", "학교 답변 서버에서 답변을 받지 못했습니다.")
RATE_LIMITED = Answer("unavailable", "현재 요청이 많습니다. 잠시 후 다시 질문해 주세요.")


class RequestGate:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        self.slots = BoundedSemaphore(2)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS requests (client BLOB NOT NULL, at REAL NOT NULL)")

    def _consume(self, client: str) -> bool:
        identity = hashlib.sha256(client.encode()).digest()
        now = self.clock()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM requests WHERE at <= ?", (now - 60,))
            total, per_client = db.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN client = ? THEN 1 END) FROM requests", (identity,)
            ).fetchone()
            if per_client >= 6 or total >= 30:
                return False
            db.execute("INSERT INTO requests VALUES (?, ?)", (identity, now))
            return True

    @contextmanager
    def admit(self, client: str) -> Iterator[bool]:
        if not self.slots.acquire(blocking=False):
            yield False
            return
        try:
            yield self._consume(client)
        finally:
            self.slots.release()


def client_ip(proxy_header: str | None, remote: str | None, trust_proxy: bool) -> str:
    candidate = proxy_header if trust_proxy else remote
    if not candidate or "%" in candidate:
        return "anonymous"
    try:
        address = ip_address(candidate.strip())
    except ValueError:
        return "anonymous"
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


@st.cache_resource(show_spinner=False)
def get_gate(directory: Path) -> RequestGate:
    return RequestGate(directory / "visitor_rate.sqlite3")


@st.cache_resource(show_spinner=False)
def get_engine(directory: Path, read_only: bool):
    """Share the backend for the configured data directory."""
    from university import Engine, Warehouse

    return Engine(Warehouse(directory, read_only=read_only))


def respond(question: str) -> tuple[Answer, list[Chunk]]:
    from question_context import prepare_turn
    from turn_retrieval import retrieve_turn
    from university_live import augment

    directory = Path(os.environ.get("SILLA_DATA_DIR") or ROOT / ".cache" / "university").resolve()
    rate_directory = Path(os.environ.get("SILLA_RATE_DIR") or directory).resolve()
    read_only = bool(os.environ.get("SILLA_READ_ONLY"))
    identity = client_ip(
        st.context.headers.get("X-Silla-Client-IP"), st.context.ip_address,
        os.environ.get("SILLA_TRUST_PROXY") == "1",
    )
    try:
        with get_gate(rate_directory).admit(identity) as admitted:
            if not admitted:
                return RATE_LIMITED, []
            query, context = prepare_turn(question, [])
            found = retrieve_turn(get_engine(directory, read_only), query, context)
            chunks = (found.chunks if context and context.get("comparison")
                      else augment(query, found.chunks, limit=found.profile.top_k))
            result = answer(question, chunks, context=context) if context else answer(question, chunks)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return UNAVAILABLE, []
    if result.status == "unavailable":
        if os.environ.get("SILLA_LOCAL_CHAT") == "1" and not read_only:
            return result, chunks
        return GENERATION_UNAVAILABLE, chunks
    return result, chunks


def show_answer(result: Answer, chunks: list[Chunk]) -> None:
    if result.status == "unavailable":
        st.warning(result.text)
        numbers = range(1, len(chunks) + 1)
        if chunks:
            st.caption("검색된 공식 자료")
    elif result.status == "insufficient":
        st.info(result.text)
        return
    else:
        st.text(result.text)
        st.caption("답변 출처")
        numbers = result.citations
    for number in numbers:
        source = chunks[number - 1]
        page = f" · PDF {source.page}쪽" if source.page else ""
        with st.expander(f"[{number}] {source.title}{page}"):
            department = source.department if source.department != "신라대학교" else None
            year = f"적용 학번 {source.academic_year}" if source.academic_year else None
            metadata = " · ".join(filter(None, (department, year, source.published)))
            if metadata:
                st.caption(metadata)
            st.text(source.text)
            st.link_button("공식 원문 열기", source.url)


def main() -> None:
    local_chat = os.environ.get("SILLA_LOCAL_CHAT") == "1" and not os.environ.get("SILLA_READ_ONLY")
    st.set_page_config(
        page_title="신라대학교 공식 자료 안내",
        page_icon=str(MARK),
        initial_sidebar_state="expanded" if local_chat else "collapsed",
        menu_items={"Get Help": None, "Report a Bug": None, "About": None},
    )
    if not local_chat:
        st.html("<style>[data-testid='stMainMenu'], [data-testid='stToolbar'] {display:none}</style>")
    heading("신라대학교 공식 자료 안내")
    if local_chat:
        from app import select_chat
        from chat_store import ChatStore

        chat_directory = Path(os.environ.get("SILLA_DATA_DIR") or ROOT / ".cache")
        store = ChatStore(chat_directory / "chat_history.sqlite3")
        with st.sidebar:
            chat_id = select_chat(store)
        history = store.list_turns(chat_id) if chat_id is not None else []
    else:
        history = st.session_state.setdefault("visitor_turns", [])
    for question, result, chunks in history:
        with st.chat_message("user"):
            st.text(question)
        with st.chat_message("assistant"):
            show_answer(result, chunks)

    question = st.chat_input("질문을 입력하세요", max_chars=1000)
    if not question or not question.strip():
        return
    question = question.strip()
    with st.chat_message("user"):
        st.text(question)
    with st.chat_message("assistant"):
        with st.spinner("답변 작성 중"):
            result, chunks = respond(question)
        if local_chat:
            if chat_id is None:
                chat_id = store.create_chat()
                st.session_state["chat_selection"] = chat_id
            if store.append_turn(chat_id, question, result, chunks):
                st.rerun()
            st.warning("채팅이 삭제되어 이 질문과 답변을 저장하지 못했습니다.")
        else:
            history.append((question, result, chunks))
        show_answer(result, chunks)


if __name__ == "__main__":
    main()
