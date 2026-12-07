"""Tests for the storage and delivery logic (no web framework needed).

Run from the project root:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server.db import Database, dm_key  # noqa: E402


def texts(rows):
    return [m["text"] for m in rows]


def make_db(*names):
    db = Database(":memory:")
    for n in names or ("alice", "bob", "carol"):
        db.register(n, "secret")
    return db


class AccountTest(unittest.TestCase):
    def test_register_login(self):
        db = make_db("alice")
        self.assertIsNotNone(db.login("alice", "secret"))
        self.assertIsNone(db.login("alice", "wrong"))
        with self.assertRaises(ValueError):
            db.register("alice", "secret")        # duplicate
        with self.assertRaises(ValueError):
            db.register("x", "secret")            # too short

    def test_new_user_has_no_chats(self):
        db = make_db()
        self.assertEqual(db.groups_of("bob"), [])
        self.assertEqual(db.list_dms("bob"), [])


class DirectChatTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.dm = dm_key("alice", "bob")

    def test_access(self):
        self.assertTrue(self.db.can_access("alice", self.dm))
        self.assertFalse(self.db.can_access("carol", self.dm))
        self.assertFalse(self.db.can_access("alice", "d:bob|alice"))      # non-canonical key
        self.assertFalse(self.db.can_access("alice", dm_key("alice", "nobody")))

    def test_open_dm_validation(self):
        self.assertEqual(self.db.open_dm("alice", "bob"), self.dm)
        self.assertEqual(self.db.list_dms("alice"), ["bob"])
        self.assertEqual(self.db.list_dms("bob"), [])            # nothing shown to bob until a message exists
        with self.assertRaises(ValueError):
            self.db.open_dm("alice", "alice")
        with self.assertRaises(ValueError):
            self.db.open_dm("alice", "nobody")

    def test_message_makes_chat_visible_for_both(self):
        self.db.add_message("alice", self.dm, "hi", "cid-00000001")
        self.assertEqual(self.db.list_dms("bob"), ["alice"])
        self.assertEqual(self.db.list_dms("alice"), ["bob"])

    def test_delete_is_per_user_and_chat_returns_on_new_message(self):
        self.db.add_message("alice", self.dm, "old", "cid-00000001")
        self.db.delete_dm("bob", "alice")
        self.assertEqual(self.db.list_dms("bob"), [])
        self.assertEqual(self.db.messages_since("bob", 0), [])              # gone for bob
        self.assertEqual(texts(self.db.messages_since("alice", 0)), ["old"])  # alice keeps her copy
        self.db.add_message("alice", self.dm, "new", "cid-00000002")
        self.assertEqual(self.db.list_dms("bob"), ["alice"])
        self.assertEqual(texts(self.db.messages_since("bob", 0)), ["new"])  # only what came after the delete

    def test_underscore_usernames_do_not_leak(self):
        # "_" is a wildcard in SQL LIKE; make sure we do not rely on it
        self.db.register("a_c", "secret")
        self.db.register("abc", "secret")
        self.db.add_message("bob", dm_key("abc", "bob"), "private", "cid-00000009")
        self.assertEqual(self.db.messages_since("a_c", 0), [])
        self.assertEqual(len(self.db.messages_since("abc", 0)), 1)

    def test_duplicate_cid_is_idempotent(self):
        m1, new1 = self.db.add_message("alice", self.dm, "hi", "cid-12345678")
        m2, new2 = self.db.add_message("alice", self.dm, "hi", "cid-12345678")
        self.assertEqual((new1, new2), (True, False))
        self.assertEqual(m1["id"], m2["id"])
        self.assertEqual(len(self.db.messages_since("alice", 0)), 1)

    def test_since_returns_only_newer(self):
        a = self.db.add_message("alice", self.dm, "1", "cid-00000001")[0]["id"]
        self.db.add_message("alice", self.dm, "2", "cid-00000002")
        self.assertEqual(texts(self.db.messages_since("bob", 0)), ["1", "2"])
        self.assertEqual(texts(self.db.messages_since("bob", a)), ["2"])
        self.assertEqual(self.db.messages_since("carol", 0), [])


if __name__ == "__main__":
    unittest.main()
