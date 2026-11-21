"use strict";
// Broadcast File Checker - web interface. Plain JS, no build step.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let state = null;
let version = null;
let filter = "all";
let search = "";
let openId = null;
let openSig = "";
let profilesData = null;
let settingsDirty = false;
let settingsRendered = false;

// ---------------------------------------------------------------- API

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.json !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.json);
  } else if (opts.text !== undefined) {
    init.headers["Content-Type"] = "text/plain; charset=utf-8";
    init.body = opts.text;
  }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* not JSON */ }
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}

// ---------------------------------------------------------------- formatting

function fmtDur(sec) {
  if (sec == null || !isFinite(sec)) return "";
  sec = Math.max(0, sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}
function fmtEta(sec) {
  if (sec == null) return "";
  if (sec < 60) return "< 1 min left";
  if (sec < 3600) return `~${Math.round(sec / 60)} min left`;
  return `~${(sec / 3600).toFixed(1)} h left`;
}
function ago(ts) {
  if (!ts) return "";
  const d = (Date.now() / 1000) - ts;
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.floor(d / 60)} min ago`;
  if (d < 86400) return `${Math.floor(d / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}
function clock(ts) {
  const dt = new Date(ts * 1000);
  const today = new Date().toDateString() === dt.toDateString();
  return today ? dt.toLocaleTimeString() : dt.toLocaleString();
}
function fmtBytes(n) {
  if (!n) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
function relPath(f) {
  const folder = f.folder.replace(/\/+$/, "");
  return f.path.startsWith(folder + "/") ? f.path.slice(folder.length + 1) : f.path;
}
function dirOf(p) {
  const i = p.lastIndexOf("/");
  return i > 0 ? p.slice(0, i) : "";
}

const ICON_PAUSE = `<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><rect x="2.5" y="2" width="3" height="10" rx="1" fill="currentColor"/><rect x="8.5" y="2" width="3" height="10" rx="1" fill="currentColor"/></svg>`;
const ICON_PLAY = `<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M3.5 2.2v9.6a.6.6 0 0 0 .9.5l7.6-4.8a.6.6 0 0 0 0-1L4.4 1.7a.6.6 0 0 0-.9.5z" fill="currentColor"/></svg>`;
const VERDICT = { pass: "Passed", warn: "Warnings", fail: "Failed" };

function statusInfo(f) {
  if (f.status === "running" && f.paused) return { cls: "paused", label: "Paused" };
  switch (f.status) {
    case "running": return { cls: "running", label: "Checking" };
    case "queued": return { cls: "queued", label: "Queued" };
    case "waiting": return { cls: "waiting", label: "Waiting" };
    case "done": return { cls: f.verdict || "pass", label: VERDICT[f.verdict] || "Done" };
    case "error": return { cls: "error", label: "Error" };
    case "cancelled": return { cls: "cancelled", label: "Cancelled" };
    case "missing": return { cls: "missing", label: "Missing" };
  }
  return { cls: "", label: f.status };
}

function group(f) {
  if (["running", "queued", "waiting"].includes(f.status)) return "active";
  if (f.status === "done" && f.verdict === "pass") return "passed";
  if ((f.status === "done" && f.verdict !== "pass") || f.status === "error") return "problems";
  return "other";
}

// ---------------------------------------------------------------- polling

async function poll() {
  try {
    const st = await api(`/api/state${version != null ? `?v=${version}` : ""}`);
    $("#conn-banner").hidden = true;
    if (!st.unchanged) {
      state = st;
      version = st.version;
      render();
    }
  } catch (e) {
    $("#conn-banner").hidden = false;
  }
  setTimeout(poll, document.hidden ? 4000 : 1000);
}

function render() {
  renderHeader();
  renderFiles();
  renderEvents();
  if (!settingsDirty) renderSettings(!settingsRendered);
  if (openId != null) refreshDrawer();
}

function renderHeader() {
  const c = state.counts || {};
  const done = state.files.filter((f) => f.status === "done");
  const pass = done.filter((f) => f.verdict === "pass").length;
  const fail = done.filter((f) => f.verdict === "fail").length + (c.error || 0);
  const warn = done.filter((f) => f.verdict === "warn").length;
  const chips = [];
  if (c.running) chips.push(`<span class="chip run"><b>${c.running}</b> ${state.paused ? "paused" : "checking"}</span>`);
  if (c.queued) chips.push(`<span class="chip"><b>${c.queued}</b> queued</span>`);
  if (c.waiting) chips.push(`<span class="chip"><b>${c.waiting}</b> waiting</span>`);
  if (pass) chips.push(`<span class="chip pass"><b>${pass}</b> passed</span>`);
  if (warn) chips.push(`<span class="chip warn"><b>${warn}</b> warnings</span>`);
  if (fail) chips.push(`<span class="chip fail"><b>${fail}</b> failed</span>`);
  $("#counts").innerHTML = chips.join("");
  const b = $("#btn-pause");
  b.classList.toggle("paused", state.paused);
  b.innerHTML = state.paused ? `${ICON_PLAY}<span>Resume all</span>` : `${ICON_PAUSE}<span>Pause all</span>`;
  b.title = state.paused ? "Continue the suspended checks and start new ones"
    : "Suspend all running checks (frees the network at once) and start no new ones";
  $("#paused-banner").hidden = !state.paused;
  const lim = state.read_limit_mbps ? ` · read ≤ ${state.read_limit_mbps} Mbit/s` : "";
  $("#brand-sub").textContent = `v${state.app_version} · ${state.workers} parallel${lim}`;
}

function renderFiles() {
  const files = state.files.filter((f) => f.status !== "missing" || filter === "other" || filter === "all");
  const counts = { all: files.length, active: 0, problems: 0, passed: 0, other: 0 };
  for (const f of files) counts[group(f)]++;
  const labels = { all: "All", active: "In progress", problems: "Problems", passed: "Passed", other: "Other" };
  $("#filters").innerHTML = Object.keys(labels).map((k) =>
    `<button data-filter="${k}" class="${filter === k ? "active" : ""}">${labels[k]}<span class="n">${counts[k]}</span></button>`).join("");

  const alerts = (state.folders || []).filter((f) => !f.ok)
    .map((f) => `<div class="alert">Cannot read watch folder <code>${esc(f.path)}</code>: ${esc(f.error)}</div>`);
  if (state.profiles_error) alerts.push(`<div class="alert">Profiles file: ${esc(state.profiles_error)}</div>`);
  $("#folder-alerts").innerHTML = alerts.join("");

  const q = search.trim().toLowerCase();
  const order = { running: 0, queued: 1, waiting: 2 };
  const shown = files
    .filter((f) => filter === "all" || group(f) === filter)
    .filter((f) => !q || f.path.toLowerCase().includes(q))
    .sort((a, b) => {
      const oa = order[a.status] ?? 3, ob = order[b.status] ?? 3;
      if (oa !== ob) return oa - ob;
      if (oa === 1) return (a.queued_at - b.queued_at) || (a.id - b.id);
      return (b.finished_at || b.first_seen) - (a.finished_at || a.first_seen);
    });

  const empty = $("#files-empty");
  if (!shown.length) {
    $("#files tbody").innerHTML = "";
    empty.hidden = false;
    empty.innerHTML = state.files.length
      ? `<strong>Nothing here</strong>No file matches this filter.`
      : (state.folders.length
        ? `<strong>No files yet</strong>Copy media files into a watch folder – they are checked once the copy has finished.`
        : `<strong>No watch folders</strong>Add one under <a href="#" data-goto="settings">Settings</a>.`);
    return;
  }
  empty.hidden = true;
  $("#files tbody").innerHTML = shown.map(rowHtml).join("");
}

function rowHtml(f) {
  const si = statusInfo(f);
  let status = `<span class="status s-${si.cls}"><span class="dot"></span>${si.label}</span>`;
  if (f.status === "running") {
    const pct = Math.round((f.progress || 0) * 100);
    status += `<div class="progress"><div style="width:${pct}%"></div></div>
      <div class="stage">${esc(f.paused ? "Suspended" : (f.stage || ""))} ${pct}%${!f.paused && f.eta ? " · " + fmtEta(f.eta) : ""}</div>`;
  } else if (f.status === "waiting") {
    status += `<div class="stage">until the file stops changing</div>`;
  } else if (f.status === "queued" && f.stage) {
    status += `<div class="stage">${esc(f.stage)}</div>`;
  }
  let result = "";
  if (f.status === "done") {
    result = `<span class="badge ${f.verdict}">${VERDICT[f.verdict] || "Done"}</span>`;
    if (f.export_status === "done")
      result += ` <span class="badge ${f.output_verdict === "fail" ? "fail" : "idle"}" title="${esc(f.output_path)}">→ exported${f.output_verdict === "fail" ? ", output fails" : ""}</span>`;
    else if (f.export_status === "error") result += ` <span class="badge fail" title="${esc(f.export_error)}">export failed</span>`;
    if (f.verdict !== "pass" && f.summary) result += `<div class="summary">${esc(f.summary)}</div>`;
  } else if (f.status === "error") {
    result = `<span class="badge fail">Error</span><div class="summary">${esc((f.error || "").split("\n")[0])}</div>`;
  }
  const rel = relPath(f);
  const base = f.folder.replace(/\/+$/, "").split("/").pop() || f.folder;
  const where = dirOf(rel) ? `${base}/${dirOf(rel)}` : base;
  const sub = [`<span title="${esc(dirOf(f.path))}">${esc(where)}</span>`, esc(state.profile_names[f.profile] || f.profile)];
  const acts = [];
  if (["running", "queued", "waiting"].includes(f.status))
    acts.push(`<button class="icon-btn danger" data-act="cancel" data-id="${f.id}" title="Cancel this check">✕</button>`);
  if (["done", "error", "cancelled"].includes(f.status))
    acts.push(`<button class="icon-btn" data-act="recheck" data-id="${f.id}" title="Check again">↻</button>`);
  const media = [f.media, fmtDur(f.duration)].filter(Boolean).join(" · ") || fmtBytes(f.size);
  return `<tr data-id="${f.id}">
    <td class="c-status">${status}</td>
    <td><div class="fname">${esc(f.name)}</div><div class="sub">${sub.join(" · ")}</div></td>
    <td>${result}</td>
    <td class="c-loud num">${esc(f.loudness || "")}</td>
    <td class="c-media sub">${esc(media)}</td>
    <td class="c-time" title="${f.finished_at ? esc(new Date(f.finished_at * 1000).toLocaleString()) : ""}">${f.status === "done" || f.status === "error" ? ago(f.finished_at) : ""}</td>
    <td class="c-act">${acts.join(" ")}</td>
  </tr>`;
}

function renderEvents() {
  const ev = state.events || [];
  $("#events").innerHTML = ev.length ? ev.map((e) =>
    `<li><time>${esc(clock(e.time))}</time><span class="lvl-${e.level}">${e.file != null && state.files.some((f) => f.id === e.file)
      ? `<a href="#" data-open="${e.file}">${esc(e.text)}</a>` : esc(e.text)}</span></li>`).join("")
    : `<li><span class="hint">Nothing has happened yet.</span></li>`;
}

// ---------------------------------------------------------------- actions

async function act(id, action) {
  try {
    await api(`/api/files/${id}/${action}`, { method: "POST" });
  } catch (e) {
    alert(e.message);
  }
  version = null;
}

document.addEventListener("click", (ev) => {
  const t = ev.target.closest("button, a, tr[data-id]");
  if (!t) return;
  if (t.dataset.act) {
    ev.stopPropagation();
    act(+t.dataset.id, t.dataset.act);
    return;
  }
  if (t.dataset.filter) { filter = t.dataset.filter; renderFiles(); return; }
  if (t.dataset.goto) { ev.preventDefault(); showTab(t.dataset.goto); return; }
  if (t.dataset.open) { ev.preventDefault(); openDrawer(+t.dataset.open); return; }
  if (t.dataset.tab) { showTab(t.dataset.tab); return; }
  if (t.matches("tr[data-id]")) openDrawer(+t.dataset.id);
});

$("#search").addEventListener("input", (e) => { search = e.target.value; renderFiles(); });
$("#btn-scan").addEventListener("click", async () => { await api("/api/scan", { method: "POST" }); });
async function togglePause() {
  await api(state && state.paused ? "/api/resume" : "/api/pause", { method: "POST" });
  version = null;
}
$("#btn-pause").addEventListener("click", togglePause);
$("#btn-resume-banner").addEventListener("click", togglePause);

function showTab(name) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".tab").forEach((s) => s.classList.toggle("active", s.id === `tab-${name}`));
  if (name === "profiles") loadProfiles();
  try { localStorage.setItem("bfc-tab", name); } catch { /* private mode */ }
}

// ---------------------------------------------------------------- drawer

function openDrawer(id) {
  openId = id;
  if (location.hash !== `#file=${id}`) history.replaceState(null, "", `#file=${id}`);
  openSig = "";
  $("#drawer").hidden = false;
  $("#drawer-backdrop").hidden = false;
  $("#d-body").innerHTML = `<p class="hint">Loading…</p>`;
  refreshDrawer(true);
}
function closeDrawer() {
  openId = null;
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  $("#drawer").hidden = true;
  $("#drawer-backdrop").hidden = true;
}
$("#d-close").addEventListener("click", closeDrawer);
$("#drawer-backdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && openId != null) closeDrawer(); });

let drawerBusy = false;
async function refreshDrawer(force = false) {
  const f = state && state.files.find((x) => x.id === openId);
  if (!f && state) { $("#d-body").innerHTML = `<p class="hint">This file is no longer listed.</p>`; return; }
  const sig = f ? [f.status, f.paused, f.finished_at, f.path, f.verdict].join("|") : "";
  if (!force && sig === openSig) {
    if (f && f.status === "running") updateDrawerProgress(f);
    return;
  }
  if (drawerBusy) return;
  drawerBusy = true;
  try {
    const d = await api(`/api/files/${openId}`);
    openSig = sig;
    drawDetail(d);
  } catch (e) {
    $("#d-body").innerHTML = `<pre class="err">${esc(e.message)}</pre>`;
  } finally {
    drawerBusy = false;
  }
}

function updateDrawerProgress(f) {
  const pct = Math.round((f.progress || 0) * 100);
  const bar = $("#d-progress");
  if (bar) bar.style.width = pct + "%";
  const st = $("#d-stage");
  if (st) st.textContent = `${f.paused ? "Suspended" : (f.stage || "")} ${pct}%${!f.paused && f.eta ? " · " + fmtEta(f.eta) : ""}`;
}

function drawDetail(d) {
  $("#d-name").textContent = d.name;
  $("#d-path").textContent = `${d.path} · ${fmtBytes(d.size)} · profile: ${state.profile_names[d.profile] || d.profile}`;
  const res = d.result;
  const si = statusInfo(d);
  const actions = [];
  if (["running", "queued", "waiting"].includes(d.status))
    actions.push(`<button class="btn ghost small" data-act="cancel" data-id="${d.id}">Cancel check</button>`);
  if (["done", "error", "cancelled"].includes(d.status))
    actions.push(`<button class="btn ghost small" data-act="recheck" data-id="${d.id}">Check again</button>`);
  const wf = (state.folders || []).find((x) => x.path === d.folder);
  if (wf && wf.export_dir && ["done", "error", "cancelled"].includes(d.status)) {
    const fmt = wf.export_format ? (state.profile_names[wf.export_format] || wf.export_format) : "the source format";
    actions.push(`<button class="btn ghost small" data-act="export" data-id="${d.id}" title="Check again and write a loudness-conformed copy in ${esc(fmt)} to ${esc(wf.export_dir)}">Export conformed</button>`);
  }
  if (res) {
    actions.push(`<a class="btn ghost small" href="/api/files/${d.id}/report.txt">TXT report</a>`);
    actions.push(`<a class="btn ghost small" href="/api/files/${d.id}/report.json">JSON</a>`);
  }
  const vcls = d.status === "done" ? d.verdict : (d.status === "error" ? "fail" : "idle");
  let head = `<div class="verdict ${vcls}"><div><div class="big">${esc(si.label)}</div>`;
  if (d.status === "done" && d.summary) head += `<div>${esc(d.summary)}</div>`;
  if (d.status === "running") {
    head += `<div class="progress" style="width:260px"><div id="d-progress" style="width:${Math.round(d.progress * 100)}%"></div></div><div class="stage" id="d-stage"></div>`;
  } else if (d.status === "waiting") {
    head += `<div>Waiting until the file stops changing (still being copied?)</div>`;
  } else if (d.status === "done") {
    head += `<div class="hint">Checked ${esc(clock(d.finished_at))} in ${fmtDur(d.active_seconds)}</div>`;
  }
  head += `</div><div class="actions">${actions.join("")}</div></div>`;
  let html = head;
  if (d.status === "error" && d.error) html += `<div class="section"><h3>Error</h3><pre class="err">${esc(d.error)}</pre></div>`;
  if (res) {
    html += exportHtml(d, res);
    if (res.format_check) html += checksHtml(res.format_check);
    if (res.programmes && res.programmes.length) html += loudnessHtml(res, d);
    html += mediaHtml(res);
  }
  $("#d-body").innerHTML = html;
  if (d.status === "running") updateDrawerProgress(Object.assign({}, d, state.files.find((x) => x.id === d.id)));
  if (res && d.has_curves) loadGraph(d.id, null, res);
}

function exportHtml(d, res) {
  if (d.export_status === "error")
    return `<div class="section"><h3>Export</h3><pre class="err">${esc(d.export_error)}</pre></div>`;
  if (d.export_status !== "done") return "";
  const out = (res.programmes || []).filter((p) => p.output && !p.silent);
  const rows = out.map((p) => `<tr class="${p.output_conforms ? "" : "bad"}"><td>${esc(p.programme)}</td>
    <td class="num">${db(p.output.integrated, "LUFS")}</td><td class="num">${db(p.output.true_peak, "dBTP")}</td>
    <td>${esc(p.processing || "")}</td></tr>`).join("");
  const notes = (res.notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
  const oc = res.output_format_check;
  let verdict = "";
  if (oc) {
    const label = { pass: "passes", warn: "passes with warnings", fail: "fails" }[oc.verdict] || oc.verdict;
    verdict = `<div style="margin-top:8px"><span class="badge ${oc.verdict}">The copy ${label} ${esc(oc.profile_name)}</span>
      ${oc.verdict !== "pass" ? `<div class="summary">${esc(oc.summary)}</div>` : ""}</div>`;
  }
  let html = `<div class="section"><h3>Exported copy <span class="right hint">${res.passes || 1} pass${res.passes > 1 ? "es" : ""}</span></h3>
    <div class="pad"><div class="mono">${esc(d.output_path)}</div>${verdict}${notes ? `<ul class="hint">${notes}</ul>` : ""}</div>
    ${rows ? `<table class="kv"><tr><th>Programme</th><th>Integrated</th><th>True peak</th><th>Processing</th></tr>${rows}</table>` : ""}`;
  if (oc) {
    html += `<details class="peaks" ${oc.verdict !== "pass" ? "open" : ""}><summary>Format check of the copy (${oc.items.length} checks)</summary>
      ${checksHtml(oc).replace('<div class="section">', "<div>")}</details>`;
  }
  return html + "</div>";
}

const MARK = { pass: "✓", fail: "✕", warn: "!", info: "i", skip: "–" };
function checksHtml(fc) {
  let rows = "", cat = "";
  for (const it of fc.items) {
    if (it.category !== cat) {
      cat = it.category;
      rows += `<tr class="cat"><td colspan="4">${esc(cat)}</td></tr>`;
    }
    const bad = it.status === "fail" ? "bad" : it.status === "warn" ? "warnrow" : "";
    const exp = (it.status === "fail" || it.status === "warn") && it.expected ? `<div class="exp">expected ${esc(it.expected)}</div>` : "";
    rows += `<tr class="${bad}"><td class="st st-${it.status}" title="${it.status}">${MARK[it.status] || ""}</td>
      <td>${esc(it.name)}</td><td>${esc(it.actual)}${exp}</td><td class="det">${esc(it.detail)}</td></tr>`;
  }
  return `<div class="section"><h3>Format check <span class="right hint">${esc(fc.profile_name)}</span></h3>
    <table class="kv">${rows}</table></div>`;
}

function db(v, unit = "") {
  return v == null ? "–" : `${v.toFixed(1)}${unit ? " " + unit : ""}`;
}

function loudnessHtml(res, d) {
  const s = res.settings || {};
  let rows = "";
  let peaks = "";
  for (const p of res.programmes) {
    const r = p.source;
    if (!r) continue;
    if (p.silent) {
      rows += `<tr><td>${esc(p.programme)}</td><td colspan="6" class="hint">silent – ignored</td></tr>`;
      continue;
    }
    const ok = p.source_conforms;
    const over = (r.peaks_over_ceiling || []).length;
    rows += `<tr class="${ok ? "" : "bad"}"><td>${esc(p.programme)}</td><td class="num">${db(r.integrated, "LUFS")}</td>
      <td class="num">${db(r.lra, "LU")}</td><td class="num">${db(r.true_peak, "dBTP")}</td>
      <td class="num">${db(r.max_momentary)}</td><td class="num">${db(r.max_short_term)}</td><td class="num">${over}</td></tr>`;
    if (over) {
      peaks += `<details class="peaks"><summary>${esc(p.programme)}: ${over} passage${over > 1 ? "s" : ""} above ${db(s.true_peak, "dBTP")}</summary>
        <table class="kv"><tr><th>Start</th><th>End</th><th>Max</th><th>At</th><th>Channel</th></tr>${r.peaks_over_ceiling.slice(0, 300).map((e) =>
          `<tr><td class="num">${esc(e.start_timecode || fmtDur(e.start))}</td><td class="num">${esc(e.start_timecode ? "" : fmtDur(e.end))}${e.duration ? ` (${e.duration.toFixed(1)} s)` : ""}</td>
          <td class="num">${db(e.max_true_peak_dbtp, "dBTP")}</td><td class="num">${esc(e.max_timecode || fmtDur(e.max_time))}</td><td>${esc(e.channel)}</td></tr>`).join("")}</table></details>`;
    }
  }
  return `<div class="section"><h3>Loudness <span class="right hint">target ${db(s.target_lufs)} ±${s.tolerance_lu} LUFS · ceiling ${db(s.true_peak)} dBTP</span></h3>
    <div class="graph-wrap" id="graph-wrap" ${d.has_curves ? "" : "hidden"}>
      <div class="row" style="margin:0 6px 6px"><select id="graph-prog" aria-label="Programme"></select></div>
      <canvas id="graph"></canvas><div class="tip" id="graph-tip" hidden></div>
    </div>
    <div class="legend" ${d.has_curves ? "" : "hidden"}><span style="--c:var(--c-m)">Momentary</span><span style="--c:var(--c-s)">Short-term</span>
      <span style="--c:var(--c-i)">Integrated</span><span style="--c:var(--c-target)">Target ± tolerance</span><span style="--c:var(--c-ceil)">True peak over ceiling</span></div>
    <table class="kv"><tr><th>Programme</th><th>Integrated</th><th>LRA</th><th>True peak</th><th>Max M</th><th>Max S</th><th>Overs</th></tr>${rows}</table>
    ${peaks}</div>`;
}

function mediaHtml(res) {
  let html = "";
  const vs = res.video_scan;
  if (vs) {
    const types = Object.entries(vs.picture_types || {}).map(([k, v]) => `${k} ${v}`).join(", ");
    const rows = [
      ["Profile / level", vs.profile_level], ["Chroma", vs.chroma_format], ["Frames", vs.frames],
      ["Field order", vs.field_order], ["Nominal bit rate", vs.declared_bit_rate ? `${(vs.declared_bit_rate / 1e6).toFixed(1)} Mb/s` : ""],
      ["GOP", vs.gop_length ? `${vs.gop_length} frames · ${vs.gops} GOPs · ${vs.closed_gops} closed` : ""], ["Pictures", types],
      ["GOP time code", vs.first_timecode ? `${vs.first_timecode} – ${vs.last_timecode}` : ""],
      ["Time code jumps", vs.timecode_discontinuities],
    ].filter((r) => r[1] !== "" && r[1] != null);
    html += `<div class="section"><h3>Video bitstream</h3><table class="kv">${rows.map((r) =>
      `<tr><td style="width:180px" class="hint">${esc(r[0])}</td><td>${esc(r[1])}</td></tr>`).join("")}</table></div>`;
  }
  const st = res.streams || [];
  if (st.length) {
    html += `<div class="section"><h3>Streams <span class="right hint">${esc(res.format || "")}${res.timecode ? " · TC " + esc(res.timecode) : ""}${res.duration ? " · " + fmtDur(res.duration) : ""}</span></h3>
      <table class="kv">${st.map((s) => `<tr><td style="width:60px" class="hint">#${s.index}</td><td style="width:70px">${esc(s.type)}</td>
      <td>${esc(s.description)}${s.language ? ` [${esc(s.language)}]` : ""}${s.title ? ` ${esc(s.title)}` : ""}</td></tr>`).join("")}</table></div>`;
  }
  return html;
}

// ---------------------------------------------------------------- loudness graph

let graph = null;

async function loadGraph(id, key, res) {
  let data;
  try {
    data = await api(`/api/files/${id}/curves?points=2400${key != null ? `&programme=${key}` : ""}`);
  } catch { $("#graph-wrap").hidden = true; return; }
  if (!data.curve) { $("#graph-wrap").hidden = true; return; }
  const sel = $("#graph-prog");
  sel.innerHTML = data.programmes.map((p) => `<option value="${p.key}" ${p.key === data.curve.key ? "selected" : ""}>${esc(p.label)}</option>`).join("");
  sel.hidden = data.programmes.length < 2;
  sel.onchange = () => loadGraph(id, +sel.value, res);
  const fps = rateOf(res);
  graph = { c: data.curve, s: res.settings || {}, tc: res.timecode || "", fps, hover: null };
  drawGraph();
}

function rateOf(res) {
  const vs = res.video_scan;
  const r = (vs && vs.frame_rate) || "";
  if (r) { const [n, dd] = r.split("/").map(Number); if (n && dd) return n / dd; }
  const v = (res.streams || []).find((s) => s.type === "video");
  const m = v && /, ([\d.]+) fps/.exec(v.description);
  return m ? +m[1] : 25;
}

function tcAt(sec) {
  if (!graph.tc || graph.tc.includes(";")) return "";
  const m = /^(\d+):(\d\d):(\d\d)[:.](\d\d)$/.exec(graph.tc);
  if (!m) return "";
  const n = Math.round(graph.fps);
  let fr = ((+m[1] * 60 + +m[2]) * 60 + +m[3]) * n + +m[4] + Math.floor(sec * graph.fps + 1e-6);
  const f = fr % n; fr = Math.floor(fr / n);
  const s = fr % 60, mi = Math.floor(fr / 60) % 60, h = Math.floor(fr / 3600) % 24;
  return [h, mi, s, f].map((x) => String(x).padStart(2, "0")).join(":");
}

function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

function drawGraph() {
  const cv = $("#graph");
  if (!cv || !graph) return;
  const dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  const g = cv.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  const { c, s } = graph;
  const n = c.t.length;
  if (!n) return;
  const L = 44, R = 10, T = 8, stripH = 46, gap = 18, B = 22;
  const plotH = H - T - stripH - gap - B;
  const t1 = c.t[n - 1] || 1;
  const vals = c.m.concat(c.s).filter((v) => v != null);
  const top = Math.min(0, Math.ceil((Math.max(...vals, (s.target_lufs ?? -23) + 3) + 3) / 5) * 5);
  const bot = Math.max(-70, Math.min(top - 30, Math.floor((Math.min(...vals.filter((v) => v > -70), (s.target_lufs ?? -23) - 12) - 3) / 5) * 5));
  const x = (t) => L + (t / t1) * (W - L - R);
  const y = (v) => T + (top - v) / (top - bot) * plotH;
  const muted = cssVar("--muted"), line = cssVar("--line");
  g.font = "11px -apple-system, \"Segoe UI\", Roboto, \"Noto Sans\", Arial, sans-serif";
  g.fillStyle = muted; g.strokeStyle = line; g.lineWidth = 1;
  // grid + axis
  for (let v = top; v >= bot; v -= 5) {
    g.beginPath(); g.moveTo(L, Math.round(y(v)) + .5); g.lineTo(W - R, Math.round(y(v)) + .5); g.stroke();
    if ((top - v) % 10 === 0) { g.textAlign = "right"; g.textBaseline = "middle"; g.fillText(String(v), L - 6, y(v)); }
  }
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];
  const step = steps.find((st) => (W - L - R) / (t1 / st) >= 80) || 7200;
  g.textAlign = "center"; g.textBaseline = "top";
  for (let t = 0; t <= t1; t += step) g.fillText(fmtDur(t), x(t), H - B + 6);
  // target band
  if (s.target_lufs != null) {
    const tc = cssVar("--c-target");
    g.fillStyle = tc + "22";
    g.fillRect(L, y(s.target_lufs + s.tolerance_lu), W - L - R, y(s.target_lufs - s.tolerance_lu) - y(s.target_lufs + s.tolerance_lu));
    g.strokeStyle = tc; g.setLineDash([5, 4]);
    g.beginPath(); g.moveTo(L, y(s.target_lufs)); g.lineTo(W - R, y(s.target_lufs)); g.stroke(); g.setLineDash([]);
  }
  const series = (arr, color, width) => {
    g.strokeStyle = color; g.lineWidth = width; g.beginPath();
    let pen = false;
    for (let i = 0; i < n; i++) {
      const v = arr[i];
      if (v == null || v < bot) { pen = false; continue; }
      const px = x(c.t[i]), py = y(Math.min(v, top));
      if (pen) g.lineTo(px, py); else g.moveTo(px, py);
      pen = true;
    }
    g.stroke();
  };
  if (c.m_lo) { // momentary envelope of a long file
    g.fillStyle = cssVar("--c-m") + "40";
    for (let i = 0; i < n; i++) {
      if (c.m[i] == null || c.m_lo[i] == null) continue;
      const lo = Math.max(c.m_lo[i], bot);
      g.fillRect(x(c.t[i]) - .5, y(c.m[i]), 1.5, Math.max(1, y(lo) - y(c.m[i])));
    }
  } else series(c.m, cssVar("--c-m"), 1);
  series(c.s, cssVar("--c-s"), 1.6);
  series(c.i, cssVar("--c-i"), 2);
  // true-peak strip
  const sy0 = T + plotH + gap, ceil = s.true_peak ?? -3;
  const tpTop = 0, tpBot = Math.min(ceil - 12, -24);
  const ty = (v) => sy0 + (tpTop - Math.max(tpBot, Math.min(tpTop, v))) / (tpTop - tpBot) * stripH;
  g.fillStyle = muted; g.textAlign = "right"; g.textBaseline = "middle";
  g.fillText("TP", L - 6, sy0 + stripH / 2);
  const bw = Math.max(1, (W - L - R) / n);
  const pk = cssVar("--c-peak"), cl = cssVar("--c-ceil");
  for (let i = 0; i < n; i++) {
    const v = c.tp[i];
    if (v == null || v <= tpBot) continue;
    g.fillStyle = v > ceil + 1e-9 ? cl : pk + "99";
    const yy = ty(v);
    g.fillRect(x(c.t[i]) - bw, yy, bw, sy0 + stripH - yy);
  }
  g.strokeStyle = cl; g.setLineDash([3, 3]); g.lineWidth = 1;
  g.beginPath(); g.moveTo(L, ty(ceil)); g.lineTo(W - R, ty(ceil)); g.stroke(); g.setLineDash([]);
  g.strokeStyle = line; g.strokeRect(L + .5, sy0 + .5, W - L - R - 1, stripH);
  // hover
  if (graph.hover != null) {
    const i = graph.hover;
    g.strokeStyle = muted; g.beginPath(); g.moveTo(x(c.t[i]) + .5, T); g.lineTo(x(c.t[i]) + .5, sy0 + stripH); g.stroke();
  }
  graph.geom = { L, R, W, t1, n };
}

function graphHover(ev) {
  if (!graph || !graph.geom) return;
  const cv = $("#graph");
  const rect = cv.getBoundingClientRect();
  const { L, R, W, t1, n } = graph.geom;
  const px = ev.clientX - rect.left;
  if (px < L || px > W - R) { graphLeave(); return; }
  const t = (px - L) / (W - L - R) * t1;
  let lo = 0, hi = n - 1;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (graph.c.t[mid] < t) lo = mid + 1; else hi = mid; }
  graph.hover = lo;
  drawGraph();
  const c = graph.c, i = lo;
  const start = Math.max(0, c.t[i] - 0.1);
  const tc = tcAt(start);
  const ch = c.channels && c.channels[(c.chi || [])[i]];
  const tip = $("#graph-tip");
  tip.hidden = false;
  tip.innerHTML = `<b>${fmtDur(start)}</b>${tc ? ` · TC ${tc}` : ""}<br>M ${db(c.m[i])} · S ${db(c.s[i])} · I ${db(c.i[i])} LUFS<br>TP ${db(c.tp[i])} dBTP${ch ? ` (${esc(ch)})` : ""}`;
  const wrap = $("#graph-wrap").getBoundingClientRect();
  let left = ev.clientX - wrap.left + 14;
  if (left + tip.offsetWidth > wrap.width - 4) left = ev.clientX - wrap.left - tip.offsetWidth - 14;
  tip.style.left = left + "px";
  tip.style.top = (ev.clientY - wrap.top + 12) + "px";
}
function graphLeave() {
  if (!graph) return;
  graph.hover = null;
  const tip = $("#graph-tip");
  if (tip) tip.hidden = true;
  drawGraph();
}
document.addEventListener("mousemove", (ev) => { if (ev.target.id === "graph") graphHover(ev); });
document.addEventListener("mouseout", (ev) => { if (ev.target.id === "graph") graphLeave(); });
window.addEventListener("resize", () => drawGraph());

// ---------------------------------------------------------------- settings

let cfg = null;

async function loadConfig() {
  cfg = await api("/api/config");
  settingsDirty = false;
  renderSettings(true);
}

function profileOptions(selected) {
  const names = state ? state.profile_names : {};
  const ids = Object.keys(names);
  if (selected && !ids.includes(selected)) ids.push(selected);
  return ids.map((id) => `<option value="${esc(id)}" ${id === selected ? "selected" : ""}>${esc(names[id] || id + " (unknown)")}</option>`).join("");
}

function renderSettings(force = false) {
  if (!cfg || !state) return;
  if (!force && settingsDirty) return;
  const form = $("#settings-form");
  if (force) {
    settingsRendered = true;
    $("#folders").innerHTML = cfg.folders.map((f, i) => folderRow(f, i)).join("") ||
      `<p class="hint">No watch folders yet.</p>`;
    for (const k of ["workers", "read_limit_mbps", "stable_seconds", "scan_interval", "forget_missing_hours", "reports_dir"])
      form.elements[k].value = cfg[k];
    form.elements.extensions.value = cfg.extensions.join(", ");
    form.elements.ignore.value = cfg.ignore.join(", ");
    readLimitHint();
  }
  // live folder status
  for (const row of $$(".folder-row")) {
    const p = row.querySelector("[name=path]").value.trim();
    const st = (state.folders || []).find((f) => f.path === p);
    const el = row.querySelector(".folder-state");
    if (!st) { el.textContent = "not scanned yet (save first)"; el.className = "folder-state ok"; continue; }
    el.textContent = st.ok ? (st.disabled ? "disabled" : `${st.files} media file${st.files === 1 ? "" : "s"}`) : `cannot read: ${st.error}`;
    el.className = `folder-state ${st.ok ? "ok" : "bad"}`;
  }
}

function formatOptions(selected) {
  const ids = (state && state.format_profiles) || [];
  return ids.map((id) => `<option value="${esc(id)}" ${id === selected ? "selected" : ""}>${esc(state.profile_names[id] || id)}</option>`).join("");
}

function folderRow(f, i) {
  return `<div class="folder-row" data-i="${i}">
    <input name="path" value="${esc(f.path)}" placeholder="/watch/incoming" aria-label="Folder path">
    <select name="profile" aria-label="Profile">${profileOptions(f.profile)}</select>
    <label><input type="checkbox" name="recursive" ${f.recursive ? "checked" : ""}> sub-folders</label>
    <label><input type="checkbox" name="enabled" ${f.enabled ? "checked" : ""}> enabled</label>
    <button type="button" class="icon-btn danger" data-remove-folder="${i}" title="Remove">✕</button>
    <div class="folder-state ok"></div>
    <div class="export-row">
      <span class="hint">Conformed copies:</span>
      <select name="export" aria-label="Export">
        <option value="off" ${f.export === "off" || !f.export ? "selected" : ""}>Don't export</option>
        <option value="failed" ${f.export === "failed" ? "selected" : ""}>Export when the check fails</option>
        <option value="always" ${f.export === "always" ? "selected" : ""}>Export every file</option>
      </select>
      <select name="export_format" aria-label="Export format" title="Format of the exported files">
        <option value="">Same format as the source</option>${formatOptions(f.export_format)}
      </select>
      <input name="export_dir" value="${esc(f.export_dir || "")}" placeholder="/output (outside the watch folders)" aria-label="Export folder">
    </div>
  </div>`;
}

function collectSettings() {
  const form = $("#settings-form");
  const folders = $$(".folder-row").map((row) => ({
    path: row.querySelector("[name=path]").value.trim(),
    profile: row.querySelector("[name=profile]").value,
    recursive: row.querySelector("[name=recursive]").checked,
    enabled: row.querySelector("[name=enabled]").checked,
    export: row.querySelector("[name=export]").value,
    export_format: row.querySelector("[name=export_format]").value,
    export_dir: row.querySelector("[name=export_dir]").value.trim(),
  })).filter((f) => f.path);
  const num = (k) => form.elements[k].value === "" ? null : Number(form.elements[k].value);
  return {
    folders, workers: num("workers"), read_limit_mbps: num("read_limit_mbps"), stable_seconds: num("stable_seconds"),
    scan_interval: num("scan_interval"), forget_missing_hours: num("forget_missing_hours"),
    reports_dir: form.elements.reports_dir.value.trim(),
    extensions: form.elements.extensions.value, ignore: form.elements.ignore.value,
  };
}

function readLimitHint() {
  const v = Number($("#settings-form").elements.read_limit_mbps.value) || 0;
  $("#readlimit-hint").textContent = v > 0
    ? `≈ ${(v / 59).toFixed(1)}× real time for XDCAM HD422 (59 Mbit/s with audio). 0 = unlimited.`
    : "0 = unlimited. Pausing frees the network completely.";
}

$("#settings-form").addEventListener("input", (e) => {
  settingsDirty = true;
  if (e.target.name === "read_limit_mbps") readLimitHint();
});
$("#settings-form").addEventListener("click", (e) => {
  const b = e.target.closest("[data-remove-folder]");
  if (b) { settingsDirty = true; b.closest(".folder-row").remove(); }
});
$("#add-folder").addEventListener("click", () => {
  settingsDirty = true;
  const wrap = $("#folders");
  if (!$(".folder-row", wrap)) wrap.innerHTML = "";
  wrap.insertAdjacentHTML("beforeend", folderRow({ path: "", profile: Object.keys(state.profile_names)[0], recursive: true, enabled: true, export: "off", export_format: "", export_dir: "" }, wrap.children.length));
  wrap.lastElementChild.querySelector("input").focus();
});
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("#settings-msg");
  msg.className = "msg"; msg.textContent = "Saving…";
  try {
    const r = await api("/api/config", { method: "PUT", json: collectSettings() });
    cfg = r.config;
    settingsDirty = false;
    renderSettings(true);
    msg.className = "msg ok"; msg.textContent = "Saved.";
    version = null;
  } catch (err) {
    msg.className = "msg err"; msg.textContent = err.message;
  }
});

