"""Streamlit chat interface for the university document index."""

from pathlib import Path

import streamlit as st
from httpx import HTTPError

from chat_store import ChatStore
from qwen import Answer, answer
from rag import INDEX_DIR, INDEX_FILE, ROOT, Chunk, Retriever
from silla_ui import MARK, heading


@st.cache_resource(show_spinner=False, max_entries=1)
def load_retriever(directory: Path, archive_mtime_ns: int) -> Retriever:
    """Cache the retriever for the current archive modification time."""
    return Retriever.load(directory)


def select_chat(store: ChatStore) -> int | None:
    st.header("채팅")
    if st.button("새 채팅", key="new_chat"):
        st.session_state["chat_selection"] = store.create_chat()

    chats = store.list_chats()
    if not chats:
        return None

    labels = chats
    if len(set(chats.values())) != len(chats):
        labels = {chat_id: f"#{chat_id} · {title}" for chat_id, title in chats.items()}
    chat_ids = list(chats)
    previous = st.session_state.get("chat_selection")
    selected_index = chat_ids.index(previous) if previous in chats else 0
    menu_key = f"chat_menu_{hash(tuple(chats.items()))}"
    chat_id = st.selectbox(
        "채팅 선택", chat_ids, index=selected_index, format_func=labels.__getitem__, key=menu_key,
    )
    st.session_state["chat_selection"] = chat_id

    with st.expander("채팅 관리"):
        with st.form(f"rename_chat_{chat_id}", border=False):
            title = st.text_input("채팅 이름", value=chats[chat_id], max_chars=80)
            if st.form_submit_button("이름 저장"):
                title = title.strip()
                if title:
                    store.rename_chat(chat_id, title)
                    st.rerun()
                st.warning("채팅 이름을 입력해 주세요.")

        confirmed = st.checkbox("이 채팅 기록을 삭제합니다", key=f"confirm_delete_{chat_id}")
        if st.button("채팅 삭제", key=f"delete_chat_{chat_id}", disabled=not confirmed) and confirmed:
            store.delete_chat(chat_id)
            st.rerun()

    return chat_id


def render_source_refresh() -> None:
    with st.expander("공식 자료 수집"):
        if not st.button("공식 자료 다시 수집", key="refresh_sources"):
            return

        from build_index import rebuild

        try:
            with st.spinner("공식 자료를 다시 수집하고 검색 색인을 검증하고 있습니다."):
                refreshed = rebuild(refresh=True)
        except (HTTPError, OSError, RuntimeError, ValueError):
            refreshed = False

        if refreshed:
            st.success("공식 자료를 다시 수집하고 검색 색인을 갱신했습니다.")
        elif (INDEX_DIR / INDEX_FILE).is_file():
            st.warning("공식 자료를 갱신하지 못했습니다. 기존 검색 색인을 유지합니다.")
        else:
            st.warning("공식 자료를 갱신하지 못했습니다. 사용 가능한 검색 색인이 없습니다.")


def render_answer(result: Answer, chunks: list[Chunk]) -> None:
    if result.status == "insufficient":
        st.info(result.text)
        return

    if result.status == "answered":
        st.text(result.text)
        st.caption("답변 근거")
        sources = [(number, chunks[number - 1]) for number in result.citations]
    else:
        st.warning(result.text)
        if not chunks:
            return
        st.caption("검색된 자료")
        sources = list(enumerate(chunks, 1))

    for number, chunk in sources:
        page = f" · PDF {chunk.page}쪽" if chunk.page is not None else ""
        with st.expander(f"[{number}] {chunk.title}{page}"):
            year = f"{chunk.academic_year}학년도" if chunk.academic_year is not None else "적용 학번 미표기"
            metadata = [chunk.department, year]
            if chunk.section and chunk.section != chunk.title:
                metadata.append(chunk.section)
            if chunk.published:
                metadata.append(chunk.published)
            st.caption(" · ".join(metadata))
            st.text(chunk.text)
            st.link_button("공식 PDF 다운로드" if chunk.page is not None else "공식 원문 열기", chunk.url)


def main() -> None:
    st.set_page_config(page_title="신라대학교 글로벌공과대학 자료 검색", page_icon=str(MARK))
    heading("신라대학교 글로벌공과대학")

    store = ChatStore(ROOT / ".cache" / "chat_history.sqlite3")
    with st.sidebar:
        chat_id = select_chat(store)
        render_source_refresh()

    history = store.list_turns(chat_id) if chat_id is not None else []
    for question, result, chunks in history:
        with st.chat_message("user"):
            st.text(question)
        with st.chat_message("assistant"):
            render_answer(result, chunks)

    question = st.chat_input("질문을 입력하세요", max_chars=1000)
    if question is None or not question.strip():
        return
    question = question.strip()

    with st.chat_message("user"):
        st.text(question)
    with st.chat_message("assistant"):
        with st.spinner("공식 자료를 검색하고 답변을 준비하고 있습니다."):
            try:
                archive_mtime_ns = (INDEX_DIR / INDEX_FILE).stat().st_mtime_ns
                chunks = load_retriever(INDEX_DIR, archive_mtime_ns).search(question)
            except (OSError, RuntimeError, ValueError):
                chunks = []
                result = Answer("unavailable", "검색 자료를 불러올 수 없습니다. 검색 색인을 확인해 주세요.")
            else:
                result = answer(question, chunks)
        if chat_id is None:
            chat_id = store.create_chat()
            st.session_state["chat_selection"] = chat_id
        if store.append_turn(chat_id, question, result, chunks):
            st.rerun()

        render_answer(result, chunks)
        st.warning("채팅이 삭제되어 이 질문과 답변을 저장하지 못했습니다.")


if __name__ == "__main__":
    main()
