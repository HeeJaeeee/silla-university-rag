"""Private Streamlit entry point for the official source warehouse."""

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from threading import Lock
from zipfile import BadZipFile, ZipFile

import streamlit as st
from httpx import HTTPError

from public_accounts import Accounts, Rejected
from silla_ui import MARK, heading

SESSION_SECONDS = 30 * 60
PAGE_SIZE = 25
WAREHOUSE_ERRORS = (HTTPError, OSError, RuntimeError, sqlite3.Error)


class LoginGate:
    def __init__(self) -> None:
        self.lock = Lock()
        self.failures = 0
        self.retry_at = 0.0

    def check(self, pin: str, expected: str, *, now: float) -> tuple[bool, int]:
        with self.lock:
            if now < self.retry_at:
                return False, math.ceil(self.retry_at - now)
            if len(pin) == 4 and pin.isascii() and pin.isdigit():
                digest = hashlib.sha256(pin.encode()).hexdigest()
                if hmac.compare_digest(digest, expected):
                    self.failures = 0
                    self.retry_at = 0.0
                    return True, 0
            self.failures = min(self.failures + 1, 6)
            delay = min(2 ** self.failures, 60)
            self.retry_at = now + delay
            return False, delay


@st.cache_resource(show_spinner=False)
def login_gate() -> LoginGate:
    return LoginGate()


