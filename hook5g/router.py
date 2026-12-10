"""The home router (Synology SRM): read its policy routes over SSH and temporarily move devices pinned to a WAN.

SRM turns each Policy Route into an ip rule `from <source> lookup <source>-table`, and that table holds one route,
`default via <modem> dev <wan>`. SRM never touches these tables when Smart WAN marks the WAN "Failed"; only a lost
link (the WAN loses its address) empties them, and then the lookup falls through to `main`, where failover lives.

Escape does on purpose what a lost link does: it replaces the pinned tables' route with `throw default`, so their
lookup falls through to `main` (the household's WAN with normal failover). Restore puts the original route back.
Both changes live only in the router's memory: a router reboot or a WAN reconnect restores SRM's own routes, so
while an escape is wanted the daemon checks every `poll_s` and escapes again if the route has come back.

The router side is a single authorized_keys line (see `python3 -m hook5g.router authorized-key`): the key can run
only `status`, `escape <tables>` and `restore <tables>`, and only from the Mac's address.
"""
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

from .util import EventLog, notify, now_iso

log = logging.getLogger("hook5g")

DEFAULTS = {
    "enabled": False,
    "name": "Router",
    "host": "192.168.57.1",
    "user": "root",
    "admin_user": "admin",            # your SRM admin account: only used by install-command, with a typed password
    "key": "~/.ssh/zte-router",
    "lan_prefix": "192.168.57.",      # policy routes for sources in this LAN are shown and can be moved
    # the WANs: router interface -> label (and the modem behind it, for links in the UI)
    "wans": [{"dev": "eth0", "gateway": "192.168.254.1", "name": "Smarty", "modem": "m1"},
             {"dev": "eth4", "gateway": "192.168.0.1", "name": "EE", "modem": "m2"}],
    "escape_dev": "eth4",             # devices pinned to this WAN are the ones Escape moves
    "allowed_from": "",               # the Mac's address for the key's from= option (e.g. 192.168.57.16)
    "poll_s": 30,
    "max_escape_h": 24,
    # automatic escape while the modem behind escape_dev is dead
    "auto": {"enabled": False,
             "bad_s": 60,             # escape after the modem is unreachable / disconnected / answers no ping this long
             "good_s": 300,           # restore after it has been healthy this long
             "max_h": 12,             # an automatic escape lasts at most this long (then re-checked)
             "pause_min": 30},        # a manual Restore during an automatic escape pauses the automation this long
}
SYSTEM_TABLES = {"local", "main", "default"}
TABLE_RE = re.compile(r"^[0-9a-z./-]+$")


def config(user):
    c = dict(DEFAULTS, **(user or {}))
    c["auto"] = dict(DEFAULTS["auto"], **((user or {}).get("auto") or {}))
    c["key"] = os.path.expanduser(c["key"])
    devs = {w["dev"] for w in c["wans"]}
    if c["escape_dev"] not in devs:
        raise ValueError("router.escape_dev %r is not one of router.wans" % c["escape_dev"])
    c["auto_modem"] = next((w.get("modem", "") for w in c["wans"] if w["dev"] == c["escape_dev"]), "")
    return c


def modem_health(m, now):
    """(True | False | None, why) for the modem behind the escape WAN; None = cannot tell (paused, starting)."""
    if m.is_paused():
        return None, "monitoring paused"
    with m.lock:
        ok, row, age = m.modem_ok, dict(m.sample), now - m.sample_ts
    if ok is None:
        return None, "starting"
    if not ok or age > 30:
        return False, "modem unreachable"
    if row.get("ppp_status") != "ppp_connected":
        return False, "data connection down"
    if (m.strategy.eng.sig or {}).get("stall_s", 0) > 0:
        return False, "no ping answered"
    if row.get("loss", "") == "":
        return None, "no ping result yet"
    return True, "healthy"


