"""Data usage per modem, measured from the modem's own byte counters but accounted here.

The counters are fields of the poller's normal status read (same request, same modem session); one
sample a minute is kept. The modem's own month is not trusted: it resets on its own schedule, loses data on a factory reset and
knows nothing about the plan's period. Instead every poll records all three counter families the ZTE
firmware keeps, and the usage is derived from how they *increase* between samples:

    rt   realtime_rx/tx_bytes, realtime_time   since the current data session (resets on reconnect/reboot)
    mon  monthly_rx/tx_bytes                   the modem's own month (resets on traffic_clear_date)
    tot  total_rx/tx_bytes                     lifetime of the modem's counters

Between two samples a and b (see delta()):
    - normal case, session continues and the samples are close: the rt increase;
    - a reset or a gap (daemon down, modem unreachable): the largest plausible increase among rt (or, for a
      session that began within the gap, its whole count), tot and mon. Each is a lower bound of what moved;
    - a decrease is never counted; an increase faster than MAX_BPS is a glitch (e.g. a 32-bit wrap) and is
      dropped. Nothing is ever reset on the modem.

Files under data/<modem>/traffic/:
    raw-YYYY-MM-DD.csv   every sample's counters: lets the ledger be rebuilt with new rules (rebuild())
    ledger-YYYY-MM.csv   increments: one line per minute, plus one line per gap spanning its whole length
    state.json           the last sample and the open minute, so a restart continues without loss
Usage over any range (a billing period, a day, an hour) is summed from the ledger; an interval that
crosses a boundary is split in proportion to time.
"""
import calendar
import csv
import glob
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta

log = logging.getLogger("hook5g")

GAP_S = 180                 # samples (one a minute) further apart than this bound a gap
MAX_BPS = 3e9               # faster than any modem here: a counter glitch
SLACK_B = 2_000_000         # tolerance on top of MAX_BPS for very short intervals
RT_START_SLACK_S = 30       # a session that started within the interval (plus this) counts whole
HOLD_DROPS = 3              # samples with lower counters compared against the last good one before adopting them
GB = 1e9                    # operators count decimal gigabytes

KEYS = ("rt_rx", "rt_tx", "rt_time", "mon_rx", "mon_tx", "tot_rx", "tot_tx", "clear_day")
RAW_COLS = ["ts", "t"] + list(KEYS)
LEDGER_COLS = ["ts", "secs", "rx", "tx", "lost_s", "how"]
# soft_gb: where to start limiting this link; limit_gb: the plan's (fair-use) cap. 0 = none.
DEFAULTS = {"soft_gb": 0, "limit_gb": 0, "period": "monthly", "start_day": 1, "length_days": 30, "anchor": "",
            "count": "both", "opening": True, "rolling_days": 30}


def config(raw):
    """Per-modem "traffic" settings with defaults; raises ValueError on a bad one."""
    c = dict(DEFAULTS, **(raw or {}))
    if c["period"] not in ("monthly", "days"):
        raise ValueError("traffic.period must be monthly or days")
    if not 1 <= int(c["start_day"]) <= 31:
        raise ValueError("traffic.start_day must be 1-31")
    if c["period"] == "days":
        if int(c["length_days"]) < 1:
            raise ValueError("traffic.length_days must be at least 1")
        date.fromisoformat(c["anchor"])     # the first day of any one period
    if c["count"] not in ("both", "rx"):
        raise ValueError("traffic.count must be both or rx")
    c["limit_gb"] = float(c["limit_gb"] or 0)
    c["soft_gb"] = float(c["soft_gb"] or 0)
    c["rolling_days"] = int(c["rolling_days"] or 0)
    if c["soft_gb"] and c["limit_gb"] and c["soft_gb"] > c["limit_gb"]:
        raise ValueError("traffic.soft_gb must not exceed limit_gb")
    return c


def levels(cfg):
    """Alert levels in ascending order: (key, bytes, message)."""
    out = []
    if cfg["soft_gb"]:
        out += [("soft80", 0.8 * cfg["soft_gb"] * GB, "80 %% of the %g GB soft limit" % cfg["soft_gb"]),
                ("soft", cfg["soft_gb"] * GB, "soft limit %g GB reached: start limiting this link" % cfg["soft_gb"])]
    if cfg["limit_gb"]:
        out += [("hard90", 0.9 * cfg["limit_gb"] * GB, "90 %% of the %g GB cap" % cfg["limit_gb"]),
                ("hard", cfg["limit_gb"] * GB, "%g GB cap reached" % cfg["limit_gb"])]
    return sorted(out, key=lambda x: x[1])


