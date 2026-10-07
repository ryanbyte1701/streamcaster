/* StreamCaster UI — vanilla JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const S = {
  cfg: null, streams: [], summary: null, system: null,
  expanded: new Set(), cards: new Map(), mediaPath: "", mediaSel: null, tab: "streams",
  restreams: [], rexpanded: new Set(), rcards: new Map(), analysis: new Map(),
};

/* ---------------------------------------------------------------- formatting */
const fmtBits = (b) => {
  b = +b || 0;
  if (b >= 1e9) return (b / 1e9).toFixed(2) + " Gbps";
  if (b >= 1e6) return (b / 1e6).toFixed(1) + " Mbps";
  if (b >= 1e3) return (b / 1e3).toFixed(0) + " kbps";
  return b.toFixed(0) + " bps";
};
const fmtBytes = (b) => {
  b = +b || 0; const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return b.toFixed(i ? 1 : 0) + " " + u[i];
};
const fmtDur = (s) => {
  if (s == null || isNaN(s)) return "–";
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s / 3600) % 24, m = Math.floor(s / 60) % 60, x = s % 60;
  const hms = `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(x).padStart(2, "0")}`;
  return d ? `${d}d ${hms}` : hms;
};
const fmtWhen = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "medium" }) : "–");
const toLocalInput = (iso) => {
  if (!iso) return "";
  const d = new Date(iso); const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};
const fromLocalInput = (v) => (v ? new Date(v).toISOString() : null);
const host = () => location.hostname;

/* ---------------------------------------------------------------- api */
async function api(method, path, body) {
  const r = await fetch(path, {
    method, headers: body !== undefined ? { "content-type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch { /* empty */ }
  if (!r.ok) throw new Error((data && data.detail) || `${r.status} ${r.statusText}`);
  return data;
}
function toast(msg, err = false) {
  const t = document.createElement("div");
  t.className = "toast" + (err ? " err" : "");
  t.textContent = msg;
  $("#toasts").append(t);
  setTimeout(() => t.remove(), err ? 7000 : 3500);
}
async function act(fn, ok) {
  try { const r = await fn(); if (ok) toast(ok); return r; } catch (e) { toast(e.message, true); throw e; }
}

/* ---------------------------------------------------------------- tabs + clock */
$$("nav.tabs button[data-tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
function showTab(t) {
  S.tab = t;
  $$("nav.tabs button[data-tab]").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
  ["streams", "restreamer", "media", "schedule", "settings", "about", "api"].forEach((x) => $(`#tab-${x}`).classList.toggle("hidden", x !== t));
  if (t === "media") loadMedia(S.mediaPath);
  if (t === "schedule") loadSchedule();
  if (t === "api") loadSwagger();
  if (t === "settings") loadSettings();
  if (t === "about") loadAbout();
  history.replaceState(null, "", "#" + t);
}
setInterval(() => {
  const d = new Date();
  $("#clock-local").textContent = d.toLocaleTimeString([], { hour12: false });
  $("#clock-utc").textContent = "UTC " + d.toISOString().slice(11, 19);
}, 500);

/* ---------------------------------------------------------------- charts */
function sizeCanvas(c) {
  const r = c.getBoundingClientRect(), dpr = devicePixelRatio || 1;
  if (c.width !== Math.round(r.width * dpr) || c.height !== Math.round(r.height * dpr)) {
    c.width = Math.round(r.width * dpr); c.height = Math.round(r.height * dpr);
  }
  const ctx = c.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return [ctx, r.width, r.height];
}
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
function lineChart(c, series, { max = null, fill = true, grid = false } = {}) {
  if (!c || !c.offsetParent) return;
  const [ctx, w, h] = sizeCanvas(c);
  ctx.clearRect(0, 0, w, h);
  const n = Math.max(...series.map((s) => s.data.length), 2);
  const top = max ?? Math.max(1, ...series.flatMap((s) => s.data)) * 1.15;
  if (grid) {
    ctx.strokeStyle = css("--line"); ctx.lineWidth = 1;
    for (let i = 1; i < 4; i++) { const y = Math.round((h * i) / 4) + 0.5; ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke(); }
    ctx.fillStyle = css("--dim"); ctx.font = "12px " + css("--mono");
    ctx.fillText(series[0].fmt ? series[0].fmt(top) : top.toFixed(0), 4, 11);
  }
  for (const s of series) {
    const d = s.data; if (!d.length) continue;
    const x = (i) => (w * (i + (n - d.length))) / (n - 1), y = (v) => h - 1 - (v / top) * (h - 2);
    ctx.beginPath(); d.forEach((v, i) => (i ? ctx.lineTo(x(i), y(v)) : ctx.moveTo(x(i), y(v))));
    ctx.strokeStyle = s.color; ctx.lineWidth = 1.5; ctx.stroke();
    if (fill) {
      ctx.lineTo(x(d.length - 1), h); ctx.lineTo(x(0), h); ctx.closePath();
      const g = ctx.createLinearGradient(0, 0, 0, h); g.addColorStop(0, s.color + "44"); g.addColorStop(1, s.color + "00");
      ctx.fillStyle = g; ctx.fill();
    }
  }
}
function meter(el, pct) {
  el.style.width = Math.min(100, pct).toFixed(1) + "%";
  el.classList.toggle("hi", pct >= 75 && pct < 95); el.classList.toggle("full", pct >= 95);
}

/* ---------------------------------------------------------------- telemetry */
function renderTiles() {
  const m = S.system, sm = S.summary;
  if (m && m.cpu) {
    const h = m.history;
    $("#t-cpu").innerHTML = `${m.cpu.percent.toFixed(0)}<small>%</small>`;
    $("#t-cpu-sub").textContent = `${m.cpu.cores} cores · load ${m.cpu.load.map((x) => x.toFixed(2)).join(" ")}`;
    $("#t-mem").innerHTML = `${m.mem.percent.toFixed(0)}<small>%</small>`;
    $("#t-mem-sub").textContent = `${fmtBytes(m.mem.used)} / ${fmtBytes(m.mem.total)}`;
    const dm = m.disk.media;
    $("#t-disk").innerHTML = `${dm.percent.toFixed(0)}<small>% used</small>`;
    $("#t-disk-sub").textContent = `${fmtBytes(dm.free)} free · R ${fmtBytes(m.disk.read_Bps)}/s W ${fmtBytes(m.disk.write_Bps)}/s`;
    $("#t-net").innerHTML = `${(m.net.tx_bps / 1e6).toFixed(1)}<small> / ${(m.net.rx_bps / 1e6).toFixed(1)} Mbps</small>`;
    $("#t-net-sub").textContent = `${m.net.interfaces.filter((i) => i.up && i.name !== "lo").length} interfaces up`;
    lineChart($("#sp-cpu"), [{ data: h.cpu, color: css("--live") }], { max: 100 });
    lineChart($("#sp-mem"), [{ data: h.mem, color: css("--info") }], { max: 100 });
    lineChart($("#sp-disk"), [{ data: h.disk_r, color: css("--info") }, { data: h.disk_w, color: css("--accent") }]);
    lineChart($("#sp-net"), [{ data: h.net_tx, color: css("--accent") }, { data: h.net_rx, color: css("--info") }]);
  }
  if (sm) {
    $("#t-streams").innerHTML = `${sm.streams_running}<small> / ${sm.max_streams}</small>`;
    $("#t-streams-sub").textContent = `${sm.playouts_running ?? "–"} playout · ${sm.restreams_running ?? "–"} restream`;
    meter($("#m-streams"), (sm.streams_running / sm.max_streams) * 100);
    $("#t-bw").innerHTML = `${(sm.budget_bps / 1e6).toFixed(1)}<small> / ${sm.max_mbps} Mbps</small>`;
    $("#t-bw-sub").textContent = `live est. ${fmtBits(sm.measured_bps)}`;
    meter($("#m-bw"), (sm.budget_bps / (sm.max_mbps * 1e6)) * 100);
  }
}

/* ---------------------------------------------------------------- system pop-ups (click a tile) */
const SYS_POPS = {
  cpu: { title: "CPU & memory", body: `
    <div class="pop-sub"><span class="muted mono" id="pp-load"></span></div>
    <canvas class="big-chart" id="pp-ch"></canvas>
    <div class="legend"><span><i style="background:var(--live)"></i>CPU %</span><span><i style="background:var(--info)"></i>Memory %</span></div>
    <div class="cores" id="pp-cores" style="margin-top:14px"></div>
    <dl class="kv" id="pp-mem" style="margin-top:14px"></dl>` },
  disk: { title: "Disk", body: `
    <canvas class="big-chart" id="pp-ch"></canvas>
    <div class="legend"><span><i style="background:var(--info)"></i>Read</span><span><i style="background:var(--accent)"></i>Write</span></div>
    <div id="pp-vol" style="margin-top:14px"></div>` },
  net: { title: "Network", body: `
    <div class="pop-sub"><span class="muted mono">host interfaces, excluding loopback</span></div>
    <canvas class="big-chart" id="pp-ch"></canvas>
    <div class="legend"><span><i style="background:var(--accent)"></i>TX</span><span><i style="background:var(--info)"></i>RX</span><span><i style="background:var(--live)"></i>Stream estimate</span></div>
    <table style="margin-top:12px"><thead><tr><th>Interface</th><th class="num">TX</th><th class="num">RX</th><th class="num">Link</th><th class="num">Drops in/out</th></tr></thead><tbody id="pp-if"></tbody></table>` },
};
function openSysPop(kind) {
  const def = SYS_POPS[kind]; if (!def) return;
  const m = modal(def.title, def.body, { wide: true });
  m.classList.add("sys-pop");
  S.sysPop = { kind, el: m };
  m.onclose = () => { if (S.sysPop && S.sysPop.el === m) S.sysPop = null; };
  requestAnimationFrame(renderSysPop);
}
$$(".tile[data-pop]").forEach((t) => t.addEventListener("click", () => openSysPop(t.dataset.pop)));
function renderSysPop() {
  const p = S.sysPop, m = S.system; if (!p || !m || !m.cpu) return;
  const el = p.el, h = m.history, q = (sel) => $(sel, el);
  if (p.kind === "cpu") {
    q("#pp-load").textContent = `load ${m.cpu.load.map((x) => x.toFixed(2)).join(" / ")} · ${m.cpu.cores} cores`;
    lineChart(q("#pp-ch"), [{ data: h.cpu, color: css("--live"), fmt: () => "100%" }, { data: h.mem, color: css("--info") }], { max: 100, grid: true });
    q("#pp-cores").innerHTML = m.cpu.per_core.map((v, i) =>
      `<div class="core">cpu${i} ${v.toFixed(0)}%<div class="meter"><i style="width:${v}%" class="${v > 95 ? "full" : v > 75 ? "hi" : ""}"></i></div></div>`).join("");
    q("#pp-mem").innerHTML = [["Memory used", `${fmtBytes(m.mem.used)} of ${fmtBytes(m.mem.total)} (${m.mem.percent.toFixed(0)}%)`],
      ["Swap", m.mem.swap_total ? `${fmtBytes(m.mem.swap_used)} of ${fmtBytes(m.mem.swap_total)}` : "none"]]
      .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
  } else if (p.kind === "disk") {
    lineChart(q("#pp-ch"), [{ data: h.disk_r, color: css("--info"), fmt: (v) => fmtBytes(v) + "/s" }, { data: h.disk_w, color: css("--accent") }], { grid: true });
    q("#pp-vol").innerHTML = ["media", "output"].map((k) => {
      const v = m.disk[k];
      return `<div style="margin-bottom:12px"><div class="mono" style="font-size:14px"><b>${k}</b> <span class="muted">${esc(v.path)}</span>
        <span style="float:right">${fmtBytes(v.used)} / ${fmtBytes(v.total)} (${v.percent}%)</span></div><div class="meter"><i style="width:${v.percent}%" class="${v.percent > 95 ? "full" : v.percent > 75 ? "hi" : ""}"></i></div></div>`;
    }).join("");
  } else if (p.kind === "net") {
    lineChart(q("#pp-ch"), [{ data: h.net_tx, color: css("--accent"), fmt: fmtBits }, { data: h.net_rx, color: css("--info") },
      { data: h.streams_mbps.map((x) => x * 1e6), color: css("--live") }], { grid: true, fill: false });
    q("#pp-if").innerHTML = m.net.interfaces.map((i) => `<tr><td class="mono">${esc(i.name)} ${i.up ? "" : '<span class="dim">(down)</span>'}</td>
      <td class="num">${fmtBits(i.tx_bps)}</td><td class="num">${fmtBits(i.rx_bps)}</td>
      <td class="num">${i.speed_mbps ? i.speed_mbps + " Mb" : "–"}</td><td class="num">${i.drop_in} / ${i.drop_out}</td></tr>`).join("");
  }
}

/* ---------------------------------------------------------------- theme */
function currentTheme() { return document.documentElement.dataset.theme === "light" ? "light" : "dark"; }
function paintThemeBtn() {
  const t = currentTheme();
  $("#theme-ico").textContent = t === "light" ? "☀" : "☾";
  $("#theme-label").textContent = t === "light" ? "Light" : "Dark";
}
$("#theme-btn").addEventListener("click", () => {
  const t = currentTheme() === "light" ? "dark" : "light";
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("sc-theme", t); } catch { /* private mode */ }
  paintThemeBtn(); renderTiles(); renderSysPop();       // canvases read CSS colours at draw time
});
paintThemeBtn();
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-go]"); if (!a) return;
  e.preventDefault(); showTab(a.dataset.go); window.scrollTo(0, 0);
});

