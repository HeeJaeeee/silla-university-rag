"""Public Silla chat API. Run on loopback behind the HTTPS virtual host."""

from argparse import ArgumentParser
from dataclasses import asdict
from functools import lru_cache
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from public_accounts import Accounts, GUEST_LIMIT, Rejected, SESSION_SECONDS, network_id
from question_context import prepare_turn, valid_history

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)
STATIC = {
    "/": ("desk/index.html", "text/html; charset=utf-8"),
    "/desk.css": ("desk/style.css", "text/css; charset=utf-8"),
    "/desk.js": ("desk/app.js", "text/javascript; charset=utf-8"),
    "/fingerprint.js": ("public_web/fingerprint.js", "text/javascript; charset=utf-8"),
    "/mark.png": ("assets/silla-mark.png", "image/png"),
    "/nanum.woff2": ("assets/nanum-square-neo.woff2", "font/woff2"),
    "/nanum-bold.woff2": ("assets/nanum-square-neo-bold.woff2", "font/woff2"),
}


@lru_cache(maxsize=1)
def retrieval_engine():
    from university import Engine, Warehouse
    directory = Path(os.environ.get("SILLA_DATA_DIR") or ROOT / ".cache" / "university").resolve()
    return Engine(Warehouse(directory, read_only=True))


def generate(question, previous):
    from qwen import answer
    from turn_retrieval import retrieve_turn
    from university import official_url
    from university_live import augment

    query, context = prepare_turn(question, previous)
    if context and context.get("missing_reference"):
        return {
            "status": "insufficient",
            "text": "이 대화에서 찾을 수 없는 이전 답변입니다. 이어서 물어볼 질문이나 답변 내용을 알려 주세요.",
            "citations": [],
            "sources": [],
        }
    result = retrieve_turn(retrieval_engine(), query, context)
    chunks = result.chunks
    if not (context and context.get("comparison")):
        chunks = [chunk for chunk in chunks if official_url(chunk.url)]
        chunks = augment(query, chunks, limit=result.profile.top_k)
    result = answer(question, chunks, context=context)
    message = "학교 답변 서버에서 답변을 받지 못했습니다." if result.status == "unavailable" else result.text
    return {"status": result.status, "text": message, "citations": result.citations,
            "sources": [asdict(chunk) for chunk in chunks]}