# --- the counting rule ---------------------------------------------------------
def _num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def counters(r):
    """Driver response -> counter sample (None where the modem gave nothing usable)."""
    return {"rt_rx": _num(r.get("realtime_rx_bytes")), "rt_tx": _num(r.get("realtime_tx_bytes")),
            "rt_time": _num(r.get("realtime_time")),
            "mon_rx": _num(r.get("monthly_rx_bytes")), "mon_tx": _num(r.get("monthly_tx_bytes")),
            "tot_rx": _num(r.get("total_rx_bytes")), "tot_tx": _num(r.get("total_tx_bytes")),
            "clear_day": _num(r.get("traffic_clear_date"))}


def _inc(a, b, fam):
    kr, kt = fam + "_rx", fam + "_tx"
    if None in (a.get(kr), a.get(kt), b.get(kr), b.get(kt)):
        return None
    rx, tx = b[kr] - a[kr], b[kt] - a[kt]
    return (rx, tx) if rx >= 0 and tx >= 0 else None


def delta(a, b, max_bps=MAX_BPS):
    """Bytes moved between counter samples a and b (dicts with "t" and KEYS): (rx, tx, how).
    how: "rt" (normal), "gap:<family>" or "reset:<family>" (the family used), "jump" (every candidate
    implausibly large: dropped), "drop" (every counter went down), "none" (no counter usable)."""
    dt = b["t"] - a["t"]
    cap = max_bps / 8 * max(dt, 1) + SLACK_B
    ok = lambda d: d is not None and d[0] <= cap and d[1] <= cap
    rt = _inc(a, b, "rt")
    cont = rt is not None and (a.get("rt_time") is None or b.get("rt_time") is None or b["rt_time"] >= a["rt_time"])
    if cont and dt <= GAP_S and ok(rt):
        return rt[0], rt[1], "rt"
    cands = {}
    if cont:
        cands["rt"] = rt
    elif None not in (b.get("rt_rx"), b.get("rt_tx"), b.get("rt_time")) and b["rt_time"] <= dt + RT_START_SLACK_S:
        cands["rt"] = (b["rt_rx"], b["rt_tx"])      # the new session began within the interval
    for fam in ("tot", "mon"):
        d = _inc(a, b, fam)
        if d is not None:
            cands[fam] = d
    good = {k: d for k, d in cands.items() if ok(d)}
    if not good:
        if cands:
            return 0, 0, "jump"
        return 0, 0, "drop" if usable(a) and usable(b) else "none"
    k = max(good, key=lambda k: sum(good[k]))
    return good[k][0], good[k][1], ("gap:" if dt > GAP_S else "reset:") + k


def usable(c):
    """A sample is worth keeping when at least one counter family is complete."""
    return any(c.get(f + "_rx") is not None and c.get(f + "_tx") is not None for f in ("rt", "mon", "tot"))


# --- periods ---------------------------------------------------------------------
def _midnight(d):
    return datetime.combine(d, datetime.min.time()).astimezone()


def _add_month(y, m, n):
    m += n
    return y + (m - 1) // 12, (m - 1) % 12 + 1


