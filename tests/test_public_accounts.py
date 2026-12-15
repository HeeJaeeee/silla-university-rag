from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from ipaddress import IPv4Address, IPv6Address
from tempfile import TemporaryDirectory
import unittest

from public_accounts import Accounts, Rejected, digest_password, network_id

IP = str(IPv4Address(2))
FP = "a" * 32
OTHER = "b" * 32
PASSWORD = "study at silla 2026"


class PublicAccountTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "accounts.sqlite3"
        self.db = Accounts(self.path)

    def test_guest_limit_persists_and_shared_network_separates_browsers(self):
        for left in reversed(range(5)):
            self.assertEqual(self.db.admit(IP, None, FP, None)[0], left)
        reopened = Accounts(self.path)
        with self.assertRaisesRegex(Rejected, "5회") as err:
            reopened.admit(IP, None, FP, None)
        self.assertEqual(err.exception.code, "guest_limit")
        self.assertEqual(reopened.admit(IP, None, OTHER, None)[0], 4)

    def test_sticky_cookie_and_invalid_fingerprints(self):
        _, cookie = self.db.admit(IP, None, FP, None)
        self.assertEqual(self.db.admit(IP, None, OTHER, cookie)[0], 3)
        self.assertEqual(self.db.remaining(IP, FP, None), 3)
        self.assertEqual(self.db.remaining(IP, OTHER, None), 3)
        with self.assertRaises(Rejected):
            self.db.admit(IP, None, "random", cookie)

    def test_concurrent_requests_cannot_exceed_five(self):
        with ThreadPoolExecutor(max_workers=8) as workers:
            futures = [workers.submit(self.db.admit, IP, None, FP, None) for _ in range(8)]
        accepted = sorted(fut.result()[0] for fut in futures if fut.exception() is None)
        errors = [fut.exception().code for fut in futures if fut.exception() is not None]
        self.assertEqual(accepted, [0, 1, 2, 3, 4])
        self.assertEqual(errors, ["guest_limit"] * 3)

    def test_new_visitor_rotation_is_bounded(self):
        for i in range(16):
            self.db.admit(IP, None, f"{i:032x}", None)
        with self.assertRaises(Rejected) as err:
            self.db.admit(IP, None, "e" * 32, None)
        self.assertEqual(err.exception.code, "network_limit")
        self.assertEqual(self.db.admit(str(IPv4Address(3)), None, "e" * 32, None)[0], 4)

    def test_approval_password_session_and_suspension(self):
        application = self.db.signup(IP, "Student.1", PASSWORD)
        self.assertEqual(application["role"], "member")
        self.assertEqual(application["username"], "student.1")
        self.assertEqual(application["status"], "pending")
        with self.assertRaises(Rejected) as invalid:
            self.db.login(IP, "student.1", "wrong password")
        self.assertEqual(invalid.exception.code, "invalid_login")
        with self.assertRaises(Rejected) as pending:
            self.db.login(IP, "student.1", PASSWORD)
        self.assertEqual(pending.exception.code, "application_pending")
        manager = Accounts(self.path)
        self.assertEqual(manager.list_members()[0]["status"], "pending")
        self.assertTrue(manager.list_members()[0]["disabled"])
        with self.assertRaises(Rejected):
            manager.set_disabled(application["id"], False)
        manager.review_member(application["id"], True)
        self.assertEqual(manager.list_members()[0]["status"], "approved")
        self.assertFalse(manager.list_members()[0]["disabled"])
        self.assertIsNotNone(manager.list_members()[0]["reviewedAt"])
        with self.assertRaises(Rejected):
            manager.review_member(application["id"], False)
        user, token = self.db.login(IP, "student.1", PASSWORD)
        self.assertEqual(self.db.session(token)["id"], user["id"])
        self.assertIsNone(self.db.admit(IP, user, None, None)[0])
        manager.set_disabled(user["id"], True)
        self.assertIsNone(self.db.session(token))
        with self.assertRaises(Rejected) as disabled:
            self.db.login(IP, "student.1", PASSWORD)
        self.assertEqual(disabled.exception.code, "account_disabled")
        manager.set_disabled(user["id"], False)
        _, new_token = self.db.login(IP, "student.1", PASSWORD)
        self.assertNotEqual(token, new_token)
        self.db.logout(new_token)
        self.assertIsNone(self.db.session(new_token))
        stored = self.path.read_bytes()
        self.assertNotIn(PASSWORD.encode(), stored)
        self.assertNotIn(token.encode(), stored)
        self.assertNotIn(FP.encode(), stored)

    def test_rejected_application_cannot_login_or_be_submitted_again(self):
        application = self.db.signup(IP, "applicant", PASSWORD)
        self.db.review_member(application["id"], False)
        self.assertEqual(self.db.list_members()[0]["status"], "rejected")
        self.assertTrue(self.db.list_members()[0]["disabled"])
        with self.assertRaises(Rejected) as rejected:
            self.db.login(IP, "applicant", PASSWORD)
        self.assertEqual(rejected.exception.code, "application_rejected")
        with self.assertRaises(Rejected) as invalid:
            self.db.login(IP, "applicant", "bad password")
        self.assertEqual(invalid.exception.code, "invalid_login")
        with self.assertRaises(Rejected) as duplicate:
            self.db.signup(IP, "applicant", PASSWORD)
        self.assertEqual(duplicate.exception.code, "username_taken")

    def test_legacy_accounts_and_active_sessions_survive_migration(self):
        old_path = self.path.with_name("legacy.sqlite3")
        salt = b"s" * 16
        token = "a" * 43
        with closing(sqlite3.connect(old_path)) as db, db:
            db.execute("""CREATE TABLE accounts (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL, salt BLOB NOT NULL, password BLOB NOT NULL,
                disabled INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL)""")
            db.execute("CREATE TABLE sessions (token BLOB PRIMARY KEY, account TEXT NOT NULL, expires REAL NOT NULL)")
            db.execute("INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("legacy-account", "student", "member", salt, digest_password(PASSWORD, salt), 0, 900))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (Accounts._session_key(token), "legacy-account", 2000))
        migrated = Accounts(old_path, clock=lambda: 1000)
        self.assertEqual(migrated.list_members()[0]["status"], "approved")
        self.assertEqual(migrated.session(token)["id"], "legacy-account")
        self.assertEqual(migrated.login(IP, "student", PASSWORD)[0]["id"], "legacy-account")

    def test_proxy_rejects_non_ip_and_normalizes_scope(self):
        self.assertEqual(network_id(f"::ffff:{IP}"), IP)
        self.assertEqual(network_id(str(IPv6Address(12345))), f"{IPv6Address(0)}/64")
        self.assertIsNone(network_id(f"{IP}, {IPv4Address(3)}"))
        self.assertIsNone(network_id(f"{IPv6Address(1)}%1"))


if __name__ == "__main__":
    unittest.main()
