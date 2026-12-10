"use strict";
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
let TAB = "now", HOURS = 1, META = null, NOW = null, MID = null, GMETA = null;   // MID null = Overview

async function api(path, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json", "X-Hook": "1"}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const mapi = (path, body) => api(`/api/m/${MID}${path}`, body);   // the selected modem

// --- colour grading ---
const grade = {
  sinr: v => v >= 10 ? "good" : v >= 0 ? "ok" : "bad",
  rsrp: v => v >= -90 ? "good" : v >= -105 ? "ok" : "bad",
  rsrq: v => v >= -12 ? "good" : v >= -16 ? "ok" : "bad",
  ping: v => v < 60 ? "good" : v < 150 ? "ok" : "bad",
  loss: v => v == 0 ? "good" : v < 5 ? "ok" : "bad",
};
const num = v => (v === "" || v === null || v === undefined) ? null : Number(v);
function card(label, v, unit, g, sub) {
  const n = num(v);
  const cls = n !== null && g ? grade[g](n) : "";
  return `<div class="c"><div class="l">${label}</div><div class="v ${cls}">${n === null ? "—" : esc(v)}<small>${n === null ? "" : unit}</small></div><div class="s">${sub || "&nbsp;"}</div></div>`;
}
function dur(s) {
  s = Number(s); if (!s && s !== 0) return "—";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return (d ? d + "d " : "") + (d || h ? h + "h " : "") + m + "m";
}
const mbps = v => v === "" || v == null ? "—" : (Number(v) * 8 / 1e6).toFixed(1);

// Ping and loss are not shown for a modem whose probes leave through another modem's WAN.
function offPath(i) {
  const path = (i && i.path) || {};
  return path.ok === false ? `not measured: probes leave via ${esc(path.hop)}` : "";
}
function pingVia(i) {
  return ((i && i.path) || {}).via === "modem" ? "pinged from the modem" : "";
}

// --- Now ---
function renderNow(n) {
  const r = n.row, i = n.info, p = n.ping || {};
  const st = $("#hdr-status");
  $("#lnk-devices").classList.toggle("hidden", !i.is_local);
  if (i.paused_until) { st.className = "pill ok"; st.textContent = "paused"; }
  else if (!i.modem_ok) { st.className = "pill bad"; st.textContent = "modem unreachable"; }
  else if (!i.login_ok) { st.className = "pill bad"; st.textContent = "not logged in" + (i.login_error ? ": " + i.login_error : ""); }
  else if (r.ppp_status !== "ppp_connected") { st.className = "pill bad"; st.textContent = r.ppp_status || "disconnected"; }
  else { st.className = "pill " + (num(p.loss) > 5 ? "ok" : "good"); st.textContent = (r.network_type || "") + " · " + (NETMODE(r.mode)); }
  const nr = r.nr_rsrp ? `${esc(r.nr_arfcn)} / PCI ${esc(r.nr_pci)} · RSRP ${esc(r.nr_rsrp)}` : "not attached";
  $("#now-cards").innerHTML = [
    card("PCC", r.earfcn ? `${r.earfcn}:${r.pci}` : "", "", null, `B${esc(r.band)} · ${esc(r.bw)} MHz · cell ${esc(r.cell_id)}`),
    card("SINR", r.sinr, " dB", "sinr"),
    card("RSRQ", r.rsrq, " dB", "rsrq"),
    card("RSRP", r.rsrp, " dBm", "rsrp"),
    card("Ping", p.avg, " ms", "ping", offPath(i) || (p.max != null ? `max ${p.max} ms` : "")),
    card("Loss", p.loss, " %", "loss", offPath(i) || pingVia(i) || Object.entries(p.targets || {}).map(([h, t]) => `${h}: ${t.recv}/${t.sent}`).join(" · ")),
    card("5G SINR", r.nr_sinr, " dB", "sinr", nr),
    card("Link up", r.link_s ? dur(r.link_s) : "", "", null, `↓ ${mbps(r.rx_bps)} ↑ ${mbps(r.tx_bps)} Mbps`),
  ].join("");
  const rows = [];
  if (r.earfcn) rows.push(`<tr class="pcc"><td>PCC</td><td>B${esc(r.band)}</td><td>${esc(r.earfcn)}</td><td>${esc(r.pci)}</td><td>${esc(r.bw)}</td></tr>`);
  for (const s of n.scells) rows.push(`<tr><td>SCC</td><td>B${esc(s.band)}</td><td>${esc(s.earfcn)}</td><td>${esc(s.pci)}</td><td>${esc(s.bw)}</td></tr>`);
  if (r.nr_rsrp) rows.push(`<tr><td>5G</td><td>${esc(r.nr_band || "n78")}</td><td>${esc(r.nr_arfcn)}</td><td>${esc(r.nr_pci)}</td><td></td></tr>`);
  $("#ca-table tbody").innerHTML = rows.join("") || `<tr><td colspan=5 class=muted>no data</td></tr>`;
  const c = n.config;
  $("#now-config").innerHTML = [
    ["Network mode", NETMODE(c.net_select)],
    ["LTE bands", (n.bands_enabled || []).map(b => "B" + b).join(" ") + ` (${esc(c.lte_band_lock)})`],
    ["Cell lock", c.lte_pci_lock && c.lte_pci_lock !== "0" ? `PCI ${esc(c.lte_pci_lock)} / EARFCN ${esc(c.lte_earfcn_lock)}` : "none"],
    ["5G bands", esc(c.nr5g_band_lock)],
    ["Sample age", i.sample_age != null ? i.sample_age + " s" : "—"],
    ["Last write", i.last_write ? new Date(i.last_write * 1000).toLocaleString() + " (" + esc(i.last_write_name) + ")" : "never"],
  ].map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("");
}
const NETMODE = m => (META && META.modes[m]) || m || "—";

function renderBanner(n) {
  const b = $("#banner"), a = n.action || {};
  let msg = "", bad = false;
  if (n.info.paused_until) msg = `⏸ Daemon paused until ${new Date(n.info.paused_until * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})} — log in at <a href="${esc(META.modem)}" target="_blank">${esc(META.modem)}</a>. <button id="bn-resume">Resume now</button>`;
  else if (n.trial && !n.trial.outcome) msg = `🧪 Cell trial ${esc(n.trial.cell)}: ${esc(n.trial.phase)}${left(n.trial)}` +
    (n.trial.phase.startsWith("waiting for your decision") ? ` <button data-trial="keep">Keep lock</button> <button data-trial="revert">Revert</button>` : "");
  else if (a.busy) msg = `⏳ ${esc(a.name)}: ${esc(a.phase)} — the link is being interrupted, wait.`;
  else if (n.revert) msg = `↩ Auto-revert check for ${esc(n.revert.name)} in ${Math.max(0, Math.round(n.revert.due_in / 60))} min. <button id="rv-keep">Keep change</button>`;
  else if (a.last && !a.last.ok) { msg = `✗ ${esc(a.last.name)} failed: ${esc(a.last.error || "modem rejected the write")}`; bad = true; }
  else if (!n.info.modem_ok) { msg = "Modem unreachable (rebooting?)"; bad = true; }
  b.innerHTML = msg; b.className = "banner" + (msg ? "" : " hidden") + (bad ? " bad" : "");
  const k = $("#rv-keep"); if (k) k.onclick = () => mapi("/revert/keep", {}).then(refresh);
  const rs = $("#bn-resume"); if (rs) rs.onclick = () => mapi("/resume", {}).then(refresh);
  bindTrialButtons();
  $("#resume").classList.toggle("hidden", !n.info.paused_until);
  document.querySelectorAll("[data-pause]").forEach(x => x.classList.toggle("hidden", !!n.info.paused_until));
  $("#act-status").textContent = a.busy ? "Action in progress…" :
    n.info.write_gap_left > 0 ? `Next unforced write allowed in ${Math.ceil(n.info.write_gap_left / 60)} min.` : "Writes allowed.";
  document.querySelectorAll("#tab-actions button:not([data-trial]), #tab-ngbr td button").forEach(x =>
    x.disabled = !!a.busy || (!!n.info.paused_until && !x.matches("#resume, #pause-btns button")));
}

// --- charts ---
function chart(title, t, ys, opts) {
  const W = 1000, H = 120, P = {l: 34, r: 6, t: 6, b: 16};
  const vals = ys.flatMap(s => s.v).filter(v => v !== null && !isNaN(v));
  const last = ys[0].v.filter(v => v !== null).slice(-1)[0];
  if (!vals.length || !t.length) return `<div class="chart"><div class="h"><span>${title}</span></div><div class="muted">no data</div></div>`;
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (opts.min !== undefined) lo = Math.min(lo, opts.min);
  if (opts.max !== undefined) hi = Math.max(hi, opts.max);
  if (hi - lo < 1) { hi += 0.5; lo -= 0.5; }
  const t0 = t[0], t1 = Math.max(t[t.length - 1], t0 + 1);
  const X = x => P.l + (x - t0) / (t1 - t0) * (W - P.l - P.r);
  const Y = y => P.t + (hi - y) / (hi - lo) * (H - P.t - P.b);
  let svg = "";
  for (const g of opts.ref || []) if (g >= lo && g <= hi) svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(g)}" y2="${Y(g)}" stroke="#2a313a"/>`;
  for (const y of [hi, (hi + lo) / 2, lo]) svg += `<text x="${P.l - 4}" y="${Y(y) + 3}" text-anchor="end">${Math.round(y)}</text>`;
  const gap = (t1 - t0) / t.length * 6;
  for (const s of ys) {
    let d = "", prevT = null;
    s.v.forEach((v, i) => {
      if (v === null) { prevT = null; return; }
      d += (prevT === null || t[i] - prevT > gap ? "M" : "L") + X(t[i]).toFixed(1) + "," + Y(v).toFixed(1);
      prevT = t[i];
    });
    svg += `<path d="${d}" fill="none" stroke="${s.c}" stroke-width="1.5" vector-effect="non-scaling-stroke"/>`;
  }
  const mcol = {pcc_change: "#58a6ff", write: "#d29922", auto_revert: "#d29922", disconnected: "#f85149"};
  for (const m of opts.marks || []) {
    if (!mcol[m.type] || m.t < t0 || m.t > t1) continue;
    svg += `<line x1="${X(m.t)}" x2="${X(m.t)}" y1="${P.t}" y2="${H - P.b}" stroke="${mcol[m.type]}" stroke-dasharray="3,3"><title>${esc(m.type + " " + m.label)}</title></line>`;
  }
  const fmt = x => new Date(x * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  for (let k = 0; k <= 4; k++) { const x = t0 + (t1 - t0) * k / 4; svg += `<text x="${X(x)}" y="${H - 3}" text-anchor="${k == 0 ? "start" : k == 4 ? "end" : "middle"}">${fmt(x)}</text>`; }
  const leg = ys.length > 1 ? ys.map(s => `<span style="color:${s.c}">${s.n}</span>`).join(" ") : "";
  return `<div class="chart"><div class="h"><span>${title} ${leg}</span><span>${last != null ? last + (opts.unit || "") : ""}</span></div><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${svg}</svg></div>`;
}
async function renderCharts() {
  const h = await mapi("/history?h=" + HOURS);
  $("#charts").innerHTML = [
    chart("SINR (dB)", h.t, [{v: h.sinr, c: "#3fb950", n: "4G"}, {v: h.nr_sinr, c: "#a371f7", n: "5G"}], {ref: [0, 10], marks: h.marks, unit: " dB"}),
    chart("RSRQ (dB)", h.t, [{v: h.rsrq, c: "#58a6ff"}], {ref: [-12, -16], marks: h.marks, unit: " dB"}),
    chart("RSRP (dBm)", h.t, [{v: h.rsrp, c: "#79c0ff"}], {ref: [-90, -105], marks: h.marks, unit: " dBm"}),
    chart("Ping avg (ms)", h.t, [{v: h.ping, c: "#d29922"}], {min: 0, ref: [100], marks: h.marks, unit: " ms"}),
    chart("Loss (%)", h.t, [{v: h.loss, c: "#f85149"}], {min: 0, max: 10, ref: [5], marks: h.marks, unit: " %"}),
  ].join("");
}

// --- neighbours ---
async function renderNgbr() {
  const n = await mapi("/neighbours");
  const lk = n.lock.pci && n.lock.pci !== "0" ? `Cell lock: PCI ${esc(n.lock.pci)} / EARFCN ${esc(n.lock.earfcn)}` : "No cell lock.";
  $("#ngbr-lock").textContent = lk + " Sorted by RSRP. Greyed rows are on bands disabled in the band mask.";
  $("#ngbr-table tbody").innerHTML = n.cells.map(c => `<tr class="${c.role === "PCC" ? "pcc" : c.role === "SCC" ? "scc" : ""} ${c.band_enabled ? "" : "off"}">
    <td>${esc(c.earfcn)}</td><td>${c.band ? "B" + esc(c.band) : ""}</td><td>${esc(c.pci)}</td>
    <td class="${c.rsrp != null ? grade.rsrp(c.rsrp) : ""}">${c.rsrp ?? ""}</td><td class="${c.rsrq != null ? grade.rsrq(c.rsrq) : ""}">${c.rsrq ?? ""}</td><td>${c.rssi ?? ""}</td>
    <td>${c.role}</td><td><button data-lock="${esc(c.pci)}:${esc(c.earfcn)}">Lock</button> <button data-try="${esc(c.earfcn)}:${esc(c.pci)}">Trial</button></td></tr>`).join("")
    || `<tr><td colspan=8 class=muted>no neighbour data</td></tr>`;
  document.querySelectorAll("[data-lock]").forEach(b => b.onclick = () => {
    const [pci, earfcn] = b.dataset.lock.split(":");
    doAction("cell_lock", {pci, earfcn, reboot: true}, `Lock to cell PCI ${pci} / EARFCN ${earfcn}?`, "Sets the lock and reboots the modem so it takes effect.");
  });
  const cells = await mapi("/cells");
  const bm = (b, m, u) => b == null ? "" : `${b} / ${m ?? "—"}`;
  const roles = r => ["pcc", "scc", "ngbr"].filter(k => r[k]).map(k => `${k.toUpperCase()} ${r[k]}`).join(" · ");
  const ago = ts => { const s = (Date.now() - new Date(ts)) / 1000; return s < 120 ? "now" : s < 7200 ? Math.round(s / 60) + " min ago" : s < 172800 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " d ago"; };
  $("#cells-table tbody").innerHTML = cells.map(c => `<tr class="${c.good ? "goodcell" : ""}" title="${c.good ? esc(c.good.why + " at " + c.good.ts) : ""}">
    <td>${esc(c.cell)}</td><td>${c.band ? "B" + esc(c.band) : ""}</td><td class="small">${roles(c.roles)}</td>
    <td>${bm(c.best.rsrp, c.median.rsrp)}</td><td>${bm(c.best.rsrq, c.median.rsrq)}</td><td>${bm(c.best.sinr, c.median.sinr)}</td>
    <td class="small">${ago(c.last)}</td><td><button data-try="${esc(c.earfcn)}:${esc(c.pci)}">Trial</button></td></tr>`).join("")
    || `<tr><td colspan=8 class=muted>no cells yet</td></tr>`;
  document.querySelectorAll("[data-try]").forEach(b => b.onclick = () => {
    const [earfcn, pci] = b.dataset.try.split(":");
    $("#tr-earfcn").value = earfcn; $("#tr-pci").value = pci;
    show("actions"); $("#trial-card").scrollIntoView();
  });
}

// --- stability ---
async function renderStability() {
  const r = await mapi("/stability");
  const v = x => x == null ? "—" : x;
  $("#st-daily").innerHTML = r.daily.map(d => `<p class="${d.workday ? "" : "muted"}"><b>${esc(new Date(d.date + "T12:00").toLocaleDateString([], {weekday: "short", month: "short", day: "numeric"}))}</b>${d.workday ? "" : " (not a working day)"} — ` +
    (d.samples ? `Working hours: <span class="${d.loss_bad_min > 0 ? "bad" : "good"}">${d.loss_bad_min} min with loss &gt; ${r.loss_bad} %</span>, ${d.outages} outages &gt; ${r.outage_s} s, ${d.pcc_changes} PCC changes, ${d.nr_detaches} 5G detaches, p95 ping ${v(d.ping_p95)} ms` : "no data in working hours") +
    `<br><span class="muted small">All day: AUTO ${d.auto_pct} % · 4G only ${d.lte_pct} % · strategy actions ${d.actions} (reboots ${d.reboots})</span></p>`).join("")
    || `<p class="muted">no data</p>`;
  $("#st-note").textContent = `Days with data: ${r.days.join(", ")}. Working hours (${META.work_hours}) highlighted. SINR column: share of samples below ${r.sinr_low} dB.`;
  const stCells = (h, a, b) => `<td class="${grade.ping(h.ping_p50)}">${v(h.ping_p50)}</td><td class="${grade.ping(h.ping_p95)}">${v(h.ping_p95)}</td><td class="${h.loss != null ? grade.loss(h.loss) : ""}">${v(h.loss)}</td>
     <td class="${h.sinr_low_pct > 5 ? "bad" : h.sinr_low_pct > 1 ? "ok" : "good"}">${v(h.sinr_low_pct)} %</td><td>${v(a)}</td><td>${v(b)}</td>`;
  $("#st-last24 tbody").innerHTML = (r.last24 || []).map(h => {
    const day = new Date(h.date + "T12:00").toLocaleDateString([], {weekday: "short"});
    const label = `${String(h.hour).padStart(2, "0")}:00` + (h.current ? ' <span class="pill good">now</span>' : "");
    return `<tr class="${h.work ? "work" : ""}"><td><span class="muted">${esc(day)}</span> ${label}</td>` +
      (h.samples ? stCells(h, h.pcc, h.nr_det) : `<td colspan=6 class=muted>no data</td>`) + `</tr>`;
  }).join("");
  $("#st-table tbody").innerHTML = r.hours.map(h => `<tr class="${h.work ? "work" : ""}"><td>${String(h.hour).padStart(2, "0")}:00</td>` + (h.samples ?
    `<td class="${grade.ping(h.ping_p50)}">${v(h.ping_p50)}</td><td class="${grade.ping(h.ping_p95)}">${v(h.ping_p95)}</td><td class="${h.loss != null ? grade.loss(h.loss) : ""}">${v(h.loss)}</td>
     <td class="${h.sinr_low_pct > 5 ? "bad" : h.sinr_low_pct > 1 ? "ok" : "good"}">${v(h.sinr_low_pct)} %</td><td>${v(h.pcc_per_day)}</td><td>${v(h.nr_det_per_day)}</td>` :
    `<td colspan=6 class=muted>no data</td>`) + `</tr>`).join("");
}

// --- strategy ---
const hm = t => t ? new Date(t * 1000).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"}) : "—";
async function renderStrategy() {
  const s = await mapi("/strategy");
  $("#sg-file").textContent = "config/" + s.config_file;
  const ph = $("#sg-phase");
  ph.textContent = s.phase.replace("_", " "); ph.className = "pill " + (s.phase === "full" ? "good" : s.phase === "demote" ? "ok" : "");
  const st = s.state === "HOLD" ? `HOLD (${esc(s.hold_reason)}, until ${hm(s.hold_until)})` : esc(s.state || "—");
  $("#sg-status").innerHTML = [
    ["State", st + (s.probation_left ? ` · probation ${Math.ceil(s.probation_left / 60)} min` : "") + (s.frozen ? ` · <span class="bad">frozen: ${esc(s.frozen)}</span>` : "")],
    ["Last decision", s.last ? `${hm(s.last.t)} ${esc(s.last.kind)} — ${esc(s.last.reason)}` : "none yet"],
    ["Meeting", s.quiet_until ? `no return to 5G until ${hm(s.quiet_until)}` : "—"],
    ["Next promotion", s.state === "LTE_SAFE" ? (s.signals.promote_blockers && s.signals.promote_blockers.length ? "blocked: " + esc(s.signals.promote_blockers.join(", ")) : "possible now") + (s.next_promote ? ` · backoff until ${hm(s.next_promote)}` : "") : "—"],
    ["Backoff", `${s.backoff_h} h`],
    ["Actions today", `${s.actions_today} / ${s.max_actions} (reboots ${s.reboots_today})`],
    ["Protected window", s.protected_now ? "yes" : "no"],
    ["Notifications", s.notify],
  ].concat(s.config_error ? [["Config", `<span class="bad">${esc(s.config_error)}</span>`]] : [])
   .map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("");
  const g = s.signals || {}, c = s.config;
  const flag = (bad, txt) => `<span class="${bad ? "bad" : ""}">${txt}</span>`;
  $("#sg-signals").innerHTML = [
    ["Anchor", flag(g.anchor && !c.good_anchors.includes(g.anchor), esc(g.anchor || "—")) + ` · good for ${g.anchor_good_s ?? 0} s`],
    ["n78 carrier", flag(c.bad_nr.includes(g.last_nr), esc(g.nr_arfcn || "detached")) + (g.last_nr && !g.nr_arfcn ? ` (last ${esc(g.last_nr)})` : "")],
    ["5G flaps / 60 s", flag(g.nr_flaps_60s >= c.flaps_60s, g.nr_flaps_60s ?? "—")],
    ["Loss 30 s / 5 min", `${g.loss_30s ?? "—"} % / ${g.loss_5m ?? "—"} %`],
    ["Ping p95 5 min", `${g.p95_5m ?? "—"} ms`],
    ["Upload", `${g.ul_mbps ?? "—"} Mbps` + (g.busy ? " · busy" : "")],
    ["No service", `${g.no_service_s ?? 0} s`],
  ].concat(c.good_nr_pci && c.good_nr_pci.length ? [
    ["5G cell (PCI)", flag(g.nr_pci && !c.good_nr_pci.includes(g.nr_pci), esc(g.nr_pci || "—")) +
      (g.weak_nr_s ? ` · off good cell ${Math.floor(g.weak_nr_s / 60)}/${Math.round(c.weak_nr_s / 60)} min, median SINR ` +
        flag(g.weak_nr_sinr != null && g.weak_nr_sinr < c.weak_nr_sinr, `${g.weak_nr_sinr ?? "—"} dB`) : " · good")],
    ["Refresh", `${s.refreshes_today} / ${c.refresh_per_day} today` + (s.next_refresh ? ` · next not before ${hm(s.next_refresh)}` : "") +
      (c.refresh_live || s.phase === "full" ? "" : " · dry run")],
  ] : []).concat(c.heal_stall_s || c.heal_drops ? [
    ["Heal", `${s.heals_today} / ${c.heal_per_day} today` + (s.next_heal ? ` · next not before ${hm(s.next_heal)}` : "") +
      (g.stall_s ? ` · ${flag(true, `no data ${g.stall_s}/${c.heal_stall_s} s`)}` : "") +
      (c.heal_drops ? ` · drops ${g.drops ?? 0}/${c.heal_drops} in ${Math.round(c.heal_drops_window_s / 60)} min` : "") +
      (c.heal_live || s.phase === "full" ? "" : " · dry run")],
  ] : []).map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("");
  const ev = (await mapi("/events?n=1000")).filter(e => /^(would_|strategy_)/.test(e.type)).slice(0, 40);
  $("#sg-events tbody").innerHTML = ev.map(e => `<tr><td>${esc(new Date(e.ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit"}))}</td>
    <td class="${/demote|reboot|refresh|heal|freeze/.test(e.type) ? "bad" : /promote/.test(e.type) ? "good" : ""}">${esc(e.type)}</td><td class="det">${esc(e.reason || e.label || e.to || e.phase || "")}</td></tr>`).join("")
    || `<tr><td colspan=3 class=muted>no decisions yet</td></tr>`;
  const days = $("#rp-day");
  if (!days.options.length) (await mapi("/strategy/days")).reverse().forEach(d => days.add(new Option(d, d)));
}
async function runReplay() {
  $("#rp-out").innerHTML = `<p class="muted">Replaying…</p>`;
  try {
    const r = await mapi(`/strategy/replay?date=${$("#rp-day").value}&detect=${$("#rp-mode").value}`);
    const sig = g => `anchor ${esc(g.anchor)}, n78 ${esc(g.last_nr || "—")}, flaps ${g.nr_flaps_60s}, loss30 ${g.loss_30s ?? "—"} %, loss5m ${g.loss_5m ?? "—"} %`;
    $("#rp-out").innerHTML = `<p>${r.samples} samples · AUTO ${r.time_pct.AUTO} % · LTE_SAFE ${r.time_pct.LTE_SAFE} % · ` +
      `${r.counts.demote} demotions, ${r.counts.promote} promotions, ${r.counts.reboot} reboots, ${r.counts.adopt} outside mode changes</p>` +
      `<div class="scroll"><table><thead><tr><th>Time</th><th>Decision</th><th>Why</th><th>Signals</th></tr></thead><tbody>` +
      r.decisions.map(d => `<tr><td>${esc(d.ts.slice(11, 19))}</td><td class="${/demote|reboot|freeze/.test(d.kind) ? "bad" : d.kind === "promote" ? "good" : ""}">${esc(d.kind)}</td>
        <td>${esc(d.reason)}</td><td class="det">${sig(d.signals)}</td></tr>`).join("") + `</tbody></table></div>`;
  } catch (e) { $("#rp-out").innerHTML = `<p class="bad">${esc(e.message)}</p>`; }
}

// --- cell trial ---
const left = t => t.left != null ? ` (${Math.floor(t.left / 60)}:${String(t.left % 60).padStart(2, "0")} left)` : "";
function trialTable(t) {
  const b = t.before || {}, a = t.after || {};
  const rows = [["PCC", "pcc"], ["SINR avg dB", "sinr"], ["SINR min dB", "sinr_min"], ["RSRQ dB", "rsrq"], ["RSRP dBm", "rsrp"],
    ["Ping avg ms", "ping"], ["Ping p95 ms", "ping_p95"], ["Loss %", "loss"], ["PCC changes", "pcc_changes"], ["5G attached %", "nr_pct"],
    ["Download Mbps", "dl_mbps"], ["Upload Mbps", "ul_mbps"]];
  const higher = {sinr: 1, sinr_min: 1, rsrq: 1, rsrp: 1, nr_pct: 1, dl_mbps: 1, ul_mbps: 1, ping: -1, ping_p95: -1, loss: -1, pcc_changes: -1};
  const cls = k => { if (b[k] == null || a[k] == null || !higher[k] || b[k] === a[k]) return ""; return (a[k] - b[k]) * higher[k] > 0 ? "good" : "bad"; };
  return `<table><thead><tr><th></th><th>Before</th><th>Locked to ${esc(t.cell)}</th></tr></thead><tbody>` +
    rows.map(([l, k]) => `<tr><td>${l}</td><td>${esc(b[k] ?? (b[k.replace("mbps", "error")] ? "error" : "—"))}</td><td class="${cls(k)}">${esc(a[k] ?? (a[k.replace("mbps", "error")] ? "error" : "—"))}</td></tr>`).join("") +
    `</tbody></table>`;
}
function renderTrial(n) {
  const t = n.trial, el = $("#trial");
  if (!t) { el.innerHTML = ""; return; }
  const active = !t.outcome;
  let ctl = "";
  if (active && t.phase.startsWith("waiting for your decision")) ctl = `<button data-trial="keep">Keep lock</button> <button data-trial="revert" class="danger">Revert</button>`;
  else if (active && t.phase !== "reverting: unlock + reboot") ctl = `<button data-trial="revert" class="danger">${t.phase === "baseline" ? "Cancel" : "Stop and revert"}</button>`;
  el.innerHTML = `<div class="trial"><div class="phase">${active ? "🧪 " + esc(t.cell) + " (B" + esc(t.band) + "): " + esc(t.phase) + left(t) :
      `Last trial ${esc(t.cell)} (${esc(t.started.slice(0, 16).replace("T", " "))}): <span class="${t.outcome === "kept" ? "good" : t.outcome === "error" ? "bad" : "ok"}">${esc(t.outcome)}</span> — ${esc(t.reason)}`}</div>
    <div class="btns">${ctl}</div>${t.before ? trialTable(t) : ""}</div>`;
  $("#tr-start").disabled = active || !!(n.action || {}).busy || !!n.info.paused_until;
  bindTrialButtons();
}
function bindTrialButtons() {
  document.querySelectorAll("[data-trial]").forEach(b => b.onclick = () => {
    const keep = b.dataset.trial === "keep";
    if (!keep && !confirm("Revert: clear the cell lock and reboot the modem?")) return;
    mapi("/trial/decide", {keep}).then(refresh).catch(e => alert(e.message));
  });
}
function startTrial() {
  const p = {earfcn: $("#tr-earfcn").value.trim(), pci: $("#tr-pci").value.trim(),
             minutes: Number($("#tr-min").value), dl_mb: Number($("#tr-dl").value), ul_mb: Number($("#tr-ul").value)};
  if (!p.earfcn || !p.pci) { alert("Enter EARFCN and PCI, or pick a cell with Trial in the Cells tab."); return; }
  const work = NOW && NOW.info.work_now, force = $("#opt-force").checked;
  const total = Math.round(2 * p.minutes + 8);
  confirmDlg(`Trial cell ${p.earfcn} / PCI ${p.pci}?`,
    `${p.minutes} min baseline, lock + reboot, ${p.minutes} min on the new cell, then up to 10 min for your decision (about ${total}–${total + 10} min in all). ` +
    `Throughput tests download ${p.dl_mb} MB and upload ${p.ul_mb} MB twice (Cloudflare).` + (force ? " (forced)" : ""),
    (work ? `⚠ Working hours (${META.work_hours}). ` : "") + "Two outages of about 1–2 minutes each.",
    async () => {
      try { await mapi("/trial/start", {params: p, force, work_hours_ok: !!work}); $("#opt-force").checked = false; }
      catch (e) { $("#banner").className = "banner bad"; $("#banner").textContent = "✗ " + e.message; }
      refresh();
    });
}

// --- events ---
async function renderEvents() {
  const ev = await mapi("/events?n=300");
  $("#events-table tbody").innerHTML = ev.map(e => {
    const {ts, type, ...rest} = e;
    let det;
    if (type === "write") det = `${esc(rest.action)} ${esc(JSON.stringify(rest.params))} → ${rest.ok ? "ok" : "FAILED " + esc(rest.error)}<br>before: ${esc(JSON.stringify(rest.before))}<br>after: ${esc(JSON.stringify(rest.after))}`;
    else det = esc(Object.entries(rest).map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" "));
    const cls = /disconn|unreach|high_loss|fail|blocked|revert$/.test(type) ? "bad" : /write|pcc|band/.test(type) ? "ok" : "";
    return `<tr><td>${new Date(ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit"})}</td><td class="${cls}">${esc(type)}</td><td class="det">${det}</td></tr>`;
  }).join("") || `<tr><td colspan=3 class=muted>no events</td></tr>`;
}