/* ---------------------------------------------------------------- API page (Swagger UI inside the site) */
let swaggerLoaded = false;
function loadSwagger() {
  if (swaggerLoaded) return;
  swaggerLoaded = true;
  const start = () => {
    $("#swagger").innerHTML = "";
    window.SwaggerUIBundle({
      url: "/openapi.json", dom_id: "#swagger", deepLinking: false, docExpansion: "list",
      defaultModelsExpandDepth: 0, displayRequestDuration: true, filter: true, tryItOutEnabled: true,
      persistAuthorization: false, layout: "BaseLayout",
    });
  };
  if (window.SwaggerUIBundle) return start();
  const sc = document.createElement("script");
  sc.src = "/static/vendor/swagger-ui/swagger-ui-bundle.js";
  sc.onload = start;
  sc.onerror = () => { $("#swagger").innerHTML = '<p style="color:var(--err)">Could not load the API page.</p>'; swaggerLoaded = false; };
  document.head.append(sc);
}

/* ---------------------------------------------------------------- streams */
function outputChips(c, rt) {
  const chips = [];
  const ip = S.cfg?.host_ips?.[0] || host();
  if (c.multicast.enabled) {
    const rtp = c.multicast.protocol === "rtp";
    const u = `${rtp ? "rtp" : "udp"}://@${c.multicast.address}:${c.multicast.port}`;
    const mr = rt.muxrate ? ` <span class="dim">CBR ${(rt.muxrate / 1e6).toFixed(1)} Mbps</span>` : (c.multicast.cbr || rtp ? ` <span class="dim">CBR</span>` : ` <span class="dim">VBR</span>`);
    chips.push(`<span class="chip"><b>${rtp ? "RTP 2022-2" : isMcast(c.multicast.address) ? "MCAST" : "UDP"}</b>${esc(u)}${mr}${c.multicast.iface_ip ? ` <span class="dim">via ${esc(c.multicast.iface_ip)}</span>` : ""}<span class="cp" data-copy="${esc(u)}" title="Copy">⧉</span></span>`);
  }
  if (c.srt.enabled) {
    const u = c.srt.mode === "listener" ? `srt://${host()}:${c.srt.port}` : `srt://${c.srt.host}:${c.srt.port}`;
    const st = rt.srt_state ? ` <span class="dim">· ${esc(rt.srt_state)}${rt.srt?.rtt_ms != null && rt.srt_state === "connected" ? ` · RTT ${rt.srt.rtt_ms.toFixed(1)} ms` : ""}</span>` : "";
    chips.push(`<span class="chip"><b>SRT</b>${esc(u)} <span class="dim">${c.srt.mode}${c.srt.passphrase ? " · 🔒" : ""}</span>${st}<span class="cp" data-copy="${esc(u)}" title="Copy">⧉</span></span>`);
  }
  if (c.hls.enabled) {
    const u = `${location.origin}/live/hls/${c.__id}/index.m3u8`;
    chips.push(`<span class="chip"><b>HLS</b><a href="${u}" target="_blank">/live/hls/${c.__id}/index.m3u8</a><span class="cp" data-copy="${u}" title="Copy">⧉</span></span>`);
  }
  if (c.dash.enabled) {
    const u = `${location.origin}/live/dash/${c.__id}/manifest.mpd`;
    chips.push(`<span class="chip"><b>DASH</b><a href="${u}" target="_blank">/live/dash/${c.__id}/manifest.mpd</a><span class="cp" data-copy="${u}" title="Copy">⧉</span></span>`);
  }
  return chips.join("");
}
const isMcast = (a) => { const f = +String(a).split(".")[0]; return f >= 224 && f <= 239; };

function mediaSummary(info) {
  if (!info) return "probing…";
  if (info.error) return `⚠ ${info.error}`;
  const v = info.streams.find((s) => s.type === "video"), a = info.streams.filter((s) => s.type === "audio");
  const parts = [];
  if (v) parts.push(`${v.codec}${v.width ? ` ${v.width}×${v.height}` : ""}${v.fps ? ` @${v.fps}` : ""}${isInterlaced(v) ? " interlaced" : ""}`);
  if (a.length) parts.push(a.map((x) => `${x.codec}${x.channels ? " " + x.channels + "ch" : ""}`).join(", "));
  parts.push(fmtBits(info.bitrate));
  return parts.join(" · ");
}

function cardSkeleton(s) {
  const el = document.createElement("div");
  el.className = "card stream"; el.dataset.id = s.id;
  el.innerHTML = `<div class="bar"></div><div class="body">
    <div class="srow">
      <span class="pill" data-f="pill"></span>
      <span class="sname" data-f="name"></span><span class="sid">#${s.id}</span>
      <span data-f="score"></span>
      <span class="sfile" data-f="file"></span>
      <div class="actions" data-f="actions"></div>
    </div>
    <div class="outs" data-f="outs"></div>
    <div class="prog"><i data-f="prog" style="width:0"></i></div>
    <div class="stats">
      <div class="stat"><div class="k">Position</div><div class="v" data-f="pos">–</div></div>
      <div class="stat"><div class="k">Loop</div><div class="v" data-f="loop">–</div></div>
      <div class="stat"><div class="k">Uptime</div><div class="v" data-f="up">–</div></div>
      <div class="stat"><div class="k">Speed</div><div class="v" data-f="speed">–</div></div>
      <div class="stat"><div class="k">Bitrate (est.)</div><div class="v" data-f="br">–</div></div>
      <div class="stat"><div class="k">CPU / RSS</div><div class="v" data-f="cpu">–</div></div>
      <div class="stat"><div class="k">Window</div><div class="v" data-f="win">–</div></div>
    </div>
    <div class="reason" data-f="reason"></div>
    <div class="detail hidden" data-f="detail">
      <div><div class="kv" data-f="dinfo"></div><div class="tracks" data-f="tracks"></div></div>
      <div><div class="head" style="margin:0 0 6px"><b style="font-size:16px">ffmpeg log</b><span class="grow"></span>
        <button class="btn sm ghost" data-a="refresh-log">Refresh</button></div><pre class="log" data-f="log"></pre></div>
      <div class="anal hidden" data-f="anal"></div>
    </div>
  </div>`;
  el.addEventListener("click", onCardClick);
  return el;
}

function renderStreams() {
  const box = $("#streams");
  if (!S.streams.length) {
    box.innerHTML = `<div class="empty">No streams yet.<br><br><button class="btn primary" data-empty-new>+ Create your first stream</button></div>`;
    $("[data-empty-new]", box).addEventListener("click", () => openEditor());
    S.cards.clear(); return;
  }
  $(".empty", box)?.remove();
  const seen = new Set();
  S.streams.forEach((s, idx) => {
    seen.add(s.id);
    let rec = S.cards.get(s.id);
    if (!rec) { rec = { el: cardSkeleton(s), sig: "" }; S.cards.set(s.id, rec); }
    if (box.children[idx] !== rec.el) box.insertBefore(rec.el, box.children[idx] || null);
    updateCard(rec, s);
  });
  for (const [id, rec] of S.cards) if (!seen.has(id)) { rec.el.remove(); S.cards.delete(id); }
  $("#streams-count").textContent = `${S.streams.length} defined`;
}

function updateCard(rec, s) {
  const el = rec.el, c = s.config, rt = s.runtime, f = (k) => $(`[data-f="${k}"]`, el);
  c.__id = s.id;
  const active = ["starting", "running", "stopping"].includes(s.state);
  const armed = s.desired === "on";
  el.dataset.state = s.state;
  const sig = JSON.stringify([c, s.state, armed, rt.srt_state, rt.srt?.rtt_ms != null, s.info && s.info.bitrate, !!s.analysis]);
  if (sig !== rec.sig) {
    rec.sig = sig;
    const pill = f("pill"); pill.className = "pill " + s.state; pill.textContent = s.state;
    f("name").textContent = c.name;
    f("file").textContent = `${c.file} · ${mediaSummary(s.info)}`;
    f("file").title = c.file;
    f("outs").innerHTML = outputChips(c, rt) + (c.mode === "transcode"
      ? `<span class="chip"><b>X264</b>${c.video_bitrate_k}k${c.resolution ? " " + c.resolution : ""} · aac ${c.audio_bitrate_k}k</span>`
      : `<span class="chip"><b>COPY</b>passthrough</span>`);
    const startBtn = armed || active
      ? `<button class="btn sm stop" data-a="stop">■ Stop</button>`
      : `<button class="btn sm go" data-a="start">▶ ${c.start_at && new Date(c.start_at) > new Date() ? "Arm" : "Start"}</button>`;
    f("actions").innerHTML = `${startBtn}
      ${active ? '<button class="btn sm" data-a="restart" title="Restart playout">↻</button>' : ""}
      <button class="btn sm" data-a="replace">Replace file</button>
      ${c.hls.enabled ? '<button class="btn sm" data-a="preview">Preview</button>' : ""}
      <button class="btn sm" data-a="edit">Edit</button>
      ${analyzeBtn(s.analysis)}
      <button class="btn sm ghost" data-a="details">${S.expanded.has(s.id) ? "▴" : "▾"} Details</button>
      <button class="btn sm ghost" data-a="delete" title="Delete">✕</button>`;
    const parts = [];
    if (c.start_at) parts.push("▶ " + new Date(c.start_at).toLocaleString([], { dateStyle: "short", timeStyle: "short" }));
    if (c.stop_at) parts.push("■ " + new Date(c.stop_at).toLocaleString([], { dateStyle: "short", timeStyle: "short" }));
    f("win").textContent = parts.join("  ") || "manual";
    f("win").title = parts.join("\n");
  }
  const dur = s.info && s.info.duration;
  f("prog").style.width = active && dur ? ((rt.position / dur) * 100).toFixed(2) + "%" : "0";
  f("pos").textContent = active ? `${fmtDur(rt.position)}${dur ? " / " + fmtDur(dur) : ""}` : dur ? `– / ${fmtDur(dur)}` : "–";
  f("loop").textContent = active && rt.loop ? `${rt.loop} / ${c.loops === 0 ? "∞" : c.loops}` : (c.loops === 0 ? "∞" : `${c.loops}×`);
  f("up").textContent = active ? fmtDur(rt.uptime) : "–";
  f("speed").textContent = active ? (rt.speed || "–") : "–";
  const perOut = c.mode === "transcode" ? (c.video_bitrate_k + c.audio_bitrate_k) * 1000 : s.info?.bitrate || 0;
  f("br").textContent = active ? fmtBits(rt.measured_bps) : `≈ ${fmtBits(perOut)}/out`;
  f("cpu").textContent = active ? `${rt.cpu.toFixed(0)}% / ${fmtBytes(rt.rss)}` : "–";
  const reason = f("reason");
  reason.textContent = s.reason || "";
  reason.className = "reason" + (s.state === "error" ? " err" : "");
  reason.classList.toggle("hidden", !s.reason);

  f("score").innerHTML = scoreChip(s.analysis);
  const det = f("detail");
  det.classList.toggle("hidden", !S.expanded.has(s.id));
  f("anal").classList.toggle("hidden", !s.analysis);
  if (S.expanded.has(s.id)) renderDetail(el, s);
}

