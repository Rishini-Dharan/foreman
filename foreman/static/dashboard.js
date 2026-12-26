"use strict";
const TOKEN = document.querySelector('meta[name="foreman-token"]').content;
const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...kids) {           // all text goes through textContent: no XSS
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
  }
  for (const k of kids) if (k != null) n.append(k);
  return n;
}
const api = (p, opts = {}) => fetch("/api/" + p, {
  ...opts, headers: {"X-Foreman-Token": TOKEN, "Content-Type": "application/json", ...(opts.headers || {})}
}).then(r => r.ok ? r.json() : r.json().then(e => Promise.reject(e)));

const ago = (ts) => {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now"; if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago"; return Math.floor(s / 86400) + "d ago";
};
const PAGE = 200;                                   // rows the API returns at most
const howMany = (list) => !list.length ? "" : list.length < PAGE ? String(list.length) : PAGE + "+";
const more = (list) => list.length < PAGE ? null
  : el("div", {class: "empty", text: `Showing the oldest ${PAGE}. The next ones appear as you decide these.`});
const money = (v) => v < 0.01 && v > 0 ? "$" + v.toFixed(4) : "$" + v.toFixed(2);

const STATUS = {   // icon + label: status is never color alone
  done: ["Done", "M3 8.5 6.5 12 13 4.5"], running: ["Running", "M8 3v5l3 2"],
  waiting_approval: ["Waiting", "M8 4v5 M8 11.5v.5"], failed: ["Failed", "M4 4l8 8 M12 4l-8 8"],
  needs_attention: ["Needs attention", "M8 4v5 M8 11.5v.5"],
};
function statusBadge(s) {
  const [label, path] = STATUS[s] || [s, ""];
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 16 16"); svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", path); p.setAttribute("fill", "none"); p.setAttribute("stroke", "currentColor");
  p.setAttribute("stroke-width", "2"); p.setAttribute("stroke-linecap", "round"); p.setAttribute("stroke-linejoin", "round");
  svg.append(p);
  return el("span", {class: "status s-" + s}, svg, el("span", {text: label}));
}

// --- summary ----------------------------------------------------------------------
async function loadSummary() {
  const s = await api("summary");
  const tp = $("t-pending");
  tp.querySelector(".v").textContent = s.pending;
  tp.classList.toggle("attn", s.pending > 0);
  $("t-runs").textContent = s.runs_today;
  $("t-failed").textContent = s.failed_7d ? `${s.failed_7d} failed or stuck this week` : "none failed this week";
  $("t-spend").textContent = money(s.spend_7d);
  $("t-calls").textContent = `${s.calls_7d} calls`;
  $("t-p50").textContent = s.p50_ms == null ? "–" : (s.p50_ms / 1000).toFixed(1) + "s";
  $("t-p95").textContent = s.p95_ms == null ? "p95 needs 20+ calls" : `p95 ${(s.p95_ms / 1000).toFixed(1)}s`;
  if (s.eval) {
    $("t-eval").textContent = Math.round(s.eval.pass_rate * 100) + "%";
    $("t-evaln").textContent = `prompt ${s.eval.prompt}`;
  }
}

// --- approvals --------------------------------------------------------------------
const apprErrors = new Map();                        // approval id -> message; survives redraws
async function decide(id, approve, row) {
  apprErrors.delete(id);
  row.querySelectorAll("button").forEach(b => b.disabled = true);
  try { await api("approvals/" + id, {method: "POST", body: JSON.stringify({approve})}); }
  catch (e) {
    apprErrors.set(id, e.error || "could not reach Foreman");
    row = $("appr").querySelector(`[data-id="${id}"]`) || row;   // redrawn while we waited
    alertRow(row, apprErrors.get(id));
    row.querySelectorAll("button").forEach(b => b.disabled = false);
    return;
  }
  refresh();
}
function alertRow(row, msg) {
  row.querySelector("[role=alert]")?.remove();
  row.append(el("div", {class: "n", role: "alert", text: msg}));
}

async function loadApprovals() {
  const list = await api("approvals"), box = $("appr");
  $("apprCount").textContent = howMany(list);
  box.replaceChildren();
  if (!list.length) { box.append(el("div", {class: "empty", text: "Nothing waiting. Writes that need approval show up here."})); return; }
  for (const a of list) {
    const row = el("div", {class: "appr", "data-id": a.id},
      el("div", {class: "top"}, el("span", {class: "tool", text: a.tool}),
         el("span", {class: "meta", text: `run ${a.run_id} · ${ago(a.created)}`})),
      el("pre", {text: JSON.stringify(a.args, null, 2)}));
    row.append(el("div", {class: "acts"},
      el("button", {class: "btn primary", text: "Approve", onclick: () => decide(a.id, true, row)}),
      el("button", {class: "btn", text: "Deny", onclick: () => decide(a.id, false, row)})));
    if (apprErrors.has(a.id)) alertRow(row, apprErrors.get(a.id));
    box.append(row);
  }
  if (more(list)) box.append(more(list));
}