// --- actions ---
function confirmDlg(title, body, warn, onOk) {
  $("#cf-title").textContent = title;
  $("#cf-body").textContent = body;
  $("#cf-warn").textContent = warn;
  const dlg = $("#confirm");
  dlg.returnValue = "";
  dlg.onclose = () => { if (dlg.returnValue === "ok") onOk(); };
  dlg.showModal();
}
function doAction(action, params, title, body) {
  const force = $("#opt-force").checked, revert = Number($("#opt-revert").value);
  confirmDlg(title, body + (force ? " (forced)" : "") + (revert ? ` Auto-revert check after ${revert} min.` : ""),
    "The link will drop for 30–90 seconds.", async () => {
      try {
        await mapi("/action", {action, params, force, revert_minutes: revert});
        $("#opt-force").checked = false;
      } catch (e) { $("#banner").className = "banner bad"; $("#banner").textContent = "✗ " + e.message; }
      refresh();
    });
}
function setupActions() {
  $("#act-modes").innerHTML = Object.entries(META.modes).map(([k, v]) => `<button data-mode="${k}">${esc(v)}</button>`).join("");
  document.querySelectorAll("[data-mode]").forEach(b => b.onclick = () =>
    doAction("network_mode", {mode: b.dataset.mode}, `Set network mode to ${META.modes[b.dataset.mode]}?`, "Re-applying the current mode does nothing."));
  document.querySelectorAll("[data-preset]").forEach(b => b.onclick = () =>
    doAction("band_mask", {preset: b.dataset.preset}, `Set LTE bands: ${b.textContent}?`, `Mask ${META.presets[b.dataset.preset]}.`));
  $("#band-boxes").innerHTML = Object.keys(META.bands).map(b => `<label><input type="checkbox" value="${b}"> B${b}</label>`).join("");
  $("#band-custom").onclick = () => {
    const sel = [...document.querySelectorAll("#band-boxes input:checked")].map(x => Number(x.value));
    if (!sel.length) return;
    const mask = "0x" + sel.reduce((m, b) => m + BigInt(META.bands[b]), 0n).toString(16);
    doAction("band_mask", {mask}, `Set LTE bands: ${sel.map(b => "B" + b).join(" ")}?`, `Mask ${mask}.`);
  };
  $("#lock-clear").onclick = () => doAction("cell_lock", {pci: "0", earfcn: "0", reboot: true}, "Clear the cell lock?", "Clears the lock and reboots the modem.");
  $("#modem-url").innerHTML = `<a href="${esc(META.modem)}" target="_blank">${esc(META.modem)}</a>`;
  $("#modem-open-link").href = `/modem/${MID}/`;
  document.querySelectorAll("[data-pause]").forEach(b => b.onclick = () =>
    mapi("/pause", {minutes: Number(b.dataset.pause)}).then(refresh).catch(e => alert(e.message)));
  $("#resume").onclick = () => mapi("/resume", {}).then(refresh);
  $("#reboot").onclick = () => doAction("reboot", {}, "Reboot the modem?", "Full modem reboot.");
  $("#tr-min").value = META.trial.minutes; $("#tr-dl").value = META.trial.dl_mb; $("#tr-ul").value = META.trial.ul_mb;
  $("#tr-start").onclick = startTrial;
  $("#rp-run").onclick = runReplay;
  document.querySelectorAll("[data-hold]").forEach(b => b.onclick = () => {
    const h = b.dataset.hold;
    mapi("/strategy/hold", h === "tomorrow" ? {until: "tomorrow"} : {hours: Number(h)}).then(refresh).catch(e => alert(e.message));
  });
  document.querySelectorAll("[data-force]").forEach(b => b.onclick = () =>
    confirmDlg(`Force ${b.dataset.force}?`, `Sets the network mode to ${b.dataset.force === "AUTO" ? "4G+5G" : "4G only"} now; the strategy continues from there.`,
      "The link may drop for a few seconds.",
      () => mapi("/strategy/force", {state: b.dataset.force}).then(refresh).catch(e => alert(e.message))));
  $("#sg-resume").onclick = () => mapi("/strategy/resume", {}).then(refresh).catch(e => alert(e.message));
}
function syncBandBoxes(n) {
  const en = new Set((n.bands_enabled || []).map(String));
  document.querySelectorAll("#band-boxes input").forEach(x => { if (!x.dataset.touched) x.checked = en.has(x.value); x.onchange = () => x.dataset.touched = 1; });
  document.querySelectorAll("[data-mode]").forEach(b => b.classList.toggle("on", b.dataset.mode === n.config.net_select));
  const m = (n.config.lte_band_lock || "").toLowerCase();
  document.querySelectorAll("[data-preset]").forEach(b => b.classList.toggle("on", META.presets[b.dataset.preset] === m));
}

