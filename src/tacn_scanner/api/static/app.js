// Scanner web UI. The list: /api/transmissions, kept up to date over a WebSocket (/api/ws). Listen live:
// a second WebSocket subscription with its own filters, whose transmissions are played as they arrive.
"use strict";

const PAGE = 100;        // rows per page; the live page keeps only the newest PAGE
const MAX_QUEUE = 20;    // live transmissions waiting to be played; beyond this the oldest are dropped
const $ = (id) => document.getElementById(id);
const emptyFilters = () => ({ category: [], agency: "", tgid: [], q: "", rid: "" });

const state = {
  filters: emptyFilters(),   // the list's
  talkgroups: [],
  rows: [],            // [{t, el}] newest first (by time, then id)
  ids: new Set(),
  page: 0,             // 0: the live page (newest PAGE rows); n: the nth page of history
  cursors: [],         // cursors[n]: {ts, id} of the last row of page n-1; page n starts after it
  more: false,         // older rows exist
  away: 0,             // live transmissions that arrived while on a history page
  paused: false,
  pending: [],         // transmissions that arrived while paused
  unseen: 0,           // arrived while scrolled down
  loadSeq: 0,
  loadedAt: 0,         // when the live page last finished loading
};

const listen = {
  on: false,
  filters: emptyFilters(),
  queue: [],           // live transmissions waiting to be played
  dropped: 0,
};

let playing = null;    // {t, endAt, live, done}: what the player is playing

// ---------------------------------------------------------------- helpers

function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k === "style") e.style.cssText = v;  // through the CSSOM: the CSP blocks style attributes
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v);
  }
  for (const c of children) if (c !== null && c !== undefined) e.append(c);
  return e;
}

const CATEGORY_LABELS = { law: "Law", fire: "Fire", ems: "EMS", interop: "Interop" };
const categoryLabel = (c) => CATEGORY_LABELS[c] || c.charAt(0).toUpperCase() + c.slice(1);

function tgColor(tgid) {
  return `hsl(${Math.round((tgid * 137.508) % 360)} 70% 68%)`;
}

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