def forced_command(c):
    """The shell run on the router for every login with the key. No eval: arguments are only ever quoted words."""
    gw = next(w["gateway"] for w in c["wans"] if w["dev"] == c["escape_dev"])
    dev = c["escape_dev"]
    return ("set -f; set -- $SSH_ORIGINAL_COMMAND; a=$1; [ $# -gt 0 ] && shift; "
            "case \"$a\" in "
            "status) ip rule show; echo ---; ip route show table all | grep -E '^(default|throw)'; "
            "echo ---; ip -4 -o addr show;; "
            "escape|restore) for t in \"$@\"; do case \"$t\" in *[!0-9./-]*-table|*[!0-9a-z./-]*) echo \"bad $t\"; continue;; [0-9]*-table) ;; *) echo \"bad $t\"; continue;; esac; "
            "if [ \"$a\" = escape ]; then "
            "ip route replace throw default table \"$t\" && echo \"escaped $t\"; "
            "else ip route replace default via %s dev %s table \"$t\" && echo \"restored $t\"; fi; done;; "
            "*) echo denied; exit 1;; esac" % (gw, dev))


def authorized_key_line(c, pubkey):
    opts = ['command="%s"' % forced_command(c).replace("\\", "\\\\").replace('"', '\\"'), "restrict"]
    if c["allowed_from"]:
        opts.insert(0, 'from="%s"' % c["allowed_from"])
    return "%s %s" % (",".join(opts), pubkey.strip())


def install_command(c, pubkey, known_hosts):
    """A one-liner for the Mac's terminal that (re)installs the key on the router, e.g. after a reset.
    It logs in with the admin account (password typed at the prompt, then once more for sudo) and writes
    /etc/ssh/keys/root/authorized_keys. The key line travels base64-encoded, so no quoting can break it."""
    import base64
    b64 = base64.b64encode((authorized_key_line(c, pubkey) + "\n").encode()).decode()
    d = "/etc/ssh/keys/root"
    # no shell variables: the command passes through the Mac's shell inside double quotes
    remote = ("sudo sh -c 'mkdir -p %s && chmod 700 %s && "
              "{ echo %s | base64 -d > %s/authorized_keys 2>/dev/null || echo %s | openssl base64 -d -A > %s/authorized_keys; } && "
              "chmod 600 %s/authorized_keys && chown -R root:root %s && echo installed'" % (d, d, b64, d, b64, d, d, d))
    # a reset gives the router a new host key: forget the old one (daemon's file and your own)
    return ("ssh-keygen -R %s -f %s >/dev/null 2>&1; ssh-keygen -R %s >/dev/null 2>&1; "
            "ssh -t -o StrictHostKeyChecking=accept-new %s@%s \"%s\"" % (c["host"], known_hosts, c["host"],
                                                                        c["admin_user"], c["host"], remote))


def parse_status(out, c):
    """Output of `status` -> rules, routes per table, addresses per interface."""
    parts = out.split("\n---\n")
    if len(parts) < 3:
        raise ValueError("unexpected status output: %r" % out[:200])
    rules = []
    for ln in parts[0].splitlines():
        m = re.match(r"^(\d+):\s+from (\S+) lookup (\S+)", ln.strip())
        if m:
            rules.append({"pref": int(m.group(1)), "src": m.group(2), "table": m.group(3)})
    routes = {}
    for ln in parts[1].splitlines():
        ln = ln.strip()
        m = re.match(r"^(throw )?default(?: via (\S+))?(?: dev (\S+))?.*?(?:table (\S+))?\s*$", ln)
        if not m:
            continue
        routes[m.group(4) or "main"] = {"throw": bool(m.group(1)), "via": m.group(2) or "", "dev": m.group(3) or ""}
    addrs = {}
    for ln in parts[2].splitlines():
        m = re.match(r"^\d+:\s+(\S+)\s+inet (\S+)", ln.strip())
        if m:
            addrs[m.group(1)] = m.group(2).split("/")[0]
    return rules, routes, addrs