// --- survey ---
async function renderSurvey(n) {
  const s = n && n.survey;
  $("#sv-status").textContent = !s ? "" : s.phase === "reselecting" ? `"${s.label}": re-selecting cells, waiting for a steady PCC…`
    : `Sampling "${s.label}": ${s.got}/${s.n}`;
  $("#sv-mark").disabled = !!s;
  const rows = await mapi("/survey");
  $("#sv-table tbody").innerHTML = rows.slice().reverse().map(r => `<tr><td>${esc(r.ts.slice(11, 16))}</td><td>${esc(r.label)}</td><td>${esc(NETMODE(r.mode))}</td>
    <td>${esc(r.pcc)}${r.pcc_changes > 0 ? " *" : ""}</td><td>${esc(r.band)}</td><td>${esc(r.rsrp)}</td><td>${esc(r.rsrq)}</td>
    <td class="${r.sinr !== "" ? grade.sinr(Number(r.sinr)) : ""}">${esc(r.sinr)} (${esc(r.sinr_min)}…${esc(r.sinr_max)})</td>
    <td>${esc(r.nr) || "—"}</td><td>${esc(r.nr_sinr)}</td><td>${esc(r.ping_avg)}</td><td>${esc(r.loss)}</td></tr>`).join("")
    || `<tr><td colspan=12 class=muted>no survey points today</td></tr>`;
}
$("#sv-mark").onclick = async () => {
  try { await mapi("/survey/mark", {label: $("#sv-label").value, samples: Number($("#sv-n").value), reselect: $("#sv-reselect").checked}); }
  catch (e) { $("#sv-status").textContent = e.message; }
  refresh();
};