// --- writes cut off by a crash ----------------------------------------------------
const intErrors = new Map();                         // run id -> message; survives redraws
async function settle(id, answer, row) {
  intErrors.delete(id);
  row.querySelectorAll("button").forEach(b => b.disabled = true);
  try { await api("interrupted/" + id, {method: "POST", body: JSON.stringify({answer})}); }
  catch (e) { intErrors.set(id, e.error || "could not reach Foreman"); }
  refresh();
}
async function loadInterrupted() {
  const list = await api("interrupted"), box = $("int");
  $("interrupted").hidden = !list.length;
  $("intCount").textContent = howMany(list);
  box.replaceChildren();
  for (const a of list) {
    const row = el("div", {class: "appr"},
      el("div", {class: "top"}, el("span", {class: "tool", text: a.tool}),
         el("span", {class: "meta", text: `run ${a.run_id} · ${ago(a.started)}`})),
      el("pre", {text: JSON.stringify(a.args, null, 2)}));
    row.append(el("div", {class: "acts"},
      el("button", {class: "btn", text: "It arrived", onclick: () => settle(a.run_id, "yes", row)}),
      el("button", {class: "btn", text: "Send it now", onclick: () => settle(a.run_id, "retry", row)}),
      el("button", {class: "btn", text: "Skip it", onclick: () => settle(a.run_id, "no", row)})));
    if (intErrors.has(a.run_id)) alertRow(row, intErrors.get(a.run_id));
    box.append(row);
  }
  if (more(list)) box.append(more(list));
}

// --- spend chart: single series, one hue, hover tooltip, table view ----------------
async function loadSpend() {
  const data = await api("spend"), chart = $("chart"), tip = $("tip");
  chart.querySelector("svg")?.remove();
  const W = Math.max(280, Math.round(chart.clientWidth || 560)), H = 180, L = 44, B = 22, T = 8;
  const max = Math.max(...data.map(d => d.cost), 0.0001);
  const nice = niceMax(max), ticks = [0, nice / 2, nice];
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", `LLM spend per day, last 14 days, peak ${money(max)}`);
  const y = v => H - B - (v / nice) * (H - B - T);
  const g = document.createElementNS(NS, "g"); g.setAttribute("class", "grid");
  for (const t of ticks) {
    const ln = document.createElementNS(NS, "line");
    ln.setAttribute("x1", L); ln.setAttribute("x2", W); ln.setAttribute("y1", y(t)); ln.setAttribute("y2", y(t));
    g.append(ln);
    const lb = document.createElementNS(NS, "text");
    lb.setAttribute("x", L - 6); lb.setAttribute("y", y(t) + 4); lb.setAttribute("text-anchor", "end");
    lb.setAttribute("class", "axis"); lb.textContent = money(t); g.append(lb);
  }
  svg.append(g);
  const step = (W - L) / data.length, bw = Math.min(22, step - 2);   // >=2px gap between bars
  data.forEach((d, i) => {
    const x = L + i * step + (step - bw) / 2, top = y(d.cost), h = Math.max(0, H - B - top);
    const hit = document.createElementNS(NS, "rect");               // hit target bigger than the mark
    hit.setAttribute("x", L + i * step); hit.setAttribute("y", T); hit.setAttribute("width", step);
    hit.setAttribute("height", H - B - T); hit.setAttribute("fill", "transparent"); hit.setAttribute("class", "hit");
    const bar = document.createElementNS(NS, "path");               // 4px rounded top, flat on baseline
    const r = Math.min(4, h, bw / 2);
    bar.setAttribute("d", h <= 0 ? "" : `M${x},${H - B} V${top + r} Q${x},${top} ${x + r},${top} H${x + bw - r} Q${x + bw},${top} ${x + bw},${top + r} V${H - B} Z`);
    bar.setAttribute("class", "bar");
    const show = () => {
      bar.classList.add("on");
      const box = chart.getBoundingClientRect(), sx = box.width / W;
      tip.textContent = `${d.day}: ${money(d.cost)} · ${d.calls} calls`;
      tip.style.left = ((x + bw / 2) * sx) + "px"; tip.style.top = (Math.min(top, H - B - 10) * (svg.getBoundingClientRect().height / H)) + "px";
      tip.style.display = "block";
    };
    const hide = () => { bar.classList.remove("on"); tip.style.display = "none"; };
    hit.addEventListener("mouseenter", show); hit.addEventListener("mouseleave", hide);
    svg.append(hit, bar);
    const every = W < 420 ? 4 : 2;                       // count back from today: never crowded
    if ((data.length - 1 - i) % every === 0) {
      const lb = document.createElementNS(NS, "text");
      lb.setAttribute("x", x + bw / 2); lb.setAttribute("y", H - 6); lb.setAttribute("text-anchor", "middle");
      lb.setAttribute("class", "axis"); lb.textContent = d.day.slice(5); svg.append(lb);
    }
  });
  chart.prepend(svg);
  const tbl = el("table", {}, el("thead", {}, el("tr", {}, el("th", {text: "Day"}), el("th", {class: "num", text: "Spend"}), el("th", {class: "num", text: "Calls"}))));
  const tb = el("tbody");
  for (const d of [...data].reverse()) tb.append(el("tr", {}, el("td", {text: d.day}), el("td", {class: "num", text: money(d.cost)}), el("td", {class: "num", text: d.calls})));
  tbl.append(tb); $("spendTable").replaceChildren(tbl);
}
function niceMax(v) { const p = Math.pow(10, Math.floor(Math.log10(v))); for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p; return 10 * p; }
$("tableToggle").addEventListener("click", (e) => {
  const on = $("spendTable").hidden; $("spendTable").hidden = !on; $("chart").hidden = on;
  e.target.textContent = on ? "Show chart" : "Show table"; e.target.setAttribute("aria-pressed", String(on));
});

