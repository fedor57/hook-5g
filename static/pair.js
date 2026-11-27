"use strict";
const ua = navigator.userAgent;
const standalone = window.navigator.standalone || matchMedia("(display-mode: standalone)").matches;
document.getElementById("name").value =
  (/iPhone/.test(ua) ? "iPhone" : /iPad/.test(ua) ? "iPad" : /Android/.test(ua) ? "Android" : /Mac/.test(ua) ? "Mac" : "Browser")
  + (standalone ? " (home screen)" : "");
document.getElementById("f").onsubmit = async e => {
  e.preventDefault();
  const msg = document.getElementById("msg");
  msg.textContent = "";
  const r = await fetch("/pair", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({code: document.getElementById("code").value, name: document.getElementById("name").value})});
  const j = await r.json().catch(() => ({}));
  if (r.ok) location.href = "/";
  else msg.textContent = j.error || "pairing failed";
};