// --- overview ---
const SG_CLASS = {AUTO: "good", LTE_SAFE: "ok", HOLD: "ok"};
function strategyCard(m) {
  const s = m.strategy;
  let sub = s.phase.replace("_", " ");
  if (s.frozen) sub += ` · <span class="bad">frozen</span>`;
  else if (s.quiet_until && s.state !== "HOLD") sub += ` · meeting, no 5G switch until ${hm(s.quiet_until)}`;
  else if (s.state === "HOLD") sub += ` · until ${hm(s.hold_until)}`;
  else if (s.probation_left) sub += ` · probation ${Math.ceil(s.probation_left / 60)} min`;
  else if (s.state === "LTE_SAFE") sub += s.next_promote ? ` · 5G retry after ${hm(s.next_promote)}` :
    m.promote_blockers.length ? " · waiting: " + esc(m.promote_blockers[0]) : " · 5G retry possible";
  if (s.config_error) sub += ` · <span class="bad">config error</span>`;
  return `<div class="c"><div class="l">Strategy</div><div class="v ${s.frozen ? "bad" : SG_CLASS[s.state] || ""}">${esc(s.state || "—")}</div><div class="s">${sub}</div></div>`;
}
function renderOverview(o) {
  const st = $("#hdr-status");
  const bad = o.modems.filter(m => !m.info.modem_ok || m.row.ppp_status !== "ppp_connected").length;
  st.className = "pill " + (bad ? "bad" : "good");
  st.textContent = bad ? `${bad} of ${o.modems.length} down` : `${o.modems.length} up`;
  $("#lnk-devices").classList.add("hidden");
  $("#banner").className = "banner hidden";
  const quiet = Math.max(0, ...o.modems.map(m => m.strategy.quiet_until || 0));
  $("#ov-quiet-status").textContent = quiet ? `No switch back to 5G until ${hm(quiet)}.` : "";
  $("#ov-quiet-end").classList.toggle("hidden", !quiet);
  $("#ov-cards").innerHTML = o.modems.map(m => {
    const r = m.row, p = m.ping || {}, i = m.info, s = m.strategy;
    let state = "good", label = (r.network_type || "") + " · " + (m.mode_label || "");
    if (i.paused_until) { state = "ok"; label = "paused"; }
    else if (!i.modem_ok) { state = "bad"; label = "unreachable"; }
    else if (!i.login_ok) { state = "bad"; label = "not logged in"; }
    else if (r.ppp_status !== "ppp_connected") { state = "bad"; label = r.ppp_status || "disconnected"; }
    const path = i.path || {};
    const where = [m.model, m.side, m.azimuth != null ? m.azimuth + "°" : ""].filter(Boolean).join(" · ");
    const nr = r.nr_rsrp ? `${esc(r.nr_arfcn)} / PCI ${esc(r.nr_pci)}` : "not attached";
    const last = s.last ? `Last decision ${hm(s.last.t)}: ${esc(s.last.kind)} — ${esc(s.last.reason)}` : "No strategy decisions yet";
    return `<div class="ov-m">
      <div class="ov-h"><h2>${esc(m.name)}</h2><span class="pill ${state}">${esc(label)}</span>
        ${m.busy ? '<span class="pill ok">action</span>' : ""}${m.trial ? '<span class="pill ok">trial</span>' : ""}
        <a class="ov-link" href="#${esc(m.id)}/now">Details →</a></div>
      <div class="muted ov-sub">${esc(where)}${path.ok === false ? ` · <span class="bad">probes left via ${esc(path.hop)}, expected ${esc(path.expect)}</span>` : ""}</div>
      <div class="grid">
        ${strategyCard(m)}
        ${card("PCC", r.earfcn ? `${r.earfcn}:${r.pci}` : "", "", null, r.earfcn ? `B${esc(r.band)} · ${esc(r.bw)} MHz` : "")}
        ${card("SINR", r.sinr, " dB", "sinr")}
        ${card("RSRQ", r.rsrq, " dB", "rsrq")}
        ${card("RSRP", r.rsrp, " dBm", "rsrp")}
        ${card("Ping", p.avg, " ms", "ping", offPath(i) || (p.max != null ? `max ${p.max} ms` : ""))}
        ${card("Loss", p.loss, " %", "loss", offPath(i) || pingVia(i) || (path.ok ? `via ${esc(path.hop)}` : ""))}
        ${card("5G SINR", r.nr_sinr, " dB", "sinr", nr)}
        ${card("Link up", r.link_s ? dur(r.link_s) : "", "", null, `↓ ${mbps(r.rx_bps)} ↑ ${mbps(r.tx_bps)} Mbps`)}
        ${usageCard(m.traffic)}
      </div>
      <div class="muted ov-sub">${last}</div>
    </div>`;
  }).join("") + (o.router ? routerCard(o.router) : "");
}
function routerCard(r) {
  const st = r.state, esc_on = st.mode === "escape";
  const state = r.ok === false ? "bad" : esc_on ? "ok" : "good";
  const label = r.ok === false ? "unreachable" : r.ok == null ? "checking…" : esc_on ? "ESCAPE" : "normal";
  const byWan = {};
  for (const p of r.pins) (byWan[p.escaped ? "escaped" : p.to] = byWan[p.escaped ? "escaped" : p.to] || []).push(p.src);
  const pins = Object.entries(byWan).map(([to, srcs]) =>
    `<div class="c"><div class="l">${to === "escaped" ? "Escaped → " + esc(r.household) : "Pinned to " + esc(to)}</div>
      <div class="v ${to === "escaped" ? "ok" : ""}">${srcs.length}<small> source${srcs.length === 1 ? "" : "s"}</small></div>
      <div class="s">${srcs.map(esc).join(" · ")}</div></div>`).join("");
  return `<div class="ov-m">
    <div class="ov-h"><h2>${esc(r.name)}</h2><span class="pill ${state}">${label}</span>
      <a class="ov-link" href="#router">Details →</a></div>
    <div class="muted ov-sub">Household via ${esc(r.household || "—")}${esc_on ? ` · escape until ${hm(st.until)}` + (st.by ? ` (${esc(st.by)})` : "") : ""}</div>
    <div class="grid">${r.wans.map(w => `<div class="c"><div class="l">${esc(w.name)} WAN</div>
      <div class="v ${w.up ? "good" : "bad"}">${w.up ? "up" : "down"}</div><div class="s">${w.up ? esc(w.addr) : "no address"}${w.household ? " · household" : ""}</div></div>`).join("")}${pins}</div>
    <div class="muted ov-sub">Automatic: ${r.ok === false ? `<span class="bad">${esc(r.error)}</span>` : autoText(r)}</div>
  </div>`;
}

