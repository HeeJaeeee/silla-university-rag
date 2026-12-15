"""Persist local chat history and the sources shown for each answer."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from qwen import Answer
from rag import Chunk


class ChatStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS chats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    citations TEXT NOT NULL,
                    chunks TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS turns_by_chat ON turns(chat_id);
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def list_chats(self) -> dict[int, str]:
        with self._connect() as db:
            return dict(db.execute("SELECT id, COALESCE(title, '새 채팅') FROM chats ORDER BY id DESC"))

    def create_chat(self) -> int:
        with self._connect() as db:
            return db.execute("INSERT INTO chats DEFAULT VALUES").lastrowid

    def rename_chat(self, chat_id: int, title: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat_id))

    def delete_chat(self, chat_id: int) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))

    def list_turns(self, chat_id: int) -> list[tuple[str, Answer, list[Chunk]]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT question, status, answer, citations, chunks FROM turns WHERE chat_id = ? ORDER BY id",
                (chat_id,),
            ).fetchall()
        return [
            (
                question,
                Answer(status, answer, tuple(json.loads(citations))),
                [Chunk(**chunk) for chunk in json.loads(chunks)],
            )
            for question, status, answer, citations, chunks in rows
        ]

    def append_turn(self, chat_id: int, question: str, result: Answer, chunks: list[Chunk]) -> bool:
        citations = json.dumps(result.citations)
        evidence = json.dumps([asdict(chunk) for chunk in chunks], ensure_ascii=False)
        with self._connect() as db:
            saved = db.execute(
                """
                INSERT INTO turns (chat_id, question, status, answer, citations, chunks)
                SELECT id, ?, ?, ?, ?, ? FROM chats WHERE id = ?
                """,
                (question, result.status, result.text, citations, evidence, chat_id),
            ).rowcount
            if saved:
                db.execute(
                    "UPDATE chats SET title = ? WHERE id = ? AND title IS NULL",
                    (question.splitlines()[0][:40], chat_id),
                )
            return bool(saved)