def require_login() -> bool:
    expected = os.environ.get("SILLA_ADMIN_HASH", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        st.error("관리자 인증 설정을 확인해 주세요.")
        return False

    now = time.monotonic()
    if st.session_state.get("admin_until", 0.0) > now:
        return True
    st.session_state.pop("admin_until", None)

    with st.form("admin_login_form", clear_on_submit=True):
        pin = st.text_input("관리자 PIN", type="password", max_chars=4, key="admin_pin")
        submit = st.form_submit_button("로그인", key="admin_login", type="primary")
    if submit:
        accepted, wait = login_gate().check(pin, expected, now=now)
        if accepted:
            st.session_state["admin_until"] = now + SESSION_SECONDS
            st.rerun()
        st.warning(f"로그인할 수 없습니다. {wait}초 후 다시 시도해 주세요.")
    return False


def apply_change(action, message: str) -> None:
    try:
        action()
    except ValueError as error:
        st.error(str(error))
    except WAREHOUSE_ERRORS:
        st.error("작업을 완료하지 못했습니다. 자료 수집 상태와 저장소를 확인해 주세요.")
    else:
        st.session_state["admin_notice"] = message
        st.rerun()


def edit_record(store, row: dict) -> None:
    record_id = row.get("id")
    with st.form(f"source_record_{record_id or 'new'}"):
        title = st.text_input("제목", value=row.get("title") or "", max_chars=300)
        text = st.text_area("근거 본문", value=row.get("text") or "", height=180, max_chars=30_000)
        url = st.text_input("공식 원문 주소", value=row.get("url") or "", placeholder="https://…")
        with st.expander("자료 정보", expanded=bool(record_id)):
            department = st.text_input("학과", value=row.get("department") or "")
            left, right = st.columns(2)
            with left:
                academic_year = st.number_input(
                    "적용 학번", min_value=1900, max_value=2200, value=row.get("academic_year"), step=1
                )
            with right:
                page = st.number_input("PDF 쪽", min_value=1, value=row.get("page"), step=1)
            published = st.text_input("게시일", value=row.get("published") or "", placeholder="YYYY-MM-DD")
            section = st.text_input("항목", value=row.get("section") or "")

        if st.form_submit_button("자료 저장", type="primary"):
            values = dict(
                id=record_id, title=title, text=text, url=url, department=department,
                academic_year=academic_year, page=page, published=published, section=section,
            )
            apply_change(lambda: store.edit(values), "자료를 저장했습니다.")

    if record_id:
        if row["deleted"] and st.button("자료 복원", key=f"restore_{record_id}"):
            apply_change(lambda: store.restore(record_id), "자료를 복원했습니다.")
        if not row["deleted"] and st.button("자료 비활성화", key=f"deactivate_{record_id}"):
            apply_change(lambda: store.deactivate(record_id), "자료를 비활성화했습니다.")


def show_records(store) -> None:
    query = st.text_input("자료 검색", key="record_query")
    if st.session_state.get("last_record_query") != query:
        st.session_state["last_record_query"] = query
        st.session_state["record_offset"] = 0
    offset = st.session_state.get("record_offset", 0)
    rows = store.records(query.strip(), limit=PAGE_SIZE + 1, offset=offset)
    previous, next_page = st.columns(2)
    if previous.button("이전 목록", disabled=offset == 0):
        st.session_state["record_offset"] = max(0, offset - PAGE_SIZE)
        st.rerun()
    if next_page.button("다음 목록", disabled=len(rows) <= PAGE_SIZE):
        st.session_state["record_offset"] = offset + PAGE_SIZE
        st.rerun()

    records = {row["id"]: row for row in rows[:PAGE_SIZE]}
    if not rows and query.strip():
        st.caption("일치하는 자료가 없습니다.")
    labels = {"": "새 자료 추가"}
    for record_id, row in records.items():
        status = "비활성 · " if row["deleted"] else ""
        labels[record_id] = f"{status}{row['title']} · {row['department']} · {record_id}"
    options = list(labels)
    previous = st.session_state.get("record_selection", "")
    selected = st.selectbox("편집할 자료", options, index=options.index(previous) if previous in labels else 0,
                            format_func=labels.get)
    st.session_state["record_selection"] = selected
    edit_record(store, records.get(selected, {}))


def show_publication(store, state: dict) -> None:
    from university import Profile

    presets = [Profile(*choice) for choice in product((4, 8), (192, 384), ("rank", "ends"))]
    orders = {"rank": "검색 순위순", "ends": "주요 근거를 양끝에 배치"}
    with st.form("search_profile"):
        profile = st.selectbox(
            "검색 프리셋", presets, index=presets.index(Profile(**state["profile"])),
            format_func=lambda p: f"근거 {p.top_k}개 · {p.chunk_size}토큰 · {orders[p.order]}",
        )
        if st.form_submit_button("프리셋 저장"):
            apply_change(lambda: store.set_profile(profile), "검색 프리셋을 적용했습니다.")

    if st.button("변경 사항 게시", type="primary"):
        with st.spinner("자료를 검증하고 새 검색 버전을 게시하고 있습니다."):
            from tools.refresh_university import publish_checked

            apply_change(lambda: publish_checked(store), "새 검색 버전을 게시했습니다.")
    if st.button("공식 자료 다시 수집 및 게시"):
        with st.spinner("공식 자료를 다시 수집하고 검증하고 있습니다."):
            from tools.refresh_university import publish_checked

            apply_change(lambda: publish_checked(store, collect=True), "공식 자료를 다시 수집해 게시했습니다.")
    if st.button("이전 버전으로 복원", disabled=not state["previous"]):
        apply_change(store.rollback, "이전 검색 버전으로 복원했습니다.")
    if state["revision"] and st.checkbox("공식 출처 수집 현황 표시"):
        show_collection_census(store.directory, state["revision"], state["profile"]["chunk_size"])
        show_ocr_review(store)


def show_ocr_review(store):
    from benchmarking import checkpoint
    from university import official_url

    work = store.directory / "refresh"
    report = work / "last-evaluation.json"
    if not report.is_file():
        return
    receipt_file = work / "ocr-receipts.json"
    try:
        receipts = json.loads(receipt_file.read_bytes()) if receipt_file.is_file() else {}
        candidates = {row["url"]: row for row in json.loads(report.read_bytes()).get("ocr_review", [])
                      if official_url(row["url"]) and receipts.get(row["url"]) != row["ocr_hash"]}
    except (OSError, ValueError):
        return
    if not candidates:
        return
    with st.expander("OCR 원문 대조"):
        url = st.selectbox("검토 자료", tuple(candidates), format_func=lambda value: candidates[value]["entity"])
        entry = candidates[url]
        st.link_button("공식 원문 열기", url)
        excerpts = entry.get("excerpts", [])
        if excerpts:
            st.text_area("추출한 자료", "\n\n".join(
                (f"PDF {row['page']}쪽\n" if row["page"] else "") + row["text"] for row in excerpts),
                height=200, disabled=True)
        if st.button("원문 대조 완료", key="approve_ocr_source", disabled=not excerpts):
            def save():
                with store.writer("ocr-review.lock"):
                    current = json.loads(receipt_file.read_bytes()) if receipt_file.is_file() else {}
                    checkpoint(receipt_file, {**current, url: entry["ocr_hash"]})
            apply_change(save, "이번 판본의 원문 대조를 기록했습니다.")


@st.cache_data(show_spinner=False, max_entries=4)
def published_census(directory, revision, chunk_size):
    from rag import INDEX_FILE
    from tools.coverage_matrix import measure_coverage

    root = directory / "revisions" / revision
    manifest = json.loads((root / "manifest.json").read_bytes())
    with ZipFile(root / str(chunk_size) / INDEX_FILE) as archive, archive.open("chunks.jsonl") as chunks:
        return measure_coverage(manifest["coverage"], (json.loads(line) for line in chunks))


def show_collection_census(directory, revision, chunk_size):
    evaluation = directory / "refresh" / "last-evaluation.json"
    candidate = {}
    if evaluation.is_file():
        try:
            candidate = json.loads(evaluation.read_bytes())
        except (OSError, ValueError):
            st.caption("최근 후보 검증 보고서를 열 수 없습니다.")
    selection = "게시 색인"
    if candidate.get("coverage_matrix"):
        selection = st.radio("확인 대상", ("게시 색인", "최근 검증 후보"), horizontal=True)
    if selection == "최근 검증 후보":
        report = candidate["coverage_matrix"]
        st.caption(f"후보 버전 {candidate['revision']} · 게시 검증 {'통과' if candidate['passed'] else '보류'}")
    else:
        try:
            report = published_census(directory, revision, chunk_size)
        except (OSError, ValueError, BadZipFile):
            st.warning("게시 색인의 자료 범위표를 확인할 수 없습니다.")
            return
    routes = report["routes"]
    st.caption(f"등록 경로 {routes['count']:,}곳 · 처리 {routes['processed']:,}곳 · 접근 제한 {routes['restricted']:,}곳")
    st.dataframe(
        [{"분야": area, "필수": facts["required"], "검증": facts["verified"],
          "누락·검토": facts["required"] - facts["verified"], "검증률": f"{facts['coverage']:.1%}",
          "기준": "통과" if facts["passed"] else "미충족"} for area, facts in report["areas"].items()],
        hide_index=True,
    )
    labels = {"verified": "검증 완료", "missing": "미발견", "queued": "수집 대기", "extract_failed": "추출 실패",
              "needs_review": "원본 검토 필요", "restricted": "접근 제한", "wrong_scope": "기간·조건 불일치"}
    area = st.selectbox("확인 분야", ("전체", *report["areas"]))
    missing_only = st.checkbox("누락·검토 항목만 표시", value=True)
    cells = []
    for row in report["cells"]:
        if (area != "전체" and row["area"] != area) or (missing_only and row["status"] == "verified"):
            continue
        period = str(row.get("year") or "상시")
        if semester := row.get("semester"):
            period += f"년 {semester}학기"
        cells.append(
            {"분야": row["area"], "주제": row["topic"], "적용 기간": period, "대상": row["audience"],
             "확인 항목": row["facet"], "상태": labels[row["status"]],
             "공식 원문": " · ".join(row["matched_urls"][:3] or row["sources"])}
        )
    if cells:
        st.dataframe(cells, hide_index=True)
    else:
        st.caption("현재 조건에 표시할 항목이 없습니다.")
    with st.expander("등록 출처별 수집 상태"):
        st.dataframe(
            [{"분야": row["area"], "출처": row["title"], "처리": "예" if row["processed"] else "대기",
              "수집 상태": ("접근 제한" if row["restricted"] else
                            labels.get(row["status"], row["status"])), "원문": row["url"]}
             for row in routes["entries"] if area == "전체" or row["area"] == area],
            hide_index=True,
        )


def member_action(action, message):
    try:
        action()
    except Rejected as error:
        st.warning(str(error))
    except (OSError, sqlite3.Error):
        st.error("회원 상태를 저장하지 못했습니다.")
    else:
        st.session_state["admin_notice"] = message
        st.rerun()


def local_date(value):
    if not value:
        return "—"
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")


def show_members() -> None:
    local_db = Path(__file__).resolve().parent / ".cache" / "public_accounts.sqlite3"
    configured_db = os.environ.get("SILLA_ACCOUNTS_DB")
    if not configured_db:
        st.info("로컬 회원 저장소입니다. 운영 회원을 보려면 바탕화면 Silla RAG Admin을 실행하세요.")
    if origin := os.environ.get("SILLA_PUBLIC_ORIGIN", "").strip():
        st.link_button("공개 사이트에서 가입 신청", origin)
    try:
        store = Accounts(Path(configured_db or local_db))
        rows = store.list_members()
    except (OSError, sqlite3.Error):
        st.error("회원 저장소를 열 수 없습니다.")
        return

    statuses = {"all": "전체", "pending": "승인 대기", "approved": "이용 중", "rejected": "반려", "disabled": "이용 정지"}
    members = [r | {"state": "disabled" if r["status"] == "approved" and r["disabled"] else r["status"]}
               for r in rows if r["role"] == "member"]
    status = st.selectbox("회원 상태", statuses, format_func=lambda key: statuses[key])
    query = st.text_input("아이디 검색", max_chars=32).strip().lower()
    filtered = [r for r in members if (status == "all" or r["state"] == status) and query in r["username"]]
    if not filtered:
        st.caption("해당하는 회원이 없습니다.")
        return
    st.caption(f"{len(filtered):,}명")
    options = {r["id"]: r for r in filtered}
    selected = st.selectbox("회원", options, format_func=lambda key: f"{options[key]['username']} · {statuses[options[key]['state']]}")
    row = options[selected]
    status = row["state"]
    st.write(f"신청 {local_date(row['createdAt'])} · 심사 {local_date(row.get('reviewedAt'))}")
    if status == "pending":
        approve, reject = st.columns(2)
        if approve.button("가입 승인", type="primary"):
            member_action(lambda: store.review_member(selected, True), "가입을 승인했습니다.")
        if reject.button("신청 반려"):
            member_action(lambda: store.review_member(selected, False), "가입 신청을 반려했습니다.")
    elif status in ("approved", "disabled"):
        disable = status == "approved"
        if st.button("이용 정지" if disable else "정지 해제"):
            member_action(lambda: store.set_disabled(selected, disable),
                          "이용을 정지했습니다." if disable else "이용 정지를 해제했습니다.")


def main() -> None:
    st.set_page_config(page_title="공식 자료 관리", page_icon=str(MARK))
    heading("공식 자료 관리")
    if not require_login():
        return

    if st.button("로그아웃", key="admin_logout"):
        st.session_state.pop("admin_until", None)
        st.rerun()
    if notice := st.session_state.pop("admin_notice", None):
        st.success(notice)

    if st.sidebar.radio("관리 메뉴", ("RAG 자료", "회원 관리")) == "회원 관리":
        show_members()
        return

    from university import Warehouse

    try:
        store = Warehouse()
        state = store.state()
        revision = state["revision"] or "게시 전"
        previous = state["previous"] or "없음"
        st.caption(f"현재 버전 {revision} · 이전 버전 {previous} · 게시 대기 {state['pending']}건")
        records, publication = st.tabs(["자료 편집", "검색 설정과 게시"])
        with records:
            show_records(store)
        with publication:
            show_publication(store, state)
    except (ValueError, *WAREHOUSE_ERRORS):
        st.error("관리 저장소를 열 수 없습니다.")


if __name__ == "__main__":
    main()
