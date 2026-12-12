# Counts what happens on the server: who is connected, new messages,
# repeated messages that were ignored, copies sent out, and bytes in/out.
# The dashboard calls snapshot() every second to show these numbers live.

import time
from collections import deque

RATE_WINDOW = 10.0  # seconds used for the messages/second figure


class Metrics:
    def __init__(self):
        self.started = time.time()
        self._open = set()          # currently connected sinks
        self.total_connections = 0
        self.received = 0           # new messages accepted
        self.duplicates = 0         # retries ignored thanks to the cid check
        self.delivered = 0          # copies pushed to connected clients
        self.bytes_in = 0           # application-layer payload bytes
        self.bytes_out = 0
        self._proc = deque(maxlen=1000)   # server processing times (seconds)
        self._stamps = deque()            # arrival times of recent messages

    # connections (who is online)
    def connection_opened(self, sink):
        self.total_connections += 1
        self._open.add(sink)

    def connection_closed(self, sink):
        self._open.discard(sink)

    # messages: new vs duplicate
    def message_received(self, is_new: bool):
        if is_new:
            self.received += 1
            self._stamps.append(time.time())
        else:
            self.duplicates += 1

    # delivered = copies sent out
    def messages_delivered(self, n: int):
        self.delivered += n

    # processing time of one message
    def processing_time(self, seconds: float):
        self._proc.append(seconds)

    # bytes in / out
    def add_in(self, n: int):
        self.bytes_in += n

    def add_out(self, n: int):
        self.bytes_out += n

    # snapshot = what the dashboard shows
    def snapshot(self) -> dict:
        now = time.time()
        # messages per second: remove times older than 10 s, divide the rest by 10
        while self._stamps and now - self._stamps[0] > RATE_WINDOW:
            self._stamps.popleft()
        window = min(RATE_WINDOW, max(now - self.started, 1.0))
        # connections per protocol (ws / sse)
        per_proto = {}
        for s in self._open:
            per_proto[s.proto] = per_proto.get(s.proto, 0) + 1
        # average processing time in ms
        avg_ms = (sum(self._proc) / len(self._proc) * 1000) if self._proc else 0.0
        return {
            "uptime_s": round(now - self.started, 1),
            "active_connections": len(self._open),
            "active_by_protocol": per_proto,
            "total_connections": self.total_connections,
            "messages_received": self.received,
            "duplicates_ignored": self.duplicates,
            "messages_delivered": self.delivered,
            "msgs_per_sec": round(len(self._stamps) / window, 2),
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "avg_processing_ms": round(avg_ms, 3),
            "connections": [
                {"user": s.user, "proto": s.proto, "since": round(now - s.since)}
                for s in sorted(self._open, key=lambda s: s.since)],
        }