function renderDetail(el, s) {
  const info = s.info || {}, rt = s.runtime, f = (k) => $(`[data-f="${k}"]`, el);
  const rows = [
    ["File", s.config.file], ["Container", info.format_long || info.format], ["Duration", fmtDur(info.duration)],
    ["Size", fmtBytes(info.size)], ["Bitrate", fmtBits(info.bitrate)], ["Programs", info.programs],
    ["PID", rt.pid ?? "–"], ["Frame / fps", rt.frame ? `${rt.frame} / ${rt.fps}` : "–"],
    ["Dup / drop", rt.dup != null ? `${rt.dup} / ${rt.drop}` : "–"], ["Out time", fmtDur(rt.out_time)],
    ["Restarts", rt.restarts], ["SRT reconnects", rt.srt_reconnects], ["Last exit", rt.last_exit ?? "–"],
  ];
  f("dinfo").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v ?? "–")}</dd>`).join("");
  f("tracks").innerHTML = (info.streams || []).map(trackHtml).join("");
}
const isInterlaced = (v) => !!v && ["tt", "bb", "tb", "bt"].includes(v.field_order);
const fieldOrder = (f) => ({ progressive: "progressive", tt: "interlaced (top field first)", bb: "interlaced (bottom field first)",
  tb: "interlaced (TB)", bt: "interlaced (BT)" }[f] || esc(f));
const trackHtml = (t) => `<div class="track"><b>${esc(t.type)}</b>${esc(t.codec)}${t.profile ? " (" + esc(t.profile) + ")" : ""}
  ${t.width ? ` · ${t.width}×${t.height}` : ""}${t.fps ? ` · ${t.fps} fps` : ""}${t.field_order && t.field_order !== "unknown" ? ` · ${fieldOrder(t.field_order)}` : ""}${t.pix_fmt ? ` · ${esc(t.pix_fmt)}` : ""}
  ${t.channels ? ` · ${t.channels}ch ${esc(t.layout || "")}` : ""}${t.sample_rate ? ` · ${t.sample_rate / 1000} kHz` : ""}
  ${t.bitrate ? ` · ${fmtBits(t.bitrate)}` : ""}${t.pid ? ` · pid ${esc(t.pid)}` : ""}${t.language ? ` · ${esc(t.language)}` : ""}</div>`;

async function loadLog(id) {
  const rec = S.cards.get(id); if (!rec) return;
  const pre = $('[data-f="log"]', rec.el);
  try {
    const { lines } = await api("GET", `/api/streams/${id}/log`);
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 10;
    pre.textContent = lines.join("\n") || "(empty)";
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  } catch (e) { pre.textContent = e.message; }
}
setInterval(() => S.expanded.forEach(loadLog), 3000);

async function onCardClick(ev) {
  const cp = ev.target.closest("[data-copy]");
  if (cp) { navigator.clipboard?.writeText(cp.dataset.copy); toast("Copied " + cp.dataset.copy); return; }
  const b = ev.target.closest("[data-a]"); if (!b) return;
  const id = +ev.currentTarget.dataset.id, s = S.streams.find((x) => x.id === id);
  const a = b.dataset.a;
  if (a === "start") await act(() => api("POST", `/api/streams/${id}/start`), `Started ${s.config.name}`).catch(() => {});
  if (a === "stop") await act(() => api("POST", `/api/streams/${id}/stop`), `Stopped ${s.config.name}`).catch(() => {});
  if (a === "restart") await act(() => api("POST", `/api/streams/${id}/restart`), "Restarted").catch(() => {});
  if (a === "edit") openEditor(s);
  if (a === "replace") openReplace(s);
  if (a === "preview") openPreview(s);
  if (a === "refresh-log") loadLog(id);
  if (a === "analyze") {
    const on = !s.analysis;
    await act(() => api("POST", `/api/analysis/stream/${id}`, { enabled: on }), on ? "Analysis on" : "Analysis off").catch(() => {});
    if (on && !S.expanded.has(id)) { S.expanded.add(id); loadLog(id); }
    const rec = S.cards.get(id); rec.sig = "";
  }
  if (a === "details") {
    S.expanded.has(id) ? S.expanded.delete(id) : (S.expanded.add(id), loadLog(id));
    const rec = S.cards.get(id); rec.sig = ""; updateCard(rec, s);
  }
  if (a === "delete" && confirm(`Delete stream "${s.config.name}"? It will be stopped.`)) {
    await act(() => api("DELETE", `/api/streams/${id}`), "Deleted").catch(() => {});
    refreshStreams();
  }
  refreshStreams();
}

$("#btn-new").onclick = () => openEditor();
$("#btn-stop-all").onclick = async () => {
  const live = S.streams.filter((s) => s.desired === "on" || ["running", "starting"].includes(s.state));
  if (!live.length || !confirm(`Stop ${live.length} stream(s)?`)) return;
  for (const s of live) await api("POST", `/api/streams/${s.id}/stop`).catch(() => {});
  toast(`Stopped ${live.length} stream(s)`); refreshStreams();
};

async function refreshStreams() {
  try {
    const d = await api("GET", "/api/streams");
    S.streams = d.streams; S.summary = d.summary; renderStreams(); renderTiles();
  } catch { /* ws will retry */ }
}

/* ---------------------------------------------------------------- modal helpers */
function modal(title, bodyHtml, { wide = false, footer = "" } = {}) {
  const bg = document.createElement("div");
  bg.className = "modal-bg";
  bg.innerHTML = `<div class="modal ${wide ? "wide" : ""}"><header><h3>${esc(title)}</h3><button class="btn ghost sm" data-close>✕</button></header>
    <div class="content">${bodyHtml}</div>${footer ? `<footer>${footer}</footer>` : ""}</div>`;
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey); bg.onclose?.(); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  bg.addEventListener("mousedown", (e) => { if (e.target === bg) close(); });
  bg.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey);
  $("#modal-root").append(bg);
  bg.close = close;
  return bg;
}

/* file picker: resolves to a media-relative path or null */
function pickFile(initial = "") {
  return new Promise((resolve) => {
    let cur = initial.includes("/") ? initial.slice(0, initial.lastIndexOf("/")) : "", sel = initial;
    const m = modal("Choose media file", `<div class="crumbs" id="pk-crumbs" style="margin-bottom:8px"></div><div class="picker" id="pk-list"></div>
      <div class="hint">Files live in the host folder mounted at <span class="mono">${esc(S.cfg.media_root)}</span>. Upload more from the Media library tab.</div>`,
      { footer: `<span class="note" id="pk-sel"></span><button class="btn" data-close>Cancel</button><button class="btn primary" id="pk-ok" disabled>Select</button>` });
    m.onclose = () => resolve(null);
    const draw = async () => {
      let d;
      try { d = await api("GET", `/api/media?path=${encodeURIComponent(cur)}`); } catch (e) { toast(e.message, true); cur = ""; return; }
      const parts = d.path ? d.path.split("/") : [];
      $("#pk-crumbs", m).innerHTML = `<a data-p="">media</a>` + parts.map((p, i) => `<span>/</span><a data-p="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</a>`).join("");
      $("#pk-list", m).innerHTML = (d.path ? `<div class="it" data-d="${esc(parts.slice(0, -1).join("/"))}"><span class="ico">↰</span>..</div>` : "") +
        d.dirs.map((x) => `<div class="it" data-d="${esc(x.path)}"><span class="ico">▸</span>${esc(x.name)}/</div>`).join("") +
        d.files.map((x) => `<div class="it ${x.path === sel ? "sel" : ""}" data-f="${esc(x.path)}"><span class="ico">◼</span>${esc(x.name)}<span class="sz">${fmtBytes(x.size)}</span></div>`).join("") +
        (!d.dirs.length && !d.files.length ? `<div class="it dim">empty folder</div>` : "");
      $("#pk-sel", m).textContent = sel || "";
      $("#pk-ok", m).disabled = !sel;
    };
    m.addEventListener("click", (e) => {
      const c = e.target.closest("[data-p]"); if (c) { cur = c.dataset.p; draw(); return; }
      const d = e.target.closest("[data-d]"); if (d) { cur = d.dataset.d; draw(); return; }
      const f = e.target.closest(".it[data-f]");
      if (f) { sel = f.dataset.f; draw(); if (e.detail === 2) $("#pk-ok", m).click(); }
    });
    $("#pk-ok", m).onclick = () => { m.onclose = null; m.close(); resolve(sel); };
    draw();
  });
}

/* ---------------------------------------------------------------- stream editor */
const DEFAULTS = {
  name: "", file: "", loops: 0, start_at: null, stop_at: null, mode: "copy", video_bitrate_k: 4000, audio_bitrate_k: 128,
  resolution: "", preset: "veryfast", auto_restart: true,
  multicast: { enabled: true, protocol: "udp", address: "239.1.1.1", port: 5000, ttl: 64, iface_ip: "", pkt_size: 1316, cbr: true, muxrate_k: 0, dscp: 0 },
  srt: { enabled: false, mode: "listener", host: "", port: 9000, latency_ms: 200, passphrase: "", streamid: "" },
  hls: { enabled: false, segment_s: 4, list_size: 6 },
  dash: { enabled: false, segment_s: 4, window: 6 },
};
function nextFree() {
  const used = new Set(S.streams.map((s) => s.config.multicast.address + ":" + s.config.multicast.port));
  const srt = new Set(S.streams.map((s) => s.config.srt.port));
  let i = 1; while (used.has(`239.1.1.${i}:5000`)) i++;
  let p = 9000; while (srt.has(p)) p++;
  return { addr: `239.1.1.${i}`, srt: p };
}

