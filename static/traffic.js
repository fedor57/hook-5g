"use strict";
// Data usage (hook5g/traffic.py): the Usage tab and the overview card. Loaded before app.js; uses its
// globals ($, esc, mapi) only when called.

const GBf = b => b == null ? "—" : b >= 100e9 ? (b / 1e9).toFixed(0) : b >= 1e9 ? (b / 1e9).toFixed(1) : (b / 1e9).toFixed(2);
const MBorGB = b => b == null ? "—" : b >= 1e9 ? GBf(b) + " GB" : (b / 1e6).toFixed(b >= 10e6 ? 0 : 1) + " MB";
const TRAFFIC_STATUS = {
  ok: ["good", "within budget"],
  pace: ["ok", "on pace to pass the soft limit"],
  limit_now: ["bad", "soft limit passed: limit this link"],
  over: ["bad", "over the cap"],
};
const dshort = s => new Date(s.length > 10 ? s : s + "T12:00").toLocaleDateString([], {month: "short", day: "numeric"});

// overview: one card per modem
function usageCard(t) {
  if (!t) return "";
  const [cls, what] = TRAFFIC_STATUS[t.status] || ["", ""];
  const of = t.soft ? ` of ${GBf(t.soft)}` : t.limit ? ` of ${GBf(t.limit)}` : "";
  const sub = `today ${MBorGB(t.today)}` + (t.rolling != null ? ` · last ${t.rolling_days} days ${GBf(t.rolling)} GB` : "") + ` · projected ${GBf(t.projected)} GB by ${dshort(t.end)}` + (t.status !== "ok" ? ` · <span class="${cls}">${what}</span>` : "");
  return `<div class="c"><div class="l">Data this period</div><div class="v ${t.soft || t.limit ? cls : ""}">${GBf(t.used)}<small> GB${of}</small></div><div class="s">${sub}</div></div>`;
}

// cumulative use over the period against the soft limit and the cap, with the projection to the end
function cumulativeChart(s) {
  const p = s.period, W = 1000, H = 200, P = {l: 40, r: 8, t: 10, b: 18};
  const t0 = Date.parse(p.start) / 1000, t1 = Date.parse(p.end) / 1000, now = Date.now() / 1000;
  const pts = [[t0, 0]];
  let acc = 0;
  const count = d => s.config.count === "rx" ? d.rx : d.rx + d.tx;
  for (const d of s.days) {
    if (d.future) break;
    acc += count(d);
    const end = Math.min(now, Date.parse(d.date + "T00:00") / 1000 + 86400);
    pts.push([end, acc]);
  }
  const top = Math.max(p.limit || 0, p.soft || 0, p.projected || 0, acc) * 1.05 || 1e9;
  const X = x => P.l + (x - t0) / (t1 - t0) * (W - P.l - P.r);
  const Y = y => P.t + (1 - y / top) * (H - P.t - P.b);
  let svg = "";
  for (const k of [0, 0.25, 0.5, 0.75, 1]) {
    const v = top * k;
    svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="#20262d"/><text x="${P.l - 4}" y="${Y(v) + 3}" text-anchor="end">${GBf(v)}</text>`;
  }
  const ref = (v, col, label) => v ? `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(v)}" y2="${Y(v)}" stroke="${col}" stroke-width="1.5" stroke-dasharray="6,4" vector-effect="non-scaling-stroke"/>
    <text x="${W - P.r - 4}" y="${Y(v) - 4}" text-anchor="end">${label}</text>` : "";
  svg += ref(p.soft, "var(--ok)", `soft limit ${GBf(p.soft)} GB`) + ref(p.limit, "var(--bad)", `cap ${GBf(p.limit)} GB`);
  svg += `<line x1="${X(now)}" x2="${X(t1)}" y1="${Y(acc)}" y2="${Y(p.projected)}" stroke="var(--mut)" stroke-width="1.5" stroke-dasharray="2,4" vector-effect="non-scaling-stroke"/>`;
  svg += `<path d="${pts.map((q, i) => (i ? "L" : "M") + X(q[0]).toFixed(1) + "," + Y(q[1]).toFixed(1)).join("")}" fill="none" stroke="var(--acc)" stroke-width="2" vector-effect="non-scaling-stroke"/>`;
  svg += `<circle cx="${X(now)}" cy="${Y(acc)}" r="4" fill="var(--acc)" stroke="var(--card)" stroke-width="2"><title>${GBf(acc)} GB used</title></circle>`;
  const n = s.days.length;
  for (let k = 0; k <= 4; k++) {
    const d = s.days[Math.min(n - 1, Math.round((n - 1) * k / 4))];
    if (d) svg += `<text x="${X(Date.parse(d.date + "T12:00") / 1000)}" y="${H - 4}" text-anchor="middle">${dshort(d.date)}</text>`;
  }
  return `<div class="chart"><div class="h"><span>Used this period (GB) · dotted: projection at the current pace</span><span>${GBf(acc)} GB</span></div>
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:200px">${svg}</svg></div>`;
}