function clock(d) {
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

function ago(date) {
  const s = Math.max(0, (Date.now() - date.getTime()) / 1000);
  if (s < 60) return `${Math.round(s)} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return date.toLocaleString();
}

function debounce(fn, ms) {
  let timer;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), ms); };
}

// localStorage can be disabled (it throws then) or hold anything: settings are only a convenience.
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* not saved */ } },
};

const isTgid = (x) => Number.isInteger(x) && x > 0;

function cleanFilters(f) {
  // Filters from storage, with anything of the wrong shape dropped.
  const strings = (a) => (Array.isArray(a) ? a.filter((x) => typeof x === "string") : []);
  return {
    ...emptyFilters(),
    category: strings(f.category),
    agency: typeof f.agency === "string" ? f.agency : "",
    tgid: Array.isArray(f.tgid) ? f.tgid.filter(isTgid) : [],
    rid: typeof f.rid === "string" ? f.rid : "",
  };
}

const ridOf = (f) => (/^\d+$/.test(f.rid.trim()) ? Number(f.rid.trim()) : null);

function params(f, extra = {}) {
  const p = new URLSearchParams();
  f.category.forEach((c) => p.append("category", c));
  if (f.agency) p.append("agency", f.agency);
  f.tgid.forEach((t) => p.append("tgid", t));
  if (f.q.trim()) p.append("q", f.q.trim());
  if (ridOf(f) !== null) p.append("rid", ridOf(f));
  for (const [k, v] of Object.entries(extra)) p.append(k, v);
  return p;
}

async function getJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  return r.json();
}

// ---------------------------------------------------------------- live feed (WebSocket)

class FeedSocket {
  // One subscription to /api/ws. Reconnects on its own (1 s, doubling to 15 s) and resumes after
  // the last transmission id it saw. subscribe() again to change the filters on the same socket.
  // maxResumeMs: after a disconnection longer than this, carry on from the present instead of replaying.
  constructor({ onTransmission, onReady = () => {}, onGap = () => {}, onState = () => {}, maxResumeMs = Infinity }) {
    Object.assign(this, { onTransmission, onReady, onGap, onState, maxResumeMs });
    this.lostAt = null;    // when the connection dropped
    this.ws = null;
    this.sub = 0;          // messages for older subscriptions are ignored
    this.cursor = 0;
    this.retry = 1000;
    this.filters = null;
    this.closed = true;
  }

  get isOpen() { return !!this.ws && this.ws.readyState === WebSocket.OPEN; }

  subscribe(filters, after) {
    this.filters = filters;
    this.sub++;
    this.cursor = after || 0;
    this.closed = false;
    if (this.isOpen) this.send();
    else this.open();
  }

  invalidate() {
    // Ignore whatever the current subscription still delivers, until the next subscribe().
    this.sub++;
  }

  close() {
    this.closed = true;
    const ws = this.ws;
    this.ws = null;
    if (ws) ws.close();
  }

  send() {
    const f = this.filters;
    const rid = ridOf(f);
    this.ws.send(JSON.stringify({
      type: "subscribe", id: this.sub, after: this.cursor || null,
      category: f.category, agency: f.agency ? [f.agency] : [], tgid: f.tgid,
      rid: rid === null ? [] : [rid], q: f.q.trim() || null,
    }));
  }

  open() {
    if (this.ws && this.ws.readyState <= WebSocket.OPEN) return;  // connecting: onopen subscribes
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`);
    this.ws = ws;
    this.onState("connecting");
    ws.onopen = () => {
      this.retry = 1000;
      if (this.lostAt !== null && Date.now() - this.lostAt > this.maxResumeMs) this.cursor = 0;
      this.lostAt = null;
      this.send();
    };
    ws.onmessage = (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch (err) { console.warn("feed: unreadable message", e.data); return; }
      if (this.ws !== ws) return;
      if (m.type === "error") {  // carries no `sub`: the server couldn't read a subscribe message
        console.warn("feed: the server refused a message:", m.detail);
        return;
      }
      if (m.sub !== this.sub) return;
      if (m.type === "transmission") {
        this.cursor = Math.max(this.cursor, m.data.id);
        this.onTransmission(m.data);
      } else if (m.type === "ready") {
        // The replay is done up to last_id. Taken as is, not with max(): it is below the cursor when
        // the database was replaced and its ids went back, and resuming above it would skip new rows.
        this.cursor = m.last_id;
        this.onState("open");
        this.onReady();
      } else if (m.type === "position") {
        this.cursor = Math.max(this.cursor, m.last_id);
      } else if (m.type === "gap") {
        this.onGap();
      }
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      if (this.lostAt === null) this.lostAt = Date.now();
      this.onState("connecting");
      if (!this.closed) setTimeout(() => !this.closed && this.open(), this.retry);
      this.retry = Math.min(this.retry * 2, 15000);
    };
  }
}

// ---------------------------------------------------------------- filter controls

class FilterBar {
  // Category chips, agency, a talkgroup picker, radio ID, optionally text search, and Reset.
  // onChange(changes) gets the fields that changed; the owner applies them and calls sync().
  constructor(root, { search = false, onChange }) {
    this.root = root;
    this.search = search;
    this.onChange = onChange;
  }