function openEditor(stream, presetFile) {
  const c = structuredClone(stream ? stream.config : DEFAULTS);
  delete c.__id;
  if (!stream) {
    const nf = nextFree(); c.multicast.address = nf.addr; c.srt.port = nf.srt;
    if (presetFile) { c.file = presetFile; c.name = presetFile.split("/").pop().replace(/\.[^.]+$/, ""); }
  }
  const ifaces = (S.cfg.interfaces || []).map((i) => `<option value="${esc(i.ip)}">${esc(i.name)} — ${esc(i.ip)}</option>`).join("");
  const presets = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"].map((p) => `<option>${p}</option>`).join("");
  const m = modal(stream ? `Edit stream #${stream.id}` : "New stream", `
    <form id="ed" autocomplete="off">
    <fieldset><legend>Source</legend><div class="grid">
      <label class="f s2">Name<input name="name" required maxlength="80"></label>
      <label class="f s2">Loops<div class="row"><input name="loops" type="number" min="1" step="1">
        <label class="check" style="white-space:nowrap"><input type="checkbox" name="infinite"> Infinite</label></div></label>
      <label class="f s4">Media file<div class="row"><input name="file" required placeholder="path inside media folder"><button type="button" class="btn" id="ed-browse">Browse…</button></div></label>
      <div class="s4 hint" id="ed-info"></div>
    </div></fieldset>

    <fieldset><legend>Schedule <span class="dim" style="text-transform:none;letter-spacing:0">(your local time, ${esc(Intl.DateTimeFormat().resolvedOptions().timeZone)})</span></legend><div class="grid">
      <label class="f s2">Start at<input name="start_at" type="datetime-local" step="1"></label>
      <label class="f s2">Stop at<input name="stop_at" type="datetime-local" step="1"></label>
      <div class="s4 hint">Leave start empty to begin as soon as you press Start. A stream with a future start time is "armed" and will start on its own. Leave stop empty to run until the loops finish (or forever).</div>
      <label class="check s4"><input type="checkbox" name="auto_restart"> Auto-restart if ffmpeg crashes</label>
    </div></fieldset>

    <fieldset><legend>Processing</legend>
      <div class="seg" id="ed-mode"><button type="button" data-v="copy">Passthrough (copy)</button><button type="button" data-v="transcode">Transcode H.264 / AAC</button></div>
      <div class="hint" id="ed-mode-hint"></div>
      <div class="grid" id="ed-tx" style="margin-top:10px">
        <label class="f">Video kbps<input name="video_bitrate_k" type="number" min="100"></label>
        <label class="f">Audio kbps<input name="audio_bitrate_k" type="number" min="32"></label>
        <label class="f">Resolution<input name="resolution" placeholder="source" list="res-list"></label>
        <label class="f">x264 preset<select name="preset">${presets}</select></label>
        <label class="check s4"><input type="checkbox" name="deinterlace"> Deinterlace (bwdif → progressive at field rate, e.g. 1080i29.97 → 1080p59.94)</label>
      </div>
      <datalist id="res-list"><option>1920x1080</option><option>1280x720</option><option>960x540</option><option>720x576</option><option>720x480</option></datalist>
    </fieldset>

    <fieldset><legend><label class="check"><input type="checkbox" name="multicast.enabled"> Multicast (UDP or RTP / SMPTE 2022-2)</label></legend><div class="grid" data-sec="multicast">
      <label class="f">Protocol<select name="multicast.protocol"><option value="udp">UDP (MPEG-TS)</option><option value="rtp">RTP — SMPTE 2022-2</option></select></label>
      <label class="f">Group / address<input name="multicast.address"></label>
      <label class="f">Port<input name="multicast.port" type="number" min="1" max="65535"></label>
      <label class="f">TTL<input name="multicast.ttl" type="number" min="1" max="255"></label>
      <label class="f s2">Egress interface<select name="multicast.iface_ip"><option value="">Default route</option>${ifaces}</select></label>
      <label class="f">TS packets / datagram<select name="multicast.pkt_size"><option value="1316">7 (1316 B) — standard</option><option value="752">4 (752 B)</option><option value="188">1 (188 B)</option></select></label>
      <label class="f" data-rtp-only>DSCP (QoS)<input name="multicast.dscp" type="number" min="0" max="63" title="0 = best effort, 34 = AF41, 46 = EF"></label>
      <label class="check s2"><input type="checkbox" name="multicast.cbr"> Constant bit rate (smooth, evenly paced — recommended)</label>
      <label class="f s2">CBR mux rate kbps<input name="multicast.muxrate_k" type="number" min="0" placeholder="0 = automatic from the file's peak"></label>
      <div class="s4 hint" id="ed-mcast-hint"></div>
    </div></fieldset>

    <fieldset><legend><label class="check"><input type="checkbox" name="srt.enabled"> SRT</label></legend><div class="grid" data-sec="srt">
      <label class="f">Mode<select name="srt.mode"><option value="listener">Listener (clients pull)</option><option value="caller">Caller (push to host)</option></select></label>
      <label class="f">Destination host<input name="srt.host" placeholder="caller only"></label>
      <label class="f">Port<input name="srt.port" type="number" min="1" max="65535"></label>
      <label class="f">Latency ms<input name="srt.latency_ms" type="number" min="20" max="10000"></label>
      <label class="f s2">Passphrase (AES-128, optional)<input name="srt.passphrase" type="password" minlength="10" maxlength="79"></label>
      <label class="f s2">Stream ID (optional)<input name="srt.streamid"></label>
    </div></fieldset>

    <fieldset><legend><label class="check"><input type="checkbox" name="hls.enabled"> HLS</label></legend><div class="grid" data-sec="hls">
      <label class="f">Segment seconds<input name="hls.segment_s" type="number" min="1" max="30"></label>
      <label class="f">Playlist length<input name="hls.list_size" type="number" min="2" max="60"></label>
      <div class="s2 hint">Served at <span class="mono">${location.origin}/live/hls/&lt;id&gt;/index.m3u8</span></div>
    </div></fieldset>

    <fieldset><legend><label class="check"><input type="checkbox" name="dash.enabled"> MPEG-DASH</label></legend><div class="grid" data-sec="dash">
      <label class="f">Segment seconds<input name="dash.segment_s" type="number" min="1" max="30"></label>
      <label class="f">Window (segments)<input name="dash.window" type="number" min="2" max="60"></label>
      <div class="s2 hint">Served at <span class="mono">${location.origin}/live/dash/&lt;id&gt;/manifest.mpd</span></div>
    </div></fieldset>
    </form>`, { wide: true, footer: `<span class="note" id="ed-budget"></span><button class="btn" data-close>Cancel</button><button class="btn primary" id="ed-save">${stream ? "Save" : "Create"}</button>${stream ? "" : '<button class="btn go" id="ed-save-start">Create &amp; start</button>'}` });

  const form = $("#ed", m);
  const get = (k) => k.split(".").reduce((o, x) => o?.[x], c);
  $$("[name]", form).forEach((inp) => {
    const k = inp.name; if (k === "infinite") return;
    let v = get(k);
    if (k === "start_at" || k === "stop_at") v = toLocalInput(v);
    if (inp.type === "checkbox") inp.checked = !!v; else inp.value = v ?? "";
  });
  form.infinite.checked = c.loops === 0;
  if (c.loops === 0) form.loops.value = 1;
  let mode = c.mode, info = stream?.info || null;

  const sync = () => {
    form.loops.disabled = form.infinite.checked;
    $$("#ed-mode button", m).forEach((b) => b.classList.toggle("on", b.dataset.v === mode));
    $("#ed-tx", m).classList.toggle("disabled-block", mode !== "transcode");
    $("#ed-mode-hint", m).textContent = mode === "copy"
      ? "Re-muxes the original audio/video untouched — near-zero CPU, bit-exact. Best for .ts multicast/SRT. HLS/DASH in browsers need H.264/HEVC + AAC sources."
      : "Encodes once to H.264/AAC and fans out to every output. Use for MPEG-2 (.mpg) sources you want playable in browsers via HLS/DASH. Costs CPU per stream.";
    for (const sec of ["multicast", "srt", "hls", "dash"]) $(`[data-sec="${sec}"]`, m).classList.toggle("disabled-block", !form[`${sec}.enabled`].checked);
    form["srt.host"].disabled = form["srt.mode"].value !== "caller";
    const rtp = form["multicast.protocol"].value === "rtp";
    $$("[data-rtp-only]", m).forEach((x) => x.classList.toggle("hidden", !rtp));
    if (rtp) form["multicast.cbr"].checked = true;
    form["multicast.cbr"].disabled = rtp;
    form["multicast.muxrate_k"].disabled = !form["multicast.cbr"].checked;
    $("#ed-mcast-hint", m).textContent = rtp
      ? "SMPTE ST 2022-2: RTP/MPEG-TS (payload type 33), constant bit rate, 1/4/7 TS packets per datagram, IP Don't-Fragment set, no RTCP. Receivers open rtp://@group:port."
      : form["multicast.cbr"].checked
        ? "CBR pads with null packets to a fixed rate and sends packets at an even pace — the smoothest flow for switches, Wi-Fi bridges and IRDs."
        : "VBR sends only the real data; bursts are capped at 1.5× the file's peak rate. Can stutter on networks that drop bursts.";
    const outs = ["multicast", "srt", "hls", "dash"].filter((x) => form[`${x}.enabled`].checked).length;
    const per = mode === "transcode" ? (+form.video_bitrate_k.value + +form.audio_bitrate_k.value) * 1000 * 1.05 : info?.bitrate || 0;
    const sm = S.summary || { budget_bps: 0, max_mbps: 500 };
    const mine = stream && stream.runtime.budget_bps ? stream.runtime.budget_bps : 0;
    $("#ed-budget", m).textContent = per ? `Budget ≈ ${fmtBits(per * outs)} (${outs} output${outs === 1 ? "" : "s"}) · in use ${fmtBits(sm.budget_bps - mine)} / ${sm.max_mbps} Mbps` : "";
  };
  const showInfo = async () => {
    const p = form.file.value.trim(); if (!p) { $("#ed-info", m).textContent = ""; info = null; sync(); return; }
    try {
      info = await api("GET", `/api/media/probe?path=${encodeURIComponent(p)}`);
      $("#ed-info", m).innerHTML = `<span class="mono">${esc(info.format_long)} · ${fmtDur(info.duration)} · ${esc(mediaSummary(info))}</span>`;
      if (mode === "copy" && (form["hls.enabled"].checked || form["dash.enabled"].checked) && info.streams.some((s) => s.type === "video" && !["h264", "hevc"].includes(s.codec)))
        $("#ed-info", m).innerHTML += `<br><span style="color:var(--accent)">⚠ ${esc(info.streams.find((s) => s.type === "video").codec)} video won't play in most browsers over HLS/DASH — consider Transcode.</span>`;
      const iv = info.streams.find((s) => s.type === "video" && isInterlaced(s));
      if (iv && !(mode === "transcode" && form.deinterlace.checked))
        $("#ed-info", m).innerHTML += `<br><span style="color:var(--accent)">ⓘ Interlaced source (${fieldOrder(iv.field_order)}). Passthrough keeps it interlaced — broadcast receivers handle that, but browsers and some players show comb lines on motion. Use Transcode + Deinterlace for clean progressive output.</span>`;
    } catch (e) { info = null; $("#ed-info", m).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`; }
    sync();
  };
  form.addEventListener("input", sync); form.addEventListener("change", (e) => { sync(); if (e.target.name === "file" || e.target.name === "deinterlace" || e.target.name?.endsWith(".enabled")) showInfo(); });
  $$("#ed-mode button", m).forEach((b) => (b.onclick = () => { mode = b.dataset.v; sync(); showInfo(); }));
  $("#ed-browse", m).onclick = async () => {
    const f = await pickFile(form.file.value);
    if (f) { form.file.value = f; if (!form.name.value) form.name.value = f.split("/").pop().replace(/\.[^.]+$/, ""); showInfo(); }
  };
  sync(); showInfo();

  const collect = () => {
    const out = structuredClone(DEFAULTS);
    $$("[name]", form).forEach((inp) => {
      const k = inp.name; if (k === "infinite") return;
      let v = inp.type === "checkbox" ? inp.checked : inp.type === "number" ? (inp.value === "" ? 0 : +inp.value) : inp.value.trim();
      if (k === "start_at" || k === "stop_at") v = fromLocalInput(inp.value);
      const path = k.split("."); let o = out; path.slice(0, -1).forEach((p) => (o = o[p])); o[path.at(-1)] = v;
    });
    out.loops = form.infinite.checked ? 0 : Math.max(1, +form.loops.value || 1);
    out.mode = mode;
    return out;
  };
  const save = async (start) => {
    const body = collect();
    try {
      const r = stream ? await api("PUT", `/api/streams/${stream.id}`, body) : await api("POST", "/api/streams", body);
      if (start) await api("POST", `/api/streams/${r.id}/start`);
      toast(stream ? "Saved" + (["running", "starting"].includes(stream.state) ? " — playout restarted" : "") : start ? "Created and started" : "Created");
      m.close(); refreshStreams();
    } catch (e) { toast(e.message, true); }
  };
  $("#ed-save", m).onclick = () => save(false);
  $("#ed-save-start", m)?.addEventListener("click", () => save(true));
}

/* ---------------------------------------------------------------- replace */
async function openReplace(s) {
  const m = modal(`Replace file — ${s.config.name}`, `
    <div class="kv" style="margin-bottom:12px"><dt>Current file</dt><dd>${esc(s.config.file)}</dd></div>
    <label class="f">New file<div class="row"><input class="inp" id="rp-file" placeholder="choose a file"><button class="btn" id="rp-browse">Browse…</button></div></label>
    <div class="hint" id="rp-info"></div>
    <div style="margin:14px 0 8px" class="seg" id="rp-when"><button data-v="now" class="on">Immediately</button><button data-v="at">At date / time</button></div>
    <label class="f hidden" id="rp-at-wrap">Switch at (local time)<input class="inp" id="rp-at" type="datetime-local" step="1"></label>
    <label class="f" style="margin-top:10px">Loops after switch<div class="row"><input class="inp" id="rp-loops" type="number" min="1" value="1" disabled>
      <label class="check"><input type="checkbox" id="rp-keep" checked> Keep current (${s.config.loops === 0 ? "infinite" : s.config.loops + "×"})</label>
      <label class="check"><input type="checkbox" id="rp-inf"> Infinite</label></div></label>
    <div class="hint">If the stream is on air, playout restarts on the new file at the switch time and keeps the same outputs (multicast group, SRT port, HLS/DASH URLs). If it is stopped, the stream's file is simply updated.</div>
    <h4 style="margin:18px 0 6px;font-size:16px">Pending replacements for this stream</h4><div id="rp-pending" class="muted">loading…</div>`,
    { footer: `<button class="btn" data-close>Cancel</button><button class="btn primary" id="rp-ok">Schedule replacement</button>` });
  let when = "now";
  const d = new Date(Date.now() + 5 * 60000); $("#rp-at", m).value = toLocalInput(d.toISOString());
  $$("#rp-when button", m).forEach((b) => (b.onclick = () => { when = b.dataset.v; $$("#rp-when button", m).forEach((x) => x.classList.toggle("on", x === b)); $("#rp-at-wrap", m).classList.toggle("hidden", when !== "at"); }));
  const syncLoops = () => { $("#rp-loops", m).disabled = $("#rp-keep", m).checked || $("#rp-inf", m).checked; $("#rp-inf", m).disabled = $("#rp-keep", m).checked; };
  $("#rp-keep", m).onchange = syncLoops; $("#rp-inf", m).onchange = syncLoops;
  const probeIt = async () => {
    const p = $("#rp-file", m).value.trim(); if (!p) return;
    try { const i = await api("GET", `/api/media/probe?path=${encodeURIComponent(p)}`); $("#rp-info", m).textContent = `${i.format_long} · ${fmtDur(i.duration)} · ${mediaSummary(i)}`; }
    catch (e) { $("#rp-info", m).innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`; }
  };
  $("#rp-file", m).onchange = probeIt;
  $("#rp-browse", m).onclick = async () => { const f = await pickFile(s.config.file); if (f) { $("#rp-file", m).value = f; probeIt(); } };
  const loadPending = async () => {
    const { replacements } = await api("GET", `/api/replacements?stream_id=${s.id}&pending_only=true`);
    $("#rp-pending", m).innerHTML = replacements.length ? `<table>${replacements.map((r) => `<tr><td class="mono">${r.at ? fmtWhen(r.at) : "now"}</td><td class="mono">${esc(r.file)}</td><td><button class="btn sm ghost" data-cancel="${r.id}">Cancel</button></td></tr>`).join("")}</table>` : "None";
  };
  m.addEventListener("click", async (e) => { const c = e.target.closest("[data-cancel]"); if (c) { await act(() => api("DELETE", `/api/replacements/${c.dataset.cancel}`), "Cancelled").catch(() => {}); loadPending(); } });
  loadPending();
  $("#rp-ok", m).onclick = async () => {
    const file = $("#rp-file", m).value.trim(); if (!file) return toast("Choose a file", true);
    const body = { file, at: when === "at" ? fromLocalInput($("#rp-at", m).value) : null };
    if (!$("#rp-keep", m).checked) body.loops = $("#rp-inf", m).checked ? 0 : Math.max(1, +$("#rp-loops", m).value || 1);
    if (body.at && new Date(body.at) <= new Date()) return toast("Pick a time in the future (or choose Immediately)", true);
    try {
      const r = await api("POST", `/api/streams/${s.id}/replace`, body);
      toast(r.status === "done" ? `Switched to ${file}` : r.status === "failed" ? `Failed: ${r.note}` : `Replacement scheduled for ${fmtWhen(r.at)}`, r.status === "failed");
      m.close(); refreshStreams();
    } catch (e) { toast(e.message, true); }
  };
}

/* ---------------------------------------------------------------- preview (HLS) */
let hlsLib = null;
async function openPreview(s) {
  const url = `/live/hls/${s.id}/index.m3u8`;
  const m = modal(`Preview — ${s.config.name}`, `<video class="preview" controls autoplay muted playsinline></video>
    <div class="hint">HLS preview from <a class="mono" href="${url}" target="_blank">${location.origin}${url}</a>. Live HLS runs ~${s.config.hls.segment_s * 3}s behind playout.</div>`, { wide: true });
  const v = $("video", m);
  let hls = null;
  m.onclose = () => { hls?.destroy(); v.pause(); v.removeAttribute("src"); };
  if (v.canPlayType("application/vnd.apple.mpegurl")) { v.src = url; return; }
  try {
    if (!hlsLib) {
      await new Promise((ok, bad) => { const sc = document.createElement("script"); sc.src = "/static/vendor/hls.js/hls.min.js"; sc.onload = ok; sc.onerror = bad; document.head.append(sc); });
      hlsLib = window.Hls;
    }
    hls = new hlsLib({ liveSyncDurationCount: 3 }); hls.loadSource(url); hls.attachMedia(v);
    hls.on(hlsLib.Events.ERROR, (_, d) => { if (d.fatal) $(".hint", m).innerHTML += `<br><span style="color:var(--err)">Player error: ${esc(d.details)} (MPEG-2 video can't be decoded by browsers — use Transcode)</span>`; });
  } catch { $(".hint", m).innerHTML += `<br><span style="color:var(--err)">Could not load the HLS player. Open the URL in VLC instead.</span>`; }
}