// bars: one per day or hour; hover (or tap) shows the split
function barChart(title, items, label, total) {
  const W = 1000, H = 120, P = {l: 40, r: 8, t: 8, b: 18};
  const vals = items.map(total);
  const top = Math.max(...vals, 1) * 1.1;
  const bw = (W - P.l - P.r) / items.length;
  const Y = y => P.t + (1 - y / top) * (H - P.t - P.b);
  let svg = "";
  for (const k of [0, 0.5, 1]) svg += `<text x="${P.l - 4}" y="${Y(top * k / 1.1) + 3}" text-anchor="end">${MBorGB(top * k / 1.1).replace(" ", "")}</text>`;
  items.forEach((d, i) => {
    const v = vals[i], x = P.l + i * bw, h = Y(0) - Y(v);
    const tip = `${label(d)}: ${MBorGB(v)} (↓ ${MBorGB(d.rx)} ↑ ${MBorGB(d.tx)})` + (d.covered_pct != null && d.covered_pct < 95 && !d.future ? ` · measured ${d.covered_pct} % of the day` : "");
    if (v > 0) svg += `<rect x="${(x + 1).toFixed(1)}" y="${Y(v).toFixed(1)}" width="${Math.max(1, bw - 2).toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" rx="2" fill="var(--acc)" opacity="${d.future ? 0.3 : 0.85}"/>`;
    svg += `<rect x="${x.toFixed(1)}" y="${P.t}" width="${bw.toFixed(1)}" height="${H - P.t - P.b}" fill="transparent"><title>${esc(tip)}</title></rect>`;
  });
  const step = Math.ceil(items.length / 6);
  items.forEach((d, i) => { if (i % step === 0) svg += `<text x="${P.l + (i + 0.5) * bw}" y="${H - 4}" text-anchor="middle">${esc(label(d, true))}</text>`; });
  return `<div class="chart"><div class="h"><span>${title}</span></div><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${svg}</svg></div>`;
}

