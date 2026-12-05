"""Daytime stability report from the per-day CSV files."""
import csv
import os
import re
from datetime import date, datetime, timedelta

from .drivers.base import AUTO_MODES
from .lte import fnum

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
SINR_LOW = -5.0
LOSS_BAD = 5.0
OUTAGE_S = 10


def parse_work_hours(s):
    """'Mon-Fri 09:00-19:00' -> (weekday set, start minute, end minute)."""
    m = re.match(r"\s*(\w{3})(?:-(\w{3}))?\s+(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})\s*$", s or "")
    if not m or m.group(1).lower() not in DAYS or (m.group(2) and m.group(2).lower() not in DAYS):
        raise ValueError("WORK_HOURS must look like 'Mon-Fri 09:00-19:00'")
    a = DAYS[m.group(1).lower()]
    b = DAYS[m.group(2).lower()] if m.group(2) else a
    days = {d % 7 for d in range(a, b + 1 if b >= a else b + 8)}
    return days, int(m.group(3)) * 60 + int(m.group(4)), int(m.group(5)) * 60 + int(m.group(6))


def in_work(dt, wh):
    days, start, end = wh
    mins = dt.hour * 60 + dt.minute
    return dt.weekday() in days and start <= mins < end


def _pct(v, p):
    if not v:
        return None
    v = sorted(v)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))]


_cache = {}   # path -> (size, per-file aggregate); finished days are parsed once


def _file_stats(path, wh):
    """Per hour of day: ping values, loss values, SINR counts, PCC changes, 5G detaches; plus a work-hours summary."""
    size = os.path.getsize(path)
    hit = _cache.get(path)
    if hit and hit[0] == size and hit[1] == wh:
        return hit[2]
    hours = [{"n": 0, "ping": [], "loss": [], "sinr_n": 0, "sinr_low": 0, "pcc": 0, "nr_det": 0} for _ in range(24)]
    work = {"n": 0, "loss_bad": 0, "pcc": 0, "nr_det": 0, "ping": [], "day": None, "outages": 0}
    modes = {"auto": 0, "lte": 0}
    out_start = out_last = None      # current outage (100 % loss or no connection)
    prev = None
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                dt = datetime.fromisoformat(r["ts"]).astimezone()
            except (KeyError, ValueError):
                continue
            h = hours[dt.hour]
            w = in_work(dt, wh)
            work["day"] = work["day"] or dt.date().isoformat()
            h["n"] += 1
            ping, loss, sinr = fnum(r.get("ping_avg")), fnum(r.get("loss")), fnum(r.get("sinr"))
            if ping is not None:
                h["ping"].append(ping)
            if loss is not None:
                h["loss"].append(loss)
            if sinr is not None:
                h["sinr_n"] += 1
                h["sinr_low"] += sinr < SINR_LOW
            pcc_change = nr_detach = False
            if prev is not None:
                pcc, ppcc = (r["earfcn"], r["pci"]), (prev["earfcn"], prev["pci"])
                pcc_change = pcc != ppcc and all(pcc) and all(ppcc)
                nr_detach = bool(prev["nr_rsrp"]) and not r["nr_rsrp"] and r["ppp_status"] == "ppp_connected"
            h["pcc"] += pcc_change
            h["nr_det"] += nr_detach
            if w:
                work["n"] += 1
                work["loss_bad"] += loss is not None and loss > LOSS_BAD
                work["pcc"] += pcc_change
                work["nr_det"] += nr_detach
                if ping is not None:
                    work["ping"].append(ping)
            m = r.get("mode")
            if m in AUTO_MODES:
                modes["auto"] += 1
            elif m == "Only_LTE":
                modes["lte"] += 1
            down = (loss is not None and loss >= 100) or r.get("ppp_status") != "ppp_connected"
            t = dt.timestamp()
            if down:
                if out_start is None or t - out_last > 30:
                    out_start = t
                    out_counted = False
                out_last = t
                # an outage counts once it spans > 10 s (samples are 5 s apart, so add one interval)
                if w and not out_counted and out_last - out_start + 5 > OUTAGE_S:
                    work["outages"] += 1
                    out_counted = True
            prev = r
    out = {"hours": hours, "work": work, "modes": modes}
    _cache[path] = (size, wh, out)
    return out