class Router:
    def __init__(self, cfg, data_dir, modems=None):
        self.cfg = cfg
        self.modems = modems or {}
        self.dir = os.path.join(data_dir, "router")
        os.makedirs(self.dir, exist_ok=True)
        self.event = EventLog(os.path.join(self.dir, "events.jsonl"), "router")
        self.state_path = os.path.join(self.dir, "state.json")
        self.lock = threading.Lock()
        self.state = {"mode": "normal", "until": 0, "tables": [], "by": "", "reason": "", "since": 0,
                      "known": [],           # tables seen pointing to escape_dev: escapable while its link is down
                      "auto_paused_until": 0}
        self.health = {"ok": None, "why": "", "bad_since": 0, "good_since": 0}
        try:
            with open(self.state_path) as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.last = {"ok": None, "error": "", "t": 0, "rules": [], "routes": {}, "addrs": {}}
        self.wake = threading.Event()

    # --- ssh ---
    def _ssh(self, *words):
        c = self.cfg
        cmd = ["ssh", "-i", c["key"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "IdentitiesOnly=yes",
               "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + os.path.join(self.dir, "known_hosts"),
               "%s@%s" % (c["user"], c["host"]), " ".join(words)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip().splitlines()[-1] if (p.stderr or p.stdout).strip()
                               else "ssh exit %d" % p.returncode)
        return p.stdout

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    # --- reading ---
    def refresh(self):
        try:
            rules, routes, addrs = parse_status(self._ssh("status"), self.cfg)
            self.last = {"ok": True, "error": "", "t": time.time(), "rules": rules, "routes": routes, "addrs": addrs}
            self._learn()
        except Exception as e:
            if self.last.get("ok") is not False:
                self.event("router_unreachable", error=str(e)[:300])
            self.last = dict(self.last, ok=False, error=str(e)[:300], t=time.time())
        return self.last

    def _learn(self):
        """Keep the list of tables pinned to escape_dev: while its link is down their route is gone,
        and they must still be escaped then, before SRM puts the route back."""
        pins = self.pins()
        known = [t for t in self.state["known"] if any(p["table"] == t for p in pins)]       # rule still exists
        known = [t for t in known if not any(p["table"] == t and p["dev"] and p["dev"] != self.cfg["escape_dev"]
                                             for p in pins)]                                  # not moved to another WAN
        known += [p["table"] for p in pins if p["dev"] == self.cfg["escape_dev"] and p["table"] not in known]
        if known != self.state["known"]:
            self.state["known"] = known
            self._save()

    def pins(self):
        """Policy routes for LAN sources, with where each one goes right now."""
        c, last = self.cfg, self.last
        wans = {w["dev"]: w for w in c["wans"]}
        out = []
        for r in last["rules"]:
            if r["table"] in SYSTEM_TABLES or not r["src"].startswith(c["lan_prefix"]):
                continue
            rt = last["routes"].get(r["table"])
            if rt and rt["throw"]:
                to, dev = "escaped", ""
            elif rt:
                dev = rt["dev"]
                to = wans.get(dev, {}).get("name", dev or "?")
            else:
                to, dev = "no route (falls through)", ""
            out.append({"src": r["src"], "table": r["table"], "pref": r["pref"], "to": to, "dev": dev,
                        "escaped": bool(rt and rt["throw"]), "mine": r["table"] in self.state["tables"]})
        return out

    # --- actions ---
    def escape(self, minutes, by, reason=""):
        c = self.cfg
        minutes = max(5.0, min(c["max_escape_h"] * 60.0, float(minutes)))
        with self.lock:
            self.refresh()
            if not self.last["ok"]:
                raise ValueError("router not reachable: %s" % self.last["error"])
            tables = [p["table"] for p in self.pins() if p["dev"] == c["escape_dev"]]
            tables += [t for t in self.state["known"] + self.state["tables"] if t not in tables]
            if not tables:
                raise ValueError("no policy routes point to %s" % self._wan_name(c["escape_dev"]))
            out = self._ssh("escape", *tables)
            if self.state["mode"] != "escape":
                self.state["since"] = time.time()
            self.state.update(mode="escape", until=time.time() + minutes * 60, tables=tables, by=by, reason=reason)
            self._save()
            self.refresh()
        self.event("router_escape", tables=tables, minutes=minutes, by=by, reason=reason, out=out.strip()[:300])
        notify("router: escape", "%s moved to the household WAN for %d min" % (", ".join(tables), minutes), "")
        return self.status()

    def restore(self, by, reason=""):
        with self.lock:
            if self.state["mode"] == "escape" and self.state["by"] == "auto" and by not in ("auto", "timer", "daemon"):
                # the user overrides the automation: leave it alone for a while
                self.state["auto_paused_until"] = time.time() + self.cfg["auto"]["pause_min"] * 60
            tables = list(self.state["tables"])
            out = self._ssh("restore", *tables) if tables else ""
            self.state.update(mode="normal", until=0, tables=[], by=by, reason=reason, since=time.time())
            self._save()
            self.refresh()
        self.event("router_restore", tables=tables, by=by, reason=reason, out=out.strip()[:300])
        return self.status()

    def _wan_name(self, dev):
        return next((w["name"] for w in self.cfg["wans"] if w["dev"] == dev), dev)

    # --- loop ---
    def loop(self):
        next_poll = 0
        while True:
            now = time.time()
            if now >= next_poll:
                try:
                    self.tick()
                except Exception as e:
                    log.warning("[router] %s", e)
                # while escaped, look more often: SRM may rebuild a table when the WAN reconnects
                next_poll = time.time() + (10 if self.state["mode"] == "escape" else self.cfg["poll_s"])
            try:
                self.auto_tick(time.time())
            except Exception as e:
                log.warning("[router] auto: %s", e)
            self.wake.wait(5)
            self.wake.clear()

    def auto_tick(self, now):
        a, h, st = self.cfg["auto"], self.health, self.state
        m = self.modems.get(self.cfg["auto_modem"])
        if not m:
            return
        ok, why = modem_health(m, now)
        h["ok"], h["why"] = ok, why
        if ok is False:
            h["bad_since"], h["good_since"] = h["bad_since"] or now, 0
        elif ok is True:
            h["good_since"], h["bad_since"] = h["good_since"] or now, 0
        if not a["enabled"] or not self.last.get("ok"):
            return
        name = self._wan_name(self.cfg["escape_dev"])
        if st["mode"] == "normal":
            if now < st.get("auto_paused_until", 0) or not h["bad_since"] or now - h["bad_since"] < a["bad_s"]:
                return
            try:
                self.escape(a["max_h"] * 60, "auto", "%s: %s for %d s" % (name, why, now - h["bad_since"]))
            except (ValueError, RuntimeError) as e:
                if now - h.get("failed_t", 0) > 600:
                    self.event("router_auto_failed", error=str(e)[:300])
                    h["failed_t"] = now
        elif st["mode"] == "escape" and st["by"] == "auto":
            if h["good_since"] and now - h["good_since"] >= a["good_s"]:
                self.restore("auto", "%s healthy for %d min" % (name, (now - h["good_since"]) // 60))

    def auto_pause(self, minutes, by):
        with self.lock:
            self.state["auto_paused_until"] = time.time() + minutes * 60 if minutes else 0
            self._save()
        self.event("router_auto_pause" if minutes else "router_auto_resume", minutes=minutes, by=by)

    def tick(self):
        with self.lock:
            self.refresh()
            st = dict(self.state)
        if not self.last["ok"]:
            return
        if st["mode"] == "escape":
            if time.time() >= st["until"]:
                self.restore("timer", "escape time over")
                return
            back = [p["table"] for p in self.pins() if p["table"] in st["tables"] and not p["escaped"]]
            if back:
                # SRM rebuilt the table (router reboot, WAN reconnect): escape again
                with self.lock:
                    out = self._ssh("escape", *back)
                    self.refresh()
                self.event("router_escape_again", tables=back, out=out.strip()[:300])
        else:
            stray = [p["table"] for p in self.pins() if p["escaped"]]
            if stray:
                # left over from a run that died mid-escape: put the routes back
                with self.lock:
                    out = self._ssh("restore", *stray)
                    self.refresh()
                self.event("router_restore", tables=stray, by="daemon", reason="escaped tables found in normal mode",
                           out=out.strip()[:300])

    def start(self):
        threading.Thread(target=self.loop, daemon=True, name="router").start()

    # --- api ---
    def install_info(self):
        """The terminal command that (re)installs the key on the router; no secrets in it (public key only)."""
        pub = self.cfg["key"] + ".pub"
        if not os.path.exists(pub):
            return {"command": "", "error": "no %s: create it with  ssh-keygen -t ed25519 -N '' -C zte-monitor -f %s"
                    % (pub, self.cfg["key"])}
        with open(pub) as f:
            key = f.read()
        from .config import ROOT
        return {"command": "cd %s && python3 -m hook5g.router install" % ROOT,
                "full": install_command(self.cfg, key, os.path.join(self.dir, "known_hosts")),
                "admin_user": self.cfg["admin_user"], "error": ""}

    def status(self):
        c, last = self.cfg, self.last
        main = last["routes"].get("main") or {}
        wans = [dict(w, addr=last["addrs"].get(w["dev"], ""), up=bool(last["addrs"].get(w["dev"])),
                     household=main.get("dev") == w["dev"]) for w in c["wans"]]
        return {"name": c["name"], "host": c["host"], "ok": last["ok"], "error": last["error"], "checked": last["t"],
                "wans": wans, "household": self._wan_name(main.get("dev", "")) if main else "",
                "escape_wan": self._wan_name(c["escape_dev"]), "pins": self.pins() if last["ok"] else [],
                "state": dict(self.state, left=max(0, int(self.state["until"] - time.time())) if self.state["until"] else 0),
                "max_escape_h": c["max_escape_h"], "ts": now_iso(),
                "auto": {"enabled": c["auto"]["enabled"], "modem": c["auto_modem"], "health": self.health["ok"],
                         "why": self.health["why"], "bad_s": c["auto"]["bad_s"], "good_s": c["auto"]["good_s"],
                         "bad_for": int(time.time() - self.health["bad_since"]) if self.health["bad_since"] else 0,
                         "good_for": int(time.time() - self.health["good_since"]) if self.health["good_since"] else 0,
                         "paused_until": self.state.get("auto_paused_until", 0)
                         if self.state.get("auto_paused_until", 0) > time.time() else 0}}


def _main(argv):
    """python3 -m hook5g.router install           (re)install the key on the router; asks for your admin password
python3 -m hook5g.router authorized-key    print the line for /etc/ssh/keys/root/authorized_keys
python3 -m hook5g.router install-command   print the shell command that `install` runs"""
    from .config import DATA, load_settings
    if argv[1:2] not in (["install"], ["authorized-key"], ["install-command"]):
        sys.exit(_main.__doc__)
    c = config(load_settings().get("router"))
    pub = c["key"] + ".pub"
    if not os.path.exists(pub):
        sys.exit("no %s: create it with  ssh-keygen -t ed25519 -N '' -C zte-monitor -f %s" % (pub, c["key"]))
    with open(pub) as f:
        key = f.read()
    if argv[1] == "authorized-key":
        print(authorized_key_line(c, key))
        return
    os.makedirs(os.path.join(DATA, "router"), exist_ok=True)
    cmd = install_command(c, key, os.path.join(DATA, "router", "known_hosts"))
    if argv[1] == "install-command":
        print(cmd)
        return
    print("Installing the zte-monitor key on %s as %s: enter your router password, then the same for sudo."
          % (c["host"], c["admin_user"]))
    rc = subprocess.call(["/bin/bash", "-c", cmd])
    if rc:
        sys.exit("install failed (exit %d)" % rc)
    check = subprocess.run(["ssh", "-i", c["key"], "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                            "-o", "UserKnownHostsFile=" + os.path.join(DATA, "router", "known_hosts"),
                            "-o", "StrictHostKeyChecking=accept-new", "%s@%s" % (c["user"], c["host"]), "status"],
                           capture_output=True, text=True, timeout=20)
    if check.returncode == 0 and "---" in check.stdout:
        print("Key works: the daemon can read the router's routes.")
    else:
        sys.exit("Installed, but the key login failed: %s" % (check.stderr.strip() or check.stdout.strip()))


if __name__ == "__main__":
    _main(sys.argv)
