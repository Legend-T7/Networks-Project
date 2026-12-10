"""The hub: the single place where messages are validated, stored and fanned out.

Both application-layer protocols (WebSocket/JSON and HTTP+SSE) call the same
Hub methods, so the delivery rules are identical whichever protocol a phone uses.

Every connection is a `Sink` with an asyncio queue. The protocol handlers only
translate between the wire format and the queue.
"""
import asyncio
import time

MAX_TEXT = 2000


class ChatError(Exception):
    """A client mistake (bad input, no access). The message is safe to show the client."""


class Sink:
    def __init__(self, user: str, proto: str):
        self.user = user
        self.proto = proto            # "ws" or "sse"
        self.queue = asyncio.Queue()  # events waiting to be written to this client
        self.since = time.time()

    def push(self, event: dict):
        self.queue.put_nowait(event)


class Hub:
    def __init__(self, db, metrics):
        self.db = db
        self.metrics = metrics
        self.sinks = {}  # username -> set of Sink (one user may have several devices)

    @staticmethod
    def to_event(m: dict) -> dict:
        return {"type": "msg", "id": m["id"], "cid": m["cid"], "chat": m["chat"],
                "sender": m["sender"], "text": m["text"], "ts": m["ts"]}

    def connect(self, user: str, proto: str, last_id: int = 0) -> Sink:
        """Register a connection and queue the catch-up for everything it missed.

        Registering and querying happen in one synchronous step (no `await`), so no
        live message can slip in between: the queue is always [catch-up..., live...].
        """
        sink = Sink(user, proto)
        self.sinks.setdefault(user, set()).add(sink)
        self.metrics.connection_opened(sink)
        sink.push({"type": "hello", "user": user, "max_id": self.db.last_id(), "epoch": self.db.epoch})
        for m in self.db.messages_since(user, max(0, last_id)):
            sink.push(self.to_event(m))
        return sink

    def disconnect(self, sink: Sink):
        """Idempotent: safe to call from several cleanup paths."""
        group = self.sinks.get(sink.user)
        if group and sink in group:
            group.discard(sink)
            if not group:
                del self.sinks[sink.user]
            self.metrics.connection_closed(sink)

    def notify(self, users, event: dict):
        """Push a control event (for example {"type": "sync"}) to every device of the given users."""
        for u in set(users):
            for sink in list(self.sinks.get(u, ())):
                sink.push(event)

    def send_message(self, user: str, chat, text, cid):
        """Validate -> persist -> fan out. Returns (message_row, is_new)."""
        t0 = time.perf_counter()
        if not isinstance(cid, str) or not 8 <= len(cid) <= 64:
            raise ChatError("bad message id")
        if not isinstance(text, str) or not text.strip():
            raise ChatError("empty message")
        #we don't strip the message , left as is
        if len(text) > MAX_TEXT:
            raise ChatError(f"message too long (max {MAX_TEXT} characters)")
        if not isinstance(chat, str) or not self.db.can_access(user, chat):
            raise ChatError("no access to this chat")

        msg, is_new = self.db.add_message(user, chat, text, cid)   # persisted BEFORE delivery
        self.metrics.message_received(is_new)
        if is_new:                       # a retried cid is acknowledged but never re-delivered
            event = self.to_event(msg)
            delivered = 0
            for member in self.db.chat_members(chat):
                for sink in list(self.sinks.get(member, ())):
                    sink.push(event)
                    delivered += 1
            self.metrics.messages_delivered(delivered)
        self.metrics.processing_time(time.perf_counter() - t0)
        return msg, is_new
