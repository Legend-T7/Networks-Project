"""Latency benchmark for the two protocols.

One sender posts messages to a new group; N receivers (logged in as separate
users) listen. For every delivered copy we measure  arrival time - send time  using
this process's own clock, so the numbers are real end-to-end latency (sender ->
server -> receiver) without any clock-sync problem.

Usage (server must be running; needs `pip install -r requirements.txt`):
    python benchmark.py --host 192.168.1.20 --receivers 1 10 50 --messages 100
    python benchmark.py --receivers 1 10 --csv results/localhost.csv   # also save every sample
Run it on the server laptop for a baseline, then from another machine on the Wi-Fi
(near and far from the access point) to see the effect of the network.

Every message is numbered (0, 1, 2 ...), so for each receiver the script also counts
missing numbers (message loss) and repeated numbers (duplication), the same check the
TA does by hand with numbered messages.
"""
import argparse
import asyncio
import csv
import json
import os
import secrets
import socket
import statistics
import threading
import time
import urllib.error
import urllib.request


# talking to the server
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


# receivers: time each message and note its number
def record(lat, run, chat, ev, got):
    """Store latency and message number for a benchmark message of this run (ignore anything else)."""
    if ev.get("type") == "msg" and ev["chat"] == chat:
        tag, num, sent = ev["text"].split(":")
        if tag == run:
            lat.append(time.perf_counter() - float(sent))
            got.append(int(num))             # which numbered message this receiver got


async def ws_receiver(base, token, run, chat, lat, got):
    import websockets
    url = base.replace("http", "ws", 1) + f"/ws?token={token}"
    async with websockets.connect(url) as ws:
        async for raw in ws:
            record(lat, run, chat, json.loads(raw), got)


def sse_receiver(base, token, run, chat, lat, got, streams):
    r = urllib.request.urlopen(f"{base}/sse?token={token}")
    streams.append(r)                        # so run_once can close it when the run ends
    try:
        for line in r:
            line = line.decode().strip()
            if line.startswith("data:"):
                record(lat, run, chat, json.loads(line[5:]), got)
    except (OSError, ValueError, AttributeError):
        pass                                 # stream was closed by run_once: normal end


# one run: 1 sender, n receivers in a new group
async def run_once(base, proto, n_receivers, n_messages, interval, writer=None):
    run = secrets.token_hex(4)
    sender = get_token(base, "bench_sender")
    names = [f"bench_r{i}" for i in range(n_receivers)]
    tokens = [get_token(base, nm) for nm in names]
    gid = http(base, "/api/groups/create", {"name": f"bench {run}", "members": names}, sender)["id"]
    chat = f"g:{gid}"
    lat, tasks, streams = [], [], []
    gots = [[] for _ in tokens]              # numbers each receiver got, to spot gaps and repeats
    for tok, got in zip(tokens, gots):
        if proto == "ws":
            tasks.append(asyncio.create_task(ws_receiver(base, tok, run, chat, lat, got)))
        else:
            threading.Thread(target=sse_receiver, args=(base, tok, run, chat, lat, got, streams),
                             daemon=True).start()
    await asyncio.sleep(1.0)                 # let every receiver finish connecting

    async def post(i):
        text = f"{run}:{i}:{time.perf_counter()}"
        body = {"cid": secrets.token_hex(8), "chat": chat, "text": text}
        await asyncio.to_thread(http, base, "/api/send", body, sender)

    # send numbered messages with the send time inside the text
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
    for r in streams:                        # end the SSE connections too, so receivers of this
        try:                                 # run do not linger and load the next run
            r.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass

    expected = n_receivers * n_messages
    # loss and duplicate check
    # missing = numbers a receiver never got; duplicates = numbers it got more than once
    missing = sum(n_messages - len(set(g)) for g in gots)
    dups = sum(len(g) - len(set(g)) for g in gots)
    ms = sorted(x * 1000 for x in lat)
    if writer:                               # one CSV row per delivered copy
        for x in ms:
            writer.writerow([proto, n_receivers, n_messages, f"{x:.3f}"])
    if not ms:
        return f"| {proto} | {n_receivers} | 0/{expected} | {missing} | {dups} | - | - | - |"
    # p95 = 95% of messages were faster than this
    p95 = ms[min(len(ms) - 1, int(len(ms) * 0.95))]
    return (f"| {proto} | {n_receivers} | {len(ms)}/{expected} | {missing} | {dups} | {statistics.mean(ms):.1f} | "
            f"{statistics.median(ms):.1f} | {p95:.1f} |")


# command line options
async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--protocol", choices=["ws", "sse", "both"], default="both")
    ap.add_argument("--receivers", type=int, nargs="+", default=[1, 10])
    ap.add_argument("--messages", type=int, default=50)
    ap.add_argument("--interval", type=float, default=0.05, help="seconds between messages")
    ap.add_argument("--csv", help="also save every latency sample to this CSV file")
    a = ap.parse_args()
    base = f"http://{a.host}:{a.port}"
    protos = ["ws", "sse"] if a.protocol == "both" else [a.protocol]
    print("| protocol | receivers | delivered | missing | duplicates | avg ms | median ms | p95 ms |")
    print("|---|---|---|---|---|---|---|---|")
    if a.csv:                                # create the results/ folder if it is missing
        os.makedirs(os.path.dirname(a.csv) or ".", exist_ok=True)
    out = open(a.csv, "w", newline="") if a.csv else None
    writer = csv.writer(out) if out else None
    if writer:
        writer.writerow(["protocol", "receivers", "messages", "latency_ms"])
    try:
        for proto in protos:
            for n in a.receivers:
                print(await run_once(base, proto, n, a.messages, a.interval, writer), flush=True)
    finally:
        if out:
            out.close()
            print(f"\nsaved every sample to {a.csv}")


if __name__ == "__main__":
    asyncio.run(main())
