"""Small shared helpers: time, JSONL event logs, ping/path checks and throughput tests through a given source IP."""
import json
import logging
import os
import platform
import re
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("hook5g")


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def append_jsonl(path, obj):
    with open(path, "a") as f:
        f.write(json.dumps(obj, separators=(",", ":")) + "\n")


def pctl(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))] if v else None


def downsample(rows, n):
    """History tuples (t, sinr, rsrq, rsrp, ping, loss, pcc, nr_sinr) averaged into at most n buckets; loss is the max."""
    if len(rows) <= n:
        return rows
    size = len(rows) / n
    out = []
    for i in range(n):
        chunk = rows[int(i * size):int((i + 1) * size)]
        if not chunk:
            continue
        def avg(j):
            v = [r[j] for r in chunk if r[j] is not None]
            return round(sum(v) / len(v), 2) if v else None
        def mx(j):
            v = [r[j] for r in chunk if r[j] is not None]
            return max(v) if v else None
        out.append((chunk[len(chunk) // 2][0], avg(1), avg(2), avg(3), avg(4), mx(5), chunk[-1][6], avg(7)))
    return out


class EventLog:
    """events.jsonl writer/reader; `prefix` tags the log lines (modem id)."""

    def __init__(self, path, prefix=""):
        self.path = path
        self.prefix = prefix

    def __call__(self, kind, **kw):
        ev = {"ts": now_iso(), "type": kind}
        ev.update(kw)
        append_jsonl(self.path, ev)
        log.info("%sevent %s %s", self.prefix and "[%s] " % self.prefix, kind, json.dumps(kw)[:300])
        return ev

    def read(self, n=200, since=0):
        if not os.path.exists(self.path):
            return []
        with open(self.path) as f:
            lines = deque(f, maxlen=max(n, 5000) if since else n)
        out = []
        for ln in lines:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if since and datetime.fromisoformat(ev["ts"]).timestamp() < since:
                continue
            out.append(ev)
        return out[-n:]


# --- measurement path ---------------------------------------------------------
def ping(host, source_ip=""):
    """3 pings. source_ip pins the measurement to one modem when the router policy-routes by source."""
    cmd = ["ping", "-n", "-c", "3", "-i", "0.5"]
    cmd += ["-t", "4"] if platform.system() == "Darwin" else ["-w", "4"]
    if source_ip:
        cmd += ["-S", source_ip]
    try:
        out = subprocess.run(cmd + [host], capture_output=True, text=True, timeout=8).stdout
    except subprocess.TimeoutExpired:
        return {"sent": 3, "recv": 0, "avg": None, "max": None}
    return parse_ping(out)


def parse_ping(out, sent_default=3):
    """Summary of a ping run's text output (macOS, Linux or busybox): sent, received, avg and max ms."""
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", out)
    sent, recv = (int(m.group(1)), int(m.group(2))) if m else (sent_default, 0)
    # duplicate replies are counted as received ("+1 duplicates"), which made loss negative
    d = re.search(r"\+(\d+) duplicates", out)
    recv = max(0, min(sent, recv - (int(d.group(1)) if d else 0)))
    m = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)", out)
    return {"sent": sent, "recv": recv,
            "avg": float(m.group(1)) if m else None, "max": float(m.group(2)) if m else None}


def path_hop(target, source_ip="", hop=2):
    """Which router hop the packets towards `target` leave through: a ping with TTL=hop is answered with
    "Time to live exceeded" by that hop. With the Mac behind the router, hop 2 is the LAN address of the
    modem in use. (macOS traceroute -s refuses alias addresses; ping -S accepts them.) None if unseen."""
    cmd = ["ping", "-n", "-c", "1", "-m", str(hop)]
    cmd += ["-t", "3"] if platform.system() == "Darwin" else ["-W", "3"]
    if source_ip:
        cmd += ["-S", source_ip]
    try:
        out = subprocess.run(cmd + [target], capture_output=True, text=True, timeout=6).stdout
    except subprocess.TimeoutExpired:
        return None
    m = re.search(r"from (\d+\.\d+\.\d+\.\d+): Time to live exceeded", out)
    return m.group(1) if m else None


class _SourceAdapter(HTTPAdapter):
    def __init__(self, source_ip, **kw):
        self.source_ip = source_ip
        super().__init__(**kw)

    def init_poolmanager(self, *a, **kw):
        kw["source_address"] = (self.source_ip, 0)
        return super().init_poolmanager(*a, **kw)


def speed_test(dl_url, ul_url, dl_bytes, ul_bytes, source_ip=""):
    """Short throughput test. Rates are timed from the first byte (DL) / over the whole POST (UL)."""
    s = requests.Session()
    if source_ip:
        s.mount("http://", _SourceAdapter(source_ip))
        s.mount("https://", _SourceAdapter(source_ip))
    out = {}
    if dl_bytes:
        try:
            t0 = time.time()
            n, t1 = 0, None
            with s.get(dl_url % dl_bytes, stream=True, timeout=15) as r:
                r.raise_for_status()
                for chunk in r.iter_content(65536):
                    t1 = t1 or time.time()
                    n += len(chunk)
                    if time.time() - t0 > 40:
                        break
            out["dl_mbps"] = round(n * 8 / 1e6 / max(0.001, time.time() - t1), 1) if t1 else None
        except requests.RequestException as e:
            out["dl_error"] = str(e)[:150]
    if ul_bytes:
        try:
            t0 = time.time()
            s.post(ul_url, data=b"\0" * ul_bytes, timeout=40).raise_for_status()
            out["ul_mbps"] = round(ul_bytes * 8 / 1e6 / (time.time() - t0), 1)
        except requests.RequestException as e:
            out["ul_error"] = str(e)[:150]
    return out


def notify(title, body, url):
    """Push to ntfy if a URL is configured. Runs in the background; failures are only logged."""
    if not url:
        return
    def send():
        try:
            requests.post(url, data=body.encode(), headers={"Title": title, "Tags": "satellite"}, timeout=10)
        except requests.RequestException as e:
            log.warning("notify failed: %s", e)
    threading.Thread(target=send, daemon=True).start()