async function renderTraffic() {
  const s = await mapi("/traffic"), p = s.period, c = s.config;
  const [cls, what] = TRAFFIC_STATUS[s.status] || ["", ""];
  const count = d => c.count === "rx" ? d.rx : d.rx + d.tx;
  const kpi = (l, v, unit, sub, k) => `<div class="c"><div class="l">${l}</div><div class="v ${k || ""}">${v}<small>${unit}</small></div><div class="s">${sub || "&nbsp;"}</div></div>`;
  const per = c.period === "days" ? `${c.length_days}-day periods from ${esc(c.anchor)}` : `monthly from day ${c.start_day}`;
  $("#tf-cards").innerHTML = [
    kpi("Used", GBf(p.used), " GB", `↓ ${GBf(p.rx)} ↑ ${GBf(p.tx)} GB` + (c.count === "rx" ? " (download counted)" : ""), p.soft || p.limit ? cls : ""),
    p.soft ? kpi("To soft limit", GBf(Math.max(0, p.soft_left)), " GB", `${GBf(p.per_day_soft > 0 ? p.per_day_soft : 0)} GB/day for ${p.days_left} days`, cls) : "",
    p.limit ? kpi("To cap", GBf(Math.max(0, p.left)), " GB", `of ${GBf(p.limit)} GB · ${GBf(p.per_day_left > 0 ? p.per_day_left : 0)} GB/day`) : "",
    s.rolling ? kpi(`Last ${s.rolling.days} days`, GBf(s.rolling.used), " GB", s.basis === "rolling" ? "higher than this period: the limits count this" : "rolling window: Lyca states none", s.basis === "rolling" && (p.soft || p.limit) ? cls : "") : "",
    kpi("Projected", GBf(p.projected), " GB", `by ${dshort(p.end)} at the pace so far`, p.soft && p.projected > p.soft ? "ok" : ""),
    kpi("Today", MBorGB(s.today ? count(s.today) : 0), "", p.per_day_avg7 != null ? `7-day average ${MBorGB(p.per_day_avg7)}` : ""),
  ].join("");
  $("#tf-status").innerHTML = `<span class="pill ${cls}">${esc(what)}</span> Period ${dshort(p.start)} – ${dshort(new Date(Date.parse(p.end) - 1).toISOString())} (${per}), ${p.days_left} days left.` +
    (p.covered_pct < 95 ? ` Measured ${p.covered_pct} % of the period so far (the rest is the modem's own count from before tracking, or gaps).` : "") +
    (p.lost_s ? ` <span class="ok">${Math.round(p.lost_s / 60)} min had unusable counters and count as zero.</span>` : "");
  $("#tf-charts").innerHTML = cumulativeChart(s) +
    barChart("Per day", s.days, (d, short) => short ? dshort(d.date) : new Date(d.date + "T12:00").toLocaleDateString([], {weekday: "short", month: "short", day: "numeric"}), count) +
    barChart("Last 48 hours, per hour", s.hours, (h, short) => new Date(h.t * 1000).toLocaleString([], short ? {hour: "2-digit"} : {weekday: "short", hour: "2-digit", minute: "2-digit"}), count);
  $("#tf-days tbody").innerHTML = s.days.filter(d => !d.future).reverse().map(d => `<tr><td>${esc(new Date(d.date + "T12:00").toLocaleDateString([], {weekday: "short", month: "short", day: "numeric"}))}</td>
    <td>${MBorGB(count(d))}</td><td>${MBorGB(d.rx)}</td><td>${MBorGB(d.tx)}</td><td class="${d.covered_pct < 95 ? "muted" : ""}">${d.covered_pct} %</td></tr>`).join("");
  $("#tf-prev tbody").innerHTML = s.previous.map(q => `<tr><td>${dshort(q.start)} – ${dshort(q.end)}</td><td>${GBf(q.used)} GB</td><td>${GBf(q.rx)}</td><td>${GBf(q.tx)}</td><td>${q.covered_pct} %</td></tr>`).join("")
    || `<tr><td colspan=5 class=muted>none yet</td></tr>`;
  const dv = s.device;
  $("#tf-device").innerHTML = dv ? [
    ["This connection", `↓ ${MBorGB(dv.rt_rx)} ↑ ${MBorGB(dv.rt_tx)} · up ${dur(dv.rt_time)}`],
    ["Modem's month", `↓ ${MBorGB(dv.mon_rx)} ↑ ${MBorGB(dv.mon_tx)} (resets on day ${esc(dv.clear_day ?? "?")})`],
    ["Modem's total", `↓ ${MBorGB(dv.tot_rx)} ↑ ${MBorGB(dv.tot_tx)}`],
    ["Read", new Date(s.device_ts * 1000).toLocaleTimeString()],
  ].map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("") : `<span>—</span><span>no counters read yet</span>`;
}