def period_bounds(cfg, when):
    """(start, end) local datetimes of the billing period that contains `when`."""
    d = when.date()
    if cfg["period"] == "days":
        anchor, n = date.fromisoformat(cfg["anchor"]), int(cfg["length_days"])
        start = anchor + timedelta(days=(d - anchor).days // n * n)
        return _midnight(start), _midnight(start + timedelta(days=n))
    sd = int(cfg["start_day"])
    on = lambda y, m: date(y, m, min(sd, calendar.monthrange(y, m)[1]))
    start = on(d.year, d.month)
    if d < start:
        start = on(*_add_month(d.year, d.month, -1))
    return _midnight(start), _midnight(on(*_add_month(start.year, start.month, 1)))


# --- the meter -------------------------------------------------------------------
class Meter:
    """Counts one modem's traffic. observe() from the poller; summary() for the UI (any thread)."""

    def __init__(self, modem_dir, cfg=None, on_event=None, write_raw=True):
        self.write_raw = write_raw
        self.dir = os.path.join(modem_dir, "traffic")
        os.makedirs(self.dir, exist_ok=True)
        self.cfg = config(cfg)
        self.on_event = on_event or (lambda kind, **kw: None)
        self.lock = threading.Lock()
        self.hours = {}         # hour epoch -> [rx, tx, covered_s, lost_s]
        self.state = {"last": None, "bucket": None, "opened": False, "alerts": {}, "held": 0}
        self.device = {}        # latest counters, for comparison in the UI
        self._load()

    # --- persistence ---
    def _state_path(self):
        return os.path.join(self.dir, "state.json")

    def _save_state(self):
        tmp = self._state_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self._state_path())

    def _load(self):
        try:
            with open(self._state_path()) as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass
        last_line = None
        for p in sorted(glob.glob(os.path.join(self.dir, "ledger-????-??.csv"))):
            for row in _read_ledger(p):
                self._spread(*row)
                last_line = row
        # a crash between writing a ledger line and saving the state: never count the same bytes twice
        b, last = self.state.get("bucket"), self.state.get("last")
        if b and last_line and abs(last_line[0] - b["m"]) < 1 and last_line[5] != "opening" \
                and not last_line[5].startswith("gap"):
            self.state["bucket"] = None
        if last and last_line and last_line[5].startswith("gap") and last_line[0] + last_line[1] > last["t"] + 2:
            log.warning("traffic: %s: ledger is ahead of state.json; restarting from the next sample", self.dir)
            self.state["last"] = None

    def _write_line(self, start, secs, rx, tx, lost_s, how):
        p = os.path.join(self.dir, "ledger-%s.csv" % datetime.fromtimestamp(start).strftime("%Y-%m"))
        new = not os.path.exists(p)
        with open(p, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(LEDGER_COLS)
            w.writerow([datetime.fromtimestamp(int(start)).astimezone().isoformat(timespec="seconds"),
                        int(round(secs)), rx, tx, int(round(lost_s)), how])
        self._spread(int(start), int(round(secs)), rx, tx, lost_s, how)

    def _write_raw(self, s):
        p = os.path.join(self.dir, "raw-%s.csv" % datetime.fromtimestamp(s["t"]).strftime("%Y-%m-%d"))
        new = not os.path.exists(p)
        with open(p, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=RAW_COLS)
            if new:
                w.writeheader()
            w.writerow(dict({k: "" if s.get(k) is None else s[k] for k in KEYS},
                            ts=datetime.fromtimestamp(s["t"]).astimezone().isoformat(timespec="seconds"),
                            t=round(s["t"], 1)))

    # --- accounting ---
    def _spread(self, start, secs, rx, tx, lost_s, how):
        """Add one ledger interval to the hourly totals, split in proportion to time."""
        secs = max(1, secs)
        t, end = start, start + secs
        while t < end:
            h = int(t // 3600 * 3600)
            part = min(end, h + 3600) - t
            f = part / secs
            b = self.hours.setdefault(h, [0.0, 0.0, 0.0, 0.0])
            b[0] += rx * f
            b[1] += tx * f
            b[2] += part if how != "opening" else 0
            b[3] += lost_s * f
            t += part

    def observe(self, c, t=None):
        """One poll's counters (from counters()). Samples without any usable counter are ignored."""
        if not usable(c):
            return
        s = dict(c, t=t or time.time())
        with self.lock:
            self.device = dict(s)
            if self.write_raw:
                self._write_raw(s)
            a, st = self.state["last"], self.state
            if a is None:
                self._open(s)
            elif s["t"] > a["t"]:
                rx, tx, how = delta(a, s)
                dt = s["t"] - a["t"]
                if how == "drop" and st.get("held", 0) < HOLD_DROPS:
                    # a blip, or a real reset? keep comparing against the last good sample for a while
                    st["held"] = st.get("held", 0) + 1
                    self._save_state()
                    return
                st["held"] = 0
                if how in ("jump", "drop", "none") or how.startswith("gap"):
                    self._flush()
                    self._write_line(a["t"], dt, rx, tx, dt if how in ("jump", "drop", "none") else 0, how)
                    if how != "gap:rt":
                        self.on_event("traffic_" + how.split(":")[0], secs=round(dt), how=how,
                                      mb=round((rx + tx) / 1e6, 1))
                else:
                    m = int(s["t"] // 60 * 60)
                    if st["bucket"] and st["bucket"]["m"] != m:
                        self._flush()
                    b = st["bucket"] or {"m": m, "rx": 0, "tx": 0, "n": 0, "how": []}
                    b["rx"] += rx
                    b["tx"] += tx
                    b["n"] += 1
                    if how != "rt" and how not in b["how"]:
                        b["how"].append(how)
                    st["bucket"] = b
            # else: the clock went back; take the new sample as the reference
            st["last"] = s
            self._save_state()
            alert = self._check_alerts()
        if alert:
            self.on_event("traffic_threshold", **alert)

    def _flush(self):
        b = self.state["bucket"]
        if b:
            self._write_line(b["m"], 60, b["rx"], b["tx"], 0, "+".join(b["how"]) or "rt")
            self.state["bucket"] = None

    def _open(self, s):
        """First sample ever: the modem's own month so far becomes an opening line, spread evenly from
        the start of that month, so a period that began before tracking still counts it."""
        if self.state.get("opened") or not self.cfg["opening"]:
            return
        self.state["opened"] = True
        if s.get("mon_rx") is None or s.get("mon_tx") is None:
            return
        now = datetime.fromtimestamp(s["t"]).astimezone()
        day = s.get("clear_day") or 1
        start = now.replace(day=min(day, calendar.monthrange(now.year, now.month)[1]),
                            hour=0, minute=0, second=0, microsecond=0)
        if start > now:
            y, m = _add_month(now.year, now.month, -1)
            start = start.replace(year=y, month=m, day=min(day, calendar.monthrange(y, m)[1]))
        secs = s["t"] - start.timestamp()
        if secs > 60 and s["mon_rx"] + s["mon_tx"] > 0:
            self._write_line(start.timestamp(), secs, s["mon_rx"], s["mon_tx"], 0, "opening")
            self.on_event("traffic_opening", since=start.isoformat(timespec="minutes"),
                          gb=round((s["mon_rx"] + s["mon_tx"]) / GB, 2))

    def _check_alerts(self):
        """The highest level newly passed in this period (each fires once per period), or None.
        Also once per period: the projection to the period end passes the soft limit (after 2 days)."""
        lv = levels(self.cfg)
        if not lv:
            return None
        now = datetime.now().astimezone()
        p0, p1 = period_bounds(self.cfg, now)
        period_used = self._used(p0.timestamp(), time.time() + 3600)
        used = max(period_used, self._rolling())
        key = p0.date().isoformat()
        if not isinstance(self.state["alerts"].get(key), dict):
            self.state["alerts"] = {key: {"done": [], "pace": False}}
        a = self.state["alerts"][key]
        new = [x for x in lv if used >= x[1] and x[0] not in a["done"]]
        info = {"used_gb": round(used / GB, 1), "soft_gb": self.cfg["soft_gb"] or None,
                "limit_gb": self.cfg["limit_gb"] or None, "period_start": key}
        if new:
            a["done"] += [x[0] for x in new]
            return dict(info, level=new[-1][0], message=new[-1][2])
        elapsed = (now - p0).total_seconds()
        if self.cfg["soft_gb"] and not a["pace"] and elapsed > 2 * 86400 and used < self.cfg["soft_gb"] * GB:
            proj = period_used / elapsed * (p1 - p0).total_seconds()
            if proj > self.cfg["soft_gb"] * GB:
                a["pace"] = True
                return dict(info, level="pace", projected_gb=round(proj / GB),
                            message="on pace for %d GB this period, over the %g GB soft limit"
                                    % (proj / GB, self.cfg["soft_gb"]))
        return None

    # --- reading ---
    def _sum(self, t0, t1):
        """rx, tx, covered_s, lost_s over whole hours in [t0, t1), plus the open minute."""
        rx = tx = cov = lost = 0.0
        for h, b in self.hours.items():
            if t0 <= h < t1:
                rx, tx, cov, lost = rx + b[0], tx + b[1], cov + b[2], lost + b[3]
        b = self.state.get("bucket")
        if b and t0 <= b["m"] < t1:
            rx, tx = rx + b["rx"], tx + b["tx"]
        return rx, tx, cov, lost

    def _count(self, rx, tx):
        return rx if self.cfg["count"] == "rx" else rx + tx

    def _rolling(self):
        """Used over the last rolling_days (to the hour), or 0 when off. Lyca's 450 GB has no stated window:
        any window ending now is close to this, so the limits apply to it as well as to the period."""
        n = self.cfg["rolling_days"]
        if not n:
            return 0
        now = time.time()
        return self._used(now // 3600 * 3600 - n * 86400 + 3600, now + 3600)

    def _used(self, t0, t1):
        rx, tx, _, _ = self._sum(t0, t1)
        return self._count(rx, tx)

    def _status(self, used, projected, elapsed):
        """over: past the cap; limit_now: past the soft limit; pace: heading past it by the period end
        (judged after the first day); ok."""
        soft, lim = self.cfg["soft_gb"] * GB, self.cfg["limit_gb"] * GB
        if lim and used >= lim:
            return "over"
        if soft and used >= soft:
            return "limit_now"
        return "pace" if soft and elapsed > 86400 and projected > soft else "ok"

    def brief(self):
        """Cheap status for the overview: this period and today."""
        now = datetime.now().astimezone()
        p0, p1 = period_bounds(self.cfg, now)
        with self.lock:
            used = self._used(p0.timestamp(), now.timestamp() + 3600)
            today = self._used(_midnight(now.date()).timestamp(), now.timestamp() + 3600)
            rolling = self._rolling()
        elapsed = max(1.0, (now - p0).total_seconds())
        projected = used / elapsed * (p1 - p0).total_seconds()
        soft, lim = self.cfg["soft_gb"] * GB, self.cfg["limit_gb"] * GB
        return {"status": self._status(max(used, rolling), projected, elapsed), "used": round(used),
                "rolling": round(rolling) if self.cfg["rolling_days"] else None, "rolling_days": self.cfg["rolling_days"],
                "today": round(today), "projected": round(projected),
                "soft": round(soft) or None, "limit": round(lim) or None, "end": p1.isoformat()}

    def summary(self):
        """Usage of the current billing period (and the last few), per day and per hour."""
        with self.lock:
            now = datetime.now().astimezone()
            p0, p1 = period_bounds(self.cfg, now)
            rx, tx, cov, lost = self._sum(p0.timestamp(), now.timestamp() + 3600)
            rolling = self._rolling()
            used = self._count(rx, tx)
            # per day of this period
            days, d = [], p0
            while d < p1:
                n = _midnight(d.date() + timedelta(days=1))
                drx, dtx, dcov, dlost = self._sum(d.timestamp(), n.timestamp())
                days.append({"date": d.date().isoformat(), "rx": round(drx), "tx": round(dtx),
                             "covered_pct": round(100 * dcov / 86400, 1), "lost_s": round(dlost),
                             "future": d > now})
                d = n
            # the last 48 hours
            h_now = int(time.time() // 3600 * 3600)
            hours = []
            for h in range(h_now - 47 * 3600, h_now + 3600, 3600):
                b = self.hours.get(h, [0, 0, 0, 0])
                extra = self.state.get("bucket") if h == h_now else None
                hours.append({"t": h, "rx": round(b[0] + (extra["rx"] if extra else 0)),
                              "tx": round(b[1] + (extra["tx"] if extra else 0)), "covered_s": round(b[2])})
            # earlier periods
            periods, e0 = [], p0
            for _ in range(6):
                q0, q1 = period_bounds(self.cfg, e0 - timedelta(days=1))
                qrx, qtx, qcov, _ = self._sum(q0.timestamp(), q1.timestamp())
                if not qcov and not qrx + qtx:
                    break
                periods.append({"start": q0.date().isoformat(), "end": q1.date().isoformat(),
                                "rx": round(qrx), "tx": round(qtx), "used": round(self._count(qrx, qtx)),
                                "covered_pct": round(100 * qcov / (q1 - q0).total_seconds(), 1)})
                e0 = q0
            dev = dict(self.device)
            first = min(self.hours) if self.hours else None
        elapsed = max(1.0, (now - p0).total_seconds())
        total_s = (p1 - p0).total_seconds()
        left_s = max(0.0, (p1 - now).total_seconds())
        today = days[(now.date() - p0.date()).days] if days else None
        last7 = [x for x in days if not x["future"] and x["date"] < now.date().isoformat()][-7:]
        per_day7 = sum(self._count(x["rx"], x["tx"]) for x in last7) / len(last7) if last7 else None
        lim, soft = self.cfg["limit_gb"] * GB, self.cfg["soft_gb"] * GB
        projected = used / elapsed * total_s
        status = self._status(max(used, rolling), projected, elapsed)
        # what the soft limit leaves, on whichever of the two is higher
        basis = max(used, rolling)
        days_left = max(left_s / 86400, 1 / 24)
        out = {
            "status": status,
            "config": {k: self.cfg[k] for k in ("soft_gb", "limit_gb", "period", "start_day", "length_days",
                                                 "anchor", "count", "rolling_days")},
            "period": {"start": p0.isoformat(), "end": p1.isoformat(), "days_total": round(total_s / 86400),
                       "days_left": round(left_s / 86400, 1), "rx": round(rx), "tx": round(tx), "used": round(used),
                       "limit": round(lim) or None, "pct": round(100 * used / lim, 1) if lim else None,
                       "soft": round(soft) or None, "soft_left": round(soft - basis) if soft else None,
                       "projected": round(projected),
                       "left": round(lim - basis) if lim else None,
                       "per_day_left": round((lim - basis) / days_left) if lim else None,
                       "per_day_soft": round((soft - basis) / days_left) if soft else None,
                       "per_day_avg7": round(per_day7) if per_day7 is not None else None,
                       "covered_pct": round(100 * cov / elapsed, 1), "lost_s": round(lost)},
            "rolling": {"days": self.cfg["rolling_days"], "used": round(rolling)} if self.cfg["rolling_days"] else None,
            "basis": "rolling" if rolling > used else "period",
            "today": today, "days": days, "hours": hours, "previous": periods,
            "tracking_since": first,
            "device": {k: dev.get(k) for k in KEYS} if dev else None,
            "device_ts": dev.get("t"),
        }
        return out


def _read_ledger(path):
    """(start epoch, secs, rx, tx, lost_s, how) per line; bad lines are skipped."""
    out = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                out.append((int(datetime.fromisoformat(r["ts"]).timestamp()), int(r["secs"]), int(float(r["rx"])),
                            int(float(r["tx"])), int(float(r.get("lost_s") or 0)), r.get("how") or "rt"))
            except (KeyError, TypeError, ValueError):
                continue
    return out


# --- rebuild from the raw samples ----------------------------------------------------
def rebuild(modem_dir, cfg=None):
    """Derive the ledger again from raw-*.csv with the current rules. The old ledger and state are kept
    as *.bak; opening lines are carried over (they come from before the raw log)."""
    d = os.path.join(modem_dir, "traffic")
    openings = [r for p in sorted(glob.glob(os.path.join(d, "ledger-????-??.csv")))
                for r in _read_ledger(p) if r[5] == "opening"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for p in glob.glob(os.path.join(d, "ledger-????-??.csv")) + [os.path.join(d, "state.json")]:
        if os.path.exists(p):
            os.replace(p, "%s.bak-%s" % (p, stamp))
    m = Meter(modem_dir, dict(cfg or {}, opening=False), write_raw=False)
    m.state["opened"] = True
    for o in openings:
        m._write_line(*o)
    n = 0
    for p in sorted(glob.glob(os.path.join(d, "raw-????-??-??.csv"))):
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                try:
                    c = {k: _num(r.get(k)) for k in KEYS}
                    m.observe(c, float(r["t"]))
                    n += 1
                except (KeyError, ValueError):
                    continue
    return n


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3 or sys.argv[1] not in ("rebuild", "summary"):
        raise SystemExit("usage: python3 -m hook5g.traffic rebuild|summary data/<modem id>")
    if sys.argv[1] == "rebuild":
        print("replayed %d samples" % rebuild(sys.argv[2]))
    else:
        print(json.dumps(Meter(sys.argv[2]).summary(), indent=1))