  build(talkgroups) {
    this.talkgroups = talkgroups;
    const cats = [...new Set(talkgroups.map((t) => t.category).filter(Boolean))].sort();
    this.chips = el("div", { class: "chips", role: "group", "aria-label": "Category" },
      el("button", { type: "button", onclick: () => this.onChange({ category: [] }) }, "All"),
      ...cats.map((c) => el("button", {
        type: "button", "data-category": c, class: `cat-${c}`,
        onclick: () => {
          const cur = this.filters.category;
          this.onChange({ category: cur.includes(c) ? cur.filter((x) => x !== c) : [...cur, c] });
        },
      }, categoryLabel(c))));

    const agencies = [...new Set(talkgroups.map((t) => t.agency).filter(Boolean))].sort();
    this.agency = el("select", { "aria-label": "Agency", onchange: (e) => this.onChange({ agency: e.target.value }) },
      el("option", { value: "" }, "All agencies"), ...agencies.map((a) => el("option", { value: a }, a)));

    const groups = new Map();
    for (const t of talkgroups) {
      const g = t.agency || "Other";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(t);
    }
    const order = [...groups.keys()].sort((a, b) => (a === "Other") - (b === "Other") || a.localeCompare(b));
    this.tgSummary = el("summary", {}, "All talkgroups");
    this.tgList = el("div", {}, ...order.flatMap((g) => [
      el("h3", {}, g),
      ...groups.get(g).map((t) => el("label", {},
        el("input", {
          type: "checkbox", value: t.tgid,
          onchange: (e) => {
            const cur = this.filters.tgid.filter((x) => x !== t.tgid);
            this.onChange({ tgid: e.target.checked ? [...cur, t.tgid] : cur });
          },
        }),
        el("span", { style: `color:${tgColor(t.tgid)}` }, t.name),
        el("small", {}, String(t.tgid)))),
    ]));
    const picker = el("details", { class: "picker" }, this.tgSummary,
      el("div", { class: "picker-body" },
        el("div", { class: "picker-actions" },
          el("button", { type: "button", onclick: () => this.onChange({ tgid: [] }) }, "Clear")),
        this.tgList));

    this.q = this.search ? el("input", {
      type: "search", class: "q", placeholder: "Search text", "aria-label": "Search text", autocomplete: "off",
      oninput: debounce((e) => this.onChange({ q: e.target.value }), 400),
    }) : null;
    this.rid = el("input", {
      type: "search", class: "rid-input", placeholder: "Radio ID", "aria-label": "Radio ID",
      inputmode: "numeric", autocomplete: "off",
      oninput: debounce((e) => this.onChange({ rid: e.target.value }), 400),
    });
    const reset = el("button", { type: "button", onclick: () => this.onChange(emptyFilters()) }, "Reset");
    this.root.replaceChildren(...[this.chips, this.agency, picker, this.q, this.rid, reset].filter(Boolean));
  }

  sync(f) {
    this.filters = f;
    if (!this.chips) return;
    for (const b of this.chips.children) {
      const c = b.dataset.category;
      b.setAttribute("aria-pressed", String(c ? f.category.includes(c) : f.category.length === 0));
    }
    this.agency.value = f.agency;
    for (const box of this.tgList.querySelectorAll("input")) box.checked = f.tgid.includes(Number(box.value));
    const names = f.tgid.map((id) => (this.talkgroups.find((t) => t.tgid === id) || { name: String(id) }).name);
    this.tgSummary.textContent = names.length === 0 ? "All talkgroups"
      : names.length === 1 ? names[0] : `${names.length} talkgroups`;
    if (this.q && document.activeElement !== this.q) this.q.value = f.q;
    if (document.activeElement !== this.rid) this.rid.value = f.rid;
  }
}

document.addEventListener("click", (e) => {  // close an open talkgroup picker when clicking elsewhere
  for (const d of document.querySelectorAll("details.picker[open]")) if (!d.contains(e.target)) d.open = false;
});

// ---------------------------------------------------------------- rows

function ms(t) {  // ISO strings carry the UTC offset, which changes with DST: compare parsed times
  if (t._ms === undefined) t._ms = Date.parse(t.time);
  return t._ms;
}

function newer(a, b) {  // true if transmission a sorts above b
  return ms(a) === ms(b) ? a.id > b.id : ms(a) > ms(b);
}

function renderText(t) {
  const box = el("div", { class: "text" });
  const words = t.words || [];
  let cursor = 0;
  for (const [w, p] of words) {
    const i = t.text.indexOf(w, cursor);
    if (!w || i < 0) continue;  // collapsed by clean_text(), or spaced differently
    if (i > cursor) box.append(t.text.slice(cursor, i));
    const cls = p < 0.5 ? "w-low" : p < 0.8 ? "w-mid" : null;
    box.append(cls ? el("span", { class: cls, title: `${Math.round(p * 100)}%` }, w) : w);
    cursor = i + w.length;
  }
  box.append(t.text.slice(cursor));
  return box;
}