// --- runs + detail ----------------------------------------------------------------
const SOURCE = {ask: "agent", mcp_tool: "MCP client", standup: "standup", plan: "multi-agent"};
async function loadRuns() {
  const runs = await api("runs?n=40"), tb = $("runs");
  $("runCount").textContent = runs.length ? String(runs.length) : "";
  tb.replaceChildren();
  if (!runs.length) { tb.append(el("tr", {}, el("td", {colspan: "5", class: "empty", text: "No runs yet. Try: foreman ask \"what changed in my repos today?\""}))); return; }
  for (const r of runs) {
    let input = r.input;
    if (r.agent === "mcp_tool") { try { const j = JSON.parse(r.input); input = `${j.tool}(${JSON.stringify(j.args)})`; } catch {} }
    if (r.agent === "plan") { try { input = JSON.parse(r.input).goal; } catch {} }
    const tr = el("tr", {class: "click", tabindex: "0", onclick: () => openRun(r.id),
                         onkeydown: (e) => { if (e.key === "Enter") openRun(r.id); }},
      el("td", {}, statusBadge(r.status)), el("td", {class: "mono opt", text: r.id}),
      el("td", {class: "opt", text: SOURCE[r.agent] || r.agent}), el("td", {class: "trunc", text: input, title: input}),
      el("td", {class: "num", text: ago(r.created)}));
    tb.append(tr);
  }
}
let openId = null;
async function resumeRun(id, row) {
  row.querySelectorAll("button").forEach(b => b.disabled = true);
  try { await api("runs/" + id + "/resume", {method: "POST", body: "{}"}); }
  catch (e) { alertRow(row, e.error || "could not reach Foreman"); return; }
  refresh();
}
async function openRun(id) {
  openId = id;
  const r = await api("runs/" + id), body = $("dBody");
  $("dTitle").textContent = `Run ${r.id}`;
  $("dStatus").replaceChildren(statusBadge(r.status));
  body.replaceChildren(el("div", {class: "n", text: "Input"}), el("pre", {text: r.input}));
  for (const s of r.steps) {
    const out = el("details", {}, el("summary", {class: "mono", text: s.name}),
      el("div", {class: "n", text: "input"}), el("pre", {text: s.input}),
      el("div", {class: "n", text: "output"}), el("pre", {text: s.output || "(none)"}));
    body.append(el("div", {class: "step"}, el("span", {class: "seq", text: "#" + s.seq}),
      el("span", {class: "kind", text: s.kind}), out,
      el("span", {class: "n end", text: s.ms == null ? s.status : s.ms + " ms"})));
  }
  if (r.output || r.error) {
    const label = r.output ? "Answer" : r.status === "waiting_approval" ? "Waiting for" : "Error";
    body.append(el("div", {class: "n", text: label}), el("pre", {text: r.output || r.error}));
  }
  if (r.resumable) {
    const row = el("div", {class: "acts"});
    row.append(el("button", {class: "btn primary", text: "Resume", onclick: () => resumeRun(r.id, row)}));
    body.append(row);
  }
  if (!$("detail").open) $("detail").showModal();
}
$("dClose").addEventListener("click", () => { $("detail").close(); openId = null; });