// ---------------------------------------------------------------- profiles

function specLines(p) {
  const c = p.container || {}, v = p.video, a = p.audio || {}, t = p.timecode || {}, l = p.loudness || {};
  const join = (arr) => arr.filter((x) => x != null && x !== "" && x !== false).join(", ");
  const rows = [];
  const cont = join([c.format && c.format.toUpperCase(), c.operational_pattern, c.extensions && c.extensions.join("/")]);
  if (cont) rows.push(["Container", cont]);
  if (v) {
    const order = { tff: "interlaced TFF", bff: "interlaced BFF", progressive: "progressive" }[v.field_order] || v.field_order;
    rows.push(["Video", join([v.codec, v.profile && v.level ? `${v.profile}@${v.level}` : v.profile,
      v.width && `${v.width}×${v.height}`, v.frame_rate && `${eval_rate(v.frame_rate)} fps`, order, v.pix_fmt,
      v.display_aspect_ratio, v.bit_rate && `${v.bit_rate / 1e6} Mb/s`])]);
  }
  const au = join([a.tracks != null && `${a.tracks} tracks`, a.codec, a.channels != null && `${a.channels} ch`,
    a.sample_rate && `${a.sample_rate / 1000} kHz`, a.bit_depth && `${a.bit_depth} bit`, a.bit_rate && `${a.bit_rate / 1000} kb/s`]);
  if (au) rows.push(["Audio", au]);
  const tc = join([t.required && "required", t.continuous && "continuous", t.start && `starts ${t.start}`,
    t.drop_frame != null && (t.drop_frame ? "drop frame" : "non-drop")]);
  if (tc) rows.push(["Time code", tc]);
  rows.push(["Loudness", l.enabled === false ? "not checked"
    : `${l.target_lufs} ±${l.tolerance_lu} LUFS, ≤ ${l.true_peak} dBTP${l.max_lra != null ? `, LRA ≤ ${l.max_lra}` : ""}`]);
  return rows;
}
function eval_rate(r) { const [n, d] = String(r).split("/").map(Number); return d ? +(n / d).toFixed(3) : n; }

