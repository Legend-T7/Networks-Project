"""NetChat - FastAPI application: HTTP routes plus the two real-time protocols.

Protocol A  WebSocket + JSON frames      GET /ws?token=..&last_id=..
Protocol B  HTTP POST + Server-Sent Events   POST /api/send   and   GET /sse?token=..&last_id=..
"""
import asyncio
import json
import os
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .db import Database
from .hub import ChatError, Hub
from .metrics import Metrics

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

db = Database(os.environ.get("NETCHAT_DB", str(BASE_DIR / "netchat.db")))
metrics = Metrics()
hub = Hub(db, metrics)
app = FastAPI(title="NetChat")
NO_CACHE = {"Cache-Control": "no-cache"}


# ---------------------------------------------------------------- auth
def auth(authorization: str | None = Header(default=None)) -> str:
    token = (authorization or "").removeprefix("Bearer ").strip()
    user = db.user_for_token(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    return user


class Credentials(BaseModel):
    username: str
    password: str


# registration
@app.post("/api/register")
async def register(c: Credentials):
    name = c.username.strip()
    try:
        token = db.register(name, c.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"token": token, "username": name}


# login
@app.post("/api/login")
async def login(c: Credentials):
    name = c.username.strip()
    token = db.login(name, c.password)
    if not token:
        raise HTTPException(status_code=401, detail="wrong username or password")
    return {"token": token, "username": name}


# ---------------------------------------------------------------- directory, direct chats, groups
SYNC = {"type": "sync"}   # tells a client to re-fetch its chat list at once


def bad(e: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


@app.get("/api/directory")
async def directory(user: str = Depends(auth)):
    """Everything the sidebar needs: my groups, my direct chats and what I deleted."""
    return {"groups": db.groups_of(user), "dms": db.list_dms(user), "cleared": db.cleared_map(user)}


class UserBody(BaseModel):
    username: str


# direct chat: open / delete
@app.post("/api/chats/open")
async def open_chat(body: UserBody, user: str = Depends(auth)):
    try:
        key = db.open_dm(user, body.username)
    except ValueError as e:
        raise bad(e)
    hub.notify([user], SYNC)
    return {"chat": key}


@app.post("/api/chats/delete")
async def delete_chat(body: UserBody, user: str = Depends(auth)):
    db.delete_dm(user, body.username)
    hub.notify([user], SYNC)
    return {"ok": True}


class GroupCreate(BaseModel):
    name: str
    members: list[str] = []


# group chat: create, info, add member, make admin, leave
@app.post("/api/groups/create")
async def create_group(body: GroupCreate, user: str = Depends(auth)):
    try:
        gid = db.create_group(user, body.name, body.members)
    except ValueError as e:
        raise bad(e)
    hub.notify(db.group_members(gid), SYNC)
    return {"id": gid, "name": db.group_info(gid)["name"]}


@app.get("/api/groups/{gid}")
async def group_info(gid: int, user: str = Depends(auth)):
    info = db.group_info(gid)
    if not info or user not in [m["username"] for m in info["members"]]:
        raise HTTPException(status_code=404, detail="group not found")
    return info


@app.post("/api/groups/{gid}/add")
async def add_member(gid: int, body: UserBody, user: str = Depends(auth)):
    try:
        db.add_member(gid, user, body.username)
    except ValueError as e:
        raise bad(e)
    hub.notify(db.group_members(gid), SYNC)
    return {"ok": True}


@app.post("/api/groups/{gid}/admin")
async def make_admin(gid: int, body: UserBody, user: str = Depends(auth)):
    try:
        db.make_admin(gid, user, body.username)
    except ValueError as e:
        raise bad(e)
    hub.notify(db.group_members(gid), SYNC)
    return {"ok": True}


@app.post("/api/groups/{gid}/leave")
async def leave_group(gid: int, user: str = Depends(auth)):
    try:
        remaining = db.leave_group(gid, user)
    except ValueError as e:
        raise bad(e)
    hub.notify(remaining + [user], SYNC)
    return {"ok": True}


# ---------------------------------------------------------------- Protocol A: WebSocket + JSON
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket, token: str = "", last_id: int = 0):
    user = db.user_for_token(token) if token else None
    if not user:
        # wrong token -> close with code 4401
        await ws.close(code=4401)
        return
    await ws.accept()
    sink = hub.connect(user, "ws", last_id)

    # writer: server -> phone (takes events from the mailbox)
    async def writer():
        """Drain the sink queue into the socket."""
        try:
            while True:
                data = json.dumps(await sink.queue.get(), separators=(",", ":"))
                metrics.add_out(len(data.encode()))
                await ws.send_text(data)
        except Exception:
            pass  # socket closed; the reader loop below notices and cleans up

    # reader: phone -> server (send / ping)
    writer_task = asyncio.create_task(writer())
    try:
        while True:
            raw = await ws.receive_text()
            metrics.add_in(len(raw.encode()))
            try:
                frame = json.loads(raw)
                kind = frame.get("type")
            except (json.JSONDecodeError, AttributeError):
                sink.push({"type": "error", "detail": "malformed JSON frame"})
                continue
            # send -> ack (or error)
            if kind == "send":
                try:
                    msg, _ = hub.send_message(user, frame.get("chat"), frame.get("text"), frame.get("cid"))
                    sink.push({"type": "ack", "cid": msg["cid"], "id": msg["id"]})
                except ChatError as e:
                    sink.push({"type": "error", "cid": frame.get("cid"), "detail": str(e)})
            # ping -> pong (heartbeat)
            elif kind == "ping":
                sink.push({"type": "pong", "t": frame.get("t")})
            else:
                sink.push({"type": "error", "detail": "unknown frame type"})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass  # any broken socket only affects this client
    # connection closed -> remove device
    finally:
        writer_task.cancel()
        hub.disconnect(sink)


# ---------------------------------------------------------------- Protocol B: HTTP + SSE
class SendBody(BaseModel):
    chat: str
    text: str
    cid: str


# protocol B up: HTTP POST, the reply is the ack
@app.post("/api/send")
async def api_send(body: SendBody, request: Request, user: str = Depends(auth)):
    metrics.add_in(int(request.headers.get("content-length", 0)))
    try:
        msg, is_new = hub.send_message(user, body.chat, body.text, body.cid)
    except ChatError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"cid": msg["cid"], "id": msg["id"], "duplicate": not is_new}