function renderRow(t) {
  const d = new Date(t.time);
  const time = el("time", { datetime: t.time, title: d.toLocaleString() }, clock(d),
    sameDay(d, new Date()) ? null : el("span", { class: "date" }, d.toLocaleDateString()));
  const name = el("a", {
    class: "name", href: "#", style: `color:${tgColor(t.tgid)}`,
    title: `${t.talkgroup} (${t.tgid})${t.agency ? " · " + t.agency : ""} (click to show only this talkgroup)`,
    onclick: (e) => { e.preventDefault(); setFilters({ tgid: [t.tgid] }); },
  }, t.talkgroup);
  const meta = el("span", { class: "meta" },
    t.category ? el("span", { class: `cat cat-${t.category}` }, t.category) : null,
    t.rid ? el("button", {
      type: "button", class: "rid", title: "Show only this radio",
      "aria-label": `RID ${t.rid}: show only this radio`,
      onclick: () => setFilters({ rid: String(t.rid) }),
    }, `RID ${t.rid}`) : null);
  const row = el("li", { class: "tx", "data-id": t.id },
    el("button", {
      class: "play", type: "button", title: "Play this transmission", "aria-label": "Play",
      onclick: () => togglePlay(t),
    }, "▶"),
    time,
    el("div", { class: "tg" }, name, meta),
    renderText(t));
  if (playing && playing.t.id === t.id) row.classList.add("playing");
  return row;
}

function markCalls(i) {
  // A row continuing the call of the row above it is drawn as part of it.
  for (const j of [i, i + 1]) {
    const r = state.rows[j];
    if (r) r.el.classList.toggle("same-call", j > 0 && state.rows[j - 1].t.call_id === r.t.call_id);
  }
}

function insert(t, fresh) {
  if (state.ids.has(t.id)) return;
  const rows = state.rows;
  let lo = 0, hi = rows.length;  // rows is newest first; find the first row that t is newer than
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (newer(t, rows[mid].t)) hi = mid; else lo = mid + 1;
  }
  const i = lo;
  if (i >= PAGE) return;  // older than everything on the page
  const row = { t, el: renderRow(t) };
  $("feed").insertBefore(row.el, rows[i] ? rows[i].el : null);
  rows.splice(i, 0, row);
  state.ids.add(t.id);
  while (rows.length > PAGE) {  // keep the page at PAGE rows: the oldest moves to the next page
    const gone = rows.pop();
    gone.el.remove();
    state.ids.delete(gone.t.id);
    state.more = true;
  }
  markCalls(i);
  $("empty").hidden = true;
  if (fresh) {
    row.el.classList.add("fresh");
    if (i === 0 && window.scrollY > 120) { state.unseen++; updateBanner(); }
  }
}

function clearRows() {
  $("feed").replaceChildren();
  state.rows = [];
  state.ids = new Set();
  state.pending = [];
  state.unseen = 0;
  updateBanner();
}

function updateBanner() {
  const b = $("new-banner");
  const n = state.page ? state.away : state.paused ? state.pending.length : state.unseen;
  b.hidden = n === 0;
  b.textContent = state.page ? `${n} new · back to latest` : state.paused ? `${n} new · resume` : `↑ ${n} new`;
}

function updatePager() {
  $("newer").hidden = state.page === 0;
  $("older").hidden = !state.more;
  $("page-label").textContent = state.page ? `Page ${state.page + 1}`
    : state.rows.length ? `Latest ${state.rows.length}` : "";
}

// ---------------------------------------------------------------- the list

const listFeed = new FeedSocket({
  onTransmission: (t) => {
    noteLatest(new Date());
    if (state.page) { state.away++; updateBanner(); return; }
    if (state.paused) {
      state.pending.push(t);
      if (state.pending.length > PAGE) state.pending.shift();  // only the newest PAGE can be shown anyway
      updateBanner();
      return;
    }
    insert(t, true);
    updatePager();
  },
  onState: () => setStatus(currentStatus()),
  onGap: () => {  // missed more than the server can replay
    if (Date.now() - state.loadedAt < 10000) {  // reloading wouldn't help: carry on from the present
      listFeed.subscribe(state.filters, null);
      return;
    }
    if (state.page) listFeed.subscribe(state.filters, null);  // the live page reloads anyway on return
    else load();
  },
});