def stability(data_dir, wh, days=7, poll_s=5, actions=None):
    """actions: {date: {"actions": n, "reboots": n}} from the strategy's events."""
    today = date.today()
    files = [(d, os.path.join(data_dir, d.isoformat() + ".csv"))
             for d in (today - timedelta(days=i) for i in range(days - 1, -1, -1))]
    files = [(d, p) for d, p in files if os.path.exists(p)]
    agg = [{"n": 0, "ping": [], "loss": [], "sinr_n": 0, "sinr_low": 0, "pcc": 0, "nr_det": 0, "days": 0}
           for _ in range(24)]
    daily, by_date = [], {}
    for d, p in files:
        st = _file_stats(p, wh)
        by_date[d] = st
        for i, h in enumerate(st["hours"]):
            a = agg[i]
            if h["n"]:
                a["days"] += 1
            for k in ("n", "sinr_n", "sinr_low", "pcc", "nr_det"):
                a[k] += h[k]
            a["ping"] += h["ping"]
            a["loss"] += h["loss"]
        w = st["work"]
        md = st["modes"]
        mt = (md["auto"] + md["lte"]) or 1
        a = (actions or {}).get(d.isoformat(), {})
        daily.append({"date": d.isoformat(), "workday": d.weekday() in wh[0], "samples": w["n"],
                      "loss_bad_min": round(w["loss_bad"] * poll_s / 60), "pcc_changes": w["pcc"],
                      "nr_detaches": w["nr_det"], "ping_p95": _pct(w["ping"], 95), "outages": w["outages"],
                      "auto_pct": round(100.0 * md["auto"] / mt), "lte_pct": round(100.0 * md["lte"] / mt),
                      "actions": a.get("actions", 0), "reboots": a.get("reboots", 0)})
    hours = []
    for i, a in enumerate(agg):
        dd = a["days"] or 1
        hours.append({
            "hour": i, "work": i * 60 >= wh[1] - 59 and i * 60 < wh[2], "samples": a["n"], "days": a["days"],
            "ping_p50": _pct(a["ping"], 50), "ping_p95": _pct(a["ping"], 95),
            "loss": round(sum(a["loss"]) / len(a["loss"]), 2) if a["loss"] else None,
            "sinr_low_pct": round(100.0 * a["sinr_low"] / a["sinr_n"], 1) if a["sinr_n"] else None,
            "pcc_per_day": round(a["pcc"] / dd, 1) if a["n"] else None,
            "nr_det_per_day": round(a["nr_det"] / dd, 1) if a["n"] else None,
        })
    # sliding window: the last 24 clock hours, newest (the current, unfinished hour) first
    now = datetime.now()
    last24 = []
    for k in range(24):
        t = now - timedelta(hours=k)
        st = by_date.get(t.date())
        h = st["hours"][t.hour] if st else None
        row = {"date": t.date().isoformat(), "hour": t.hour, "current": k == 0, "work": in_work(t, wh),
               "samples": h["n"] if h else 0}
        if h and h["n"]:
            row.update({
                "ping_p50": _pct(h["ping"], 50), "ping_p95": _pct(h["ping"], 95),
                "loss": round(sum(h["loss"]) / len(h["loss"]), 2) if h["loss"] else None,
                "sinr_low_pct": round(100.0 * h["sinr_low"] / h["sinr_n"], 1) if h["sinr_n"] else None,
                "pcc": h["pcc"], "nr_det": h["nr_det"]})
        last24.append(row)
    return {"days": [d.isoformat() for d, _ in files], "hours": hours, "last24": last24, "daily": daily[::-1],
            "sinr_low": SINR_LOW, "loss_bad": LOSS_BAD, "outage_s": OUTAGE_S}
