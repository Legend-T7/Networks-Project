"use strict";
/*NetChat client
 *
 *  - Every outgoing message gets a random client id (cid) and waits in S.pending
 *    until the server confirms it. On every (re)connect all pending messages are
 *    re-sent. The server ignores repeats of a cid, so a retry never duplicates.
 *  - Every incoming message has a server id. We keep the highest one (S.lastId)
 *    and present it when reconnecting, so the server sends only what we missed.
 *    Messages are stored in a Map keyed by id, so an overlap never duplicates.
 *
 */
//saved state, cache, receiving, sending, drawing chats and groups

const $ = (id) => document.getElementById(id);

/* localStorage can throw (private mode, blocked): never let that break the app */
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* ignore */ } },
  del(k) { try { localStorage.removeItem(k); } catch { /* ignore */ } },
};
const KEY = { session: "netchat.session", proto: "netchat.proto", cache: (u) => "netchat.cache." + u };

const S = {
  user: null, token: null,
  proto: store.get(KEY.proto) || "ws",     // "ws" or "sse"
  chat: null,                              // open chat key
  msgs: new Map(),                         // server id -> message
  pending: [],                             // sent but not yet confirmed
  lastId: 0, epoch: null,                  // epoch = id of the server database; changes if it was reset
  groups: [],                              // [{id, name}]
  dms: [],                                 // usernames I have a direct chat with
  cleared: {},                             // chat key -> messages up to this id were deleted by me
  info: {},                                // group id -> last fetched {name, members}
  unread: {},
  conn: null, online: false, retry: 0, timer: null, lastPong: 0, rtts: [], saveTimer: null, poll: null,
};

/* ---------- local cache (a reload shows history instantly and resumes from lastId) ---------- */
function loadCache() {
  try {
    const c = JSON.parse(store.get(KEY.cache(S.user)) || "{}");
    S.lastId = c.lastId || 0; S.epoch = c.epoch || null;
    S.msgs = new Map((c.msgs || []).map((m) => [m.id, m]));
    S.pending = c.pending || [];
    S.groups = c.groups || []; S.dms = c.dms || []; S.cleared = c.cleared || {};
  } catch { /* corrupt cache: start empty */ }
}
function save() {
  clearTimeout(S.saveTimer);
  S.saveTimer = setTimeout(() => store.set(KEY.cache(S.user), JSON.stringify({
    lastId: S.lastId, epoch: S.epoch, msgs: [...S.msgs.values()], pending: S.pending,
    groups: S.groups, dms: S.dms, cleared: S.cleared })), 300);
}
function resetCache() {   // the server database was wiped: our lastId is meaningless
  S.msgs.clear(); S.lastId = 0; S.pending = []; S.unread = {}; save(); refreshDirectory(); connect();
}

/* ---------- incoming ---------- */
function handle(ev) {
  switch (ev.type) {
    // hello: check the server database was not reset
    case "hello":
      if ((S.epoch && ev.epoch !== S.epoch) || ev.max_id < S.lastId) { S.epoch = ev.epoch; resetCache(); }
      else if (S.epoch !== ev.epoch) { S.epoch = ev.epoch; save(); }
      break;
    case "msg": addMessage(ev); break;
    case "ack": resolvePending(ev.cid); break;
    case "pong": S.lastPong = Date.now(); break;
    case "sync":   // group or chat list changed somewhere: refresh at once
      refreshDirectory();
      if ($("dlg-info").open && S.chat && isGroup(S.chat)) openInfo(true);
      break;
    case "error":
      toast(ev.detail);
      if (ev.cid) { S.pending = S.pending.filter((p) => p.cid !== ev.cid); save(); renderLog(); }
      break;
  }
}
// new message: ignore if same id already here (no duplicates on screen), save lastId
function addMessage(m) {
  if (S.msgs.has(m.id) || m.id <= (S.cleared[m.chat] || 0)) return;   // duplicate or deleted by me: ignore
  S.msgs.set(m.id, m);
  S.lastId = Math.max(S.lastId, m.id);
  if (!isGroup(m.chat)) { const o = otherOf(m.chat); if (!S.dms.includes(o)) S.dms = [...S.dms, o].sort(); }
  if (m.sender === S.user) resolvePending(m.cid);
  else if (m.chat !== S.chat || document.hidden) S.unread[m.chat] = (S.unread[m.chat] || 0) + 1;
  save();
  renderSidebar();
  if (m.chat === S.chat) renderLog();
}
// ack: remove from pending, measure round-trip time (rtt)
function resolvePending(cid) {
  const i = S.pending.findIndex((p) => p.cid === cid);
  if (i < 0) return;
  const [p] = S.pending.splice(i, 1);
  if (p.t0 != null) { S.rtts.push(performance.now() - p.t0); if (S.rtts.length > 20) S.rtts.shift(); updateStats(); }
  save(); renderLog(); renderSidebar();
}

