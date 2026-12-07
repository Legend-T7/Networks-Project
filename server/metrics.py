# Counts what happens on the server: who is connected, new messages,
# repeated messages that were ignored, copies sent out, and bytes in/out.
# The dashboard calls snapshot() every second to show these numbers live.

import time
from collections import deque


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

    def connection_opened(self, sink):
        self.total_connections += 1
        self._open.add(sink)

    def connection_closed(self, sink):
        self._open.discard(sink)

    def message_received(self, is_new: bool):
        if is_new:
            self.received += 1
        else:
            self.duplicates += 1

    def messages_delivered(self, n: int):
        self.delivered += n

    def processing_time(self, seconds: float):
        self._proc.append(seconds)

    def add_in(self, n: int):
        self.bytes_in += n

    def add_out(self, n: int):
        self.bytes_out += n

    def snapshot(self) -> dict:
        now = time.time()
        return {
            "uptime_s": round(now - self.started, 1),
            "active_connections": len(self._open),
            "total_connections": self.total_connections,
            "messages_received": self.received,
            "duplicates_ignored": self.duplicates,
            "messages_delivered": self.delivered,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
        }