// --- router ---
const ROUTER = "router";   // MID of the router view; don't name a modem "router"
function renderRouter(r) {
  $("#rt-name").textContent = r.name;
  const pill = $("#rt-pill"), st = r.state, esc_on = st.mode === "escape";
  pill.className = "pill " + (r.ok === false ? "bad" : esc_on ? "ok" : "good");
  pill.textContent = r.ok === false ? "unreachable" : r.ok == null ? "checking…" : esc_on ? "ESCAPE" : "normal";
  const hs = $("#hdr-status"); hs.className = pill.className; hs.textContent = "router " + pill.textContent;
  document.querySelectorAll(".rt-ewan").forEach(x => x.textContent = r.escape_wan);
  const mine = st.tables.length;
  $("#rt-mode").innerHTML = [
    ["Mode", esc_on ? `<span class="warn">escape</span>: ${mine} pinned source${mine === 1 ? "" : "s"} moved off ${esc(r.escape_wan)} until ${hm(st.until)} (${Math.ceil(st.left / 60)} min left)` +
      (st.by ? ` · by ${esc(st.by)}` : "") : `normal: Policy Routes as configured in SRM` + (st.since ? ` · since ${hm(st.since)}` : "")],
    ["Automatic", autoText(r)],
    ["Household traffic", r.household ? `via ${esc(r.household)}` : "—"],
    ["Checked", r.checked ? new Date(r.checked * 1000).toLocaleTimeString() + (r.ok === false ? ` · <span class="bad">${esc(r.error)}</span>` : "") : "—"],
  ].map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("");
  $("#rt-restore").classList.toggle("hidden", !esc_on);
  $("#rt-auto-pause").classList.toggle("hidden", !r.auto.enabled || !!r.auto.paused_until);
  $("#rt-auto-resume").classList.toggle("hidden", !r.auto.enabled || !r.auto.paused_until);
  document.querySelectorAll("#rt-btns button").forEach(b => b.disabled = r.ok === false && b.id !== "rt-check");
  $("#rt-pins tbody").innerHTML = r.pins.map(p => `<tr><td>${esc(p.src)}</td>
    <td class="${p.escaped ? "warn" : p.dev === "" ? "bad" : ""}">${p.escaped ? "escaped → household (" + esc(r.household) + ")" : esc(p.to)}</td>
    <td class="muted">${esc(p.table)}</td></tr>`).join("") || `<tr><td colspan=3 class=muted>${r.ok ? "no Policy Routes for LAN devices" : "not read yet"}</td></tr>`;
  $("#rt-wans tbody").innerHTML = r.wans.map(w => `<tr><td>${esc(w.name)}</td><td>${esc(w.dev)}</td>
    <td class="${w.up ? "" : "bad"}">${w.up ? esc(w.addr) : "no address (link down)"}</td>
    <td>${w.modem ? `<a href="#${esc(w.modem)}/now">${esc(w.gateway)}</a>` : esc(w.gateway)}</td><td>${w.household ? "✓" : ""}</td></tr>`).join("");
  if (!(renderRouter.n++ % 6)) api("/api/router/events").then(ev => {
    $("#rt-events tbody").innerHTML = ev.map(e => `<tr><td>${esc(new Date(e.ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"}))}</td>
      <td class="${/escape/.test(e.type) ? "warn" : /unreachable/.test(e.type) ? "bad" : ""}">${esc(e.type)}</td>
      <td class="det">${esc(e.tables ? e.tables.join(", ") + (e.by ? " · " + e.by : "") + (e.reason ? " · " + e.reason : "") : e.error || "")}</td></tr>`).join("")
      || `<tr><td colspan=3 class=muted>none yet</td></tr>`;
  }).catch(() => {});
}
renderRouter.n = 0;
function autoText(r) {
  const a = r.auto, w = esc(r.escape_wan), st = r.state;
  if (!a.enabled) return `off (<code>router.auto.enabled</code> in settings)`;
  if (a.paused_until) return `<span class="warn">paused</span> until ${hm(a.paused_until)}`;
  const health = a.health === true ? `<span class="good">${w} healthy</span>` : a.health === false ?
    `<span class="bad">${w}: ${esc(a.why)}</span>` : `<span class="muted">${w}: ${esc(a.why || "unknown")}</span>`;
  if (st.mode === "escape" && st.by === "auto")
    return `escaped automatically · ${health}` + (a.health === true ? ` for ${Math.floor(a.good_for / 60)}/${a.good_s / 60} min, then restore` : "");
  if (st.mode === "escape") return `on · ${health} · manual escape in place`;
  return `on · ${health}` + (a.health === false ? ` for ${a.bad_for}/${a.bad_s} s, then escape` : "");
}
$("#rt-auto-pause").onclick = () => api("/api/router/auto", {pause_minutes: 60}).then(renderRouter).catch(e => alert(e.message));
$("#rt-auto-resume").onclick = () => api("/api/router/auto", {pause_minutes: 0}).then(renderRouter).catch(e => alert(e.message));
async function loadInstall() {
  const i = await api("/api/router/install").catch(e => ({error: e.message}));
  $("#rt-install").textContent = i.command || i.error;
  $("#rt-admin").textContent = i.admin_user || "your admin account";
  $("#rt-full").textContent = i.full || "";
  $("#rt-copy").disabled = !i.command;
}
$("#rt-full-toggle").onclick = e => { e.preventDefault(); $("#rt-full").classList.toggle("hidden"); };
$("#rt-copy").onclick = async () => {
  const t = $("#rt-install").textContent;
  try { await navigator.clipboard.writeText(t); $("#rt-copied").textContent = "copied"; }
  catch (e) {   // plain http on another device: select it for a manual copy
    const r = document.createRange(); r.selectNodeContents($("#rt-install"));
    const s = getSelection(); s.removeAllRanges(); s.addRange(r); $("#rt-copied").textContent = "selected: press ⌘C";
  }
  setTimeout(() => $("#rt-copied").textContent = "", 4000);
};
document.querySelectorAll("[data-escape]").forEach(b => b.onclick = () => {
  const min = Number(b.dataset.escape);
  confirmDlg("Escape for " + (min >= 60 ? min / 60 + " h" : min + " min"), "Devices pinned to the escape WAN move to the household's failover now.",
    "Their open connections drop once and reconnect.", () =>
      api("/api/router/escape", {minutes: min}).then(r => { renderRouter.n = 0; renderRouter(r); }).catch(e => alert(e.message)));
});
$("#rt-restore").onclick = () => api("/api/router/restore", {}).then(r => { renderRouter.n = 0; renderRouter(r); }).catch(e => alert(e.message));
$("#rt-check").onclick = () => api("/api/router/check", {}).then(r => { renderRouter.n = 0; renderRouter(r); }).catch(e => alert(e.message));