/* ---------- outgoing ---------- */
// send: new cid, put in pending (outbox) first, then transmit
function send(text) {
  const entry = { cid: uuid(), chat: S.chat, text, ts: Date.now() / 1000, t0: null };
  S.pending.push(entry);
  save(); renderLog(); renderSidebar();
  transmit(entry);
}
function transmit(entry) {
  if (!S.online) return;                           // stays pending; flushPending() retries on reconnect
  entry.t0 = performance.now();
  if (S.proto === "ws") {
    S.conn.send(JSON.stringify({ type: "send", cid: entry.cid, chat: entry.chat, text: entry.text }));
  } else {
    api("/api/send", { cid: entry.cid, chat: entry.chat, text: entry.text })
      .then(() => resolvePending(entry.cid))
      .catch((e) => {
        if (e.status === 400) { toast(e.message); S.pending = S.pending.filter((p) => p.cid !== entry.cid); save(); renderLog(); }
        else if (e.status === 401) logout();
        /* network error: stay pending and retry later */
      });
  }
}
// resend everything still pending after reconnect
function flushPending() { S.pending.slice().forEach(transmit); }

/* ---------- rendering (text is always inserted with textContent, so messages can't inject HTML) ---------- */
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
function conversations() {
  const last = new Map();   // chat key -> newest message (or pending one)
  for (const m of S.msgs.values()) { const c = last.get(m.chat); if (!c || m.id > c.id) last.set(m.chat, m); }
  for (const p of S.pending) last.set(p.chat, { id: Infinity, sender: S.user, text: p.text, ts: p.ts });
  const list = S.groups.map((g) => ({ key: "g:" + g.id, title: g.name, group: true }))
    .concat(S.dms.map((u) => ({ key: dmKey(S.user, u), title: u, group: false })));
  for (const c of list) c.last = last.get(c.key);
  return list.sort((a, b) => ((b.last ? b.last.ts : 0) - (a.last ? a.last.ts : 0)) || a.title.localeCompare(b.title));
}
function renderSidebar() {
  const ul = $("convs");
  const list = conversations();
  $("no-convs").hidden = list.length > 0;
  ul.replaceChildren();
  for (const c of list) {
    const b = el("button", c.key === S.chat ? "active" : "");
    const av = el("div", "avatar"); setAvatar(av, c.title, c.group);
    const top = el("div", "conv-top");
    top.append(el("span", "name", c.title), el("span", "conv-time", c.last ? fmtTime(c.last.ts) : ""));
    const bottom = el("div", "conv-bottom");
    let preview = "";
    if (c.last) preview = (c.last.sender === S.user ? "You: " : c.group ? c.last.sender + ": " : "") + c.last.text;
    bottom.append(el("span", "conv-preview", preview));
    if (S.unread[c.key]) bottom.append(el("span", "badge", String(S.unread[c.key])));
    const main = el("div", "conv-main"); main.append(top, bottom);
    b.append(av, main);
    b.onclick = () => selectChat(c.key);
    const li = el("li"); li.append(b); ul.append(li);
  }
}
function groupSubtitle() {
  const info = S.info[S.chat.slice(2)];
  return info ? info.members.map((m) => (m.username === S.user ? "You" : m.username)).join(", ") : "tap for group info";
}
function renderChat() {
  const open = !!S.chat;
  $("empty").hidden = open; $("chat-body").hidden = !open;
  $("app").classList.toggle("in-chat", open);
  if (!open) return;
  const group = isGroup(S.chat), title = chatTitle(S.chat);
  setAvatar($("chat-avatar"), title, group);
  $("chat-title").textContent = title;
  $("chat-sub").textContent = group ? groupSubtitle() : "";
  $("btn-info").hidden = !group; $("btn-delete").hidden = group;
  renderLog();
}
function bubble(m, pending) {
  const mine = m.sender === S.user;
  const li = el("li", (mine ? "out" : "in") + (pending ? " pending" : ""));
  if (!mine && isGroup(m.chat)) { const w = el("span", "who", m.sender); w.style.color = colorOf(m.sender); li.append(w); }
  li.append(el("span", "txt", m.text));
  const meta = el("span", "meta", fmtTime(m.ts) + (mine ? " " : ""));
  if (mine) meta.append(el("span", "tick", pending ? "\u{1F552}" : "✓"));
  li.append(meta);
  return li;
}
function renderLog() {
  if (!S.chat) return;
  const log = $("log");
  const items = [...S.msgs.values()].filter((m) => m.chat === S.chat).sort((a, b) => a.id - b.id).slice(-300);
  log.replaceChildren();
  for (const m of items) log.append(bubble(m, false));
  for (const p of S.pending) if (p.chat === S.chat) log.append(bubble({ ...p, sender: S.user }, true));
  log.scrollTop = log.scrollHeight;
}
function updateStats() {
  const n = S.rtts.length;
  $("stats").textContent = n ? `RTT ${Math.round(S.rtts.reduce((a, b) => a + b, 0) / n)} ms` : "";
}
function renderAll() { renderSidebar(); renderChat(); updateStats(); }
function selectChat(key) {
  S.chat = key; S.unread[key] = 0;
  renderAll();
  if (isGroup(key)) fetchGroup(key.slice(2));
  if (window.innerWidth > 720) $("text").focus();
}

