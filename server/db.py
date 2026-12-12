"""SQLite persistence: accounts, groups (with admins), direct-chat state and the message log.

Everything is synchronous and guarded by one re-entrant lock. Each query takes well
under a millisecond, which is fine for a classroom-sized deployment.

A "chat key" identifies a conversation:
    "g:<id>"             group chat; <id> is the group's numeric id (names are NOT unique)
    "d:<userA>|<userB>"  direct chat; names sorted alphabetically (canonical form)

Visibility rules (like WhatsApp):
    * a user joining a group sees only messages sent after they joined   (group_members.joined_id)
    * a user deleting a direct chat loses the old messages for themselves only (dm_state.cleared_id);
      the other person keeps their copy, and the chat reappears for you if a new message arrives
"""
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
MAX_GROUP_NAME = 40

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, salt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, username TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, created_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS group_members (
    gid       INTEGER NOT NULL,
    username  TEXT NOT NULL,
    is_admin  INTEGER NOT NULL DEFAULT 0,
    joined_id INTEGER NOT NULL DEFAULT 0,      -- last message id at the moment of joining
    PRIMARY KEY (gid, username));
CREATE TABLE IF NOT EXISTS dm_state (
    username   TEXT NOT NULL,
    chat       TEXT NOT NULL,
    cleared_id INTEGER NOT NULL DEFAULT 0,     -- messages with id <= this are deleted for this user
    visible    INTEGER NOT NULL DEFAULT 0,     -- 1 = shown in the list even without messages
    PRIMARY KEY (username, chat));
CREATE TABLE IF NOT EXISTS messages (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,  -- server-assigned, global, strictly increasing
    cid    TEXT NOT NULL,                      -- client-generated id, used to de-duplicate retries
    chat   TEXT NOT NULL,
    sender TEXT NOT NULL,
    text   TEXT NOT NULL,
    ts     REAL NOT NULL,
    UNIQUE (sender, cid));                     -- the "no duplication" guarantee
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def dm_key(a: str, b: str) -> str:
    x, y = sorted([a, b])
    return f"d:{x}|{y}"


def group_key(gid: int) -> str:
    return f"g:{gid}"


def other_user(chat: str, me: str):
    """The other participant of a direct-chat key (None if `me` is not in it)."""
    parts = chat[2:].split("|")
    if me not in parts or len(parts) != 2:
        return None
    return parts[1] if parts[0] == me else parts[0]


