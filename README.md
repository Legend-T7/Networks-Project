# NetChat: Real-Time Client-Server Messaging (CSEN 503)

A laptop runs the server; each phone opens the chat in its browser over the same Wi-Fi.
Stack: **Python + FastAPI (uvicorn), SQLite, plain HTML/CSS/JavaScript** (no build step, no front-end framework).
**Additional features:** (1) user registration with persistent history across devices, (2) group chat with admins.

## 1. Architecture
```
 Phones  ──  Protocol A: WebSocket + JSON  /ws                    ┌───────────────────────┐
 (browser)   Protocol B: HTTP POST + SSE   /api/send, /sse  ───►  │ FastAPI + uvicorn     │
             TCP port 8080 over Wi-Fi                             │  Hub ─► SQLite        │
 Laptop browser: /dashboard  ◄──── /metrics ◄─────────────────────│  Metrics              │
                                                                  └───────────────────────┘
```
- **Hub** (`server/hub.py`) validates, stores and fans out every message. Both protocols call it, so delivery rules are identical.
- Each connection is a `Sink` (asyncio queue); protocol handlers only translate wire format <-> queue.
- **SQLite** (`server/db.py`): accounts, groups and members, direct-chat state, message log.

## 2. Design decisions per layer
**Network / Link**
- All devices on one WLAN (same subnet, no routing/NAT). Server binds `0.0.0.0:8080` (all interfaces); `127.0.0.1` would be unreachable from phones.
- `run.py` finds the laptop's LAN IP and prints `http://<ip>:8080` (DHCP can change it).
- Pitfalls: firewall must allow TCP 8080; router "client isolation" must be off.

**Transport**
- **TCP only** (WebSocket and HTTP/SSE both run on TCP): reliable, ordered byte stream per connection.
- Many clients: one uvicorn process, one asyncio event loop, one TCP connection per client.
- Bi-directional: WebSocket is full duplex; Protocol B uses POST (up) + SSE (down).
- TCP does not survive Wi-Fi drops or phone sleep, so reliability is added at the application layer (table below).
- Dead links: the **server** pings each WebSocket every 5 s and drops it after 5 s without a pong (a vanished phone leaves the connection count in about 10 s); the **client** pings every 15 s, reconnects if no pong in 40 s, and reconnects at once when the network returns (`online` event); SSE sends keep-alives; reconnect uses exponential back-off (max 8 s).
- Closed sockets: errors are caught per connection and a `finally` block removes the sink (idempotent); other clients are unaffected.

**Reliability: no loss, no duplication, instant sync**
| Requirement | Mechanism |
|---|---|
| No loss (server) | Message is **stored in SQLite before** it is delivered or acknowledged |
| No loss (client) | Unconfirmed messages wait in a **pending outbox** (saved in `localStorage`) and are re-sent on every reconnect |
| No duplication | Client-generated id `cid` + `UNIQUE(sender, cid)`: a retry is acknowledged but not stored or delivered again; client also keys messages by server id |
| Ordering | Global `AUTOINCREMENT` server id |
| Sync after offline | Client connects with `last_id`; server registers the connection **and** queries `id > last_id` in one synchronous step (no `await`), so no live message can slip in between |
| Server DB reset | `hello` carries the database `epoch`; a changed epoch makes the client drop its cache |

**Application: two protocols** (both carry the same JSON events, so one hub serves both)

**Protocol A: custom JSON over WebSocket** (`ws://<ip>:8080/ws?token=<T>&last_id=<N>`). One persistent full-duplex TCP connection. One JSON object per WebSocket text frame; the field `type` selects the message.

| Direction | `type` | Fields (meaning) |
|---|---|---|
| client to server | `send` | `cid` client-made unique id (8-64 chars), `chat` chat key, `text` message (max 2000 chars) |
| client to server | `ping` | `t` client time, echoed back |
| server to client | `hello` | `user` who you are, `max_id` highest message id on the server, `epoch` database id (changes if the DB was reset) |
| server to client | `msg` | `id` global order number, `cid`, `chat`, `sender`, `text`, `ts` server time (s) |
| server to client | `ack` | `cid`, `id`: the message is stored |
| server to client | `error` | `cid`, `detail`: rejected (empty, too long, no access) |
| server to client | `pong` / `sync` | echo of `t` / "your chat list changed, refetch it" |

Rules: connection is refused (close code 4401) without a valid token; right after `hello` the server sends every message with `id > last_id` that the user may see; a repeated `cid` is acknowledged but never delivered twice; `chat` is `g:<id>` (group) or `d:<a>|<b>` (direct, names sorted); text is stored and delivered exactly as typed.

**Protocol B: HTTP + Server-Sent Events.** Two separate channels over TCP.