/* ---------- group info (members, admins, add, leave) ---------- */
async function openInfo(refreshOnly) {
  const gid = S.chat.slice(2);
  try {
    const info = await api("/api/groups/" + gid);
    S.info[gid] = info;
    const me = info.members.find((m) => m.username === S.user);
    const iAmAdmin = !!(me && me.admin);
    $("info-title").textContent = info.name;
    $("info-count").textContent = `${info.members.length} member${info.members.length === 1 ? "" : "s"}`;
    $("info-add").hidden = !iAmAdmin;
    $("info-error").textContent = "";
    const ul = $("info-members");
    ul.replaceChildren();
    for (const m of info.members) {
      const li = el("li");
      const av = el("div", "avatar"); setAvatar(av, m.username, false);
      li.append(av, el("span", "grow", m.username + (m.username === S.user ? " (You)" : "")));
      if (m.admin) li.append(el("span", "tag", "Group admin"));
      else if (iAmAdmin) {
        const b = el("button", "secondary", "Make admin");
        b.onclick = async () => {
          try { await api(`/api/groups/${gid}/admin`, { username: m.username }); openInfo(true); }
          catch (e) { $("info-error").textContent = e.message; }
        };
        li.append(b);
      }
      ul.append(li);
    }
    if (!refreshOnly) $("dlg-info").showModal();
    renderChat();
  } catch (e) { toast(e.message); }
}


//helpers, login, chat list, connection and reconnect, button wiring

/* ---------- small helpers ---------- */
function uuid() {   // crypto.randomUUID needs HTTPS; getRandomValues also works over plain http
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}
const dmKey = (a, b) => { const [x, y] = [a, b].sort(); return `d:${x}|${y}`; };
const isGroup = (key) => key.startsWith("g:");
const otherOf = (key) => key.slice(2).split("|").find((u) => u !== S.user) || S.user;
function chatTitle(key) {
  if (isGroup(key)) { const g = S.groups.find((x) => "g:" + x.id === key); return g ? g.name : "Group"; }
  return otherOf(key);
}
function chatExists(key) {
  return isGroup(key) ? S.groups.some((g) => "g:" + g.id === key) : S.dms.includes(otherOf(key));
}
function colorOf(name) {   // stable colour per name, used for avatars and sender names
  let h = 0;
  for (const c of name) h = (h * 31 + c.charCodeAt(0)) % 360;
  return `hsl(${h} 45% 42%)`;
}
function setAvatar(el, name, group) {
  el.textContent = group ? "\u{1F465}" : name.charAt(0);
  el.style.background = colorOf(name);
}
function fmtTime(ts) {
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString()
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { day: "numeric", month: "short" });
}
function toast(text) {
  const t = $("toast");
  t.textContent = text; t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), 3000);
}
async function api(path, body) {
  const opts = { headers: { "Content-Type": "application/json" } };
  if (S.token) opts.headers.Authorization = "Bearer " + S.token;
  if (body !== undefined) { opts.method = "POST"; opts.body = JSON.stringify(body); }
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const e = new Error(typeof data.detail === "string" ? data.detail : "invalid input");
    e.status = res.status;
    throw e;
  }
  return data;
}