/* ---------------------------------------------------------------- media library */
async function loadMedia(path) {
  let d;
  try { d = await api("GET", `/api/media?path=${encodeURIComponent(path)}`); } catch (e) { toast(e.message, true); if (path) return loadMedia(""); return; }
  S.mediaPath = d.path;
  const parts = d.path ? d.path.split("/") : [];
  $("#crumbs").innerHTML = `<a data-p="">media</a>` + parts.map((p, i) => `<span>/</span><a data-p="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</a>`).join("");
  const inUse = new Map(); S.streams.forEach((s) => { const l = inUse.get(s.config.file) || []; l.push(s.config.name); inUse.set(s.config.file, l); });
  $("#media-list").innerHTML =
    (d.path ? `<tr><td colspan="4"><span class="fname" data-dir="${esc(parts.slice(0, -1).join("/"))}"><span class="ico">↰</span>..</span></td></tr>` : "") +
    d.dirs.map((x) => `<tr><td><span class="fname" data-dir="${esc(x.path)}"><span class="ico">▸</span>${esc(x.name)}/</span></td><td class="num dim">—</td><td class="mono dim">${new Date(x.mtime * 1000).toLocaleString()}</td>
      <td style="text-align:right"><button class="btn sm ghost" data-del="${esc(x.path)}" data-isdir="1">Delete</button></td></tr>`).join("") +
    d.files.map((x) => `<tr><td><span class="fname mono" data-file="${esc(x.path)}"><span class="ico">◼</span>${esc(x.name)}</span>${inUse.has(x.path) ? ` <span class="pill running" title="${esc(inUse.get(x.path).join(", "))}">in use</span>` : ""}</td>
      <td class="num">${fmtBytes(x.size)}</td><td class="mono dim">${new Date(x.mtime * 1000).toLocaleString()}</td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-new="${esc(x.path)}">New stream</button> <button class="btn sm ghost" data-del="${esc(x.path)}">Delete</button></td></tr>`).join("") +
    (!d.dirs.length && !d.files.length ? `<tr><td colspan="4" class="muted" style="padding:30px;text-align:center">This folder is empty — drop files above to upload.</td></tr>` : "");
}
$("#tab-media").addEventListener("click", async (e) => {
  const t = e.target.closest("[data-p],[data-dir],[data-file],[data-new],[data-del]"); if (!t) return;
  if (t.dataset.p !== undefined) return loadMedia(t.dataset.p);
  if (t.dataset.dir !== undefined) return loadMedia(t.dataset.dir);
  if (t.dataset.file) return showMediaInfo(t.dataset.file);
  if (t.dataset.new) return openEditor(null, t.dataset.new);
  if (t.dataset.del && confirm(`Delete ${t.dataset.isdir ? "folder (and everything in it)" : "file"} "${t.dataset.del}"?`)) {
    await act(() => api("DELETE", `/api/media?path=${encodeURIComponent(t.dataset.del)}`), "Deleted").catch(() => {});
    loadMedia(S.mediaPath);
  }
});
async function showMediaInfo(p) {
  const box = $("#media-info");
  box.innerHTML = `<h3>File details</h3><p class="muted">Probing…</p>`;
  try {
    const i = await api("GET", `/api/media/probe?path=${encodeURIComponent(p)}`);
    box.innerHTML = `<h3 class="mono" style="word-break:break-all">${esc(p.split("/").pop())}</h3>
      <dl class="kv"><dt>Path</dt><dd>${esc(i.file)}</dd><dt>Container</dt><dd>${esc(i.format_long)}</dd><dt>Duration</dt><dd>${fmtDur(i.duration)}</dd>
      <dt>Size</dt><dd>${fmtBytes(i.size)}</dd><dt>Bitrate</dt><dd>${fmtBits(i.bitrate)}</dd><dt>Programs</dt><dd>${i.programs}</dd></dl>
      <div class="tracks">${i.streams.map(trackHtml).join("")}</div>
      <div style="margin-top:12px"><button class="btn primary sm" id="mi-new">New stream from this file</button></div>`;
    $("#mi-new").onclick = () => openEditor(null, p);
  } catch (e) { box.innerHTML = `<h3>File details</h3><p style="color:var(--err)">${esc(e.message)}</p>`; }
}
$("#btn-mkdir").onclick = async () => {
  const n = prompt("New folder name"); if (!n) return;
  await act(() => api("POST", "/api/media/mkdir", { path: (S.mediaPath ? S.mediaPath + "/" : "") + n }), "Folder created").catch(() => {});
  loadMedia(S.mediaPath);
};
function upload(files) {
  const ok = new Set(S.cfg.extensions);
  for (const file of files) {
    const ext = "." + file.name.split(".").pop().toLowerCase();
    if (!ok.has(ext)) { toast(`Skipped ${file.name}: unsupported type`, true); continue; }
    const row = document.createElement("div"); row.className = "up";
    row.innerHTML = `<span>${esc(file.name)}</span> <span class="muted" data-pct>0%</span><div class="meter"><i style="width:0"></i></div>`;
    $("#uploads").append(row);
    const xhr = new XMLHttpRequest(), dest = S.mediaPath;
    xhr.open("PUT", `/api/media/upload?path=${encodeURIComponent(dest)}&name=${encodeURIComponent(file.name)}`);
    const t0 = Date.now();
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const p = (e.loaded / e.total) * 100, rate = e.loaded / ((Date.now() - t0) / 1000 || 1);
      $("i", row).style.width = p + "%"; $("[data-pct]", row).textContent = `${p.toFixed(0)}% · ${fmtBytes(e.loaded)} / ${fmtBytes(e.total)} · ${fmtBytes(rate)}/s`;
    };
    xhr.onload = () => {
      if (xhr.status < 300) { toast(`Uploaded ${file.name}`); setTimeout(() => row.remove(), 1500); if (S.mediaPath === dest) loadMedia(dest); }
      else { let m = xhr.statusText; try { m = JSON.parse(xhr.responseText).detail; } catch { /* */ } toast(`Upload failed: ${m}`, true); row.remove(); }
    };
    xhr.onerror = () => { toast(`Upload failed: ${file.name}`, true); row.remove(); };
    xhr.send(file);
  }
}
$("#file-input").onchange = (e) => { upload(e.target.files); e.target.value = ""; };
const drop = $("#drop");
["dragenter", "dragover"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => upload(e.dataTransfer.files));

/* ---------------------------------------------------------------- schedule */
async function loadSchedule() {
  const { replacements } = await api("GET", "/api/replacements");
  const now = Date.now(), ev = [];
  for (const s of S.streams) {
    const c = s.config;
    if (c.start_at && new Date(c.start_at) > now) ev.push({ t: c.start_at, name: c.name, what: s.desired === "on" ? "▶ Start (armed)" : "▶ Start (not armed — press Start/Arm)", detail: c.file });
    if (c.stop_at && new Date(c.stop_at) > now) ev.push({ t: c.stop_at, name: c.name, what: "■ Stop", detail: "" });
  }
  for (const r of replacements.filter((x) => x.status === "pending"))
    ev.push({ t: r.at, name: r.stream_name, what: "⇄ Replace file", detail: r.file + (r.loops != null ? ` (loops → ${r.loops || "∞"})` : ""), rid: r.id });
  ev.sort((a, b) => new Date(a.t || 0) - new Date(b.t || 0));
  $("#sched-upcoming").innerHTML = ev.length ? ev.map((e) => `<tr><td class="mono">${e.t ? fmtWhen(e.t) : "now"}</td><td>${esc(e.name)}</td><td>${e.what}</td><td class="mono">${esc(e.detail)}</td>
    <td style="text-align:right">${e.rid ? `<button class="btn sm ghost" data-cancel="${e.rid}">Cancel</button>` : ""}</td></tr>`).join("")
    : `<tr><td colspan="5" class="muted" style="padding:24px;text-align:center">Nothing scheduled. Set start/stop times in a stream's editor, or use “Replace file” with a date/time.</td></tr>`;
  const hist = replacements.filter((x) => x.status !== "pending");
  $("#sched-history").innerHTML = hist.length ? hist.map((r) => `<tr><td class="mono">${r.at ? fmtWhen(r.at) : "immediate"}</td><td>${esc(r.stream_name)}</td><td class="mono">${esc(r.file)}</td>
    <td><span class="pill ${r.status === "done" ? "running" : r.status === "failed" ? "error" : "stopped"}">${r.status}</span></td><td class="mono">${fmtWhen(r.applied)}</td><td class="muted">${esc(r.note || "")}</td></tr>`).join("")
    : `<tr><td colspan="6" class="muted" style="padding:24px;text-align:center">No history yet.</td></tr>`;
}
$("#tab-schedule").addEventListener("click", async (e) => {
  const c = e.target.closest("[data-cancel]"); if (!c) return;
  await act(() => api("DELETE", `/api/replacements/${c.dataset.cancel}`), "Cancelled").catch(() => {});
  loadSchedule();
});
setInterval(() => { if (S.tab === "schedule") loadSchedule().catch(() => {}); }, 5000);

/* ---------------------------------------------------------------- analysis (shared) */
const GRADE_TXT = { excellent: "Excellent", good: "Good", fair: "Fair", poor: "Poor", idle: "Idle" };
function scoreChip(a) {
  if (!a) return "";
  if (a.overall == null) return `<span class="score g-idle" title="Analysis on — waiting for an active signal">◉ –</span>`;
  return `<span class="score g-${a.grade}" title="Quality score (${GRADE_TXT[a.grade]})">◉ ${Math.round(a.overall)}</span>`;
}
const analyzeBtn = (a) => `<button class="btn sm ${a ? "an-on" : ""}" data-a="analyze" title="Toggle stream analysis">${a ? "◉" : "○"} Analyze</button>`;
const scoreColor = (v) => (v == null ? "" : v >= 75 ? "" : v >= 50 ? "mid" : "low");

function renderAnalysis(box, d) {
  if (!d || !d.enabled) { box.innerHTML = ""; return; }
  const sc = d.score || {}, l = d.latest || {}, c = l.content || {}, loud = c.loudness || {}, tot = d.totals || {};
  const sub = (name, key, label) => {
    const v = sc[key];
    const why = (sc.why || {})[key] || [];
    return `<div class="sub"><div class="h"><span>${label}</span><b>${v == null ? "–" : v.toFixed(0)}</b></div>
      <div class="meter"><i class="${scoreColor(v)}" style="width:${v ?? 0}%"></i></div>
      ${why.length ? `<div class="why">${why.map(esc).join(" · ")}</div>` : ""}</div>`;
  };
  const m = (k, v, cls = "") => `<div class="m"><div class="k">${k}</div><div class="v ${cls}">${v}</div></div>`;
  const lu = (x) => (x == null ? "–" : x.toFixed(1));
  const srt = sc.srt;
  const notice = d.error ? `<div class="reason err">${esc(d.error)}</div>` : !l.active ? `<div class="reason">Stream is not on air — scoring resumes when it is.</div>` : "";
  box.innerHTML = `<div class="head" style="margin:0 0 10px"><b style="font-size:16px">Stream analysis</b>
      <span class="muted mono" style="font-size:13px">rolling 60 s · ${esc(d.source || "")}</span><span class="grow"></span></div>
    ${notice}
    <div class="anal-top">
      <div class="dial"><div class="n ${sc.overall == null ? "dim" : ""}" style="color:${sc.overall == null ? "" : sc.overall >= 90 ? "var(--live)" : sc.overall >= 75 ? "#9bdc5a" : sc.overall >= 50 ? "var(--accent)" : "var(--err)"}">${sc.overall == null ? "–" : Math.round(sc.overall)}</div>
        <div class="g">${GRADE_TXT[sc.grade] || "–"}</div><div class="src">score 0–100</div></div>
      <div class="subs">${sub("t", "transport", "Transport (TS integrity)")}${sub("d", "delivery", "Delivery (timing, loss)")}${sub("c", "content", "Content (picture & sound)")}</div>
      <div><canvas class="hist" data-hist></canvas><div class="legend"><span><i style="background:var(--live)"></i>overall</span><span><i style="background:var(--info)"></i>transport</span><span><i style="background:var(--accent)"></i>delivery</span><span><i style="background:#c38bff"></i>content</span><span class="dim">last 15 min</span></div></div>
    </div>
    <div class="mgrid">
      ${m("TS bitrate", l.bps != null ? fmtBits(l.bps) : "–")}
      ${m("Null packets", l.null_pct != null ? l.null_pct + "%" : "–")}
      ${m("PCR interval (max)", l.pcr_interval_ms != null ? l.pcr_interval_ms + " ms" : "–", l.pcr_interval_ms > 40.5 ? "warn" : "ok")}
      ${d.score && d.score.smpte2022 ? m("SMPTE 2022-2", d.score.smpte2022.compliant ? "compliant" : d.score.smpte2022.issues.join("; "), d.score.smpte2022.compliant ? "ok" : "bad") : ""}
      ${l.rtp ? m("RTP packets lost (total)", d.totals?.rtp_lost ?? 0, (d.totals?.rtp_lost || 0) > 0 ? "bad" : "ok") : ""}
      ${m("Arrival gap (max)", l.max_gap_ms != null ? l.max_gap_ms + " ms" : "–", l.max_gap_ms > 200 ? "bad" : l.max_gap_ms > 100 ? "warn" : "ok")}
      ${m("CC errors (total)", tot.cc_err || 0, tot.cc_err ? "bad" : "ok")}
      ${m("PAT/PMT late (total)", (tot.pat_err || 0) + (tot.pmt_err || 0), tot.pat_err || tot.pmt_err ? "warn" : "ok")}
      ${m("PCR errors (total)", `${tot.pcr_rep || 0} / ${tot.pcr_disc || 0}`, tot.pcr_disc ? "warn" : "ok")}
      ${m("Gaps > 200 ms (total)", tot.gaps || 0, tot.gaps ? "warn" : "ok")}
      ${m("Video", c.decoding === false ? "not decoded" : c.frozen ? "FROZEN" : "ok", c.frozen ? "bad" : "ok")}
      ${m("Audio", c.decoding === false ? "not decoded" : c.silent ? "SILENT" : "ok", c.silent ? "bad" : "ok")}
      ${m("Loudness M / S / I", `${lu(loud.M)} / ${lu(loud.S)} / ${lu(loud.I)} LUFS`, loud.I != null && Math.abs(loud.I + 23) > 3 ? "warn" : "")}
      ${m("Freeze / black / silence", `${(tot.freeze_s || 0).toFixed(0)} / ${(tot.black_s || 0).toFixed(0)} / ${(tot.silence_s || 0).toFixed(0)} s`, tot.freeze_s || tot.black_s ? "warn" : "")}
      ${srt ? m("SRT RTT", srt.rtt_ms != null ? srt.rtt_ms.toFixed(1) + " ms" : "–") + m("SRT loss / retrans", `${(srt.loss_pct || 0).toFixed(2)}% / ${(srt.retrans_pct || 0).toFixed(1)}%`, srt.loss_pct > 0.1 ? "warn" : "ok")
        + m("SRT dropped", srt.dropped || 0, srt.dropped ? "bad" : "ok") + m("SRT buffer", srt.buffer_ms != null ? srt.buffer_ms + " ms" : "–") : ""}
      ${m("Decode errors (total)", tot.decode_err || 0, tot.decode_err ? "warn" : "ok")}
    </div>
    <div class="anal-bottom">
      <div><b style="font-size:14px">PIDs</b><table><thead><tr><th>PID</th><th>Type</th><th class="num">Rate</th><th class="num">CC err</th></tr></thead><tbody>
        ${(l.pids || []).map((p) => `<tr><td class="mono">0x${p.pid.toString(16).padStart(4, "0")}${p.pcr ? ' <span class="dim">PCR</span>' : ""}</td><td>${esc(p.codec || p.type)}</td><td class="num">${fmtBits(p.bps)}</td><td class="num">${p.cc_err || 0}</td></tr>`).join("") || '<tr><td colspan="4" class="muted">no packets</td></tr>'}
      </tbody></table></div>
      <div><b style="font-size:14px">Events</b><div class="events">${(d.events || []).map((e) =>
        `<div class="e ${e.sev}"><span class="t">${new Date(e.t * 1000).toLocaleTimeString([], { hour12: false })}</span><span class="dim">${esc(e.kind)}</span><span class="msg">${esc(e.msg)}</span></div>`).join("") || '<div class="muted">No events — clean so far.</div>'}</div></div>
    </div>`;
  const h = d.history || [];
  const col = (i) => h.map((r) => r[i] ?? 0);
  lineChart($("[data-hist]", box), [
    { data: col(2), color: css("--info") }, { data: col(3), color: css("--accent") },
    { data: h.some((r) => r[4] != null) ? col(4) : [], color: "#c38bff" }, { data: col(1), color: css("--live") },
  ], { max: 100, fill: false, grid: true });
}