async function load() {
  // The live page: the newest PAGE rows, then a (re)subscription to the feed with these filters.
  const seq = ++state.loadSeq;
  state.page = 0;
  state.cursors = [];
  state.away = 0;
  listFeed.invalidate();  // what the old filters still deliver mustn't land in the new list
  clearRows();
  state.more = false;
  updatePager();  // page 0 now: hide ← Newer, which would go to page -1 while this loads
  setStatus("connecting");
  try {
    const page = await getJSON(`/api/transmissions?${params(state.filters, { limit: PAGE, words: true })}`);
    if (seq !== state.loadSeq) return;  // the filters changed meanwhile
    page.items.forEach((t) => insert(t, false));
    state.more = page.next_offset !== null;
    $("empty").hidden = page.items.length > 0;
    updatePager();
    state.loadedAt = Date.now();
    listFeed.subscribe(state.filters, page.last_id);  // replays anything stored since the page was read
  } catch (e) {
    if (seq === state.loadSeq) { setStatus("down"); setTimeout(() => seq === state.loadSeq && load(), 5000); }
  }
}

async function goPage(n) {
  // Page n of history. The feed stays subscribed: new transmissions are counted, not shown.
  if (n <= 0) { load(); window.scrollTo(0, 0); return; }
  let cursor = state.cursors[n];
  if (n > state.page) {
    if (!state.rows.length) return;
    const last = state.rows[state.rows.length - 1].t;
    cursor = { ts: last.ts, id: last.id };
  }
  if (!cursor) return;
  const seq = ++state.loadSeq;
  $("older").disabled = $("newer").disabled = true;
  try {
    const page = await getJSON(`/api/transmissions?${params(state.filters, {
      limit: PAGE, words: true, before_time: cursor.ts, before_id: cursor.id })}`);
    if (seq !== state.loadSeq) return;
    if (state.page === 0) state.away = 0;
    state.cursors[n] = cursor;  // only now: a failed fetch leaves everything as it was, to try again
    state.page = n;
    const away = state.away;
    clearRows();
    state.away = away;
    state.more = false;
    page.items.forEach((t) => insert(t, false));
    state.more = page.next_offset !== null;
    $("empty").hidden = page.items.length > 0;
    updatePager();
    updateBanner();
    setStatus(currentStatus());
    window.scrollTo(0, 0);
  } catch (e) {
    // The rows on screen are still page state.page: say so, and leave the buttons to try again.
    // The next successful load or change of the feed's state puts the status back.
    if (seq !== state.loadSeq) return;
    console.warn("page", n + 1, e);
    setStatus("down");
    $("page-label").textContent = `Couldn't load page ${n + 1}. Try again.`;
  } finally {
    $("older").disabled = $("newer").disabled = false;
  }
}

function currentStatus() {
  if (!listFeed.isOpen) return "connecting";
  return state.page ? "history" : state.paused ? "paused" : "live";
}

function setStatus(s) {
  const labels = { live: "Live", connecting: "Connecting", paused: "Paused", down: "Offline", history: "History" };
  const e = $("status");
  e.className = `status ${s}`;
  e.textContent = labels[s];
  $("pause").hidden = state.page > 0;  // also while "down" after a failed history fetch
}

let latest = null;
function noteLatest(d) { if (d && (!latest || d > latest)) latest = d; showLatest(); }
function showLatest() { $("latest").textContent = latest ? `last transcription ${ago(latest)}` : ""; }
async function pollHealth() {
  try {
    const h = await getJSON("/api/health");
    if (h.latest_transcription) noteLatest(new Date(h.latest_transcription));
  } catch (e) { /* the list's status shows connection trouble */ }
}

const listBar = new FilterBar($("list-filters"), { search: true, onChange: (c) => setFilters(c) });

function setFilters(changes) {
  Object.assign(state.filters, changes);
  listBar.sync(state.filters);
  const p = params(state.filters);
  history.replaceState(null, "", p.toString() ? `?${p}` : location.pathname);
  load();
}

function readURL() {
  const p = new URLSearchParams(location.search);
  state.filters = {
    category: p.getAll("category"),
    agency: p.get("agency") || "",
    tgid: p.getAll("tgid").map(Number).filter(isTgid),  // anything else gets a 422 from the API
    q: p.get("q") || "",
    rid: p.get("rid") || "",
  };
}

function resume() {
  state.paused = false;
  $("pause").setAttribute("aria-pressed", "false");
  $("pause").textContent = "Pause";
  const pending = state.pending;
  state.pending = [];
  pending.forEach((t) => insert(t, true));
  updatePager();
  updateBanner();
  setStatus(currentStatus());
}