/* ---------- login ---------- */
async function authenticate(kind) {
  try {
    const d = await api("/api/" + kind, { username: $("username").value.trim(), password: $("password").value });
    S.token = d.token; S.user = d.username;
    store.set(KEY.session, JSON.stringify({ token: d.token, user: d.username }));
    await startApp();
  } catch (e) { $("auth-error").textContent = e.message; }
}
function logout() { store.del(KEY.session); location.reload(); }

async function startApp() {
  loadCache();
  $("auth").hidden = true; $("app").hidden = false;
  $("proto").value = S.proto;
  $("me-name").textContent = S.user;
  setAvatar($("me-avatar"), S.user, false);
  renderAll();
  await refreshDirectory();
  connect();
  clearInterval(S.poll);
  S.poll = setInterval(refreshDirectory, 15000);   // safety net; the server also pushes "sync" events
}

/* ---------- chat list from the server ---------- */
async function refreshDirectory() {
  try {
    const d = await api("/api/directory");
    // groups I left (or was removed from) disappear together with their cached messages
    const gone = S.groups.filter((g) => !d.groups.some((n) => n.id === g.id));
    for (const g of gone) for (const [id, m] of S.msgs) if (m.chat === "g:" + g.id) S.msgs.delete(id);
    S.pending = S.pending.filter((p) => !gone.some((g) => p.chat === "g:" + g.id));
    S.groups = d.groups; S.cleared = d.cleared;
    for (const [id, m] of S.msgs) if (m.id <= (S.cleared[m.chat] || 0)) S.msgs.delete(id);   // chats I deleted
    // direct chats = server list + any chat I already hold newer messages for (protects against a stale reply)
    const names = new Set(d.dms);
    for (const m of S.msgs.values()) if (!isGroup(m.chat)) names.add(otherOf(m.chat));
    S.dms = [...names].sort();
    if (S.chat && !chatExists(S.chat)) S.chat = null;
    save(); renderAll();
    if (S.chat && isGroup(S.chat)) fetchGroup(S.chat.slice(2));
  } catch (e) { if (e.status === 401) logout(); /* other errors: offline, keep the cache */ }
}
async function fetchGroup(gid) {
  try { S.info[gid] = await api("/api/groups/" + gid); if (S.chat === "g:" + gid) renderChat(); } catch { /* ignore */ }
}