// --- shell ---
async function refresh() {
  try {
    if (MID === null) return renderOverview(await api("/api/overview"));
    if (MID === ROUTER) return renderRouter(await api("/api/router"));
    NOW = await mapi("/now");
    renderNow(NOW); renderBanner(NOW); syncBandBoxes(NOW); renderTrial(NOW);
    if (TAB === "charts") await renderCharts();
    if (TAB === "ngbr") await renderNgbr();
    if (TAB === "events") await renderEvents();
    if (TAB === "strategy") await renderStrategy();
    if (TAB === "stability" && !(refresh.n++ % 12)) await renderStability();
    if (TAB === "survey") await renderSurvey(NOW);
    if (TAB === "traffic" && !(refresh.n++ % 6)) await renderTraffic();
  } catch (e) {
    const st = $("#hdr-status"); st.className = "pill bad"; st.textContent = "daemon unreachable";
  }
}
refresh.n = 0;
function show(tab) {
  TAB = tab;
  refresh.n = 0;
  document.querySelectorAll("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  const view = MID === null ? "overview" : MID === ROUTER ? "router" : tab;
  document.querySelectorAll(".tab").forEach(s => s.classList.toggle("on", s.id === "tab-" + view));
  const h = "#" + (MID === null || MID === ROUTER ? view : MID + "/" + tab);
  if (location.hash !== h) location.hash = h;   // a new history entry, so Back/Forward work
  const name = MID === ROUTER ? GMETA.router.name : MID !== null && (GMETA.modems.find(m => m.id === MID) || {}).name;
  document.title = name ? `${name} · hook-5g` : "hook-5g";
  refresh();
}
// #overview, #m1/charts, or an old single-modem hash like #charts (first modem)
function parseHash() {
  const [a, b] = (location.hash || "#overview").slice(1).split("/");
  if (b) return [GMETA.modems.some(m => m.id === a) ? a : null, b];
  if (!a || a === "overview") return [null, TAB];
  if (a === "router") return [GMETA.router ? ROUTER : null, TAB];
  return [GMETA.modems[0].id, a];
}
async function selectModem(id, tab) {
  MID = GMETA.modems.some(m => m.id === id) || (id === ROUTER && GMETA.router) ? id : null;
  document.querySelectorAll("#modems button").forEach(b => b.classList.toggle("on", (b.dataset.m || null) === MID));
  $("#tabs").classList.toggle("hidden", MID === null || MID === ROUTER);
  if (MID === ROUTER) { $("#hdr-model").textContent = ""; $("#lnk-devices").classList.add("hidden"); $("#banner").className = "banner hidden"; loadInstall(); }
  else if (MID !== null) {
    META = await mapi("/meta");
    $("#hdr-model").textContent = META.model;
    $("#rp-day").innerHTML = "";          // replay days and band boxes belong to the previous modem
    setupActions();
  } else $("#hdr-model").textContent = "";
  show(tab || TAB);
}
document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => show(b.dataset.tab));
// meeting: block switches back to 5G for the meeting plus 15 min, so none lands in its last minutes
document.querySelectorAll("[data-quiet]").forEach(b => b.onclick = () =>
  api("/api/quiet", {minutes: Number(b.dataset.quiet) + 15}).then(refresh).catch(e => alert(e.message)));