async function refreshAnalysisPanels() {
  const jobs = [];
  for (const id of S.expanded) {
    const s = S.streams.find((x) => x.id === id), rec = S.cards.get(id);
    if (s && s.analysis && rec) jobs.push(api("GET", `/api/analysis/stream/${id}`).then((d) => renderAnalysis($('[data-f="anal"]', rec.el), d)).catch(() => {}));
  }
  for (const id of S.rexpanded) {
    const r = S.restreams.find((x) => x.id === id), rec = S.rcards.get(id);
    if (r && r.analysis && rec) jobs.push(api("GET", `/api/analysis/restream/${id}`).then((d) => renderAnalysis($('[data-f="anal"]', rec.el), d)).catch(() => {}));
  }
  await Promise.all(jobs);
}
setInterval(refreshAnalysisPanels, 2000);

/* ---------------------------------------------------------------- ReStreamer */
function rsEndpoint(side, x) {
  if (!x) return "";
  if (x.type === "hls" || x.type === "dash") return `<span class="chip"><b>${x.type.toUpperCase()}</b>${esc(x.url)}</span>`;
  if (x.type === "udp") {
    const u = x.udp;
    const pr = u.protocol === "rtp" ? "rtp" : "udp";
    return `<span class="chip"><b>${pr === "rtp" ? "RTP 2022-2" : isMcast(u.address) ? "MCAST" : "UDP"}</b>${esc(u.address)}:${u.port}${u.iface_ip ? ` <span class="dim">via ${esc(u.iface_ip)}</span>` : ""}<span class="cp" data-copy="${pr}://@${esc(u.address)}:${u.port}" title="Copy">⧉</span></span>`;
  }
  const s = x.srt;
  const url = s.mode === "listener" ? `srt://${host()}:${s.port}` : `srt://${s.host}:${s.port}`;
  return `<span class="chip"><b>SRT</b>${esc(url)} <span class="dim">${s.mode}${s.passphrase ? " · 🔒" : ""}</span><span class="cp" data-copy="${esc(url)}" title="Copy">⧉</span></span>`;
}

function rsSkeleton(r) {
  const el = document.createElement("div");
  el.className = "card stream"; el.dataset.id = r.id;
  el.innerHTML = `<div class="bar"></div><div class="body">
    <div class="srow">
      <span class="pill" data-f="pill"></span>
      <span class="sname" data-f="name"></span><span class="sid">R${r.id}</span>
      <span data-f="score"></span>
      <span class="sfile" data-f="engine"></span>
      <div class="actions" data-f="actions"></div>
    </div>
    <div class="flow" data-f="flow"></div>
    <div class="stats">
      <div class="stat"><div class="k">Bitrate</div><div class="v" data-f="br">–</div></div>
      <div class="stat"><div class="k">Uptime</div><div class="v" data-f="up">–</div></div>
      <div class="stat"><div class="k">Source quality</div><div class="v" data-f="sel">–</div></div>
      <div class="stat"><div class="k">SRT peer</div><div class="v" data-f="peer">–</div></div>
      <div class="stat"><div class="k">SRT RTT / loss</div><div class="v" data-f="srt">–</div></div>
      <div class="stat"><div class="k">CPU / RSS</div><div class="v" data-f="cpu">–</div></div>
      <div class="stat"><div class="k">Restarts</div><div class="v" data-f="rst">–</div></div>
    </div>
    <div class="reason" data-f="reason"></div>
    <div class="detail hidden" data-f="detail">
      <div><div class="kv" data-f="dinfo"></div><div class="variants" data-f="variants"></div></div>
      <div><div class="head" style="margin:0 0 6px"><b style="font-size:16px">Log</b><span class="grow"></span>
        <button class="btn sm ghost" data-a="refresh-log">Refresh</button></div><pre class="log" data-f="log"></pre></div>
      <div class="anal hidden" data-f="anal"></div>
    </div>
  </div>`;
  el.addEventListener("click", onRsClick);
  return el;
}

function renderRestreams() {
  const box = $("#restreams"); if (!box) return;
  $("#rs-count").textContent = `${S.restreams.length} defined`;
  if (!S.restreams.length) {
    box.innerHTML = `<div class="empty">No restreams yet.<br><span class="dim">HLS/DASH → multicast, SRT → multicast, multicast → SRT, and more.</span><br><br><button class="btn primary" data-empty-new>+ Create a restream</button></div>`;
    $("[data-empty-new]", box).addEventListener("click", () => openRsEditor());
    S.rcards.clear(); return;
  }
  $(".empty", box)?.remove();
  const seen = new Set();
  S.restreams.forEach((r, idx) => {
    seen.add(r.id);
    let rec = S.rcards.get(r.id);
    if (!rec) { rec = { el: rsSkeleton(r), sig: "" }; S.rcards.set(r.id, rec); }
    if (box.children[idx] !== rec.el) box.insertBefore(rec.el, box.children[idx] || null);
    updateRsCard(rec, r);
  });
  for (const [id, rec] of S.rcards) if (!seen.has(id)) { rec.el.remove(); S.rcards.delete(id); }
}