| Part | Format |
|---|---|
| up | `POST /api/send`, header `Authorization: Bearer <T>`, JSON `{cid, chat, text}`; reply `{cid, id, duplicate}`; 400 with `detail` if rejected |
| down | `GET /sse?token=<T>&last_id=<N>` answers `text/event-stream`: `retry: 2000`, then per event `id: <n>` + `data: <JSON event>` + blank line (`hello`, `msg`, `sync` as above; `ack`/`error` are the HTTP reply instead); `: keepalive` every 15 s |

Rules: after an automatic reconnect the browser sends `Last-Event-ID`, and the server resumes after the larger of it and `last_id`.

**Difference:** A is one stateful two-way connection with small frames and acknowledgements on the same channel. B splits sending (a normal HTTP request per message, headers every time) from receiving (one-way stream); it is simpler to test with `curl` and passes through ordinary HTTP proxies, but costs more bytes per message and needs a separate request for each acknowledgement.

Validation: id format, non-empty text, max 2000 chars, sender must belong to the chat. Text is inserted into the page with `textContent` (no HTML injection).

## 3. Additional functionality
**A. Registration and persistent history**
- `POST /api/register|login` return a session token; passwords stored as salted PBKDF2-SHA256 (100k iterations).
- All messages persist; a new device connects with `last_id=0` and receives everything it is allowed to see.
- Main design decision: a message is saved **before** it is acknowledged, so a server restart loses nothing that was accepted.
- Known limits: no password reset, tokens never expire, no rate limiting on login.

**B. Group chat with admins (WhatsApp-style)**
- A group has a numeric id, so **names may contain spaces and need not be unique**. Chat key `g:<id>`.
- No joining by name: you are only in a group if someone added you.
- Creator is **admin**. Only admins can **add members** and **make other members admins**.
- Any member can **leave**; if no admin remains, the longest-standing member is promoted; the group is deleted when empty.
- A new member sees messages sent **after** joining (`group_members.joined_id`).
- Server pushes a `sync` event so everyone's chat list updates instantly.
- Main design decision: groups have numeric ids and the server enforces every admin rule, so the UI buttons are only a convenience.
- Known limits: no "remove member"; admins cannot be demoted; a new member never sees older messages.

**Direct chats**
- Start one by typing a username (`POST /api/chats/open`). Key `d:<a>|<b>` (names sorted, so both sides share it).
- **Delete chat** removes it for you only (`dm_state.cleared_id`); the other person keeps theirs; it reappears if a new message arrives.

## 4. Monitoring
- `GET /metrics` (JSON) and `/dashboard` (auto-refreshing page for the laptop during the demo).
- Shows: active connections (total, per protocol, per user), messages/s (10 s window), received, delivered copies, duplicates ignored, bytes in/out (application payload), average server processing time.

## 5. Performance evaluation
Run `python benchmark.py --host <ip> --receivers 1 10 50 --messages 100 --csv results/<name>.csv` (one sender, N receivers; latency = arrival minus send time on one clock). Every message is numbered, so each run also counts missing and duplicate messages. Raw samples are saved in `results/`. Each table states its setup: protocol, number of receivers, message size (about 25 characters), messages per run, and distance to the access point.

| Metric 1: latency vs network conditions | delivered | missing | duplicates | avg ms | median ms | p95 ms |
|---|---|---|---|---|---|---|
| localhost | | | | | | |
| Wi-Fi, near access point | | | | | | |
| Wi-Fi, far from access point | | | | | | |

| Metric 2: WebSocket vs HTTP+SSE | receivers | delivered | avg ms | median ms | p95 ms |
|---|---|---|---|---|---|
| ws | 10 | | | | |
| sse | 10 | | | | |

| Metric 3: scalability | receivers | delivered | avg ms | p95 ms |
|---|---|---|---|---|
| ws | 1 | | | |
| ws | 10 | | | |
| ws | 50 | | | |

## 6. Run
```bash
python -m venv .venv && .venv\Scripts\activate     # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt                    # Python 3.10+
python run.py                                      # prints the URLs (port 8080)
python -m unittest discover -s tests -v            # optional: 38 unit tests
python manage.py users | delete <name> | reset     # admin tool (stop the server first)
```
Demo checklist: allow TCP 8080 in the firewall, AP isolation off, same Wi-Fi or hotspot, phone screen timeout set to 10 minutes, `/dashboard` open on the laptop.
Offline test: airplane mode on phone B, send from A, switch it off: messages appear with no refresh and no duplicates.

## 7. Layout
```
run.py  manage.py  benchmark.py  requirements.txt
server/  main.py (routes)  hub.py (validate/store/fan-out)  db.py (SQLite)  metrics.py
static/  web client served to the phones: index.html  style.css  app.js  dashboard.html
tests/   test_core.py
results/ raw benchmark samples (CSV)
```

## 8. Limitations
- Plain HTTP/WS: unencrypted on the LAN (HTTPS/WSS or E2E encryption would be next); tokens travel in the URL for `/ws` and `/sse`.
- One process and synchronous SQLite: fine for tens of clients, not thousands.
- Only admins add members; there is no "remove member" action.
