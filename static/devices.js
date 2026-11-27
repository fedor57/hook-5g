"use strict";
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const post = async (p, b) => {
  const r = await fetch(p, {method: "POST", headers: {"Content-Type": "application/json", "X-Hook": "1"}, body: JSON.stringify(b || {})});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { $("#err").textContent = "Error: " + (j.error || r.status); throw new Error(j.error); }
  $("#err").textContent = "";
  return j;
};
const when = ts => ts ? new Date(ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"}) : "";

async function load() {
  const d = await fetch("/api/devices").then(r => r.json());
  const c = d.code;
  $("#code").innerHTML = c ? `<span class="big">${esc(c.code.slice(0, 3))} ${esc(c.code.slice(3))}</span>
    <span class="muted">expires in ${Math.floor(c.expires_in / 60)}:${String(c.expires_in % 60).padStart(2, "0")} · ${c.tries_left} tries left</span>` : "";
  $("#tbl tbody").innerHTML = d.devices.map(x => `<tr><td>${esc(x.name)}<div class="muted small">${esc(x.ua)}</div></td>
    <td>${when(x.created)}</td><td>${when(x.last_seen)}</td><td>${esc(x.last_ip)}</td>
    <td><button class="danger" data-id="${esc(x.id)}">Revoke</button></td></tr>`).join("")
    || `<tr><td colspan=5 class=muted>no paired devices</td></tr>`;
  document.querySelectorAll("[data-id]").forEach(b => b.onclick = async () => {
    if (confirm("Revoke this device? It will need a new code.")) { await post("/api/devices/revoke", {id: b.dataset.id}); load(); }
  });
}
$("#new").onclick = async () => { await post("/api/devices/code"); load(); };
load();
setInterval(load, 1000);