function updateRsCard(rec, r) {
  const el = rec.el, c = r.config, rt = r.runtime, f = (k) => $(`[data-f="${k}"]`, el);
  const active = ["probing", "starting", "waiting", "running"].includes(r.state);
  el.dataset.state = r.state === "waiting" ? "starting" : r.state === "probing" ? "starting" : r.state;
  const sig = JSON.stringify([c, r.state, r.desired, !!r.analysis, r.analyzable, S.rexpanded.has(r.id)]);
  if (sig !== rec.sig) {
    rec.sig = sig;
    const pill = f("pill"); pill.className = "pill " + (r.state === "waiting" || r.state === "probing" ? "starting" : r.state); pill.textContent = r.state;
    f("name").textContent = c.name;
    f("engine").textContent = r.engine === "ffmpeg" ? "ffmpeg · highest-quality variant · remux to TS" : "srt-live-transmit · byte-transparent TS";
    f("flow").innerHTML = rsEndpoint("in", c.input) + `<span class="arrow">→</span>` + rsEndpoint("out", c.output);
    const on = r.desired === "on" || active;
    f("actions").innerHTML = `${on ? `<button class="btn sm stop" data-a="stop">■ Stop</button>` : `<button class="btn sm go" data-a="start">▶ Start</button>`}
      ${active ? '<button class="btn sm" data-a="restart" title="Reconnect">↻</button>' : ""}
      <button class="btn sm" data-a="edit">Edit</button>
      ${r.analyzable ? analyzeBtn(r.analysis) : '<button class="btn sm" disabled title="SRT → SRT has no multicast/HLS leg to listen to">○ Analyze</button>'}
      <button class="btn sm ghost" data-a="details">${S.rexpanded.has(r.id) ? "▴" : "▾"} Details</button>
      <button class="btn sm ghost" data-a="delete" title="Delete">✕</button>`;
  }
  const sel = r.selection;
  f("br").textContent = active && rt.measured_bps ? fmtBits(rt.measured_bps) : "–";
  f("up").textContent = active ? fmtDur(rt.uptime) : "–";
  f("sel").textContent = sel && sel.video ? `${sel.video.width}×${sel.video.height} ${sel.video.codec}` : sel && sel.audio ? `audio ${sel.audio.codec}` : c.input.type === "srt" || c.input.type === "udp" ? "passthrough" : "–";
  f("sel").title = sel ? `best of ${sel.variants.length} variants` : "";
  f("peer").textContent = rt.srt_state || (c.input.type === "srt" || c.output.type === "srt" ? "–" : "n/a");
  f("srt").textContent = rt.srt ? `${rt.srt.rtt_ms != null ? rt.srt.rtt_ms.toFixed(1) + " ms" : "–"} / ${(rt.srt.loss_pct || 0).toFixed(2)}%` : "–";
  f("cpu").textContent = active ? `${rt.cpu.toFixed(0)}% / ${fmtBytes(rt.rss)}` : "–";
  f("rst").textContent = `${rt.restarts}${rt.srt_reconnects ? ` · ${rt.srt_reconnects} SRT drops` : ""}`;
  f("score").innerHTML = scoreChip(r.analysis);
  const reason = f("reason");
  reason.textContent = r.reason || "";
  reason.className = "reason" + (r.state === "error" ? " err" : "");
  reason.classList.toggle("hidden", !r.reason);
  const open = S.rexpanded.has(r.id);
  f("detail").classList.toggle("hidden", !open);
  f("anal").classList.toggle("hidden", !r.analysis);
  if (open) {
    const rows = [["Engine", r.engine], ["Input", c.input.type.toUpperCase()], ["Output", c.output.type === "udp" ? "UDP / multicast" : "SRT"],
      ["Budget", fmtBits(rt.budget_bps || c.expected_mbps * 1e6)], ["Processes", (rt.pids || []).join(", ") || "–"]];
    if (rt.srt) rows.push(["SRT", `${rt.srt.direction} · ${rt.srt.mbps ?? "–"} Mbps · buf ${rt.srt.buffer_ms ?? "–"} ms · retrans ${(rt.srt.retrans_pct || 0).toFixed(1)}% · dropped ${rt.srt.dropped}`]);
    f("dinfo").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v ?? "–")}</dd>`).join("");
    f("variants").innerHTML = sel && sel.variants.length ? `<div class="muted" style="margin-bottom:4px">Variants in manifest (pulling the highlighted one):</div>` + sel.variants.map((v) =>
      `<div class="${sel.video && v.width === sel.video.width && v.height === sel.video.height && v.bitrate === sel.video.bitrate ? "best" : ""}">${v.width || "?"}×${v.height || "?"} · ${fmtBits(v.bitrate)}</div>`).join("") : "";
  }
}

async function loadRsLog(id) {
  const rec = S.rcards.get(id); if (!rec) return;
  const pre = $('[data-f="log"]', rec.el);
  try {
    const { lines } = await api("GET", `/api/restreams/${id}/log`);
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 10;
    pre.textContent = lines.join("\n") || "(empty)";
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  } catch (e) { pre.textContent = e.message; }
}
setInterval(() => S.rexpanded.forEach(loadRsLog), 3000);

async function onRsClick(ev) {
  const cp = ev.target.closest("[data-copy]");
  if (cp) { navigator.clipboard?.writeText(cp.dataset.copy); toast("Copied " + cp.dataset.copy); return; }
  const b = ev.target.closest("[data-a]"); if (!b) return;
  const id = +ev.currentTarget.dataset.id, r = S.restreams.find((x) => x.id === id), a = b.dataset.a;
  if (a === "start") await act(() => api("POST", `/api/restreams/${id}/start`), `Started ${r.config.name}`).catch(() => {});
  if (a === "stop") await act(() => api("POST", `/api/restreams/${id}/stop`), `Stopped ${r.config.name}`).catch(() => {});
  if (a === "restart") await act(() => api("POST", `/api/restreams/${id}/restart`), "Reconnecting").catch(() => {});
  if (a === "edit") openRsEditor(r);
  if (a === "refresh-log") loadRsLog(id);
  if (a === "analyze") {
    const on = !r.analysis;
    await act(() => api("POST", `/api/analysis/restream/${id}`, { enabled: on }), on ? "Analysis on" : "Analysis off").catch(() => {});
    if (on) { S.rexpanded.add(id); loadRsLog(id); }
  }
  if (a === "details") { S.rexpanded.has(id) ? S.rexpanded.delete(id) : (S.rexpanded.add(id), loadRsLog(id)); }
  if (a === "delete" && confirm(`Delete restream "${r.config.name}"? It will be stopped.`))
    await act(() => api("DELETE", `/api/restreams/${id}`), "Deleted").catch(() => {});
  refreshRestreams();
}

async function refreshRestreams() {
  try { const d = await api("GET", "/api/restreams"); S.restreams = d.restreams; S.summary = d.summary; renderRestreams(); renderTiles(); } catch { /* ws retries */ }
}
$("#btn-rs-new").onclick = () => openRsEditor();

const RS_DEFAULT = {
  name: "", expected_mbps: 10,
  input: { type: "hls", url: "", srt: { mode: "caller", host: "", port: 9000, latency_ms: 200, passphrase: "", streamid: "" }, udp: { protocol: "udp", address: "239.2.2.1", port: 5000, iface_ip: "", ttl: 64, dscp: 0, packets: 7 } },
  output: { type: "udp", udp: { protocol: "udp", address: "239.3.3.1", port: 5000, iface_ip: "", ttl: 64, dscp: 0, packets: 7 }, srt: { mode: "listener", host: "", port: 9100, latency_ms: 200, passphrase: "", streamid: "" } },
};

function openRsEditor(r) {
  const c = structuredClone(r ? r.config : RS_DEFAULT);
  if (!r) {
    const usedP = new Set([...S.restreams.flatMap((x) => [x.config.input.srt.port, x.config.output.srt.port]), ...S.streams.map((s) => s.config.srt.port)]);
    let p = 9100; while (usedP.has(p)) p++; c.output.srt.port = p;
    const usedG = new Set([...S.restreams.map((x) => x.config.output.udp.address), ...S.streams.map((s) => s.config.multicast.address)]);
    let i = 1; while (usedG.has(`239.3.3.${i}`)) i++; c.output.udp.address = `239.3.3.${i}`;
  }
  const ifaces = (S.cfg.interfaces || []).map((i) => `<option value="${esc(i.ip)}">${esc(i.name)} — ${esc(i.ip)}</option>`).join("");
  const srtFields = (p, callerLabel) => `
      <label class="f">Mode<select name="${p}.mode"><option value="listener">Listener (peer connects here)</option><option value="caller">Caller (connect to peer)</option></select></label>
      <label class="f">${callerLabel}<input name="${p}.host" placeholder="caller only"></label>
      <label class="f">Port<input name="${p}.port" type="number" min="1" max="65535"></label>
      <label class="f">Latency ms<input name="${p}.latency_ms" type="number" min="20" max="10000"></label>
      <label class="f s2">Passphrase (optional)<input name="${p}.passphrase" type="password" minlength="10" maxlength="79"></label>
      <label class="f s2">Stream ID (optional)<input name="${p}.streamid"></label>`;
  const udpFields = (p, out) => `
      <label class="f">Protocol<select name="${p}.protocol"><option value="udp">UDP (MPEG-TS)</option><option value="rtp">RTP — SMPTE 2022-2</option></select></label>
      <label class="f">${out ? "Group / address" : "Group (or unicast to listen)"}<input name="${p}.address"></label>
      <label class="f">Port<input name="${p}.port" type="number" min="1" max="65535"></label>
      <label class="f">${out ? "Egress interface" : "Join on interface"}<select name="${p}.iface_ip"><option value="">Default route</option>${ifaces}</select></label>
      ${out ? `<label class="f">TTL<input name="${p}.ttl" type="number" min="1" max="255"></label>
      <label class="f" data-rtp-out>TS packets / datagram<select name="${p}.packets"><option value="7">7 (1316 B) — standard</option><option value="4">4 (752 B)</option><option value="1">1 (188 B)</option></select></label>
      <label class="f" data-rtp-out>DSCP (QoS)<input name="${p}.dscp" type="number" min="0" max="63" title="0 = best effort, 34 = AF41, 46 = EF"></label>` : ""}`;
  const m = modal(r ? `Edit restream R${r.id}` : "New restream", `<form id="rs" autocomplete="off">
    <fieldset><legend>General</legend><div class="grid">
      <label class="f s3">Name<input name="name" required maxlength="80"></label>
      <label class="f">Budget Mbps<input name="expected_mbps" type="number" min="0.1" step="0.1" title="Counted against the bandwidth limit when the bitrate can't be read from the source"></label>
    </div></fieldset>
    <fieldset><legend>Input</legend>
      <div class="seg wide" id="rs-in"><button type="button" data-v="hls">HLS</button><button type="button" data-v="dash">DASH</button><button type="button" data-v="srt">SRT</button><button type="button" data-v="udp">Multicast / UDP</button></div>
      <div class="grid" data-in="hls dash" style="margin-top:12px">
        <label class="f s4">Manifest URL<div class="row"><input name="input.url" placeholder="https://example.com/live/master.m3u8"><button type="button" class="btn" id="rs-check">Check variants</button></div></label>
        <div class="s4 hint" id="rs-variants">The highest-bitrate (then highest-resolution) variant is pulled, re-checked on every reconnect. Played out at real-time speed.</div>
      </div>
      <div class="grid" data-in="srt" style="margin-top:12px">${srtFields("input.srt", "Source host")}</div>
      <div class="grid" data-in="udp" style="margin-top:12px">${udpFields("input.udp", false)}</div>
    </fieldset>
    <fieldset><legend>Output</legend>
      <div class="seg wide" id="rs-out"><button type="button" data-v="udp">Multicast / UDP</button><button type="button" data-v="srt">SRT</button></div>
      <div class="grid" data-out="udp" style="margin-top:12px">${udpFields("output.udp", true)}</div>
      <div class="grid" data-out="srt" style="margin-top:12px">${srtFields("output.srt", "Destination host")}</div>
    </fieldset>
    <div class="hint" id="rs-engine"></div>
    </form>`, { wide: true, footer: `<button class="btn" data-close>Cancel</button><button class="btn primary" id="rs-save">${r ? "Save" : "Create"}</button>${r ? "" : '<button class="btn go" id="rs-save-start">Create &amp; start</button>'}` });
  const form = $("#rs", m);
  const get = (k) => k.split(".").reduce((o, x) => o?.[x], c);
  $$("[name]", form).forEach((inp) => { const v = get(inp.name); inp.value = v ?? ""; });
  let tin = c.input.type, tout = c.output.type;
  const sync = () => {
    $$("#rs-in button", m).forEach((b) => b.classList.toggle("on", b.dataset.v === tin));
    $$("#rs-out button", m).forEach((b) => b.classList.toggle("on", b.dataset.v === tout));
    $$("[data-in]", m).forEach((g) => g.classList.toggle("hidden", !g.dataset.in.split(" ").includes(tin)));
    $$("[data-out]", m).forEach((g) => g.classList.toggle("hidden", g.dataset.out !== tout));
    form["input.srt.host"].disabled = form["input.srt.mode"].value !== "caller";
    form["output.srt.host"].disabled = form["output.srt.mode"].value !== "caller";
    const rtpIn = tin === "udp" && form["input.udp.protocol"].value === "rtp";
    const rtpOut = tout === "udp" && form["output.udp.protocol"].value === "rtp";
    $$("[data-rtp-out]", m).forEach((x) => x.classList.toggle("hidden", !rtpOut));
    const rtpNote = rtpOut
      ? (tin === "hls" || tin === "dash"
        ? " Output: SMPTE 2022-2 RTP (PT 33, CBR, DF set, no RTCP)."
        : rtpIn ? " RTP is relayed untouched (headers included) — compliance follows the source."
        : " Output: SMPTE 2022-2 RTP headers added; the TS itself is not re-muxed, so it is CBR only if the source is.")
      : rtpIn ? " RTP input: headers are stripped (sequence gaps counted) before forwarding." : "";
    $("#rs-engine", m).innerHTML = (tin === "hls" || tin === "dash"
      ? `Engine: <b>ffmpeg</b> — pulls the best variant, remuxes to a constant-bit-rate MPEG-TS (20 ms PCR, evenly paced)${tout === "srt" ? ", then srt-live-transmit for SRT so receivers can come and go without re-pulling" : ""}.`
      : `Engine: <b>srt-live-transmit</b> — forwards the transport stream byte-for-byte (PIDs, PCR, SCTE-35 untouched) with SRT link stats.`) + rtpNote;
  };
  $$("#rs-in button", m).forEach((b) => (b.onclick = () => { tin = b.dataset.v; sync(); }));
  $$("#rs-out button", m).forEach((b) => (b.onclick = () => { tout = b.dataset.v; sync(); }));
  form.addEventListener("change", sync);
  sync();
  $("#rs-check", m).onclick = async () => {
    const url = form["input.url"].value.trim(), box = $("#rs-variants", m);
    if (!url) return toast("Enter a manifest URL", true);
    box.textContent = "Checking manifest…";
    try {
      const sel = await api("POST", "/api/restreams/probe", { url });
      box.innerHTML = `<div class="variants">${sel.variants.map((v) => `<div class="${sel.video && v.width === sel.video.width && v.bitrate === sel.video.bitrate ? "best" : ""}">${v.width || "?"}×${v.height || "?"} · ${fmtBits(v.bitrate)}${sel.video && v.width === sel.video.width && v.bitrate === sel.video.bitrate ? "  ← will pull" : ""}</div>`).join("")}</div>
        <div style="margin-top:4px">Video ${esc(sel.video?.codec || "none")} · audio ${esc(sel.audio?.codec || "none")}${sel.audio?.channels ? " " + sel.audio.channels + "ch" : ""}</div>`;
      if (sel.bitrate) form.expected_mbps.value = (sel.bitrate / 1e6 * 1.1).toFixed(1);
    } catch (e) { box.innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`; }
  };
  const collect = () => {
    const out = structuredClone(RS_DEFAULT);
    $$("[name]", form).forEach((inp) => {
      const path = inp.name.split("."); let o = out; path.slice(0, -1).forEach((p) => (o = o[p]));
      o[path.at(-1)] = inp.type === "number" ? (inp.value === "" ? 0 : +inp.value) : inp.value.trim();
    });
    out.input.type = tin; out.output.type = tout;
    return out;
  };
  const save = async (start) => {
    try {
      const body = collect();
      const res = r ? await api("PUT", `/api/restreams/${r.id}`, body) : await api("POST", "/api/restreams", body);
      if (start) await api("POST", `/api/restreams/${res.id}/start`);
      toast(r ? "Saved" : start ? "Created and started" : "Created"); m.close(); refreshRestreams();
    } catch (e) { toast(e.message, true); }
  };
  $("#rs-save", m).onclick = () => save(false);
  $("#rs-save-start", m)?.addEventListener("click", () => save(true));
}

/* ---------------------------------------------------------------- websocket */
async function connect() {
  // The socket can't carry the login header: fetch a short-lived token over the API first.
  let tok = "";
  try { tok = (await api("GET", "/api/session")).ws_token; } catch { setTimeout(connect, 3000); return; }
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws?token=" + encodeURIComponent(tok));
  ws.onopen = () => $("#conn").classList.add("on");
  ws.onmessage = (e) => {
    const d = JSON.parse(e.data);
    S.system = d.system; S.summary = d.summary; S.streams = d.streams; S.restreams = d.restreams || [];
    renderTiles(); renderStreams(); renderSysPop(); renderRestreams();
  };
  ws.onclose = () => { $("#conn").classList.remove("on"); setTimeout(connect, 2000); };
  ws.onerror = () => ws.close();
}


/* ---------------------------------------------------------------- settings: NTP */
function fillForm(form, obj) {
  $$("[name]", form).forEach((i) => {
    const v = obj[i.name];
    if (v === undefined || i.name === "passphrase" || i.name === "password") return;
    if (i.type === "checkbox") i.checked = !!v; else i.value = v;
  });
}
function readForm(form) {
  const o = {};
  $$("[name]", form).forEach((i) => { o[i.name] = i.type === "checkbox" ? i.checked : i.type === "number" ? +i.value : i.value.trim(); });
  return o;
}
let ntpLoaded = false, bkLoaded = false;
async function loadSettings() {
  try { renderNtp(await api("GET", "/api/ntp"), !ntpLoaded); ntpLoaded = true; } catch (e) { toast(e.message, true); }
  try { renderBackup(await api("GET", "/api/backup"), !bkLoaded); bkLoaded = true; } catch (e) { toast(e.message, true); }
}
function renderNtp(v, fill) {
  if (fill) fillForm($("#ntp-form"), v.config);
  const st = v.status || {}, tr = st.tracking || {};
  const pill = $("#ntp-pill");
  const label = !v.config.enabled ? "off" : !v.running ? (v.mode === "unavailable" ? "unavailable" : "starting")
    : st.synced ? (st.alarm ? "warning" : "synced") : "not synced";
  pill.textContent = label;
  pill.className = "pill " + ({ synced: "running", warning: "starting", "not synced": "error", starting: "starting" }[label] || "stopped");
  $("#ntp-mode").textContent = v.config.enabled ? `· ${v.mode === "sync" ? "setting the clock" : v.mode === "monitor" ? "monitor only" : v.mode}` : "";
  const al = $("#ntp-alarm");
  const msg = [st.alarm, v.note].filter(Boolean).join(" · ");
  al.textContent = msg; al.classList.toggle("hidden", !msg); al.classList.toggle("err", !!st.alarm && !st.synced);
  $("#ntp-tracking").innerHTML = st.tracking ? [
    ["Using", st.using ? `${st.using} (${esc(tr.ref_name)})` : "—"],
    ["Clock offset", `${tr.offset_ms?.toFixed(3)} ms`], ["RMS offset", `${tr.rms_offset_ms?.toFixed(3)} ms`],
    ["Stratum", tr.stratum], ["Frequency", `${tr.freq_ppm?.toFixed(3)} ppm`],
    ["Root delay / dispersion", `${tr.root_delay_ms?.toFixed(2)} / ${tr.root_dispersion_ms?.toFixed(2)} ms`],
    ["Leap status", esc(tr.leap)],
  ].map(([k, x]) => `<dt>${k}</dt><dd>${x}</dd>`).join("") : `<dt>Status</dt><dd>${v.config.enabled ? "waiting for chronyd…" : "NTP disabled"}</dd>`;
  $("#ntp-sources").innerHTML = (st.sources || []).map((s) => `<tr><td>${s.role}</td><td class="mono">${esc(s.configured || s.address)}${s.configured && s.configured !== s.address ? ` <span class="dim">${esc(s.address)}</span>` : ""}</td>
    <td><span class="pill ${s.selected ? "running" : s.reach_pct === 0 ? "error" : "stopped"}">${esc(s.state)}</span></td>
    <td class="num">${s.reach_pct}%</td><td class="num">${s.offset_ms.toFixed(3)} ms</td><td class="num">${s.jitter_ms != null ? s.jitter_ms.toFixed(3) + " ms" : "–"}</td><td class="num">${s.stratum}</td></tr>`).join("")
    || `<tr><td colspan="7" class="muted">No sources yet.</td></tr>`;
}
$("#ntp-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { renderNtp(await api("PUT", "/api/ntp", readForm(e.target)), false); toast("NTP settings applied"); } catch (er) { toast(er.message, true); }
});