// ---------------------------------------------------------------- audio

const player = $("player");

function rowEl(t) { return document.querySelector(`.tx[data-id="${t.id}"]`); }

function stopPlaying(replaced = false) {
  // Stop the player. `replaced`: something else starts right away, so don't move on to the queue.
  const p = playing;
  if (!p) return;
  playing = null;
  player.pause();
  const r = rowEl(p.t);
  if (r) r.classList.remove("playing");
  updateNow();
  if (!replaced && p.done) p.done();
}

function setPlaying(t, live, done) {
  playing = { t, endAt: t.offset + (t.duration ?? 5), live, done };
  const r = rowEl(t);
  if (r) r.classList.add("playing");
  updateNow();
}

function play(t, { live = false, done = null } = {}) {
  stopPlaying(true);
  setPlaying(t, live, done);
  const start = () => {
    if (!playing || playing.t !== t) return;
    player.currentTime = t.offset;
    player.play().catch(() => playing && playing.t === t && stopPlaying());
  };
  if (player.getAttribute("src") === t.audio_url && player.readyState >= 1) start();
  else {
    player.src = t.audio_url;
    player.addEventListener("loadedmetadata", start, { once: true });
    player.load();
  }
}

function togglePlay(t) {
  // A row's play button. While listening live, the queue carries on once it ends.
  if (playing && playing.t.id === t.id) { stopPlaying(); return; }
  listen.queue = listen.queue.filter((x) => x.id !== t.id);  // or it would play again from the queue
  play(t, { done: playNext });
}

function continueInCall() {
  // Move on to the next queued transmission without touching the player, if the recording runs on into
  // it. Stopping and seeking to it would repeat audio: timeupdate comes up to about 250 ms late.
  const next = listen.queue[0];
  if (!playing || !listen.on || !next || next.call_id !== playing.t.call_id) return false;
  // Not only the direct neighbour: the feed leaves out transmissions without text, however short.
  const follows = next.index === playing.t.index + 1
    || (next.index > playing.t.index && player.currentTime >= next.offset);
  if (!follows) return false;
  listen.queue.shift();
  const r = rowEl(playing.t);
  if (r) r.classList.remove("playing");
  setPlaying(next, true, liveDone);
  return true;
}

player.addEventListener("timeupdate", () => {
  while (playing && player.currentTime >= playing.endAt) {  // a short one can be over already: loop
    if (!continueInCall()) { stopPlaying(); return; }
  }
});
player.addEventListener("ended", () => {
  if (!player.ended) return;  // left over from before a seek: timeupdate had already stopped that one
  while (continueInCall());   // the file is over, so the rest of the call has been heard
  stopPlaying();
});
player.addEventListener("error", () => stopPlaying());

// ---------------------------------------------------------------- listen live

const listenFeed = new FeedSocket({
  onTransmission: (t) => {
    if (!listen.on) return;
    listen.queue.push(t);
    while (listen.queue.length > MAX_QUEUE) { listen.queue.shift(); listen.dropped++; }
    if (!playing) playNext();
    else updateNow();
  },
  onState: () => updateNow(),
  onGap: () => listenFeed.subscribe(listen.filters, null),  // too far behind to catch up: carry on from now
  maxResumeMs: 30000,  // after a longer outage (e.g. the laptop slept), don't play the backlog as if live
});

function playNext() {
  if (playing || !listen.on) { updateNow(); return; }
  const t = listen.queue.shift();
  if (t) play(t, { live: true, done: liveDone });
  else updateNow();
}

function liveDone() { setTimeout(playNext, 150); }

function setListening(on) {
  listen.on = on;
  const b = $("listen-btn");
  b.setAttribute("aria-pressed", String(on));
  b.querySelector(".icon").textContent = on ? "■" : "▶";
  b.querySelector(".label").textContent = on ? "Stop" : "Listen live";
  b.title = on ? "Stop playing new transmissions" : "Play new transmissions as they arrive";
  listen.queue = [];
  listen.dropped = 0;
  if (on) listenFeed.subscribe(listen.filters, null);  // from now on, not the backlog
  else {
    listenFeed.close();
    if (playing && playing.live) stopPlaying(true);
  }
  updateNow();
}