class Database:
    def __init__(self, path: str = "netchat.db"):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            # random id of this database; a new database gets a new one (clients use it to detect a reset)
            self._conn.execute("INSERT OR IGNORE INTO meta VALUES ('epoch', ?)", (secrets.token_hex(6),))
            self._conn.commit()
            self.epoch = self._conn.execute("SELECT value FROM meta WHERE key = 'epoch'").fetchone()[0]

    # ---- helpers -----------------------------------------------------
    def _all(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _run(self, sql, params=()):
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    # passwords: salted PBKDF2-SHA256, 100k rounds, never stored as plain text
    @staticmethod
    def _hash(password: str, salt_hex: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 100_000).hex()

    # login token (session)
    def _new_session(self, username: str) -> str:
        token = secrets.token_urlsafe(24)
        self._run("INSERT INTO sessions VALUES (?, ?)", (token, username))
        return token

    # highest message id (sent in hello as max_id)
    def last_id(self) -> int:
        """Highest message id ever assigned (never decreases, even if messages are deleted)."""
        rows = self._all("SELECT seq FROM sqlite_sequence WHERE name = 'messages'")
        return rows[0]["seq"] if rows else 0

    # ---- accounts ----------------------------------------------------
    def register(self, username: str, password: str) -> str:
        """Create an account and return a session token."""
        if not USERNAME_RE.match(username):
            raise ValueError("username must be 3-20 letters, digits or _")
        if len(password) < 4:
            raise ValueError("password must be at least 4 characters")
        salt = secrets.token_hex(16)
        try:
            self._run("INSERT INTO users VALUES (?, ?, ?)", (username, self._hash(password, salt), salt))
        except sqlite3.IntegrityError:
            raise ValueError("username already taken") from None
        return self._new_session(username)

    def login(self, username: str, password: str):
        rows = self._all("SELECT pw_hash, salt FROM users WHERE username = ?", (username,))
        if not rows:
            return None
        if not hmac.compare_digest(rows[0]["pw_hash"], self._hash(password, rows[0]["salt"])):
            return None
        return self._new_session(username)

    def user_for_token(self, token: str):
        rows = self._all("SELECT username FROM sessions WHERE token = ?", (token,))
        return rows[0]["username"] if rows else None

    def user_exists(self, username: str) -> bool:
        return bool(self._all("SELECT 1 FROM users WHERE username = ?", (username,)))

    def list_users(self):
        return [r["username"] for r in self._all("SELECT username FROM users ORDER BY username")]

    # ---- groups ------------------------------------------------------
    @staticmethod
    def _clean_group_name(name) -> str:
        name = " ".join(str(name).split())          # trim and collapse repeated whitespace; spaces are allowed
        if not 1 <= len(name) <= MAX_GROUP_NAME:
            raise ValueError(f"group name must be 1-{MAX_GROUP_NAME} characters")
        if not name.isprintable():
            raise ValueError("group name contains invalid characters")
        return name

    def create_group(self, creator: str, name, members) -> int:
        """Create a group. The creator becomes its admin. Returns the new group id."""
        name = self._clean_group_name(name)
        others = sorted({m.strip() for m in members if m.strip()} - {creator})
        for m in others:
            if not self.user_exists(m):
                raise ValueError(f"no such user: {m}")
        with self._lock:
            gid = self._conn.execute(
                "INSERT INTO chat_groups(name, created_by) VALUES (?, ?)", (name, creator)).lastrowid
            base = self.last_id()
            self._conn.execute("INSERT INTO group_members VALUES (?, ?, 1, ?)", (gid, creator, base))
            for m in others:
                self._conn.execute("INSERT INTO group_members VALUES (?, ?, 0, ?)", (gid, m, base))
            self._conn.commit()
        return gid

    def group_info(self, gid: int):
        rows = self._all("SELECT name FROM chat_groups WHERE id = ?", (gid,))
        if not rows:
            return None
        members = self._all(
            "SELECT username, is_admin FROM group_members WHERE gid = ? ORDER BY is_admin DESC, username", (gid,))
        return {"id": gid, "name": rows[0]["name"],
                "members": [{"username": m["username"], "admin": bool(m["is_admin"])} for m in members]}

    def groups_of(self, user: str):
        return self._all(
            """SELECT g.id AS id, g.name AS name FROM chat_groups g
               JOIN group_members m ON m.gid = g.id WHERE m.username = ? ORDER BY g.name""", (user,))

    def group_members(self, gid: int):
        return [r["username"] for r in self._all("SELECT username FROM group_members WHERE gid = ?", (gid,))]

    def is_admin(self, gid: int, user: str) -> bool:
        return bool(self._all(
            "SELECT 1 FROM group_members WHERE gid = ? AND username = ? AND is_admin = 1", (gid, user)))

    def add_member(self, gid: int, actor: str, username: str):
        """Admin-only: add a registered user to the group (they see messages from now on)."""
        if not self.is_admin(gid, actor):
            raise ValueError("only group admins can add members")
        username = username.strip()
        if not self.user_exists(username):
            raise ValueError(f"no such user: {username}")
        if username in self.group_members(gid):
            raise ValueError(f"{username} is already in the group")
        self._run("INSERT INTO group_members VALUES (?, ?, 0, ?)", (gid, username, self.last_id()))

    def make_admin(self, gid: int, actor: str, username: str):
        """Admin-only: promote a member to admin."""
        if not self.is_admin(gid, actor):
            raise ValueError("only group admins can make other members admins")
        cur = self._run("UPDATE group_members SET is_admin = 1 WHERE gid = ? AND username = ?",
                        (gid, username.strip()))
        if cur.rowcount == 0:
            raise ValueError(f"{username} is not in this group")

    def leave_group(self, gid: int, user: str):
        """Leave a group. If no admin is left, the longest-standing member becomes admin.
        The group is deleted when its last member leaves. Returns the remaining members."""
        with self._lock:
            if user not in self.group_members(gid):
                raise ValueError("you are not in this group")
            self._conn.execute("DELETE FROM group_members WHERE gid = ? AND username = ?", (gid, user))
            rest = self._all("SELECT username, is_admin FROM group_members WHERE gid = ? ORDER BY rowid", (gid,))
            if not rest:
                self._conn.execute("DELETE FROM chat_groups WHERE id = ?", (gid,))
                self._conn.execute("DELETE FROM messages WHERE chat = ?", (group_key(gid),))
            elif not any(r["is_admin"] for r in rest):
                self._conn.execute("UPDATE group_members SET is_admin = 1 WHERE gid = ? AND username = ?",
                                   (gid, rest[0]["username"]))
            self._conn.commit()
        return [r["username"] for r in rest]

    # ---- direct chats ------------------------------------------------
    def open_dm(self, user: str, other: str) -> str:
        """Start (or re-open) a direct chat with another registered user."""
        other = other.strip()
        if other == user:
            raise ValueError("you cannot chat with yourself")
        if not self.user_exists(other):
            raise ValueError(f"no such user: {other}")
        key = dm_key(user, other)
        self._run("""INSERT INTO dm_state(username, chat, visible) VALUES (?, ?, 1)
                     ON CONFLICT(username, chat) DO UPDATE SET visible = 1""", (user, key))
        return key

    def delete_dm(self, user: str, other: str):
        """Delete a direct chat for this user only. It returns if the other person writes again."""
        key = dm_key(user, other.strip())
        self._run("""INSERT INTO dm_state(username, chat, cleared_id, visible) VALUES (?, ?, ?, 0)
                     ON CONFLICT(username, chat) DO UPDATE SET cleared_id = excluded.cleared_id, visible = 0""",
                  (user, key, self.last_id()))

    def list_dms(self, user: str):
        """Usernames this user has a visible direct chat with."""
        state = {r["chat"]: r for r in self._all(
            "SELECT chat, cleared_id, visible FROM dm_state WHERE username = ?", (user,))}
        names = {other_user(c, user) for c, r in state.items() if r["visible"]}
        for r in self._all("SELECT chat, MAX(id) AS last FROM messages WHERE substr(chat, 1, 2) = 'd:' GROUP BY chat"):
            if r["last"] > state.get(r["chat"], {}).get("cleared_id", 0):
                names.add(other_user(r["chat"], user))
        names.discard(None)
        return sorted(names & set(self.list_users()))

    def cleared_map(self, user: str):
        return {r["chat"]: r["cleared_id"] for r in self._all(
            "SELECT chat, cleared_id FROM dm_state WHERE username = ? AND cleared_id > 0", (user,))}

    def _floors(self, user: str):
        """chat key -> highest message id this user must NOT see (older history)."""
        floors = self.cleared_map(user)
        for r in self._all("SELECT gid, joined_id FROM group_members WHERE username = ?", (user,)):
            floors[group_key(r["gid"])] = r["joined_id"]
        return floors

    # ---- chats and messages -----------------------------------------
    def chat_members(self, chat: str):
        """Who may read/write this chat. Empty list = invalid chat."""
        if chat.startswith("g:"):
            return self.group_members(int(chat[2:])) if chat[2:].isdigit() else []
        if chat.startswith("d:"):
            a, _, b = chat[2:].partition("|")
            if chat == dm_key(a, b) and self.user_exists(a) and self.user_exists(b):
                return sorted({a, b})
        return []

    # member check: only members can send / read
    def can_access(self, user: str, chat: str) -> bool:
        return user in self.chat_members(chat)

    # save message; same sender + cid twice -> no duplicate (UNIQUE)
    def add_message(self, sender: str, chat: str, text: str, cid: str):
        """Persist a message. Returns (row, is_new). Re-sending the same cid is a no-op."""
        with self._lock:
            try:
                cur = self._conn.execute(
                    "INSERT INTO messages(cid, chat, sender, text, ts) VALUES (?, ?, ?, ?, ?)",
                    (cid, chat, sender, text, time.time()))
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
                return dict(row), True
            # duplicate cid: return the old message, is_new = False
            except sqlite3.IntegrityError:
                self._conn.rollback()
                row = self._conn.execute(
                    "SELECT * FROM messages WHERE sender = ? AND cid = ?", (sender, cid)).fetchone()
                return dict(row), False

    # catch-up: messages after last_id (offline / reconnect)
    def messages_since(self, user: str, last_id: int):
        """Every visible message with id > last_id in chats this user belongs to (offline catch-up).

        DM keys are matched with substr() on the exact prefix/suffix rather than LIKE,
        because "_" is a wildcard in LIKE and is legal in usernames.
        """
        prefix = f"d:{user}|"
        suffix = f"|{user}"
        rows = self._all(
            """SELECT * FROM messages
               WHERE id > :last AND (
                     chat IN (SELECT 'g:' || gid FROM group_members WHERE username = :u)
                  OR substr(chat, 1, :plen) = :prefix
                  OR substr(chat, :nslen) = :suffix)
               ORDER BY id""",
            {"last": last_id, "u": user, "plen": len(prefix), "prefix": prefix,
             "nslen": -len(suffix), "suffix": suffix})
        floors = self._floors(user)
        return [m for m in rows if m["id"] > floors.get(m["chat"], 0)]

    # ---- administration ----------------------------------------------
    def delete_user(self, name: str) -> bool:
        """Remove an account everywhere (used by manage.py). Returns False if it did not exist."""
        if not self.user_exists(name):
            return False
        for g in self.groups_of(name):
            self.leave_group(g["id"], name)
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE username = ?", (name,))
            self._conn.execute("DELETE FROM dm_state WHERE username = ?", (name,))
            self._conn.execute("DELETE FROM messages WHERE sender = ?", (name,))
            for r in self._conn.execute("SELECT DISTINCT chat FROM messages WHERE substr(chat, 1, 2) = 'd:'").fetchall():
                if other_user(r["chat"], name) is not None:   # exact comparison in Python, not SQL LIKE
                    self._conn.execute("DELETE FROM messages WHERE chat = ?", (r["chat"],))
            self._conn.execute("DELETE FROM users WHERE username = ?", (name,))
            self._conn.commit()
        return True
