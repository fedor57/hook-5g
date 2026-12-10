"""Paths, settings (config/settings.json) and secrets (.env).

config/settings.json      site settings: server, work hours, modems. Not committed.
config/strategy.<id>.json strategy rules per modem. Not committed.
config/*.example.json     committed templates; copied on first start if the real file is missing.
.env                      secrets only: MODEM_<ID>_PASSWORD=... Not committed.
"""
import json
import os
import re

from . import traffic
from .drivers import LEGACY_DRIVERS, MODELS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")
CONFIG = os.path.join(ROOT, "config")
STATIC = os.path.join(ROOT, "static")
TEMPLATES = os.path.join(ROOT, "templates")
SETTINGS = os.path.join(CONFIG, "settings.json")
SETTINGS_EXAMPLE = os.path.join(CONFIG, "settings.example.json")
STRATEGY_EXAMPLE = os.path.join(CONFIG, "strategy.example.json")

DEFAULTS = {
    "server": {"bind_ip": "127.0.0.1", "port": 8089, "local_port": 8089, "run_as_user": "", "hostnames": []},
    "work_hours": "Mon-Fri 09:00-19:00",
    "speed_test": {"dl_url": "https://speed.cloudflare.com/__down?bytes=%d",
                   "ul_url": "https://speed.cloudflare.com/__up"},
    "modems": [],
    "router": {},
}
MODEM_DEFAULTS = {"enabled": True, "name": "", "side": "", "azimuth": None, "model": "", "base_url": "",
                  "username": "admin", "password_env": "",
                  "ping": {"via": "host", "targets": ["1.1.1.1", "8.8.8.8"], "source_ip": "", "expect_hop": ""},
                  "traffic": {}}


def load_env(path=None):
    path = path or os.path.join(ROOT, ".env")
    env = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_settings(path=SETTINGS):
    if not os.path.exists(path):
        raise SystemExit("missing %s: copy %s and edit it" % (path, os.path.basename(SETTINGS_EXAMPLE)))
    with open(path) as f:
        user = json.load(f)
    s = {k: (dict(v, **user.get(k, {})) if isinstance(v, dict) else user.get(k, v)) for k, v in DEFAULTS.items()}
    modems, seen = [], set()
    for m in user.get("modems", []):
        m = dict(MODEM_DEFAULTS, **m)
        m["ping"] = dict(MODEM_DEFAULTS["ping"], **m.get("ping", {}))
        try:
            m["traffic"] = traffic.config(m.get("traffic"))
        except (TypeError, ValueError) as e:
            raise SystemExit("settings: modem %s: %s" % (m.get("id"), e))
        if not re.fullmatch(r"[a-z0-9_]+", m.get("id", "")) or m["id"] in seen:
            raise SystemExit("settings: each modem needs a unique id of a-z, 0-9, _ (got %r)" % m.get("id"))
        if not m["base_url"]:
            raise SystemExit("settings: modem %s has no base_url" % m["id"])
        seen.add(m["id"])
        if not m["enabled"]:
            continue    # kept in the file (its data/ and strategy stay), not polled
        m["model"] = m["model"] or LEGACY_DRIVERS.get(m.pop("driver", ""), "") or "MC889"
        if m["model"] not in MODELS:
            raise SystemExit("settings: modem %s has unknown model %r (known: %s)"
                             % (m["id"], m["model"], ", ".join(MODELS)))
        m["name"] = m["name"] or m["id"]
        m["password_env"] = m["password_env"] or "MODEM_%s_PASSWORD" % m["id"].upper()
        m["host"] = re.sub(r"^\w+://", "", m["base_url"]).split("/")[0].split(":")[0]
        m["ping"]["expect_hop"] = m["ping"]["expect_hop"] or m["host"]
        clash = [o["id"] for o in modems if o["host"] == m["host"]]
        if clash:
            raise SystemExit("settings: modems %s and %s both use %s; disable one (\"enabled\": false)"
                             % (clash[0], m["id"], m["host"]))
        modems.append(m)
    if not modems:
        raise SystemExit("settings: no enabled modems configured")
    s["modems"] = modems
    return s


def strategy_path(modem_id):
    return os.path.join(CONFIG, "strategy.%s.json" % modem_id)