async function loadProfiles() {
  try {
    profilesData = await api("/api/profiles");
  } catch (e) { $("#profiles-msg").textContent = e.message; return; }
  $("#profile-cards").innerHTML = profilesData.profiles.map((p) => `<div class="card profile">
    <h3>${esc(p.name)} ${p.builtin ? `<span class="badge idle">built-in</span>` : `<span class="badge pass">custom</span>`}</h3>
    <div class="pid mono">${esc(p.id)}</div>
    ${p.description ? `<p class="hint">${esc(p.description)}</p>` : ""}
    <dl>${specLines(p).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl></div>`).join("");
  $("#template-select").innerHTML = profilesData.profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  const ta = $("#profiles-json");
  if (!ta.dataset.dirty) ta.value = profilesData.user_json;
  const msg = $("#profiles-msg");
  msg.className = profilesData.error ? "msg err" : "msg";
  msg.textContent = profilesData.error || "";
}

$("#profiles-json").addEventListener("input", (e) => { e.target.dataset.dirty = "1"; });
$("#add-template").addEventListener("click", () => {
  const ta = $("#profiles-json");
  let list;
  try { list = ta.value.trim() ? JSON.parse(ta.value) : []; } catch (e) {
    $("#profiles-msg").className = "msg err"; $("#profiles-msg").textContent = "Fix the JSON first: " + e.message; return;
  }
  const src = profilesData.profiles.find((p) => p.id === $("#template-select").value);
  const copy = JSON.parse(JSON.stringify(src));
  delete copy.builtin;
  let id = copy.id + "-custom", n = 2;
  while (list.some((p) => p.id === id) || profilesData.profiles.some((p) => p.id === id)) id = `${copy.id}-custom-${n++}`;
  copy.id = id;
  copy.name = copy.name + " (custom)";
  list.push(copy);
  ta.value = JSON.stringify(list, null, 2);
  ta.dataset.dirty = "1";
});
$("#save-profiles").addEventListener("click", async () => {
  const msg = $("#profiles-msg");
  msg.className = "msg"; msg.textContent = "Saving…";
  try {
    await api("/api/profiles", { method: "PUT", text: $("#profiles-json").value });
    delete $("#profiles-json").dataset.dirty;
    await loadProfiles();
    msg.className = "msg ok"; msg.textContent = "Saved.";
    version = null;
  } catch (e) {
    msg.className = "msg err"; msg.textContent = e.message;
  }
});

// ---------------------------------------------------------------- start

(async function init() {
  let tab = "files";
  try { tab = localStorage.getItem("bfc-tab") || "files"; } catch { /* private mode */ }
  const h = /^#(files|activity|settings|profiles)$/.exec(location.hash);
  if (h) tab = h[1];
  showTab(tab);
  const m = /^#file=(\d+)$/.exec(location.hash);
  if (m) { showTab("files"); openDrawer(+m[1]); }
  poll();
  try { await loadConfig(); } catch { /* shown by the connection banner */ }
})();