class PublicServer(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, port, accounts, origin, generator=generate, *, dev=False):
        self.accounts, self.generate = accounts, generator
        self.origin = origin
        self.host = urlsplit(origin).netloc
        self.secure = not dev
        prefix = "__Host-" if self.secure else ""
        self.session_cookie, self.guest_cookie = prefix + "silla_session", prefix + "silla_guest"
        self.question_slots, self.auth_slots = BoundedSemaphore(2), BoundedSemaphore(2)
        super().__init__(("localhost", port), PublicHandler)


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "SillaRAG"
    sys_version = ""

    def setup(self):
        self.request.settimeout(12)
        super().setup()

    def log_message(self, *_args):
        pass

    def send(self, status, data, mime="application/json; charset=utf-8", cookie=None):
        content = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if status == 429 and isinstance(data, dict) and data.get("code") != "guest_limit":
            self.send_header("Retry-After", "60")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def error(self, exc):
        body = {"code": exc.code, "error": str(exc)}
        if exc.remaining is not None:
            body["remaining"] = exc.remaining
        self.send(exc.status, body)

    def cookie(self, name, value, max_age):
        secure = "; Secure" if self.server.secure else ""
        return f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def identity(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            cookies.clear()
        def get(name):
            item = cookies.get(name)
            return item.value if item else None
        token = get(self.server.session_cookie)
        return self.server.accounts.session(token), token, get(self.server.guest_cookie)

    def network(self):
        if self.server.secure:
            addresses = self.headers.get_all("X-Silla-Client-IP", [])
            value = addresses[0] if len(addresses) == 1 else None
        else:
            value = self.client_address[0]
        network = network_id(value)
        if not network:
            raise Rejected(403, "invalid_network", "접속 정보를 확인할 수 없습니다.")
        return network

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/healthz", "/_stcore/health") and self.headers.get("Host") in (
                self.server.host, f"{self.server.server_address[0]}:{self.server.server_port}"):
            return self.send(200, b"ok", "text/plain; charset=utf-8")
        if self.headers.get("Host") != self.server.host:
            return self.error(Rejected(403, "invalid_host", "서비스 주소를 확인해 주세요."))
        try:
            if path in STATIC:
                file, mime = STATIC[path]
                body = (ROOT / file).read_bytes()
                if path == "/desk.js":
                    body = (ROOT / "public_web" / "desk_adapter.js").read_bytes() + b"\n" + body
                return self.send(200, body, mime)
            if path == "/api/session":
                if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                    return self.error(Rejected(403, "invalid_origin", "이 서비스에서 다시 요청해 주세요."))
                account, token, _ = self.identity()
                expired = self.cookie(self.server.session_cookie, "", 0) if token and not account else None
                return self.send(200, {"account": account, "guestLimit": GUEST_LIMIT}, cookie=expired)
            self.error(Rejected(404, "not_found", "주소를 확인해 주세요."))
        except Rejected as exc:
            self.error(exc)
        except (OSError, sqlite3.Error):
            self.send(503, {"code": "unavailable", "error": "지금은 서비스를 이용할 수 없습니다."})

    def do_POST(self):
        if (self.headers.get("Host") != self.server.host
                or self.headers.get("Origin") != self.server.origin
                or self.headers.get_content_type() != "application/json"):
            return self.error(Rejected(403, "invalid_origin", "이 서비스에서 다시 요청해 주세요."))
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384 or self.headers.get("Transfer-Encoding"):
                return self.error(Rejected(413, "invalid_size", "요청 크기를 확인해 주세요."))
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
            body, cookie = self.action(data)
            self.send(202 if self.path == "/api/signup" else 200, body, cookie=cookie)
        except Rejected as exc:
            self.error(exc)
        except (ValueError, RecursionError):
            self.send(400, {"code": "invalid_payload", "error": "입력 내용을 확인해 주세요."})
        except (OSError, RuntimeError, sqlite3.Error):
            LOG.warning("Public service request failed", exc_info=False)
            self.send(503, {"code": "unavailable", "error": "지금은 서비스를 이용할 수 없습니다."})

    def action(self, data):
        store = self.server.accounts
        account, token, guest = self.identity()
        path = self.path
        if path in ("/api/signup", "/api/login"):
            if not self.server.auth_slots.acquire(blocking=False):
                raise Rejected(429, "auth_limit", "인증 요청이 많습니다. 잠시 후 다시 시도해 주세요.")
            try:
                credentials = (self.network(), data.get("username"), data.get("password"))
                if path == "/api/signup":
                    store.signup(*credentials)
                    return {
                        "status": "pending",
                        "message": "가입 신청이 접수되었습니다. 관리자 승인 후 로그인할 수 있습니다.",
                    }, None
                account, new_token = store.login(*credentials)
                store.logout(token)
            finally:
                self.server.auth_slots.release()
            return {"account": account, "guestLimit": GUEST_LIMIT}, self.cookie(
                self.server.session_cookie, new_token, SESSION_SECONDS)
        if path == "/api/logout":
            store.logout(token)
            return {"account": None, "guestLimit": GUEST_LIMIT}, self.cookie(self.server.session_cookie, "", 0)
        if path not in ("/api/quota", "/api/ask"):
            raise Rejected(404, "not_found", "주소를 확인해 주세요.")
        if token and not account:
            raise Rejected(401, "session_expired", "로그인 세션이 만료되었습니다. 다시 로그인해 주세요.")
        if "expectedAccount" in data and data["expectedAccount"] != (account["id"] if account else None):
            raise Rejected(401, "session_expired", "로그인 계정이 변경되었습니다. 대화를 다시 열어 주세요.")
        visitor = data.get("visitorId")
        network = self.network()
        if path == "/api/quota":
            return {"remaining": None if account else store.remaining(network, visitor, guest)}, None
        question = data.get("question")
        old_previous = data.get("previousQuestion") or ""
        previous = data.get("history", [old_previous] if old_previous else [])
        if (not isinstance(question, str) or not 1 <= len(question.strip()) <= 1000
                or not valid_history(previous)):
            raise Rejected(400, "invalid_question", "질문을 1~1,000자로 입력해 주세요.")
        # Reject invalid Unicode before consuming an allowance.
        question.encode("utf-8")
        for item in previous:
            if isinstance(item, dict):
                item["question"].encode("utf-8")
                item.get("answer", "").encode("utf-8")
            else:
                item.encode("utf-8")
        if not self.server.question_slots.acquire(blocking=False):
            raise Rejected(429, "busy", "답변 요청이 많습니다. 잠시 후 다시 질문해 주세요.")
        try:
            remaining, guest_token = store.admit(network, account, visitor, guest)
            try:
                result = self.server.generate(question.strip(), previous)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                LOG.warning("Public RAG generation failed", exc_info=False)
                result = {"status": "unavailable", "text": "지금 답변을 준비할 수 없습니다.",
                          "citations": [], "sources": []}
        finally:
            self.server.question_slots.release()
        cookie = self.cookie(self.server.guest_cookie, guest_token, 365 * 24 * 60 * 60) if guest_token else None
        return result | {"remaining": remaining}, cookie


def main():
    parser = ArgumentParser()
    parser.add_argument("--port", type=int, default=18501)
    parser.add_argument("--accounts", type=Path, default=Path(os.environ.get("SILLA_ACCOUNTS_DB")
                                                            or ROOT / ".cache" / "public_accounts.sqlite3"))
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args()
    origin = f"http://localhost:{args.port}" if args.dev else os.environ.get(
        "SILLA_PUBLIC_ORIGIN", "").strip()
    parsed = urlsplit(origin)
    if not args.dev and (parsed.scheme != "https" or not parsed.hostname or parsed.username
                         or parsed.path or parsed.query or parsed.fragment):
        parser.error("SILLA_PUBLIC_ORIGIN은 경로 없는 HTTPS 주소여야 합니다.")
    store = Accounts(args.accounts)
    with PublicServer(args.port, store, origin, dev=args.dev) as server:
        print(f"Silla public service on localhost:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
