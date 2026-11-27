"""Device pairing for LAN clients.

On the Mac (loopback only) /devices issues a one-time 6-digit code, valid 5 minutes,
max 5 wrong tries. A device that enters it at /pair gets a random 256-bit token in a
1-year HttpOnly cookie. Only the token's SHA-256 is stored, in data/devices.json.
"""
import hashlib
import json
import os
import secrets
import threading
import time
from datetime import datetime

CODE_TTL_S = 300
CODE_MAX_FAILS = 5
COOKIE = "zt"
COOKIE_MAX_AGE = 365 * 86400


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Devices:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.code = None
        self.devices = []
        try:
            with open(path) as f:
                self.devices = json.load(f)
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.devices, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def new_code(self):
        with self.lock:
            self.code = {"code": "%06d" % secrets.randbelow(10 ** 6),
                         "expires": time.time() + CODE_TTL_S, "fails": 0}
            return {"code": self.code["code"], "expires_in": CODE_TTL_S}

    def code_status(self):
        with self.lock:
            c = self.code
            if not c or time.time() > c["expires"]:
                return None
            return {"code": c["code"], "expires_in": int(c["expires"] - time.time()),
                    "tries_left": CODE_MAX_FAILS - c["fails"]}

    def pair(self, code, name, ip, ua):
        """Returns a new device token, or raises ValueError."""
        with self.lock:
            c = self.code
            if not c or time.time() > c["expires"]:
                self.code = None
                raise ValueError("no valid pairing code; create one on the Mac at /devices")
            if not secrets.compare_digest(str(code).strip(), c["code"]):
                c["fails"] += 1
                if c["fails"] >= CODE_MAX_FAILS:
                    self.code = None
                    raise ValueError("wrong code; too many tries, the code is now void")
                raise ValueError("wrong code (%d tries left)" % (CODE_MAX_FAILS - c["fails"]))
            self.code = None
            token = secrets.token_urlsafe(32)
            dev = {"id": secrets.token_hex(4), "name": (name or "device").strip()[:40],
                   "hash": _h(token), "created": _now_iso(), "last_seen": _now_iso(),
                   "last_ip": ip, "ua": (ua or "")[:200], "renewed": time.time()}
            self.devices.append(dev)
            self._save()
            return token, dev

    def check(self, token, ip):
        """Returns (device, renew_cookie) for a valid token, else (None, False)."""
        if not token:
            return None, False
        h = _h(token)
        with self.lock:
            for d in self.devices:
                if secrets.compare_digest(d["hash"], h):
                    renew = time.time() - d.get("renewed", 0) > 86400
                    changed = renew or d.get("last_ip") != ip or \
                        time.time() - d.get("_seen_ts", 0) > 300
                    d["_seen_ts"] = time.time()
                    if changed:
                        d["last_seen"], d["last_ip"] = _now_iso(), ip
                        if renew:
                            d["renewed"] = time.time()
                        self._save()
                    return d, renew
        return None, False

    def list(self):
        with self.lock:
            return [{k: d.get(k) for k in ("id", "name", "created", "last_seen", "last_ip", "ua")}
                    for d in self.devices]

    def revoke(self, dev_id):
        with self.lock:
            before = len(self.devices)
            self.devices = [d for d in self.devices if d["id"] != dev_id]
            if len(self.devices) != before:
                self._save()
                return True
            return False


def cookie_header(token, max_age=COOKIE_MAX_AGE):
    return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (COOKIE, token, max_age)