# protocol B down: SSE stream, resume with Last-Event-ID
@app.get("/sse")
async def sse_endpoint(request: Request, token: str = "", last_id: int = 0,
                       last_event_id: str | None = Header(default=None)):
    user = db.user_for_token(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    try:  # browsers resend the id of the last event they saw after an automatic reconnect
        resume = max(last_id, int(last_event_id or 0))
    except ValueError:
        resume = last_id
    sink = hub.connect(user, "sse", resume)

    async def stream():
        try:
            yield "retry: 2000\n\n"  # browser reconnect delay in ms
            while True:
                try:
                    event = await asyncio.wait_for(sink.queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    # nothing for 15 s: check phone still there, send keepalive
                    if await request.is_disconnected():
                        return
                    yield ": keepalive\n\n"
                    continue
                data = json.dumps(event, separators=(",", ":"))
                metrics.add_out(len(data.encode()))
                # message id as SSE id (for Last-Event-ID resume)
                prefix = f"id: {event['id']}\n" if event["type"] == "msg" else ""
                yield f"{prefix}data: {data}\n\n"
        finally:
            hub.disconnect(sink)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- monitoring and static files
# metrics for the dashboard
@app.get("/metrics")
async def get_metrics():
    return metrics.snapshot()


@app.get("/dashboard")
async def dashboard():
    return FileResponse(STATIC_DIR / "dashboard.html", headers=NO_CACHE)


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)


class NoCacheStatic(StaticFiles):
    """Static files that browsers must revalidate, so an updated app.js is picked up at once."""
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", NoCacheStatic(directory=STATIC_DIR), name="static")
