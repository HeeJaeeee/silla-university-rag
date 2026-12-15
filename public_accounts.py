"""Persistent public accounts and anonymous question allowance."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
import re
import secrets
import sqlite3
import time

GUEST_LIMIT = 5
SESSION_SECONDS = 14 * 24 * 60 * 60
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
VISITOR_ID = re.compile(r"[0-9a-f]{32}")
GUEST_TOKEN = re.compile(r"([0-9a-f]{64})\.([0-9a-f]{64})")
SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class Rejected(Exception):
    def __init__(self, status, code, message, remaining=None):
        super().__init__(message)
        self.status, self.code, self.remaining = status, code, remaining


def network_id(value):
    if not isinstance(value, str) or "%" in value:
        return None
    try:
        ip = ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(ip, IPv6Address):
        return str(ip.ipv4_mapped or ip_network((ip, 64), strict=False))
    return str(ip)


def digest_password(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=3, maxmem=64*1024**2)


def username_key(username):
    name = username.strip().lower() if isinstance(username, str) and username.isascii() else ""
    return name if USERNAME.fullmatch(name) else None


def actor(row):
    return {key: row[key] for key in ("id", "username", "role")}


class Accounts:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS account_keys (name TEXT PRIMARY KEY, value BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
                    salt BLOB NOT NULL, password BLOB NOT NULL, disabled INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'approved' CHECK(status IN ('pending','approved','rejected')),
                    reviewed_at REAL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token BLOB PRIMARY KEY, account TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    expires REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_account ON sessions(account);
                CREATE TABLE IF NOT EXISTS guest_questions (
                    guest TEXT PRIMARY KEY, used INTEGER NOT NULL CHECK(used BETWEEN 0 AND 5)
                );
                CREATE TABLE IF NOT EXISTS limits (label TEXT NOT NULL, identity TEXT NOT NULL, at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS limit_lookup ON limits(label, identity, at);
                CREATE INDEX IF NOT EXISTS limit_retention ON limits(at);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
            if "status" not in columns:
                db.execute("""ALTER TABLE accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'
                            CHECK(status IN ('pending','approved','rejected'))""")
            if "reviewed_at" not in columns:
                db.execute("ALTER TABLE accounts ADD COLUMN reviewed_at REAL")
            db.execute("UPDATE accounts SET disabled=1 WHERE status!='approved' AND disabled=0")
            db.execute("INSERT OR IGNORE INTO account_keys VALUES ('hmac',?)", (secrets.token_bytes(32),))
            self.key = db.execute("SELECT value FROM account_keys WHERE name='hmac'").fetchone()[0]

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def hashed(self, purpose, *values):
        return hmac.new(self.key, "\0".join((purpose, *values)).encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _check(db, rules, now):
        for label, identity, seconds, maximum, code in rules:
            count = db.execute("SELECT COUNT(*) FROM limits WHERE label=? AND identity=? AND at>?",
                               (label, identity, now - seconds)).fetchone()[0]
            if count >= maximum:
                message = ("이 네트워크의 요청이 많습니다. 로그인하거나 잠시 후 다시 시도해 주세요."
                           if code == "network_limit" else "요청이 많습니다. 잠시 후 다시 시도해 주세요.")
                raise Rejected(429, code, message)
        db.execute("DELETE FROM limits WHERE at<=?", (now - 3600,))
        db.executemany("INSERT INTO limits VALUES (?,?,?)", ((label, key, now) for label, key, *_ in rules))

    def _auth_attempt(self, operation, network, name):
        ip_key = self.hashed("network", network)
        if operation == "signup":
            rules = [("signup", ip_key, 3600, 5, "auth_limit"), ("signup_total", "", 60, 12, "auth_limit")]
        else:
            rules = [("login", ip_key, 900, 30, "auth_limit"),
                     ("account_login", self.hashed("login", network, name or ""), 900, 8, "auth_limit"),
                     ("login_total", "", 60, 60, "auth_limit")]
        with self.connect(write=True) as db:
            self._check(db, rules, self.clock())

    def signup(self, network, username, password):
        self._auth_attempt("signup", network, None)
        name = username_key(username)
        if not name:
            raise Rejected(400, "invalid_username", "아이디는 영문·숫자와 . _ -를 사용해 3~32자로 입력해 주세요.")
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise Rejected(400, "invalid_password", "비밀번호는 12~128자로 입력해 주세요.")
        salt = secrets.token_bytes(16)
        hashed = digest_password(password, salt)
        key = secrets.token_hex(16)
        try:
            with self.connect() as db:
                db.execute("""INSERT INTO accounts (id,username,role,salt,password,created,status,disabled)
                            VALUES (?,?,'member',?,?,?,'pending',1)""",
                           (key, name, salt, hashed, self.clock()))
        except sqlite3.IntegrityError as exc:
            raise Rejected(409, "username_taken", "사용할 수 없는 아이디입니다.") from exc
        return {"id": key, "username": name, "role": "member", "status": "pending"}

    def _new_session(self, account):
        token = secrets.token_urlsafe(32)
        now = self.clock()
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            if not db.execute("SELECT 1 FROM accounts WHERE id=? AND status='approved' AND disabled=0",
                              (account["id"],)).fetchone():
                raise Rejected(403, "account_disabled", "이용이 제한된 계정입니다.")
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (self._session_key(token), account["id"], now + SESSION_SECONDS))
        return token

    def login(self, network, username, password):
        name = username_key(username)
        self._auth_attempt("login", network, name)
        if not isinstance(password, str) or len(password) > 128:
            raise Rejected(401, "invalid_login", "아이디 또는 비밀번호를 확인해 주세요.")
        with self.connect() as db:
            row = db.execute("SELECT * FROM accounts WHERE username=?", (name,)).fetchone()
        salt, correct = (row["salt"], row["password"]) if row else (b"\0" * 16, b"\0" * 64)
        ok = hmac.compare_digest(correct, digest_password(password, salt))
        if not ok or not row:
            raise Rejected(401, "invalid_login", "아이디 또는 비밀번호를 확인해 주세요.")
        if row["status"] == "pending":
            raise Rejected(403, "application_pending", "가입 승인 대기 중입니다. 관리자 승인 후 로그인할 수 있습니다.")
        if row["status"] == "rejected":
            raise Rejected(403, "application_rejected", "가입 신청이 반려되었습니다.")
        account = actor(row)
        return account, self._new_session(account)

    @staticmethod
    def _session_key(token):
        return hashlib.sha256(token.encode("ascii")).digest()

    def session(self, token):
        if not token or not SESSION_TOKEN.fullmatch(token):
            return None
        with self.connect() as db:
            row = db.execute("""SELECT a.id,a.username,a.role FROM accounts a JOIN sessions s ON a.id=s.account
                                WHERE s.token=? AND s.expires>? AND a.status='approved' AND a.disabled=0""",
                             (self._session_key(token), self.clock())).fetchone()
        return actor(row) if row else None

    def logout(self, token):
        if token and SESSION_TOKEN.fullmatch(token):
            with self.connect() as db:
                db.execute("DELETE FROM sessions WHERE token=?", (self._session_key(token),))

    def list_members(self):
        with self.connect() as db:
            rows = db.execute("""SELECT id,username,role,disabled,created,status,reviewed_at FROM accounts
                                ORDER BY created DESC, id DESC""")
            return [
                actor(row) | {
                    "disabled": bool(row["disabled"]),
                    "status": row["status"],
                    "createdAt": datetime.fromtimestamp(row["created"], timezone.utc).isoformat(),
                    "reviewedAt": (datetime.fromtimestamp(row["reviewed_at"], timezone.utc).isoformat()
                                   if row["reviewed_at"] is not None else None),
                }
                for row in rows
            ]

    def review_member(self, key, approve):
        if not isinstance(key, str) or type(approve) is not bool:
            raise Rejected(400, "invalid_member", "회원과 처리 결과를 확인해 주세요.")
        status = "approved" if approve else "rejected"
        with self.connect(write=True) as db:
            changed = db.execute("""UPDATE accounts SET status=?, reviewed_at=?, disabled=?
                                    WHERE id=? AND role='member' AND status='pending'""",
                                 (status, self.clock(), not approve, key))
            if not changed.rowcount:
                raise Rejected(409, "review_changed", "가입 승인 대기 중인 신청만 처리할 수 있습니다.")

    def set_disabled(self, key, disabled):
        if not isinstance(key, str) or type(disabled) is not bool:
            raise Rejected(400, "invalid_member", "회원과 상태를 확인해 주세요.")
        with self.connect(write=True) as db:
            changed = db.execute("""UPDATE accounts SET disabled=?
                                    WHERE id=? AND role='member' AND status='approved'""", (disabled, key))
            if not changed.rowcount:
                raise Rejected(404, "member_not_found", "관리할 회원을 찾을 수 없습니다.")
            if disabled:
                db.execute("DELETE FROM sessions WHERE account=?", (key,))

    def _guest_keys(self, network, visitor, cookie):
        if not isinstance(visitor, str) or not VISITOR_ID.fullmatch(visitor):
            raise Rejected(400, "fingerprint_required", "브라우저 확인을 완료하거나 로그인해 주세요.")
        pair = self.hashed("guest", network, visitor)
        match = GUEST_TOKEN.fullmatch(cookie or "")
        if match:
            prior, signature = match.groups()
            if hmac.compare_digest(signature, self.hashed("cookie", prior)):
                return pair, prior
        return pair, pair

    @staticmethod
    def _used(db, pair, prior):
        return db.execute("SELECT COALESCE(MAX(used),0) FROM guest_questions WHERE guest IN (?,?)",
                          (pair, prior)).fetchone()[0]

    def remaining(self, network, visitor, cookie):
        pair, prior = self._guest_keys(network, visitor, cookie)
        with self.connect() as db:
            return GUEST_LIMIT - self._used(db, pair, prior)

    def admit(self, network, account, visitor, cookie):
        now = self.clock()
        ip_key = self.hashed("network", network)
        rules = [("ask_total", "", 60, 30, "busy"), ("ask_network", ip_key, 60, 20, "network_limit")]
        with self.connect(write=True) as db:
            if account:
                key = account["id"]
                if not db.execute("SELECT 1 FROM accounts WHERE id=? AND status='approved' AND disabled=0",
                                  (key,)).fetchone():
                    raise Rejected(403, "account_disabled", "이용이 제한된 계정입니다.")
                rules.append(("ask_member", key, 60, 8, "busy"))
                self._check(db, rules, now)
                return None, None
            pair, prior = self._guest_keys(network, visitor, cookie)
            used = self._used(db, pair, prior)
            if used >= GUEST_LIMIT:
                raise Rejected(429, "guest_limit", "비회원 질문 5회를 모두 사용했습니다. 로그인해 계속 질문할 수 있습니다.", 0)
            rules.append(("ask_guest_network", ip_key, 3600, 80, "network_limit"))
            if not db.execute("SELECT 1 FROM guest_questions WHERE guest=?", (pair,)).fetchone():
                rules.append(("new_guest", ip_key, 3600, 16, "network_limit"))
            self._check(db, rules, now)
            db.executemany("INSERT OR REPLACE INTO guest_questions VALUES (?,?)",
                           [(key, used + 1) for key in {pair, prior}])
            return GUEST_LIMIT - used - 1, prior + "." + self.hashed("cookie", prior)