$("#ov-quiet-end").onclick = () => api("/api/quiet", {minutes: 0}).then(refresh).catch(e => alert(e.message));
document.querySelectorAll("[data-goto]").forEach(a => a.onclick = e => { e.preventDefault(); show(a.dataset.goto); });
document.querySelectorAll("#range button").forEach(b => b.onclick = () => {
  HOURS = Number(b.dataset.h);
  document.querySelectorAll("#range button").forEach(x => x.classList.toggle("on", x === b));
  renderCharts();
});
(async () => {
  GMETA = await api("/api/meta");
  $("#modems").innerHTML = `<button data-m="">Overview</button>` +
    GMETA.modems.map(m => `<button data-m="${esc(m.id)}">${esc(m.name)}</button>`).join("") +
    (GMETA.router ? `<button data-m="${ROUTER}">${esc(GMETA.router.name)}</button>` : "");
  document.querySelectorAll("#modems button").forEach(b => b.onclick = () => selectModem(b.dataset.m || null));
  const [m, t] = parseHash();
  await selectModem(m, t);
  // Back/Forward and the overview's "Details" links only change the hash
  window.addEventListener("hashchange", () => {
    const [m, t] = parseHash();
    if (m !== MID) selectModem(m, t);
    else if (m !== null && t !== TAB) show(t);
  });
  // poll only while visible; iOS freezes hidden tabs anyway, so refresh at once on return
  let timer = setInterval(refresh, 5000);
  const wake = () => { clearInterval(timer); refresh(); timer = setInterval(refresh, 5000); };
  document.addEventListener("visibilitychange", () => document.hidden ? clearInterval(timer) : wake());
  window.addEventListener("pageshow", e => { if (e.persisted) wake(); });
})();