// --- account + API tokens (signed-in users only) ----------------------------------
let me = null;

async function loadMe() {
  me = await api("me");
  if (me.via !== "session") return;                  // local launch token or API token page
  const u = me.user;
  $("who").textContent = u.name || u.email || u.sub;
  $("who").title = [u.name, u.email].filter(Boolean).join(" · ");
  $("who").hidden = false;
  $("signout").hidden = false;
  $("account").hidden = false;
  $("accountWho").textContent = [u.name, u.email].filter(Boolean).join(" · ");
  await loadTokens();
}

async function loadTokens() {
  if (!me || me.via !== "session") return;
  const list = await api("tokens"), tb = $("tokens");
  tb.replaceChildren();
  if (!list.length) {
    tb.append(el("tr", {}, el("td", {colspan: "6", class: "empty", text: "No tokens yet."})));
    return;
  }
  for (const t of list) {
    tb.append(el("tr", {},
      el("td", {text: t.name}),
      el("td", {class: "mono", text: t.scopes.join(", ")}),
      el("td", {class: "opt", text: ago(t.created)}),
      el("td", {class: "opt", text: t.last_used ? ago(t.last_used) : "never"}),
      el("td", {text: t.expires ? new Date(t.expires * 1000).toLocaleDateString() : "never"}),
      el("td", {}, el("button", {class: "btn", text: "Revoke",
        "aria-label": "Revoke " + t.name, onclick: () => revokeToken(t.id, t.name)}))));
  }
}

async function revokeToken(id, name) {
  if (!confirm(`Revoke "${name}"? Anything using it stops working.`)) return;
  try { await api("tokens/" + encodeURIComponent(id) + "/revoke", {method: "POST", body: "{}"}); }
  catch (e) { $("tokenError").textContent = e.error || "could not revoke"; return; }
  await loadTokens();
}

$("tokenForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("tokenName").value.trim();
  const scopes = [...document.querySelectorAll('input[name="scope"]:checked')].map(i => i.value);
  const days = $("tokenExpiry").value;
  $("tokenError").textContent = "";
  if (!name) { $("tokenError").textContent = "Give the token a name."; return; }
  if (!scopes.length) { $("tokenError").textContent = "Pick at least one scope."; return; }
  try {
    const r = await api("tokens", {method: "POST",
      body: JSON.stringify({name, scopes, expires_days: days ? Number(days) : null})});
    $("tokenValue").value = r.token;
    $("tokenReveal").hidden = false;
    $("tokenName").value = "";
    await loadTokens();
  } catch (err) { $("tokenError").textContent = err.error || "could not create the token"; }
});

$("tokenCopy").addEventListener("click", async () => {
  const btn = $("tokenCopy");
  try {
    await navigator.clipboard.writeText($("tokenValue").value);
    btn.textContent = "Copied"; setTimeout(() => { btn.textContent = "Copy"; }, 1500);
  } catch { $("tokenValue").select(); }
});

$("signout").addEventListener("click", async () => {
  $("signout").disabled = true;
  try { await fetch("/auth/logout", {method: "POST"}); } finally { location.href = "/"; }
});

// --- live updates -----------------------------------------------------------------
async function refresh() {
  await Promise.allSettled([loadSummary(), loadInterrupted(), loadApprovals(), loadSpend(), loadRuns()]);
  if (openId && $("detail").open) openRun(openId);
}
function connect() {
  const es = new EventSource("/api/stream?t=" + encodeURIComponent(TOKEN));
  es.addEventListener("change", refresh);
  es.onopen = () => { $("live").classList.add("on"); $("liveText").textContent = "live"; };
  es.onerror = () => { $("live").classList.remove("on"); $("liveText").textContent = "reconnecting"; };
}

// --- theme: a selected dark palette, not an inversion ------------------------------
const saved = localStorage.getItem("foreman-theme");
const theme = saved || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
document.documentElement.dataset.theme = theme;
$("theme").addEventListener("click", () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; localStorage.setItem("foreman-theme", t);
});

let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(loadSpend, 150); });
refresh(); connect(); loadMe().catch(() => {});