/* ---------- connection (both protocols) ---------- */
function setStatus(online) {
  S.online = online;
  const el = $("status");
  el.textContent = online ? "online" : "offline";
  el.className = "sub " + (online ? "online" : "offline");
}
// connect: open WebSocket or SSE with token + last_id (catch-up)
function connect() {
  clearTimeout(S.timer);
  if (S.conn) { S.conn.onclose = S.conn.onerror = null; S.conn.close(); }
  setStatus(false);
  const q = `token=${encodeURIComponent(S.token)}&last_id=${S.lastId}`;
  if (S.proto === "ws") {
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws?${q}`);
    S.conn = ws;
    ws.onopen = () => { S.retry = 0; S.lastPong = Date.now(); setStatus(true); flushPending(); };
    ws.onmessage = (e) => handle(JSON.parse(e.data));
    ws.onclose = scheduleReconnect;
  } else {
    const es = new EventSource(`/sse?${q}`);   // the browser also resends Last-Event-ID by itself
    S.conn = es;
    es.onopen = () => { S.retry = 0; setStatus(true); flushPending(); };
    es.onmessage = (e) => handle(JSON.parse(e.data));
    es.onerror = () => { setStatus(false); if (es.readyState === EventSource.CLOSED) scheduleReconnect(); };
  }
}
function scheduleReconnect() {
  setStatus(false);
  clearTimeout(S.timer);
  S.timer = setTimeout(connect, Math.min(500 * 2 ** S.retry++, 8000));   // exponential back-off, max 8 s
}
setInterval(() => {   // heartbeat: detects a link that died without a close frame (phone left Wi-Fi)
  if (S.proto !== "ws" || !S.conn || S.conn.readyState !== WebSocket.OPEN) return;
  if (Date.now() - S.lastPong > 40000) { S.conn.onclose = null; S.conn.close(); scheduleReconnect(); return; }
  S.conn.send(JSON.stringify({ type: "ping", t: Date.now() }));
}, 15000);
function reconnectNow() { if (S.user) { S.retry = 0; connect(); } }   // safe: catch-up uses last_id, duplicates are ignored
document.addEventListener("visibilitychange", () => {   // phone unlocked / tab shown again
  if (!document.hidden && (!S.online || (S.proto === "ws" && Date.now() - S.lastPong > 20000))) reconnectNow();
});
window.addEventListener("online", reconnectNow);   // network is back (e.g. airplane mode off): the old socket may be dead even if it looks open


/* ---------- wiring ---------- */
document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => b.closest("dialog").close()));
$("auth-form").onsubmit = (e) => { e.preventDefault(); authenticate("login"); };
$("register").onclick = () => authenticate("register");
$("btn-menu").onclick = () => $("dlg-menu").showModal();
$("logout").onclick = logout;
// protocol switch (ws / sse)
$("proto").onchange = (e) => { S.proto = e.target.value; store.set(KEY.proto, S.proto); S.retry = 0; connect(); };
$("btn-back").onclick = () => { S.chat = null; renderAll(); };
$("chat-head").onclick = () => { if (S.chat && isGroup(S.chat)) openInfo(); };
$("btn-info").onclick = () => openInfo();

const ta = $("text");
function fitComposer() { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 120) + "px"; }
ta.addEventListener("input", fitComposer);
ta.addEventListener("keydown", (e) => {   // desktop: Enter sends, Shift+Enter = new line; phones: Enter = new line, button sends
  if (e.key === "Enter" && !e.shiftKey && !window.matchMedia("(pointer: coarse)").matches) {
    e.preventDefault();
    $("composer").requestSubmit();
  }
});
$("composer").onsubmit = (e) => {
  e.preventDefault();
  const text = ta.value;                    // sent exactly as typed
  if (text.trim() && S.chat) { send(text); ta.value = ""; fitComposer(); }
};

$("btn-new-chat").onclick = () => { $("chat-user").value = ""; $("chat-error").textContent = ""; $("dlg-chat").showModal(); $("chat-user").focus(); };
$("chat-form").onsubmit = async (e) => {
  e.preventDefault();
  const username = $("chat-user").value.trim();
  if (!username) return;
  try {
    const d = await api("/api/chats/open", { username });
    $("dlg-chat").close();
    await refreshDirectory();
    selectChat(d.chat);
  } catch (err) { $("chat-error").textContent = err.message; }
};

$("btn-new-group").onclick = () => {
  $("group-name").value = ""; $("group-members").value = ""; $("group-error").textContent = "";
  $("dlg-group").showModal(); $("group-name").focus();
};
$("group-form").onsubmit = async (e) => {
  e.preventDefault();
  const name = $("group-name").value.trim();
  const members = $("group-members").value.split(",").map((s) => s.trim()).filter(Boolean);
  try {
    const d = await api("/api/groups/create", { name, members });
    $("dlg-group").close();
    await refreshDirectory();
    selectChat("g:" + d.id);
  } catch (err) { $("group-error").textContent = err.message; }
};

$("info-add").onsubmit = async (e) => {
  e.preventDefault();
  const username = $("info-user").value.trim();
  if (!username) return;
  try {
    await api(`/api/groups/${S.chat.slice(2)}/add`, { username });
    $("info-user").value = "";
    openInfo(true);
  } catch (err) { $("info-error").textContent = err.message; }
};
$("info-leave").onclick = async () => {
  if (!confirm("Leave this group? You will stop receiving its messages.")) return;
  try {
    await api(`/api/groups/${S.chat.slice(2)}/leave`, {});
    $("dlg-info").close();
    S.chat = null;
    await refreshDirectory();
  } catch (err) { $("info-error").textContent = err.message; }
};

$("btn-delete").onclick = async () => {
  if (!confirm("Delete this chat? The messages are removed for you only.")) return;
  const other = otherOf(S.chat), key = S.chat;
  try {
    await api("/api/chats/delete", { username: other });
    for (const [id, m] of S.msgs) if (m.chat === key) S.msgs.delete(id);
    S.pending = S.pending.filter((p) => p.chat !== key);
    S.dms = S.dms.filter((u) => u !== other);
    S.chat = null;
    await refreshDirectory();
  } catch (err) { toast(err.message); }
};

(async () => {   // resume a saved session
  try {
    const s = JSON.parse(store.get(KEY.session) || "null");
    if (s) { S.token = s.token; S.user = s.user; await startApp(); }
  } catch { /* fall through to the login form */ }
})();
