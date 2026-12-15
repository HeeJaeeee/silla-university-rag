"""Loopback HTTP entry point for the local Silla conversation workspace."""

from argparse import ArgumentParser
from dataclasses import asdict
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from threading import BoundedSemaphore, Timer
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser

import httpx

from desk_store import Conflict, DeskStore
from qwen import Answer, MODEL, answer
from question_context import prepare_turn, valid_history
from rag import ROOT
from university import Engine, Warehouse, official_url

ASSETS = {
    "/": ("desk/index.html", "text/html; charset=utf-8"),
    "/desk.css": ("desk/style.css", "text/css; charset=utf-8"),
    "/desk.js": ("desk/app.js", "text/javascript; charset=utf-8"),
    "/mark.png": ("assets/silla-mark.png", "image/png"),
    "/nanum.woff2": ("assets/nanum-square-neo.woff2", "font/woff2"),
    "/nanum-bold.woff2": ("assets/nanum-square-neo-bold.woff2", "font/woff2"),
}
BUSY = BoundedSemaphore(2)


def endpoint(settings):
    name = "SILLA_QWEN_ON_CAMPUS_URL" if settings["network"] == "on" else "SILLA_QWEN_OFF_CAMPUS_URL"
    return os.environ.get(name, "").strip() or os.environ.get("SILLA_QWEN_BASE_URL", "").strip()


@lru_cache(maxsize=1)
def engine(directory):
    return Engine(Warehouse(directory, read_only=True))


def generate(question, past, settings):
    from turn_retrieval import retrieve_turn
    from university_live import augment

    question = question.strip()
    if not question or len(question) > 2000:
        raise ValueError("질문을 1~2,000자로 입력해 주세요.")
    query, context = prepare_turn(question, past if settings["context"] else [])
    if context and context.get("missing_reference"):
        return {"id": uuid4().hex, "question": question, "status": "insufficient",
                "text": "현재 대화에서 가리킨 이전 질문을 확인할 수 없습니다. 이어서 묻고 싶은 주제를 적어 주세요.",
                "citations": (), "sources": []}
    if not BUSY.acquire(blocking=False):
        raise Conflict("답변을 생성 중입니다. 잠시 후 다시 시도해 주세요.")
    try:
        directory = Path(os.environ.get("SILLA_DATA_DIR") or ROOT / ".cache" / "university")
        found = retrieve_turn(engine(directory), query, context)
        chunks = (found.chunks if context and context.get("comparison")
                  else augment(query, found.chunks, limit=found.profile.top_k))
        if settings["mode"] == "search":
            result = Answer("unavailable", "검색된 공식 자료")
        else:
            style = {"brief": "핵심만 짧게 답하세요.", "detailed": "공식 자료에서 확인 가능한 조건과 세부 사항을 함께 설명하세요."}
            instructions = "\n".join(filter(None, (style.get(settings["style"]), settings["instructions"])))
            result = answer(question, chunks, base_url=endpoint(settings), context=context, instructions=instructions)
        return {"id": uuid4().hex, "question": question, "status": result.status,
                "text": result.text, "citations": result.citations, "sources": [asdict(c) for c in chunks]}
    finally:
        BUSY.release()


def validated_turn(data):
    if not isinstance(data, dict):
        raise ValueError("저장할 답변이 없습니다.")
    question, text = data.get("question"), data.get("text")
    status, citations, sources = data.get("status"), data.get("citations"), data.get("sources")
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000 or not isinstance(text, str):
        raise ValueError("답변 형식을 확인해 주세요.")
    if (status not in ("answered", "insufficient", "unavailable") or not isinstance(citations, list)
            or not isinstance(sources, list) or len(sources) > 8
            or any(not isinstance(s, dict) or not official_url(str(s.get("url"))) for s in sources)
            or any(type(n) is not int or not 1 <= n <= len(sources) for n in citations)):
        raise ValueError("답변 출처를 확인해 주세요.")
    return {"id": uuid4().hex, "question": question.strip(), "text": text[:30_000],
            "status": status, "citations": citations, "sources": sources}


class DeskHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def safe_host(self):
        return self.headers.get("Host") in {
            f"{self.server.server_address[0]}:{self.server.server_port}", f"localhost:{self.server.server_port}"
        }

    def respond(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reply(self, data, status=200):
        self.respond(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if not self.safe_host() or self.headers.get("Sec-Fetch-Site") == "cross-site" and self.path.startswith("/api/"):
            return self.reply({"error": "로컬 앱에서 열어 주세요."}, 403)
        url = urlsplit(self.path)
        store = self.server.store
        if url.path == "/_stcore/health":
            return self.respond(200, b"ok", "text/plain")
        if url.path in ASSETS:
            file, mime = ASSETS[url.path]
            try:
                return self.respond(200, (ROOT / file).read_bytes(), mime)
            except OSError:
                return self.reply({"error": "파일을 찾을 수 없습니다."}, 404)
        try:
            if url.path == "/api/bootstrap":
                return self.reply(store.index() | {"preferences": store.settings(), "model": MODEL})
            if url.path == "/api/search":
                term = parse_qs(url.query).get("q", [""])[0].strip()[:150]
                return self.reply(store.index(term))
            if url.path == "/api/export":
                return self.reply(store.export())
            if url.path.startswith("/api/chat/"):
                return self.reply(store.chat(url.path.rsplit("/", 1)[-1]))
            self.reply({"error": "주소를 확인해 주세요."}, 404)
        except LookupError as exc:
            self.reply({"error": str(exc)}, 404)
        except sqlite3.Error:
            self.reply({"error": "대화 기록을 읽지 못했습니다. 잠시 후 다시 시도해 주세요."}, 503)

    def do_POST(self):
        host = self.headers.get("Host")
        if (not self.safe_host() or self.headers.get("Origin") != f"http://{host}"
                or self.headers.get_content_type() != "application/json"):
            return self.reply({"error": "로컬 앱에서 실행해 주세요."}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 200_000:
                return self.reply({"error": "요청 크기를 확인해 주세요."}, 413)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("요청 형식을 확인해 주세요.")
            self.reply(self.action(data))
        except LookupError as exc:
            self.reply({"error": str(exc)}, 404)
        except Conflict as exc:
            self.reply({"error": str(exc)}, 409)
        except sqlite3.IntegrityError:
            self.reply({"error": "선택한 대화나 프로젝트를 확인해 주세요."}, 400)
        except (ValueError, TypeError, KeyError) as exc:
            message = str(exc) if type(exc) is ValueError else "요청을 확인해 주세요."
            self.reply({"error": message}, 400)
        except (OSError, RuntimeError, sqlite3.Error):
            self.reply({"error": "자료를 처리하지 못했습니다. 잠시 후 다시 시도해 주세요."}, 503)

    def action(self, data):
        store = self.server.store
        path = self.path
        if path == "/api/generate":
            question = data.get("question")
            past = data.get("past", [])
            if not isinstance(question, str) or not valid_history(past):
                raise ValueError("질문 형식을 확인해 주세요.")
            return generate(question, past, store.settings())
        if path == "/api/new":
            return {"id": store.create(data.get("project"))}
        if path == "/api/branch":
            return {"id": store.branch(data["id"], data["at"])}
        if path == "/api/chat":
            store.change_chat(data["id"], data["action"], data.get("value"))
            return {"ok": True}
        if path == "/api/edit":
            action = data["action"]
            turn = validated_turn(data.get("turn")) if action in ("append", "retry", "edit") else None
            return store.edit(data["id"], data["version"], action, data.get("at"), turn)
        if path == "/api/settings":
            return store.save_settings(data)
        if path == "/api/collect":
            store.collect(data["action"])
            return {"ok": True}
        if path == "/api/project":
            return {"id": store.project(data["action"], data.get("title", ""), data.get("id"))}
        if path == "/api/connection":
            key = os.environ.get("SILLA_QWEN_API_KEY", "").strip()
            if not endpoint(store.settings()):
                return {"message": "답변 서버 주소가 설정되지 않았습니다."}
            if not key:
                return {"message": "학교 API 키가 설정되지 않았습니다."}
            try:
                with httpx.Client(timeout=8, trust_env=False) as client:
                    response = client.get(endpoint(store.settings()).rstrip("/") + "/models",
                                          headers={"Authorization": f"Bearer {key}"})
                message = "학교 API 인증 성공" if response.is_success else f"학교 API 응답 HTTP {response.status_code}"
            except httpx.HTTPError:
                message = "학교 API에 연결할 수 없습니다."
            return {"message": message}
        raise LookupError("주소를 확인해 주세요.")


def main():
    parser = ArgumentParser()
    parser.add_argument("--port", type=int, default=8503)
    parser.add_argument("--history", type=Path, default=ROOT / ".cache" / "chat_history.sqlite3")
    args = parser.parse_args()
    os.environ["SILLA_LOCAL_CHAT"] = "1"
    with ThreadingHTTPServer(("localhost", args.port), DeskHandler) as server:
        server.store = DeskStore(args.history)
        url = f"http://localhost:{args.port}/"
        print(url, flush=True)
        if os.environ.get("STREAMLIT_SERVER_HEADLESS", "").lower() != "true":
            opener = Timer(0.3, webbrowser.open, args=(url,))
            opener.daemon = True
            opener.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
