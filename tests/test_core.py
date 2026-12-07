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

class GroupTest(unittest.TestCase):
    def setUp(self):
        self.db = make_db()
        self.gid = self.db.create_group("alice", "Study  Group 1", ["bob"])
        self.key = f"g:{self.gid}"

    def test_name_with_spaces_and_validation(self):
        info = self.db.group_info(self.gid)
        self.assertEqual(info["name"], "Study Group 1")           # spaces allowed, runs collapsed
        self.assertEqual(self.db.create_group("alice", "Study Group 1", []) != self.gid, True)  # names not unique
        with self.assertRaises(ValueError):
            self.db.create_group("alice", "   ", [])
        with self.assertRaises(ValueError):
            self.db.create_group("alice", "x" * 41, [])
        with self.assertRaises(ValueError):
            self.db.create_group("alice", "ok", ["nobody"])

    def test_creator_is_admin_members_are_not(self):
        info = self.db.group_info(self.gid)
        self.assertEqual([(m["username"], m["admin"]) for m in info["members"]],
                         [("alice", True), ("bob", False)])

    def test_only_admin_can_add_members(self):
        with self.assertRaises(ValueError):
            self.db.add_member(self.gid, "bob", "carol")         # bob is not an admin
        self.db.add_member(self.gid, "alice", "carol")
        self.assertIn("carol", self.db.group_members(self.gid))
        with self.assertRaises(ValueError):
            self.db.add_member(self.gid, "alice", "carol")       # already in
        with self.assertRaises(ValueError):
            self.db.add_member(self.gid, "alice", "nobody")      # unknown user

    def test_admin_can_promote_and_new_admin_can_add(self):
        with self.assertRaises(ValueError):
            self.db.make_admin(self.gid, "bob", "bob")           # members cannot promote themselves
        self.db.make_admin(self.gid, "alice", "bob")
        self.assertTrue(self.db.is_admin(self.gid, "bob"))
        self.db.add_member(self.gid, "bob", "carol")
        with self.assertRaises(ValueError):
            self.db.make_admin(self.gid, "alice", "nobody")      # not a member

    def test_no_join_by_name_and_access_control(self):
        self.assertFalse(self.db.can_access("carol", self.key))
        self.assertFalse(self.db.can_access("alice", "g:999"))
        self.assertFalse(self.db.can_access("alice", "g:abc"))

    def test_new_member_sees_only_messages_after_joining(self):
        self.db.add_message("alice", self.key, "before", "cid-00000001")
        self.db.add_member(self.gid, "alice", "carol")
        self.db.add_message("alice", self.key, "after", "cid-00000002")
        self.assertEqual(texts(self.db.messages_since("carol", 0)), ["after"])
        self.assertEqual(texts(self.db.messages_since("bob", 0)), ["before", "after"])

    def test_leave_group(self):
        self.db.add_message("alice", self.key, "hello", "cid-00000001")
        rest = self.db.leave_group(self.gid, "bob")
        self.assertEqual(rest, ["alice"])
        self.assertFalse(self.db.can_access("bob", self.key))
        self.assertEqual(self.db.messages_since("bob", 0), [])
        self.assertEqual(self.db.groups_of("bob"), [])
        with self.assertRaises(ValueError):
            self.db.leave_group(self.gid, "bob")                 # already left

    def test_last_admin_leaving_promotes_someone(self):
        self.db.leave_group(self.gid, "alice")
        self.assertTrue(self.db.is_admin(self.gid, "bob"))

    def test_last_member_leaving_deletes_group(self):
        self.db.add_message("alice", self.key, "x", "cid-00000001")
        self.db.leave_group(self.gid, "bob")
        self.db.leave_group(self.gid, "alice")
        self.assertIsNone(self.db.group_info(self.gid))
        self.assertEqual(self.db._all("SELECT * FROM messages WHERE chat = ?", (self.key,)), [])


class AdminToolTest(unittest.TestCase):
    def test_delete_user_removes_everything(self):
        db = make_db()
        gid = db.create_group("bob", "club", ["alice", "carol"])
        db.add_message("alice", dm_key("alice", "bob"), "dm", "cid-00000001")
        db.add_message("carol", f"g:{gid}", "kept", "cid-00000002")
        db.add_message("bob", f"g:{gid}", "gone", "cid-00000003")
        self.assertTrue(db.delete_user("bob"))
        self.assertFalse(db.delete_user("bob"))
        self.assertNotIn("bob", db.list_users())
        self.assertNotIn("bob", db.group_members(gid))
        self.assertTrue(any(db.is_admin(gid, u) for u in ("alice", "carol")))   # an admin was promoted
        self.assertEqual(texts(db.messages_since("carol", 0)), ["kept"])
        self.assertEqual(db.list_dms("alice"), [])

    def test_epoch_exists(self):
        self.assertEqual(len(Database(":memory:").epoch), 12)



if __name__ == "__main__":
    unittest.main()
