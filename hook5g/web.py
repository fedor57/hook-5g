"""HTTP server: the dashboard, its JSON API and a proxy to each modem's own web UI.

Routes
    /                         dashboard (Overview + one tab per modem)
    /api/meta /api/overview   global
    /api/m/<id>/...           one modem: now, history, neighbours, events, survey, strategy, cells, stability,
                              traffic (data usage), ...
    /modem/<id>/              open that modem's own web UI through the proxy (sets the hm cookie)
    anything else             proxied to the modem selected by the hm cookie, with the daemon's session
"""
import http.server
import ipaddress
import json
import logging
import os
import re
import socketserver
import time
import traceback
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import requests

from .access import COOKIE, cookie_header
from .config import STATIC, TEMPLATES
from .report import in_work
from .util import now_iso

log = logging.getLogger("hook5g")
access = logging.getLogger("hook5g.access")

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
PROXY_COOKIE = "hm"     # which modem the proxied modem UI talks to
# request headers not forwarded to the modem (ours, or rewritten by the proxy)
PROXY_DROP_REQ = {"host", "cookie", "connection", "keep-alive", "content-length", "accept-encoding",
                  "origin", "referer", "upgrade-insecure-requests", "x-zte", "x-hook"}
PROXY_KEEP_RESP = ("Content-Type", "Location", "Cache-Control", "Pragma", "Expires", "Last-Modified", "ETag",
                   "Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "hook-5g"
    app = None          # hook5g.app.App, set in main()
    _set_cookie = None
    device = None
    _raw = None
    _t0 = 0
    protocol_version = "HTTP/1.1"   # keep-alive: fewer TCP handshakes per page load on Wi-Fi
    timeout = 60                    # close idle keep-alive connections

    def log_message(self, fmt, *a):
        pass

    def log_request(self, code="-", size="-"):
        ms = (time.time() - self._t0) * 1000 if self._t0 else 0
        ua = "" if self.path.startswith(("/api/", "/goform/")) else " | " + self.headers.get("User-Agent", "-")
        access.info("%s %s %s %s %.0fms %s%s", self.client_address[0], self.command, self.path, code, ms,
                    (self.device or {}).get("name", "-"), ua)

    def _send(self, code, body, ctype="application/json", headers=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (headers or {}):
            self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if self._set_cookie:
            self.send_header("Set-Cookie", self._set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, loc, cookie=None):
        self.send_response(302)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _template(self, name):
        with open(os.path.join(TEMPLATES, name)) as f:
            html = f.read()
        # inline CSS/JS: one response is all-or-nothing. iOS Safari sometimes loaded the HTML
        # but never requested the subresources (seen in access.log), leaving an unstyled dead page.
        def read(m):
            with open(os.path.join(STATIC, m.group(1))) as f:
                return f.read()
        html = re.sub(r'<link rel="stylesheet" href="/static/([\w.-]+)">',
                      lambda m: "<style>\n%s</style>" % read(m), html)
        html = re.sub(r'<script src="/static/([\w.-]+)"></script>',
                      lambda m: "<script>\n%s</script>" % read(m), html)
        # version remaining static URLs (icons) by mtime so they can be cached long-term on the phone
        def ver(m):
            p = os.path.join(STATIC, os.path.basename(m.group(1)))
            return '%s?v=%d"' % (m.group(1), os.path.getmtime(p)) if os.path.isfile(p) else m.group(0)
        html = re.sub(r'(/static/[\w.-]+)"', ver, html)
        return self._send(200, html, "text/html; charset=utf-8")

    # --- access ---
    def _host(self):
        h = self.headers.get("Host", "")
        return h.rsplit(":", 1)[0] if not h.endswith("]") else h

    def _is_local(self):
        """Loopback client *and* loopback Host header (defeats DNS rebinding to 127.0.0.1)."""
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
        except ValueError:
            return False
        return ip.is_loopback and self._host() in LOOPBACK_HOSTS

    def _cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _auth(self):
        self._set_cookie = None
        self.device = None
        if self._is_local():
            self.device = {"name": "local"}
            return True
        token = self._cookie(COOKIE)
        dev, renew = self.app.devices.check(token, self.client_address[0])
        if dev:
            self.device = dev
            if renew:
                self._set_cookie = cookie_header(token)
            return True
        return False

    def _same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        o = urlparse(origin)
        h = urlparse("//" + self.headers.get("Host", ""))
        # host must match; port only if the Origin carries one (some clients/extensions strip it)
        return o.hostname == h.hostname and (o.port is None or o.port == h.port)

    def _body(self):
        if self._raw is None:
            n = int(self.headers.get("Content-Length", "0") or 0)
            self._raw = self.rfile.read(n) if n else b""
        return self._raw

    def _who(self):
        return self.device.get("name", "user")

    # --- routing ---
    def do_GET(self):
        self._t0 = time.time()
        self._raw = None   # one handler serves many keep-alive requests: never reuse a body
        u = urlparse(self.path)
        q = parse_qs(u.query)
        authed = self._auth()
        try:
            if u.path == "/pair":
                return self._redirect("/") if authed and not self._is_local() else self._template("pair.html")
            if u.path.startswith("/static/"):
                return self._static(u.path, versioned="v" in q)
            if u.path == "/manifest.webmanifest":
                return self._send(200, {
                    "name": "hook-5g", "short_name": "hook-5g", "display": "standalone", "start_url": "/",
                    "background_color": "#111418", "theme_color": "#111418",
                    "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
                }, "application/manifest+json")
            if not authed:
                if u.path.startswith("/api/"):
                    return self._send(401, {"error": "device not paired"})
                return self._redirect("/pair")
            if u.path == "/":
                return self._template("index.html")
            if u.path == "/devices":
                return self._template("devices.html") if self._is_local() else self._send(403, "Mac only", "text/plain")
            m = re.fullmatch(r"/modem/([a-z0-9_]+)/?", u.path)
            if m:
                if m.group(1) not in self.app.modems:
                    return self._send(404, "unknown modem", "text/plain")
                return self._redirect("/index.html", "%s=%s; Path=/; SameSite=Strict; HttpOnly" % (PROXY_COOKIE, m.group(1)))
            if u.path.startswith("/api/"):
                return self._api_get(u.path, q)
            return self._proxy("GET")
        except Exception as e:
            log.error("GET %s\n%s", self.path, traceback.format_exc())
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        self._t0 = time.time()
        self._raw = None
        self._body()   # always consume the body: leftovers would corrupt the next keep-alive request
        u = urlparse(self.path)
        authed = self._auth()
        if not self._same_origin():
            log.warning("refused POST %s: Origin=%r Host=%r from %s", self.path, self.headers.get("Origin"),
                        self.headers.get("Host"), self.client_address[0])
            return self._send(403, {"error": "cross-origin request refused"})
        try:
            if u.path == "/pair":
                return self._pair()
            if not authed:
                return self._send(401, {"error": "device not paired"})
            if u.path.startswith("/api/"):
                # custom header: blocks cross-site form posts (X-ZTE kept for pages loaded before the rename)
                if self.headers.get("X-Hook") != "1" and self.headers.get("X-ZTE") != "1":
                    return self._send(403, {"error": "missing X-Hook header"})
                return self._api_post(u.path, json.loads(self._body() or b"{}"))
            return self._proxy("POST", self._body())
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log.error("POST %s\n%s", self.path, traceback.format_exc())
            return self._send(500, {"error": str(e)})

    def _static(self, path, versioned=False):
        name = os.path.basename(path)
        p = os.path.join(STATIC, name)
        if not os.path.isfile(p):
            return self._send(404, "not found", "text/plain")
        ctype = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
                 ".png": "image/png"}.get(os.path.splitext(name)[1], "application/octet-stream")
        cache = "public, max-age=31536000, immutable" if versioned else "no-cache"
        with open(p, "rb") as f:
            return self._send(200, f.read(), ctype, {"Cache-Control": cache})

    def _modem_path(self, path):
        """/api/m/<id>/<rest> -> (modem, /<rest>); unknown id raises KeyError."""
        m = re.fullmatch(r"/api/m/([a-z0-9_]+)(/.*)", path)
        if not m:
            return None, path
        if m.group(1) not in self.app.modems:
            raise KeyError(m.group(1))
        return self.app.modems[m.group(1)], m.group(2)

    def _api_get(self, path, q):
        app = self.app
        if path == "/api/meta":
            return self._send(200, app.meta())
        if path == "/api/overview":
            return self._send(200, {"modems": [m.api_overview() for m in app.modems.values()],
                                    "router": app.router.status() if app.router else None,
                                    "work_now": in_work(datetime.now(), app.work_hours),
                                    "ts": now_iso()})
        if path == "/api/events":
            return self._send(200, app.event.read(int(q.get("n", ["200"])[0]))[::-1])
        if path == "/api/router":
            if not app.router:
                return self._send(404, {"error": "no router configured"})
            return self._send(200, app.router.status())
        if path == "/api/router/install":
            if not app.router:
                return self._send(404, {"error": "no router configured"})
            return self._send(200, app.router.install_info())
        if path == "/api/router/events":
            if not app.router:
                return self._send(404, {"error": "no router configured"})
            return self._send(200, app.router.event.read(int(q.get("n", ["50"])[0]))[::-1])
        if path == "/api/devices":
            if not self._is_local():
                return self._send(403, {"error": "Mac only"})
            return self._send(200, {"devices": app.devices.list(), "code": app.devices.code_status()})
        try:
            m, rest = self._modem_path(path)
        except KeyError:
            return self._send(404, {"error": "unknown modem"})
        if not m:
            return self._send(404, {"error": "not found"})
        if rest == "/meta":
            return self._send(200, m.api_meta())
        if rest == "/now":
            d = m.api_now()
            d["info"]["is_local"] = self._is_local()
            d["info"]["device"] = self.device.get("name")
            return self._send(200, d)
        if rest == "/history":
            return self._send(200, m.api_history(min(26.0, float(q.get("h", ["1"])[0]))))
        if rest == "/neighbours":
            return self._send(200, m.api_neighbours())
        if rest == "/events":
            return self._send(200, m.event.read(int(q.get("n", ["200"])[0]))[::-1])
        if rest == "/survey":
            return self._send(200, m.survey_rows())
        if rest == "/strategy":
            return self._send(200, m.strategy.status())
        if rest == "/strategy/replay":
            try:
                return self._send(200, m.replay(q.get("date", [""])[0], detect=q.get("detect", ["0"])[0] == "1"))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if rest == "/strategy/days":
            return self._send(200, m.days())
        if rest == "/cells":
            return self._send(200, m.cells.list())
        if rest == "/traffic":
            return self._send(200, m.traffic.summary())
        if rest == "/stability":
            return self._send(200, m.api_stability())
        return self._send(404, {"error": "not found"})

    def _api_post(self, path, body):
        app = self.app
        if path == "/api/quiet":
            # meeting button: applies to every modem
            minutes = max(0, min(8 * 60, int(body.get("minutes") or 0)))
            for m in app.modems.values():
                m.strategy.quiet(minutes, self._who())
            return self._send(200, {"ok": True})
        if path in ("/api/router/escape", "/api/router/restore", "/api/router/check", "/api/router/auto"):
            if not app.router:
                return self._send(404, {"error": "no router configured"})
            if path.endswith("/auto"):
                app.router.auto_pause(max(0, min(24 * 60, int(body.get("pause_minutes") or 0))), self._who())
                return self._send(200, app.router.status())
            if path.endswith("/escape"):
                return self._send(200, app.router.escape(float(body.get("minutes") or 60), self._who(),
                                                         str(body.get("reason") or "")[:200]))
            if path.endswith("/restore"):
                return self._send(200, app.router.restore(self._who(), "restored by hand"))
            app.router.refresh()
            return self._send(200, app.router.status())
        if path.startswith("/api/devices/"):
            if not self._is_local():
                return self._send(403, {"error": "Mac only"})
            if path == "/api/devices/code":
                c = app.devices.new_code()
                app.event("pairing_code_issued")
                return self._send(200, c)
            if path == "/api/devices/revoke":
                ok = app.devices.revoke(str(body.get("id", "")))
                if ok:
                    app.event("device_revoked", id=body.get("id"))
                return self._send(200, {"ok": ok})
            return self._send(404, {"error": "not found"})
        try:
            m, rest = self._modem_path(path)
        except KeyError:
            return self._send(404, {"error": "unknown modem"})
        if not m:
            return self._send(404, {"error": "not found"})
        if rest == "/action":
            params = m.actions.start(body.get("action"), body.get("params") or {}, force=bool(body.get("force")),
                                     revert_min=int(body.get("revert_minutes") or 0), origin=self._who())
            return self._send(200, {"ok": True, "params": params})
        if rest == "/strategy/hold":
            m.strategy.hold(hours=body.get("hours"), until=body.get("until"))
            return self._send(200, {"ok": True})
        if rest == "/strategy/resume":
            m.strategy.resume()
            return self._send(200, {"ok": True})
        if rest == "/strategy/force":
            m.strategy.force(str(body.get("state", "")), self._who())
            return self._send(200, {"ok": True})
        if rest == "/trial/start":
            t = m.trial.start(body.get("params") or {}, force=bool(body.get("force")),
                              work_ok=bool(body.get("work_hours_ok")), origin=self._who())
            return self._send(200, {"ok": True, "trial": t})
        if rest == "/trial/decide":
            m.trial.decide(bool(body.get("keep")))
            return self._send(200, {"ok": True})
        if rest == "/revert/keep":
            with m.lock:
                rv, m.revert = m.revert, None
            if rv:
                m.event("auto_revert_cancelled", action=rv["name"])
            return self._send(200, {"ok": True})
        if rest == "/pause":
            m.pause(max(1, min(240, int(body.get("minutes") or 15))))
            return self._send(200, {"ok": True})
        if rest == "/resume":
            m.resume()
            return self._send(200, {"ok": True})
        if rest == "/survey/mark":
            label = str(body.get("label", "")).strip()[:60] or "point"
            m.survey_start(label, max(3, min(20, int(body.get("samples") or 6))), reselect=bool(body.get("reselect")))
            return self._send(200, {"ok": True})
        if rest == "/survey/cancel":
            with m.lock:
                m.survey = None
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def _pair(self):
        body = json.loads(self._body() or b"{}")
        try:
            token, dev = self.app.devices.pair(body.get("code", ""), body.get("name", ""),
                                               self.client_address[0], self.headers.get("User-Agent", ""))
        except ValueError as e:
            self.app.event("pair_failed", ip=self.client_address[0], error=str(e))
            time.sleep(1)   # slow down guessing
            return self._send(403, {"error": str(e)})
        self.app.event("device_paired", id=dev["id"], name=dev["name"], ip=self.client_address[0])
        self._set_cookie = cookie_header(token)
        return self._send(200, {"ok": True})

    # --- modem UI proxy: everything that is not ours goes to the selected modem with the daemon's session ---
    def _proxy(self, method, body=b""):
        modems = self.app.modems
        m = modems.get(self._cookie(PROXY_COOKIE)) or next(iter(modems.values()))
        base = m.cfg["base_url"].rstrip("/")
        if m.is_paused():
            return self._send(503, "<p>The daemon is paused and logged out of %s. Use <a href='%s'>%s</a> "
                                   "directly, or resume the daemon.</p>" % (m.name, base, base),
                              "text/html; charset=utf-8")
        u = urlparse(self.path)
        form = parse_qs(body.decode("utf-8", "replace")) if method == "POST" else {}
        local = m.drv.proxy_intercept(method, u.path, form)
        if local is not None:
            return self._send(200, local)
        wname = m.drv.proxy_write_name(method, u.path, form)
        if wname:
            m.event("proxy_write", goformId=wname, device=self.device.get("name"),
                    fields=sorted(k for k in form if k not in ("AD", "isTest", "goformId")))
        headers = {k: v for k, v in self.headers.items() if k.lower() not in PROXY_DROP_REQ}
        headers["Referer"] = base + "/index.html"
        try:
            r = requests.request(method, base + self.path, data=body if method == "POST" else None,
                                 headers=headers, cookies=m.drv.session_cookies() or None,
                                 allow_redirects=False, timeout=20)
        except requests.RequestException as e:
            return self._send(502, "%s unreachable: %s" % (m.name, e), "text/plain")
        out = {k: r.headers[k] for k in PROXY_KEEP_RESP if k in r.headers and k != "Content-Type"}
        if "Location" in out:
            out["Location"] = out["Location"].replace(base, "") or "/index.html"
        self.send_response(r.status_code)
        self.send_header("Content-Type", r.headers.get("Content-Type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(r.content)))
        for k, v in out.items():
            self.send_header(k, v)
        if self._set_cookie:
            self.send_header("Set-Cookie", self._set_cookie)
        self.end_headers()
        self.wfile.write(r.content)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64   # default 5 can drop SYNs when a phone opens many connections at once