function updateNow() {
  const box = $("now");
  box.hidden = !listen.on && !playing;
  const info = $("now-info");
  if (playing) {
    const t = playing.t;
    info.replaceChildren(el("span", { class: "now-info-inner" },
      el("span", { class: "now-label" }, playing.live ? "Now" : "Playing"),
      t.category ? el("span", { class: `cat cat-${t.category}` }, t.category) : null,
      el("span", { class: "now-tg", style: `color:${tgColor(t.tgid)}` }, t.talkgroup),
      el("span", { class: "muted" }, ` ${clock(new Date(t.time))}${t.rid ? " · RID " + t.rid : ""}`),
      el("span", { class: "now-text", title: t.text }, t.text)));
  } else if (listen.on) {
    info.replaceChildren(el("span", { class: "muted" },
      listenFeed.isOpen ? "Listening… waiting for the next transmission" : "Connecting…"));
  } else {
    info.replaceChildren();
  }
  const q = listen.queue.length;
  $("queue").textContent = listen.on && (q || listen.dropped)
    ? `${q} queued${listen.dropped ? ` · ${listen.dropped} skipped` : ""}` : "";
  $("skip").hidden = !playing;
}

const listenBar = new FilterBar($("listen-filters"), {
  onChange: (changes) => {
    Object.assign(listen.filters, changes);
    listenBar.sync(listen.filters);
    store.set("listenFilters", JSON.stringify(listen.filters));
    if (listen.on) {  // only what matches the new filters, from now on
      listen.queue = [];
      listenFeed.subscribe(listen.filters, null);
      updateNow();
    }
  },
});

function readListenFilters() {
  try {
    const saved = JSON.parse(store.get("listenFilters") || "null");
    if (saved && typeof saved === "object") listen.filters = cleanFilters(saved);
  } catch (e) { /* start with no filters */ }
}

// ---------------------------------------------------------------- wiring

$("older").addEventListener("click", () => goPage(state.page + 1));
$("newer").addEventListener("click", () => goPage(state.page - 1));

$("pause").addEventListener("click", () => {
  if (state.paused) return resume();
  state.paused = true;
  $("pause").setAttribute("aria-pressed", "true");
  $("pause").textContent = "Resume";
  setStatus(currentStatus());
});

$("new-banner").addEventListener("click", () => {
  if (state.page) return goPage(0);
  if (state.paused) resume();
  window.scrollTo({ top: 0, behavior: "smooth" });
  state.unseen = 0;
  updateBanner();
});
window.addEventListener("scroll", () => {
  if (window.scrollY < 60 && state.unseen) { state.unseen = 0; updateBanner(); }
}, { passive: true });

const conf = $("confidence");
conf.checked = store.get("confidence") !== "0";
document.body.classList.toggle("show-conf", conf.checked);
conf.addEventListener("change", () => {
  document.body.classList.toggle("show-conf", conf.checked);
  store.set("confidence", conf.checked ? "1" : "0");
});

$("listen-btn").addEventListener("click", () => setListening(!listen.on));
$("skip").addEventListener("click", () => stopPlaying());
const volume = $("volume");
const savedVolume = Number(store.get("volume") ?? 1);  // player.volume throws outside 0..1
volume.value = player.volume = Number.isFinite(savedVolume) ? Math.min(1, Math.max(0, savedVolume)) : 1;
volume.addEventListener("input", () => {
  player.volume = Number(volume.value);
  store.set("volume", volume.value);
});

// The new-transmissions banner sits just below whatever is sticky at the top.
new ResizeObserver(() => {
  const sticky = getComputedStyle($("sticky")).position === "sticky";
  document.documentElement.style.setProperty("--sticky-h", `${sticky ? $("sticky").offsetHeight : 0}px`);
}).observe($("sticky"));

setInterval(showLatest, 10000);
setInterval(pollHealth, 30000);

(async function init() {
  readURL();
  readListenFilters();
  try {
    state.talkgroups = await getJSON("/api/talkgroups");
  } catch (e) {
    state.talkgroups = [];
  }
  listBar.build(state.talkgroups);
  listBar.sync(state.filters);
  listenBar.build(state.talkgroups);
  listenBar.sync(listen.filters);
  updateNow();
  pollHealth();
  load();
})();
