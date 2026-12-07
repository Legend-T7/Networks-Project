"""Tests for the storage and delivery logic (no web framework needed).

Run from the project root:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server.db import Database, dm_key  # noqa: E402
from server.hub import ChatError, Hub  # noqa: E402
from server.metrics import Metrics  # noqa: E402

def drain(sink):
    out = []
    while not sink.queue.empty():
        out.append(sink.queue.get_nowait())
    return out


def msgs(events):
    return [e for e in events if e["type"] == "msg"]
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


class HubTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = make_db()
        self.metrics = Metrics()
        self.hub = Hub(self.db, self.metrics)
        self.dm = dm_key("alice", "bob")

    async def test_fan_out_reaches_only_members(self):
        a, b, c = (self.hub.connect(u, "ws") for u in ("alice", "bob", "carol"))
        for s in (a, b, c):
            drain(s)
        self.hub.send_message("alice", self.dm, "hello", "cid-00000001")
        self.assertEqual(len(msgs(drain(a))), 1)     # echo to the sender's own device
        self.assertEqual(len(msgs(drain(b))), 1)
        self.assertEqual(msgs(drain(c)), [])

    async def test_group_fan_out(self):
        gid = self.db.create_group("alice", "Team A", ["bob"])
        a, b, c = (self.hub.connect(u, "ws") for u in ("alice", "bob", "carol"))
        for s in (a, b, c):
            drain(s)
        self.hub.send_message("alice", f"g:{gid}", "hi team", "cid-00000001")
        self.assertEqual((len(msgs(drain(a))), len(msgs(drain(b))), len(msgs(drain(c)))), (1, 1, 0))
        with self.assertRaises(ChatError):
            self.hub.send_message("carol", f"g:{gid}", "let me in", "cid-00000002")

    async def test_left_group_member_cannot_send(self):
        gid = self.db.create_group("alice", "Team A", ["bob"])
        self.db.leave_group(gid, "bob")
        with self.assertRaises(ChatError):
            self.hub.send_message("bob", f"g:{gid}", "still here?", "cid-00000001")

    async def test_notify_reaches_all_devices_of_users(self):
        a1, a2, b = self.hub.connect("alice", "ws"), self.hub.connect("alice", "sse"), self.hub.connect("bob", "ws")
        for s in (a1, a2, b):
            drain(s)
        self.hub.notify(["alice"], {"type": "sync"})
        self.assertEqual((drain(a1), drain(a2), drain(b)), ([{"type": "sync"}], [{"type": "sync"}], []))

    async def test_special_characters_arrive_exactly_as_typed(self):
        # Arabic, quotes, braces, pipe, backslash, literal \n and \t typed as characters,
        # real line breaks and a real tab, leading/trailing spaces
        tricky = '  مرحبا "quote" \'single\' {brace} [x] | pipe \\ back \\n literal \\t literal\nline 2\n\tindented line 3  '
        b = self.hub.connect("bob", "ws")
        drain(b)
        self.hub.send_message("alice", self.dm, tricky, "cid-00000001")
        self.assertEqual(msgs(drain(b))[0]["text"], tricky)                 # live delivery
        self.assertEqual(self.db.messages_since("bob", 0)[0]["text"], tricky)   # stored / offline catch-up

    async def test_quick_burst_stays_separate_and_ordered(self):
        b = self.hub.connect("bob", "ws")
        drain(b)
        for i in range(20):
            self.hub.send_message("alice", self.dm, f"n{i}", f"cid-{i:08d}")
        got = msgs(drain(b))
        self.assertEqual([m["text"] for m in got], [f"n{i}" for i in range(20)])
        self.assertEqual([m["id"] for m in got], sorted(m["id"] for m in got))

    async def test_retry_is_acknowledged_but_not_redelivered(self):
        a, b = self.hub.connect("alice", "ws"), self.hub.connect("bob", "sse")
        drain(a), drain(b)
        _, new1 = self.hub.send_message("alice", self.dm, "hello", "cid-00000001")
        _, new2 = self.hub.send_message("alice", self.dm, "hello", "cid-00000001")
        self.assertEqual((new1, new2), (True, False))
        self.assertEqual(len(msgs(drain(b))), 1)
        self.assertEqual(self.metrics.duplicates, 1)

    async def test_offline_catch_up_and_resume(self):
        for i in range(3):
            self.hub.send_message("alice", self.dm, f"m{i}", f"cid-0000000{i}")
        b = self.hub.connect("bob", "ws", last_id=0)
        got = drain(b)
        self.assertEqual(got[0]["type"], "hello")
        self.assertEqual(got[0]["epoch"], self.db.epoch)
        self.assertEqual(texts(msgs(got)), ["m0", "m1", "m2"])
        second_id = msgs(got)[1]["id"]
        self.hub.disconnect(b)
        b2 = self.hub.connect("bob", "ws", last_id=second_id)
        self.assertEqual(texts(msgs(drain(b2))), ["m2"])

    async def test_validation_and_access_control(self):
        with self.assertRaises(ChatError):
            self.hub.send_message("carol", self.dm, "sneaky", "cid-00000001")   # not her chat
        with self.assertRaises(ChatError):
            self.hub.send_message("alice", self.dm, "   ", "cid-00000002")      # empty
        with self.assertRaises(ChatError):
            self.hub.send_message("alice", self.dm, "x" * 5000, "cid-00000003")  # too long
        with self.assertRaises(ChatError):
            self.hub.send_message("alice", self.dm, "hi", "short")               # bad cid

    async def test_closed_connection_does_not_affect_others(self):
        a, b = self.hub.connect("alice", "ws"), self.hub.connect("bob", "ws")
        drain(a), drain(b)
        self.hub.disconnect(b)
        self.hub.disconnect(b)                        # twice: must be harmless
        self.hub.send_message("alice", self.dm, "still works", "cid-00000001")
        self.assertEqual(len(msgs(drain(a))), 1)
        self.assertEqual(self.metrics.snapshot()["active_connections"], 1)

    async def test_metrics_snapshot(self):
        self.hub.connect("alice", "ws")
        self.hub.connect("bob", "sse")
        self.hub.send_message("alice", self.dm, "hi", "cid-00000001")
        snap = self.metrics.snapshot()
        self.assertEqual(snap["active_by_protocol"], {"ws": 1, "sse": 1})
        self.assertEqual(snap["messages_received"], 1)
        self.assertEqual(snap["messages_delivered"], 2)
        self.assertEqual(len(snap["connections"]), 2)
if __name__ == "__main__":
    unittest.main()
