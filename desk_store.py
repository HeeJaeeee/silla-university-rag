"""Local chat workspace backed by the existing Windows history database."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from chat_store import ChatStore

DEFAULTS = {"theme": "system", "name": "", "enter": True, "sources": True,
            "context": True, "network": "default", "mode": "answer", "style": "default",
            "instructions": ""}


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Conflict(ValueError):
    pass


class DeskStore:
    def __init__(self, path):
        self.path = Path(path)
        ChatStore(self.path)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS desk_projects (id TEXT PRIMARY KEY, title TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS desk_chats (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, turns TEXT NOT NULL DEFAULT '[]',
                    version INTEGER NOT NULL DEFAULT 0, cursor INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
                    deleted INTEGER NOT NULL DEFAULT 0, touched INTEGER NOT NULL DEFAULT 0,
                    project TEXT REFERENCES desk_projects(id) ON DELETE SET NULL
                );
                CREATE TABLE IF NOT EXISTS desk_edits (
                    chat TEXT NOT NULL REFERENCES desk_chats(id) ON DELETE CASCADE, step INTEGER NOT NULL,
                    at INTEGER NOT NULL, before_tail TEXT NOT NULL, after_tail TEXT NOT NULL,
                    PRIMARY KEY(chat, step)
                );
                CREATE TABLE IF NOT EXISTS desk_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM desk_config WHERE key='imported'").fetchone():
                return
            for row in db.execute("SELECT id,title FROM chats ORDER BY id"):
                messages = []
                for t in db.execute("SELECT * FROM turns WHERE chat_id=? ORDER BY id", (row["id"],)):
                    messages.append({"id": str(t["id"]), "question": t["question"], "status": t["status"],
                                     "text": t["answer"], "citations": json.loads(t["citations"]),
                                     "sources": json.loads(t["chunks"])})
                db.execute("INSERT INTO desk_chats (id,title,turns,touched) VALUES (?,?,?,?)",
                           (str(row["id"]), row["title"] or "새 대화", packed(messages), row["id"]))
            db.execute("INSERT INTO desk_config VALUES ('imported','true')")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def settings(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM desk_config WHERE key='preferences'").fetchone()
            return DEFAULTS | (json.loads(row[0]) if row else {})

    def save_settings(self, options):
        switches = {"enter", "sources", "context"}
        optionsets = {"theme": ("system", "light", "dark"), "network": ("default", "on", "off"),
                      "mode": ("answer", "search"), "style": ("default", "brief", "detailed")}
        result = dict(DEFAULTS)
        for field, value in options.items():
            if field in switches and type(value) is bool:
                result[field] = value
            elif field in optionsets and value in optionsets[field]:
                result[field] = value
            elif field in ("name", "instructions") and isinstance(value, str):
                result[field] = value.strip()[: (40 if field == "name" else 1500)]
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO desk_config VALUES ('preferences',?)", (packed(result),))
        return result

    def index(self, query=""):
        with self.connect() as db:
            if query:
                where = """WHERE deleted=0 AND (instr(lower(title),lower(?))>0 OR EXISTS (
                    SELECT 1 FROM json_each(turns) WHERE
                    instr(lower(json_extract(value,'$.question')),lower(?))>0 OR
                    instr(lower(json_extract(value,'$.text')),lower(?))>0))"""
                values = (query,) * 3
            else:
                where, values = "", ()
            chats = [dict(r) for r in db.execute(
                f"SELECT id,title,archived,pinned,deleted,touched,project FROM desk_chats {where} "
                "ORDER BY pinned DESC,touched DESC", values)]
            projects = [dict(r) for r in db.execute("SELECT * FROM desk_projects ORDER BY title")]
            return {"chats": chats, "projects": projects}

    @staticmethod
    def _row(db, chat_id):
        row = db.execute("SELECT * FROM desk_chats WHERE id=?", (chat_id,)).fetchone()
        if not row:
            raise LookupError("대화를 찾을 수 없습니다.")
        return row

    @staticmethod
    def _view(db, row):
        result = dict(row)
        result["turns"] = json.loads(row["turns"])
        result["undo"] = row["cursor"] > 0
        result["redo"] = db.execute("SELECT 1 FROM desk_edits WHERE chat=? AND step=?",
                                   (row["id"], row["cursor"] + 1)).fetchone() is not None
        return result

    def chat(self, chat_id):
        with self.connect() as db:
            return self._view(db, self._row(db, chat_id))

    @staticmethod
    def _insert(db, title="새 대화", turns=(), project=None):
        key = uuid4().hex
        db.execute("""INSERT INTO desk_chats(id,title,turns,project,touched)
                      VALUES (?,?,?,?,(SELECT COALESCE(MAX(touched),0)+1 FROM desk_chats))""",
                   (key, title, packed(turns), project))
        return key

    def create(self, project=None):
        with self.connect() as db:
            return self._insert(db, project=project)

    def branch(self, chat_id, at):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, chat_id)
            turns = json.loads(row["turns"])
            if row["deleted"] or not 0 <= at < len(turns):
                raise ValueError("분기할 답변을 확인해 주세요.")
            return self._insert(db, row["title"][:70] + " · 분기", turns[:at + 1], row["project"])

    def change_chat(self, chat_id, action, value=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, chat_id)
            if action == "rename" and isinstance(value, str) and value.strip():
                db.execute("UPDATE desk_chats SET title=? WHERE id=?", (value.strip()[:90], chat_id))
            elif action == "project" and (value is None or isinstance(value, str)):
                db.execute("UPDATE desk_chats SET project=? WHERE id=?", (value, chat_id))
            elif action in ("pinned", "archived", "deleted") and type(value) is bool:
                db.execute(f"UPDATE desk_chats SET {action}=? WHERE id=?", (value, chat_id))
            elif action == "purge" and row["deleted"] and value is True:
                db.execute("DELETE FROM desk_chats WHERE id=?", (chat_id,))
                if chat_id.isascii() and chat_id.isdecimal():
                    db.execute("DELETE FROM chats WHERE id=?", (int(chat_id),))
            else:
                raise ValueError("대화 관리 작업을 확인해 주세요.")

    def collect(self, action):
        with self.connect() as db:
            if action == "archive":
                db.execute("UPDATE desk_chats SET archived=1 WHERE deleted=0")
            elif action == "trash":
                db.execute("UPDATE desk_chats SET deleted=1 WHERE deleted=0")
            else:
                raise ValueError("대화 관리 작업을 확인해 주세요.")

    def project(self, action, title="", key=None):
        with self.connect() as db:
            if action == "create" and title.strip():
                key = uuid4().hex
                db.execute("INSERT INTO desk_projects VALUES (?,?)", (key, title.strip()[:80]))
            elif action == "rename" and key and title.strip():
                db.execute("UPDATE desk_projects SET title=? WHERE id=?", (title.strip()[:80], key))
            elif action == "remove" and key:
                db.execute("DELETE FROM desk_projects WHERE id=?", (key,))
            else:
                raise ValueError("프로젝트 정보를 확인해 주세요.")
            return key

    def edit(self, chat_id, expected, action, index=None, turn=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, chat_id)
            if row["deleted"] or row["archived"] or row["version"] != expected:
                raise Conflict("다른 창에서 대화가 바뀌었습니다. 대화를 다시 열어 주세요.")
            turns = json.loads(row["turns"])
            cursor = row["cursor"]
            if action in ("undo", "redo"):
                step = cursor if action == "undo" else cursor + 1
                event = db.execute("SELECT * FROM desk_edits WHERE chat=? AND step=?", (chat_id, step)).fetchone()
                if not event:
                    return self._view(db, row)
                tail = event["before_tail"] if action == "undo" else event["after_tail"]
                turns = turns[:event["at"]] + json.loads(tail)
                cursor += -1 if action == "undo" else 1
            else:
                at = len(turns) if action == "append" else index
                if type(at) is not int or not 0 <= at <= len(turns) or (action != "append" and at == len(turns)):
                    raise ValueError("변경할 질문을 확인해 주세요.")
                if action == "append":
                    tail = [turn]
                elif action in ("retry", "edit"):
                    tail = [turn]
                elif action == "remove":
                    tail = []
                else:
                    raise ValueError("편집 작업을 확인해 주세요.")
                db.execute("DELETE FROM desk_edits WHERE chat=? AND step>?", (chat_id, cursor))
                cursor += 1
                db.execute("INSERT INTO desk_edits VALUES (?,?,?,?,?)",
                           (chat_id, cursor, at, packed(turns[at:]), packed(tail)))
                turns = turns[:at] + tail
            title = turns[0]["question"][:48] if row["title"] == "새 대화" and turns else row["title"]
            db.execute("""UPDATE desk_chats SET title=?,turns=?,version=version+1,cursor=?,
                          touched=(SELECT COALESCE(MAX(touched),0)+1 FROM desk_chats) WHERE id=?""",
                       (title, packed(turns), cursor, chat_id))
            return self._view(db, self._row(db, chat_id))

    def export(self):
        with self.connect() as db:
            chats = [self._view(db, row) for row in db.execute("SELECT * FROM desk_chats")]
            revisions = [dict(row) for row in db.execute("SELECT * FROM desk_edits ORDER BY chat,step")]
        return {"chats": chats, "preferences": self.settings(), "projects": self.index()["projects"],
                "revisions": revisions}
