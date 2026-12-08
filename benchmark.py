"""Latency benchmark for the two protocols.

One sender posts messages to a new group; N receivers (logged in as separate
users) listen. For every delivered copy we measure  arrival time - send time  using
this process's own clock, so the numbers are real end-to-end latency (sender ->
server -> receiver) without any clock-sync problem.

Usage (server must be running; needs `pip install -r requirements.txt`):
    python benchmark.py --host 192.168.1.20 --receivers 1 10 50 --messages 100
Run it on the server laptop for a baseline, then from another machine on the Wi-Fi
(near and far from the access point) to see the effect of the network.
"""
import argparse
import asyncio
import json
import secrets
import statistics
import threading
import time
import urllib.error
import urllib.request


def http(base, path, body=None, token=None):
    req = urllib.request.Request(base + path, method="POST" if body is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data=data, timeout=10) as r:
        return json.loads(r.read())


def get_token(base, name):
    creds = {"username": name, "password": "bench1234"}
    try:
        return http(base, "/api/register", creds)["token"]
    except urllib.error.HTTPError:          # already registered by an earlier run
        return http(base, "/api/login", creds)["token"]


def record(lat, run, chat, ev):
    """Store latency for a benchmark message of this run (ignore anything else)."""
    if ev.get("type") == "msg" and ev["chat"] == chat:
        tag, _, sent = ev["text"].split(":")
        if tag == run:
            lat.append(time.perf_counter() - float(sent))


async def ws_receiver(base, token, run, chat, lat):
    import websockets
    url = base.replace("http", "ws", 1) + f"/ws?token={token}"
    async with websockets.connect(url) as ws:
        async for raw in ws:
            record(lat, run, chat, json.loads(raw))


def sse_receiver(base, token, run, chat, lat):
    with urllib.request.urlopen(f"{base}/sse?token={token}") as r:
        for line in r:
            line = line.decode().strip()
            if line.startswith("data:"):
                record(lat, run, chat, json.loads(line[5:]))


async def run_once(base, proto, n_receivers, n_messages, interval):
    run = secrets.token_hex(4)
    sender = get_token(base, "bench_sender")
    names = [f"bench_r{i}" for i in range(n_receivers)]
    tokens = [get_token(base, nm) for nm in names]
    gid = http(base, "/api/groups/create", {"name": f"bench {run}", "members": names}, sender)["id"]
    chat = f"g:{gid}"
    lat, tasks = [], []
    for tok in tokens:
        if proto == "ws":
            tasks.append(asyncio.create_task(ws_receiver(base, tok, run, chat, lat)))
        else:
            threading.Thread(target=sse_receiver, args=(base, tok, run, chat, lat), daemon=True).start()
    await asyncio.sleep(1.0)                 # let every receiver finish connecting

    async def post(i):
        text = f"{run}:{i}:{time.perf_counter()}"
        body = {"cid": secrets.token_hex(8), "chat": chat, "text": text}
        await asyncio.to_thread(http, base, "/api/send", body, sender)

    if proto == "ws":
        import websockets
        async with websockets.connect(base.replace("http", "ws", 1) + f"/ws?token={sender}") as ws:
            for i in range(n_messages):
                text = f"{run}:{i}:{time.perf_counter()}"
                await ws.send(json.dumps({"type": "send", "cid": secrets.token_hex(8), "chat": chat, "text": text}))
                await asyncio.sleep(interval)
    else:
        for i in range(n_messages):
            await post(i)
            await asyncio.sleep(interval)
    await asyncio.sleep(1.5)                 # allow the last copies to arrive
    for t in tasks:
        t.cancel()

    expected = n_receivers * n_messages
    ms = sorted(x * 1000 for x in lat)
    if not ms:
        return f"| {proto} | {n_receivers} | 0/{expected} | - | - | - |"
    p95 = ms[min(len(ms) - 1, int(len(ms) * 0.95))]
    return (f"| {proto} | {n_receivers} | {len(ms)}/{expected} | {statistics.mean(ms):.1f} | "
            f"{statistics.median(ms):.1f} | {p95:.1f} |")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--protocol", choices=["ws", "sse", "both"], default="both")
    ap.add_argument("--receivers", type=int, nargs="+", default=[1, 10])
    ap.add_argument("--messages", type=int, default=50)
    ap.add_argument("--interval", type=float, default=0.05, help="seconds between messages")
    a = ap.parse_args()
    base = f"http://{a.host}:{a.port}"
    protos = ["ws", "sse"] if a.protocol == "both" else [a.protocol]
    print("| protocol | receivers | delivered | avg ms | median ms | p95 ms |")
    print("|---|---|---|---|---|---|")
    for proto in protos:
        for n in a.receivers:
            print(await run_once(base, proto, n, a.messages, a.interval), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
