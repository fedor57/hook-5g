"""Daemon entry point: load settings, start one Modem per configured modem, serve the web UI."""
import glob
import ipaddress
import logging
import logging.handlers
import os
import shutil
import sys
import threading

from .access import Devices
from .config import DATA, LOGS, load_env, load_settings
from .modem import Modem
from . import router as router_mod
from .report import parse_work_hours
from .util import EventLog
from .web import Handler, Server

log = logging.getLogger("hook5g")
access = logging.getLogger("hook5g.access")

# files of the single-modem layout (everything directly in data/) that now belong to a modem
LEGACY_DATA = ("????-??-??.csv", "????-??-??.csv.bak", "????-??-??-ngbr.jsonl", "survey-*.csv",
               "cells.json", "state.json", "strategy-state.json", "events.jsonl")


class App:
    def __init__(self, settings, env):
        self.settings = settings
        self.work_hours = settings["_work_hours"]
        self.event = EventLog(os.path.join(DATA, "events.jsonl"))
        self.devices = Devices(os.path.join(DATA, "devices.json"))
        self.modems = {}
        for i, mc in enumerate(settings["modems"]):
            pw = env.get(mc["password_env"]) or (env.get("password", "") if i == 0 else "")
            if not pw:
                log.warning("[%s] no password in .env (%s): read-only until it is set", mc["id"], mc["password_env"])
            self.modems[mc["id"]] = Modem(mc, settings, pw)
        self.router = None
        rc = router_mod.config(settings.get("router"))
        if rc["enabled"]:
            self.router = router_mod.Router(rc, DATA, self.modems)

    def meta(self):
        return {"work_hours": self.settings["work_hours"], "hostnames": self.settings["server"]["hostnames"],
                "modems": [{"id": m.id, "name": m.name, "side": m.cfg["side"], "azimuth": m.cfg["azimuth"],
                            "model": m.drv.model} for m in self.modems.values()],
                "router": {"name": self.router.cfg["name"]} if self.router else None}


def migrate_legacy_data(first_id):
    """Move a single-modem data/ layout into data/<first modem>/. Runs before any writer starts."""
    if not glob.glob(os.path.join(DATA, "????-??-??.csv")):
        return      # already migrated (data/events.jsonl is now the daemon-wide log)
    moved = 0
    dst = os.path.join(DATA, first_id)
    for pat in LEGACY_DATA:
        for p in glob.glob(os.path.join(DATA, pat)):
            os.makedirs(dst, exist_ok=True)
            target = os.path.join(dst, os.path.basename(p))
            if os.path.exists(target):
                log.warning("migration: %s already exists, leaving %s in place", target, p)
                continue
            shutil.move(p, target)
            moved += 1
    if moved:
        log.info("migration: moved %d files from data/ to data/%s/", moved, first_id)


def drop_privileges(user):
    if os.geteuid() != 0 or not user:
        return
    import pwd
    pw = pwd.getpwnam(user)
    os.initgroups(pw.pw_name, pw.pw_gid)
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)
    os.environ.update(HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name)
    log.info("dropped privileges to %s", user)


def setup_logging():
    os.makedirs(LOGS, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(os.path.join(LOGS, "monitor.log"), maxBytes=5_000_000, backupCount=3)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    if sys.stderr.isatty():
        log.addHandler(logging.StreamHandler(sys.stderr))
    log.setLevel(logging.INFO)
    ah = logging.handlers.RotatingFileHandler(os.path.join(LOGS, "access.log"), maxBytes=5_000_000, backupCount=3)
    ah.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    access.addHandler(ah)
    access.propagate = False
    access.setLevel(logging.INFO)


def main():
    os.makedirs(DATA, exist_ok=True)
    setup_logging()
    settings = load_settings()
    settings["_work_hours"] = parse_work_hours(settings["work_hours"])
    srv = settings["server"]
    # bind everything before dropping root, if any
    binds = [(srv["bind_ip"], int(srv["port"]))]
    ip = ipaddress.ip_address(srv["bind_ip"])
    if not ip.is_loopback and not ip.is_unspecified:
        binds.append(("127.0.0.1", int(srv["local_port"])))   # Mac-only access for /devices and pairing codes
    servers = [Server(b, Handler) for b in binds]
    drop_privileges(srv["run_as_user"])
    if os.geteuid() == 0:
        log.warning("running as root; set server.run_as_user in config/settings.json")
    migrate_legacy_data(settings["modems"][0]["id"])
    app = App(settings, load_env())
    Handler.app = app
    app.event("daemon_start", bind=" ".join("%s:%d" % b for b in binds), modems=list(app.modems))
    for m in app.modems.values():
        m.event("strategy_start", phase=m.strategy.cfg["phase"], state=m.strategy.eng.s["state"])
        m.start()
    if app.router:
        app.router.start()
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    log.info("serving on %s", " ".join("http://%s:%d" % b for b in binds))
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
