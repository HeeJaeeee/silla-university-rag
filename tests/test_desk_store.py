from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from chat_store import ChatStore
from desk_store import Conflict, DeskStore
from qwen import Answer


def turn(question):
    return {"id": question, "question": question, "text": "공식 문서 근거", "status": "answered",
            "citations": [], "sources": []}


class DeskStoreTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "chat.sqlite3"

    def test_import_does_not_duplicate_or_leave_purged_legacy_chat(self):
        legacy = ChatStore(self.path)
        key = legacy.create_chat()
        legacy.append_turn(key, "운영체제는 몇 학점인가요?", Answer("answered", "3학점입니다."), [])
        store = DeskStore(self.path)
        self.assertEqual(store.chat(str(key))["turns"][0]["text"], "3학점입니다.")
        self.assertEqual(len(DeskStore(self.path).index()["chats"]), 1)
        with self.assertRaises(ValueError):
            store.change_chat(str(key), "purge", True)
        store.change_chat(str(key), "deleted", True)
        self.assertEqual(store.index("운영체제")["chats"], [])
        store.change_chat(str(key), "purge", True)
        self.assertEqual(legacy.list_chats(), {})
        self.assertEqual(legacy.list_turns(key), [])
        self.assertEqual(DeskStore(self.path).index()["chats"], [])

    def test_edit_replay_reconstructs_followups_and_keeps_branch_independent(self):
        store = DeskStore(self.path)
        key = store.create()
        store.edit(key, 0, "append", turn=turn("도서관 위치"))
        store.edit(key, 1, "append", turn=turn("운영 시간"))
        branch = store.branch(key, 1)
        old_turns = store.chat(key)["turns"]
        with self.assertRaises(Conflict):
            store.edit(key, 1, "retry", 0, turn("도서관 위치"))
        self.assertEqual(store.edit(key, 2, "edit", 0, turn("운동장 위치"))["turns"], [turn("운동장 위치")])
        self.assertEqual(DeskStore(self.path).edit(key, 3, "undo")["turns"], old_turns)
        self.assertEqual(store.edit(key, 4, "redo")["turns"], [turn("운동장 위치")])
        store.edit(key, 5, "undo")
        self.assertFalse(store.edit(key, 6, "remove", 1)["redo"])
        self.assertEqual(store.chat(branch)["turns"], old_turns)

    def test_project_removal_preserves_chats_and_settings_survive_reopen(self):
        store = DeskStore(self.path)
        project = store.project("create", "발표 준비")
        key = store.create(project)
        store.edit(key, 0, "append", turn=turn("테니스장"))
        store.change_chat(key, "pinned", True)
        store.change_chat(key, "archived", True)
        self.assertEqual(store.index("공식 문서")["chats"][0]["archived"], 1)
        with self.assertRaises(Conflict):
            store.edit(key, 1, "append", turn=turn("도서관"))
        store.project("remove", key=project)
        store.save_settings({"theme": "dark", "name": "신라", "mode": "search", "enter": False})
        reopened = DeskStore(self.path)
        self.assertIsNone(reopened.chat(key)["project"])
        self.assertEqual(reopened.settings()["theme"], "dark")
        self.assertFalse(reopened.settings()["enter"])
        self.assertEqual(reopened.export()["chats"][0]["turns"], [turn("테니스장")])


if __name__ == "__main__":
    unittest.main()