/* ---------------------------------------------------------------- settings: backup / restore */
function renderBackup(d, fill) {
  if (fill) {
    fillForm($("#bk-form"), d.config);
    $("#bk-form").passphrase.placeholder = d.config.passphrase_set ? "•••••••• (set — leave empty to keep)" : "at least 10 characters";
    $("#bk-form").password.placeholder = d.config.password_set ? "•••••••• (set — leave empty to keep)" : "enter password";
    $("#bk-pubkey").textContent = d.public_key;
    bkAuthSync();
  }
  renderJob(d.job);
  $("#bk-history").innerHTML = (d.history || []).slice(0, 15).map((h) => `<tr><td class="mono">${new Date(h.started * 1000).toLocaleString()}</td>
    <td>${h.op}${h.trigger === "scheduled" ? ' <span class="dim">(auto)</span>' : ""}</td>
    <td><span class="pill ${h.ok ? "running" : "error"}">${h.ok ? "ok" : "failed"}</span> <span class="muted">${esc(h.message)}</span></td></tr>`).join("")
    || `<tr><td colspan="3" class="muted">No backups yet.</td></tr>`;
}
function renderJob(j) {
  const box = $("#bk-job");
  if (!j) { box.textContent = "No backup or restore running."; return; }
  const pct = j.total ? Math.min(100, (j.bytes / j.total) * 100) : null;
  box.innerHTML = `<div><b>${j.op}</b> ${esc(j.file || "")} — <span class="${j.ok === false ? "" : "muted"}" style="${j.ok === false ? "color:var(--err)" : ""}">${esc(j.finished ? j.message : j.phase)}</span></div>
    <div class="mono muted" style="font-size:14px;margin-top:4px">${fmtBytes(j.bytes)}${j.total ? " / " + fmtBytes(j.total) : ""} · ${fmtDur(((j.finished || Date.now() / 1000) - j.started))}</div>
    ${!j.finished ? `<div class="meter"><i style="width:${pct ?? 30}%"></i></div>` : ""}`;
  if (!j.finished) setTimeout(pollJob, 1000);
}
let polling = false;
async function pollJob() {
  if (polling) return; polling = true;
  try {
    const d = await api("GET", "/api/backup");
    renderBackup(d, false);
    if (d.job && d.job.finished && S.lastJobDone !== d.job.started) {
      S.lastJobDone = d.job.started;
      toast(`${d.job.op === "backup" ? "Backup" : "Restore"} ${d.job.ok ? "finished" : "failed"}: ${d.job.message}`, !d.job.ok);
      if (d.job.op === "backup" && d.job.ok) listRemote();
      if (d.job.op === "restore" && d.job.ok) { refreshStreams(); refreshRestreams(); loadSettings(); }
    }
  } catch { /* ignore */ } finally { polling = false; }
}
function bkAuthSync() {
  const a = $("#bk-form").auth.value;
  $$("[data-auth]").forEach((x) => x.classList.toggle("hidden", x.dataset.auth !== a));
}
$("#bk-form").auth.addEventListener("change", bkAuthSync);
async function saveBackup() {
  const body = readForm($("#bk-form"));
  if (!body.passphrase) delete body.passphrase;
  if (!body.password) delete body.password;
  const r = await api("PUT", "/api/backup", body);
  $("#bk-form").passphrase.value = "";
  $("#bk-form").password.value = "";
  $("#bk-form").password.placeholder = r.config.password_set ? "•••••••• (set — leave empty to keep)" : "enter password";
  $("#bk-form").passphrase.placeholder = r.config.passphrase_set ? "•••••••• (set — leave empty to keep)" : "at least 10 characters";
  return r;
}
$("#bk-form").addEventListener("submit", async (e) => { e.preventDefault(); try { await saveBackup(); toast("Backup settings saved"); } catch (er) { toast(er.message, true); } });
$("#bk-copykey").onclick = () => { navigator.clipboard?.writeText($("#bk-pubkey").textContent); toast("Public key copied"); };
$("#bk-keyscan").onclick = async () => {
  try {
    await saveBackup();
    const k = await api("POST", "/api/backup/keyscan");
    const box = $("#bk-hostkey");
    box.innerHTML = `<div style="margin-top:10px"><b>${esc(k.host)}:${k.port}</b> presents:</div>` +
      k.keys.map((x) => `<div class="mono">${esc(x.type)} ${esc(x.fingerprint)}</div>`).join("") +
      (k.trusted ? `<div style="color:var(--live);margin-top:4px">✓ already trusted</div>`
        : `<div style="margin-top:6px">Compare with <span class="mono">ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</span> on the server, then
           <button class="btn sm go" id="bk-trust" type="button">Trust these keys</button></div>`);
    $("#bk-trust")?.addEventListener("click", async () => {
      try { await api("POST", "/api/backup/trust", { lines: k.keys.map((x) => x.line) }); toast("Host key trusted"); $("#bk-keyscan").click(); } catch (er) { toast(er.message, true); }
    });
  } catch (er) { toast(er.message, true); }
};
$("#bk-test").onclick = async () => {
  try { await saveBackup(); const r = await api("POST", "/api/backup/test"); toast(`Connection OK — ${r.free_bytes != null ? fmtBytes(r.free_bytes) + " free in " : ""}${r.path}`); }
  catch (er) { toast(er.message, true); }
};
$("#bk-run").onclick = async () => {
  try { await saveBackup(); renderJob(await api("POST", "/api/backup/run")); } catch (er) { toast(er.message, true); }
};
async function listRemote() {
  const tb = $("#bk-list");
  tb.innerHTML = `<tr><td colspan="4" class="muted">Loading…</td></tr>`;
  try {
    const { backups } = await api("GET", "/api/backup/remote");
    tb.innerHTML = backups.map((b) => `<tr><td class="mono" style="font-size:14px">${esc(b.name)}<br><span class="dim">${b.created ? new Date(b.created).toLocaleString() : ""}</span></td>
      <td class="num">${fmtBytes(b.size)}</td><td>${b.encrypted ? "🔒 " : ""}config${b.media ? " + media" : ""}</td>
      <td style="text-align:right;white-space:nowrap"><button class="btn sm" data-restore="${esc(b.name)}" data-enc="${b.encrypted ? 1 : ""}" data-media="${b.media ? 1 : ""}">Restore…</button>
      <button class="btn sm ghost" data-del="${esc(b.name)}">Delete</button></td></tr>`).join("")
      || `<tr><td colspan="4" class="muted">No backups in ${esc($("#bk-form").path.value)} yet.</td></tr>`;
  } catch (e) { tb.innerHTML = `<tr><td colspan="4" style="color:var(--err)">${esc(e.message)}</td></tr>`; }
}
$("#bk-refresh").onclick = listRemote;
$("#bk-list").addEventListener("click", async (e) => {
  const r = e.target.closest("[data-restore]"), d = e.target.closest("[data-del]");
  if (d && confirm(`Delete ${d.dataset.del} from the backup server?`)) {
    try { await api("DELETE", `/api/backup/remote/${encodeURIComponent(d.dataset.del)}`); toast("Deleted"); listRemote(); } catch (er) { toast(er.message, true); }
  }
  if (r) openRestore({ name: r.dataset.restore, encrypted: !!r.dataset.enc, media: !!r.dataset.media });
});
function openRestore(src) {
  const m = modal(`Restore — ${src.name}`, `
    <p>Choose what to restore. Running playouts and restreams are stopped briefly and then resume exactly as they were in the backup. A copy of the current configuration is kept locally as an undo point.</p>
    <div style="display:flex;flex-direction:column;gap:8px;margin:12px 0">
      <label class="check"><input type="checkbox" id="rs-config" checked> Configuration — playouts, restreams, schedules, analysis toggles, NTP &amp; backup settings</label>
      <label class="check"><input type="checkbox" id="rs-certs"> TLS certificate (if included; applied after a container restart)</label>
      <label class="check"><input type="checkbox" id="rs-media" ${src.media ? "" : "disabled"}> Media files ${src.media ? "(overwrites files with the same name; others are kept)" : "— not in this backup"}</label>
    </div>
    <label class="f ${src.encrypted ? "" : "hidden"}">Passphrase<input class="inp" id="rs-pass" type="password" placeholder="leave empty to use the saved passphrase"></label>`,
    { footer: `<button class="btn" data-close>Cancel</button><button class="btn primary" id="rs-go">Restore</button>` });
  $("#rs-go", m).onclick = async () => {
    const parts = ["config", "certs", "media"].filter((p) => $(`#rs-${p}`, m).checked);
    if (!parts.length) return toast("Choose at least one part", true);
    if (!confirm("Restore now? Current settings for the chosen parts will be replaced.")) return;
    const pass = $("#rs-pass", m).value;
    try {
      let job;
      if (src.file) {
        job = await new Promise((ok, bad) => {
          const x = new XMLHttpRequest();
          x.open("PUT", `/api/backup/restore-upload?name=${encodeURIComponent(src.file.name)}&parts=${parts.join(",")}`);
          if (pass) x.setRequestHeader("X-Backup-Passphrase", pass);
          x.upload.onprogress = (ev) => { if (ev.lengthComputable) $("#bk-job").textContent = `Uploading ${fmtBytes(ev.loaded)} / ${fmtBytes(ev.total)}…`; };
          x.onload = () => { let d = {}; try { d = JSON.parse(x.responseText); } catch { /* */ } x.status < 300 ? ok(d) : bad(new Error(d.detail || x.statusText)); };
          x.onerror = () => bad(new Error("upload failed"));
          x.send(src.file);
        });
      } else {
        job = await api("POST", "/api/backup/restore", { name: src.name, parts, passphrase: pass });
      }
      m.close(); renderJob(job);
    } catch (er) { toast(er.message, true); }
  };
}
$("#bk-upload").onchange = (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (f) openRestore({ name: f.name, file: f, encrypted: f.name.endsWith(".enc"), media: !f.name.endsWith(".gz") && !f.name.endsWith(".gz.enc") });
};
setInterval(async () => {
  if (S.tab !== "settings") return;
  try { renderNtp(await api("GET", "/api/ntp"), false); } catch { /* */ }
}, 5000);

/* ---------------------------------------------------------------- about */
async function loadAbout() {
  let d;
  try { d = await api("GET", "/api/about"); } catch (e) { toast(e.message, true); return; }
  $("#ab-version").textContent = "v" + d.app.version;
  const h = d.host;
  $("#ab-host").innerHTML = [
    ["Hostname", h.hostname], ["Operating system", h.os], ["Kernel", `${h.kernel} (${h.arch})`],
    ["CPU", `${h.cpu} · ${h.cores} cores`], ["Memory", fmtBytes(h.memory)],
    ["Running in", h.container ? "Docker container (host network)" : "bare host"], ["Time zone", h.timezone],
    ["Host uptime", fmtDur(h.uptime_s)], ["StreamCaster uptime", fmtDur(d.app.uptime_s)],
    ["Limits", `${d.limits.max_streams} streams · ${d.limits.max_mbps} Mbps`],
  ].map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
  $("#ab-standards").innerHTML = d.standards.map((x) => `<li>${esc(x)}</li>`).join("");
  $("#ab-components").innerHTML = d.components.map((c) => `<tr><td><b>${esc(c.name)}</b></td>
    <td class="mono">${esc(c.version)}</td><td class="muted">${esc(c.role)}</td><td class="muted">${esc(c.license)}</td></tr>`).join("");
}

(async function init() {
  S.cfg = await api("GET", "/api/config");
  $("#media-root").textContent = S.cfg.media_root;
  await refreshStreams();
  await refreshRestreams();
  connect();
  const t = location.hash.slice(1);
  if (["streams", "restreamer", "media", "schedule", "settings", "about", "api"].includes(t)) showTab(t);
  else if (t === "system") showTab("streams");
})();
