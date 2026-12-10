"""Automatic network-mode strategy, see STRATEGY.md.

The Engine is a pure state machine: feed it one sample at a time with `step(t, row, ctx)` and it returns
decisions; the caller executes them (or only logs them in dry-run) and calls `commit()` for those that
took effect. The same code drives the live daemon and the replay of logged CSV days.
"""
import copy
import csv
import json
import os
from collections import deque
from datetime import datetime, timedelta

from .drivers.base import AUTO_MODES
from .lte import fnum
from .report import in_work, parse_work_hours

DEFAULT_CONFIG = {
    "phase": "dry_run",                 # dry_run: log would_* only | demote: demotions real | full: everything real
    "good_anchors": [],                 # PCC "earfcn:pci" known to give a stable NSA link; required for real phases
    "good_nr": [],                      # n78 ARFCNs known to be good (informational)
    "bad_nr": [],                       # n78 ARFCNs that flap: being on one demotes at once
    # demote
    "flaps_60s": 3,
    "bad_nr_s": 10,
    "bad_anchor_s": 30,
    "bad_anchor_loss_30s": 10,
    "nsa_loss_30s": 20,
    "nsa_loss_hold_s": 0,               # ... and it must last this long (0 = one 30 s window is enough)
    # promote
    "busy_ul_mbps": 1.0,
    "busy_s": 60,
    "protected": ["Mon-Fri 09:00-19:00", "Mon-Sun 18:00-23:00"],
    "allow_promote_in_protected": False,
    "promote_anchor_s": 900,
    "promote_loss_5m": 1.0,
    "promote_p95_ms": 150,
    "backoff_h": [1, 2, 4, 8, 16, 24],
    "backoff_reset_h": 24,
    "max_promotes_day": 0,              # after this many returns to 4G+5G in a day, stay on 4G (0 = no limit)
    "probation_s": 600,
    # recovery
    "recovery_no_service_s": 120,
    "recovery_loss_5m": 50,
    "reboots_per_hour": 1,
    "reboots_per_day": 3,
    # refresh: 5G stuck on a weak n78 cell -> reboot so the modem picks its 5G cell again
    "good_nr_pci": [],                  # n78 PCIs known to be good; empty = refresh rule off
    "weak_nr_sinr": 7.0,                # median 5G SINR below this ...
    "weak_nr_s": 1200,                  # ... on a cell not in good_nr_pci for this long
    "refresh_gap_h": [1, 2, 4],         # wait after the 1st, 2nd, 3rd... refresh of the day
    "refresh_per_day": 4,
    "refresh_live": False,              # refresh for real even when phase is not full
    # heal: radio up but no data passes -> reboot; own limits, works even when frozen or on hold
    "heal_stall_s": 0,                  # connected, no ping answered and almost no download for this long (0 = off)
    "heal_stall_rx_bps": 2000,          # ... "almost no download": mean bytes/s received below this
    "heal_drops": 0,                    # this many data-connection drops ... (0 = off)
    "heal_drops_window_s": 1800,        # ... within this window
    "heal_gap_h": [0.5, 1, 2, 4],       # wait after the 1st, 2nd, 3rd... heal of the day
    "heal_per_day": 4,
    "heal_live": False,                 # heal for real even when phase is not full
    # rails
    "mode_gap_s": 600,
    "mode_gap_failure_s": 120,
    "max_actions_day": 8,
    "settle_s": 120,                    # after any write, ignore the link drop it causes
    "notify_ntfy_url": "",              # e.g. https://ntfy.sh/<your-private-topic>; empty = off
}

NSA_TYPES = ("ENDC", "LTE-NSA")
MODE_FOR = {"AUTO": "4G_AND_5G", "LTE_SAFE": "Only_LTE"}
GAP_S = 60   # a hole in the samples longer than this resets all running durations


def mode_state(net_select):
    return "AUTO" if net_select in AUTO_MODES else "LTE_SAFE" if net_select == "Only_LTE" else None


def default_config():
    return dict(DEFAULT_CONFIG, _protected=[parse_work_hours(w) for w in DEFAULT_CONFIG["protected"]])


def load_config(path, example=None):
    """Defaults overlaid with the JSON file. A missing file is created from `example` (or the defaults)."""
    if not os.path.exists(path):
        src = DEFAULT_CONFIG
        if example and os.path.exists(example):
            with open(example) as f:
                src = json.load(f)
        with open(path, "w") as f:
            json.dump(src, f, indent=2)
    with open(path) as f:
        user = json.load(f)
    unknown = set(user) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError("unknown keys: %s" % ", ".join(sorted(unknown)))
    cfg = dict(DEFAULT_CONFIG, **user)
    if cfg["phase"] not in ("dry_run", "demote", "full"):
        raise ValueError("phase must be dry_run, demote or full")
    if cfg["phase"] != "dry_run" and not cfg["good_anchors"]:
        raise ValueError("good_anchors is empty: list the anchors you trust before leaving dry_run")
    cfg["_protected"] = [parse_work_hours(w) for w in cfg["protected"]]
    return cfg


def fresh_state():
    return {"state": None, "hold_until": 0, "hold_reason": "", "frozen": "", "frozen_day": "",
            "last_demote": 0, "backoff_i": 0, "probation_until": 0, "last_mode_change": 0,
            "actions": [], "reboots": [], "promotes": [], "refreshes": [], "heals": [], "heal_limited": 0,
            "pending": None, "last": None, "quiet_until": 0}


class Engine:
    def __init__(self, cfg, state=None):
        self.cfg = cfg
        self.s = state or fresh_state()
        self.win = deque()            # (t, row-ish dict) for the last 16 min
        self.since = {}               # condition -> since t
        self.prev_t = None
        self.prev_mode = None
        self.last_nr = ""
        self.last_nr_pci = ""
        self.ping_measured = False    # pings are configured and have produced a result at least once
        self.prev_connected = None
        self.drops = deque()          # times the data connection dropped (not caused by our own writes)
        self.sig = {}

    # --- signals ---
    def _dur(self, name, cond, t):
        if not cond:
            self.since.pop(name, None)
            return 0
        self.since.setdefault(name, t)
        return t - self.since[name]

    def _signals(self, t, r, last_write=0):
        c = self.cfg
        if self.prev_t is not None and t - self.prev_t > GAP_S:
            self.win.clear()
            self.since.clear()
        self.prev_t = t
        connected = r.get("ppp_status") == "ppp_connected"
        nr_on = bool(r.get("nr_rsrp")) and connected
        if r.get("nr_arfcn"):
            self.last_nr = r["nr_arfcn"]
        if r.get("nr_pci"):
            self.last_nr_pci = r["nr_pci"]
        anchor = "%s:%s" % (r["earfcn"], r["pci"]) if r.get("earfcn") else ""
        self.win.append((t, {"nr_on": nr_on, "loss": fnum(r.get("loss")), "ping": fnum(r.get("ping_avg")),
                             "tx": fnum(r.get("tx_bps")), "rx": fnum(r.get("rx_bps")), "connected": connected,
                             "nr_sinr": fnum(r.get("nr_sinr")) if nr_on else None}))
        while self.win and t - self.win[0][0] > max(960, c["weak_nr_s"]):
            self.win.popleft()
        def last(sec):
            return [x for ts, x in self.win if t - ts <= sec]
        def mean(v):
            v = [x for x in v if x is not None]
            return round(sum(v) / len(v), 1) if v else None
        w60 = last(60)
        flaps = sum(1 for a, b in zip(w60, w60[1:]) if a["nr_on"] != b["nr_on"] and a["connected"] and b["connected"])
        nsa = r.get("network_type") in NSA_TYPES
        w5m = last(300)
        pings = sorted(x["ping"] for x in w5m if x["ping"] is not None)
        span = t - self.win[0][0] if self.win else 0
        wb = last(c["busy_s"])
        tx = mean([x["tx"] for x in wb])
        loss_30s = mean([x["loss"] for x in last(30)])
        weak_s = self._dur("weak_nr", nsa and connected and bool(c["good_nr_pci"]) and bool(self.last_nr_pci)
                           and self.last_nr_pci not in c["good_nr_pci"], t)
        # heal signals: a stall (modem connected, nothing comes back) and repeated drops
        loss = fnum(r.get("loss"))
        if loss is not None:
            self.ping_measured = True
        stall_s = self._dur("stall", connected and self.ping_measured and (loss is None or loss >= 100), t)
        rx_stall = mean([x["rx"] for x in last(stall_s)]) if stall_s else None
        if self.prev_connected and not connected and t - last_write >= c["settle_s"]:
            self.drops.append(t)
        self.prev_connected = connected
        while self.drops and t - self.drops[0] > c["heal_drops_window_s"]:
            self.drops.popleft()
        nr_sinrs = sorted(x["nr_sinr"] for x in last(weak_s) if x["nr_sinr"] is not None) if weak_s else []
        self.sig = {
            "mode": r.get("mode", ""), "network_type": r.get("network_type", ""), "anchor": anchor,
            "nr_arfcn": r.get("nr_arfcn", "") or "", "last_nr": self.last_nr,
            "nr_flaps_60s": flaps,
            "bad_nr_s": round(self._dur("bad_nr", nsa and self.last_nr in c["bad_nr"], t)),
            "anchor_bad_s": round(self._dur("anchor_bad", bool(anchor) and anchor not in c["good_anchors"], t)),
            "anchor_good_s": round(self._dur("anchor_good", anchor in c["good_anchors"] and connected, t)),
            "loss_30s": loss_30s,
            "nsa_loss_s": round(self._dur("nsa_loss", nsa and (loss_30s or 0) >= c["nsa_loss_30s"], t)),
            "loss_5m": mean([x["loss"] for x in w5m]),
            "p95_5m": pings[min(len(pings) - 1, int(round(0.95 * (len(pings) - 1))))] if pings else None,
            "connected_s": round(self._dur("connected", connected, t)),
            "no_service_s": round(self._dur("no_service", r.get("network_type") == "NO_SERVICE" or not connected, t)),
            "ul_mbps": round(tx * 8 / 1e6, 2) if tx is not None else None,
            "busy": tx is not None and span >= c["busy_s"] and tx * 8 / 1e6 >= c["busy_ul_mbps"],
            "connected": connected, "span_s": round(span),
            "nr_pci": self.last_nr_pci, "weak_nr_s": round(weak_s),
            "weak_nr_sinr": nr_sinrs[len(nr_sinrs) // 2] if nr_sinrs else None,
            "stall_s": round(stall_s), "stall_rx_bps": rx_stall, "drops": len(self.drops),
        }
        return self.sig

    # --- helpers ---
    def _today(self, t):
        return datetime.fromtimestamp(t).date().isoformat()

    def _count_today(self, key, t):
        d = self._today(t)
        return sum(1 for x in self.s[key] if self._today(x) == d)

    def backoff_s(self, t):
        s = self.s
        i = s["backoff_i"] if s["last_demote"] and t - s["last_demote"] < self.cfg["backoff_reset_h"] * 3600 else 0
        steps = self.cfg["backoff_h"]
        return steps[min(i, len(steps) - 1)] * 3600

    def next_refresh(self, t):
        """Earliest time for the next refresh: the gap grows with each refresh of the day."""
        today = [x for x in self.s.get("refreshes", []) if self._today(x) == self._today(t)]
        if not today:
            return 0
        steps = self.cfg["refresh_gap_h"]
        return today[-1] + steps[min(len(today) - 1, len(steps) - 1)] * 3600

    def next_heal(self, t):
        today = [x for x in self.s.get("heals", []) if self._today(x) == self._today(t)]
        if not today:
            return 0
        steps = self.cfg["heal_gap_h"]
        return today[-1] + steps[min(len(today) - 1, len(steps) - 1)] * 3600

    def _heal(self, t, ctx):
        """Reboot when the radio is up but no data passes. Returns a decision or None."""
        c, s, sig = self.cfg, self.s, self.sig
        if ctx.get("blocked") or t - ctx.get("last_write", 0) < c["settle_s"]:
            return None
        why = ""
        if c["heal_stall_s"] and sig["stall_s"] >= c["heal_stall_s"] and sig["stall_rx_bps"] is not None \
                and sig["stall_rx_bps"] < c["heal_stall_rx_bps"]:
            why = "connected but no data for %d s (no ping answered, %.0f B/s received)" % (
                sig["stall_s"], sig["stall_rx_bps"])
        elif c["heal_drops"] and sig["drops"] >= c["heal_drops"]:
            why = "data connection dropped %d× in %d min" % (sig["drops"], c["heal_drops_window_s"] // 60)
        if not why:
            return None
        if self._count_today("heals", t) >= c["heal_per_day"] or t < self.next_heal(t):
            if t - s.get("heal_limited", 0) < 3600:
                return None
            nxt = self.next_heal(t)
            lim = "%d heals today" % c["heal_per_day"] if self._count_today("heals", t) >= c["heal_per_day"] \
                else "next heal not before %s" % datetime.fromtimestamp(nxt).strftime("%H:%M")
            return self._decide("heal_limit", "%s; %s" % (why, lim), t)
        return self._decide("heal", why, t)

    def next_promote(self, t):
        s = self.s
        return s["last_demote"] + self.backoff_s(t) if s["last_demote"] else 0

    def protected(self, dt):
        return any(in_work(dt, w) for w in self.cfg["_protected"])

    def _decide(self, kind, reason, t, **kw):
        d = {"kind": kind, "reason": reason, "t": t, "state": self.s["state"],
             "signals": dict(self.sig)}
        d.update(kw)
        return d

    # --- main step ---
    def step(self, t, r, ctx=None):
        """One sample. ctx: blocked (bool: action running / paused), last_write (ts of any modem write)."""
        ctx = ctx or {}
        c, s = self.cfg, self.s
        sig = self._signals(t, r, ctx.get("last_write", 0))
        out = []
        observed = mode_state(r.get("mode"))
        # day rollover: daily freeze ends
        if s["frozen"] and s["frozen_day"] != self._today(t):
            out.append(self._decide("unfreeze", "new day", t))
            s["frozen"] = ""
        if s["state"] is None and observed:
            s["state"] = observed
        # someone else changed the mode (UI, modem UI, user): adopt it
        if observed and self.prev_mode and observed != self.prev_mode:
            p = s.get("pending")
            if p and p["to"] == observed and t - p["t"] < 600:
                s["pending"] = None
            elif s["state"] != "HOLD":
                s["state"] = observed
                s["probation_until"] = 0
                s["last_mode_change"] = t
                out.append(self._decide("adopt", "mode changed outside the strategy to %s" % r.get("mode"), t))
        if observed:
            self.prev_mode = observed
        # heal comes first: a dead link is worth a reboot even when the strategy is frozen or on hold
        h = self._heal(t, ctx)
        if h:
            out.append(h)
            if h["kind"] == "heal":
                return out
        if s["state"] == "HOLD":
            if t < s["hold_until"]:
                return out
            s["state"], s["hold_until"] = observed or "LTE_SAFE", 0
            out.append(self._decide("hold_end", "hold expired", t))
        if ctx.get("blocked") or t - ctx.get("last_write", 0) < c["settle_s"]:
            return out
        if s["frozen"]:
            return out
        acts_today = self._count_today("actions", t)

        # recovery (any state)
        if t - ctx.get("last_write", 0) >= 300 and (
                sig["no_service_s"] >= c["recovery_no_service_s"]
                or (sig["connected"] and sig["loss_5m"] is not None and sig["loss_5m"] >= c["recovery_loss_5m"]
                    and sig["span_s"] >= 300)):
            why = "no service for %d s" % sig["no_service_s"] if sig["no_service_s"] >= c["recovery_no_service_s"] \
                else "loss %.0f%% over 5 min" % sig["loss_5m"]
            hour = sum(1 for x in s["reboots"] if t - x < 3600)
            if hour < c["reboots_per_hour"] and self._count_today("reboots", t) < c["reboots_per_day"] \
                    and acts_today < c["max_actions_day"]:
                out.append(self._decide("reboot", why, t))
            else:
                out.append(self._decide("freeze", "reboot limit reached (%s); not acting any more today" % why, t))
            return out

        # daily action limit: freeze in LTE_SAFE
        if acts_today >= c["max_actions_day"]:
            if s["state"] == "AUTO":
                out.append(self._decide("demote", "daily action limit (%d) reached" % c["max_actions_day"], t,
                                        then_freeze=True))
            else:
                out.append(self._decide("freeze", "daily action limit (%d) reached" % c["max_actions_day"], t))
            return out

        # refresh: 5G on a weak cell for a long time; a reboot makes the modem pick its 5G cell again
        if sig["weak_nr_s"] >= c["weak_nr_s"] and sig["weak_nr_sinr"] is not None \
                and sig["weak_nr_sinr"] < c["weak_nr_sinr"] and t >= self.next_refresh(t) \
                and self._count_today("refreshes", t) < c["refresh_per_day"] and acts_today < c["max_actions_day"]:
            out.append(self._decide("refresh", "5G on weak cell PCI %s for %d min (median SINR %.1f dB)"
                                    % (sig["nr_pci"], sig["weak_nr_s"] // 60, sig["weak_nr_sinr"]), t))
            return out

        if s["state"] == "AUTO":
            why = []
            if sig["nr_flaps_60s"] >= c["flaps_60s"]:
                why.append("5G flapped %d× in 60 s" % sig["nr_flaps_60s"])
            if sig["bad_nr_s"] >= c["bad_nr_s"]:
                why.append("NSA on bad n78 %s for %d s" % (sig["last_nr"], sig["bad_nr_s"]))
            # loss rules only once the link has been up for 30 s: right after the modem itself was
            # unreachable, loss_30s still holds that outage, and changing mode would not help
            fresh = sig["connected_s"] < 30
            if not fresh and sig["anchor_bad_s"] >= c["bad_anchor_s"] and (sig["loss_30s"] or 0) >= c["bad_anchor_loss_30s"]:
                why.append("anchor %s not good for %d s and loss %.0f%%" % (sig["anchor"], sig["anchor_bad_s"],
                                                                              sig["loss_30s"]))
            if not fresh and (sig["loss_30s"] or 0) >= c["nsa_loss_30s"] and sig["network_type"] in NSA_TYPES \
                    and sig["nsa_loss_s"] >= c["nsa_loss_hold_s"]:
                why.append("loss %.0f%% over 30 s in %s" % (sig["loss_30s"], sig["network_type"]) +
                           (" for %d s" % sig["nsa_loss_s"] if c["nsa_loss_hold_s"] else ""))
            if why and t - s["last_mode_change"] >= c["mode_gap_failure_s"]:
                if t < s["probation_until"]:
                    why.append("during probation")
                out.append(self._decide("demote", "; ".join(why), t))
        elif s["state"] == "LTE_SAFE":
            nxt = self.next_promote(t)
            blockers = []
            if t < s.get("quiet_until", 0):
                blockers.append("meeting until %s" % datetime.fromtimestamp(s["quiet_until"]).strftime("%H:%M"))
            if c["max_promotes_day"] and self._count_today("promotes", t) >= c["max_promotes_day"]:
                blockers.append("%d returns to 5G today already" % c["max_promotes_day"])
            if sig["busy"]:
                blockers.append("busy (upload %.1f Mbps)" % sig["ul_mbps"])
            if self.protected(datetime.fromtimestamp(t)) and not c["allow_promote_in_protected"]:
                blockers.append("protected window")
            if sig["anchor_good_s"] < c["promote_anchor_s"]:
                blockers.append("anchor good for %d/%d s" % (sig["anchor_good_s"], c["promote_anchor_s"]))
            if sig["span_s"] < 300:
                blockers.append("collecting 5 min of samples")
            elif sig["loss_5m"] is None or sig["loss_5m"] >= c["promote_loss_5m"]:
                blockers.append("loss 5 min %s%%" % sig["loss_5m"])
            if sig["p95_5m"] is None or sig["p95_5m"] >= c["promote_p95_ms"]:
                blockers.append("ping p95 %s ms" % sig["p95_5m"])
            if t < nxt:
                blockers.append("backoff until %s" % datetime.fromtimestamp(nxt).strftime("%H:%M"))
            if t - s["last_mode_change"] < c["mode_gap_s"]:
                blockers.append("mode changed %d s ago" % (t - s["last_mode_change"]))
            self.sig["promote_blockers"] = blockers
            if not blockers:
                out.append(self._decide("promote", "anchor %s good for %d min, loss %.1f%%, p95 %.0f ms"
                                        % (sig["anchor"], sig["anchor_good_s"] // 60, sig["loss_5m"],
                                           sig["p95_5m"]), t))
        return out

    def commit(self, d):
        """Record that decision `d` took effect (really, or virtually in dry-run)."""
        s, t = self.s, d["t"]
        k = d["kind"]
        if k in ("demote", "promote", "reboot", "refresh"):
            s["actions"] = [x for x in s["actions"] if t - x < 2 * 86400] + [t]
        if k == "demote":
            recent = s["last_demote"] and t - s["last_demote"] < self.cfg["backoff_reset_h"] * 3600
            s["backoff_i"] = s["backoff_i"] + 1 if recent else 0
            s["last_demote"] = t
            s["state"], s["probation_until"], s["last_mode_change"] = "LTE_SAFE", 0, t
            s["pending"] = {"to": "LTE_SAFE", "t": t}
            if d.get("then_freeze"):
                s["frozen"], s["frozen_day"] = d["reason"], self._today(t)
        elif k == "promote":
            s["promotes"] = [x for x in s.get("promotes", []) if t - x < 2 * 86400] + [t]
            s["state"], s["probation_until"], s["last_mode_change"] = "AUTO", t + self.cfg["probation_s"], t
            s["pending"] = {"to": "AUTO", "t": t}
        elif k == "reboot":
            s["reboots"] = [x for x in s["reboots"] if t - x < 2 * 86400] + [t]
        elif k == "refresh":
            s["refreshes"] = [x for x in s.get("refreshes", []) if t - x < 2 * 86400] + [t]
        elif k == "heal":
            s["heals"] = [x for x in s.get("heals", []) if t - x < 2 * 86400] + [t]
            self.drops.clear()     # the reboot starts a fresh count
        elif k == "heal_limit":
            s["heal_limited"] = t
        elif k == "freeze":
            s["frozen"], s["frozen_day"] = d["reason"], self._today(t)
        s["last"] = {"t": t, "kind": k, "reason": d["reason"]}

    # --- user controls ---
    def hold(self, until, reason):
        self.s.update(state="HOLD", hold_until=until, hold_reason=reason)

    def quiet(self, until):
        """No promotion before `until` (a meeting); demotions still happen."""
        self.s["quiet_until"] = until

    def resume(self, observed_mode):
        self.s.update(state=mode_state(observed_mode) or "LTE_SAFE", hold_until=0, hold_reason="", frozen="")

    def forced(self, to, t):
        """The user forced a state: treat like an own mode change (no adopt event, no probation)."""
        self.s.update(state=to, hold_until=0, probation_until=0, last_mode_change=t,
                      pending={"to": to, "t": t}, last={"t": t, "kind": "force", "reason": "forced %s by the user" % to})


def replay(path, cfg, write_times=(), detect=False):
    """Run the engine over one logged day. Returns decisions and a summary.
    simulate (default): every decision is treated as taken, so the strategy's own state, rate limits and
        backoff evolve as they would have live (but the logged signals are still what the modem really did).
    detect: the state always follows the mode the modem was really in, showing where the rules fire on
        the actual timeline (rate limits still apply)."""
    eng = Engine(copy.deepcopy(cfg))
    writes = sorted(write_times)
    decisions, time_in = [], {"AUTO": 0, "LTE_SAFE": 0, "HOLD": 0}
    prev_t, n = None, 0
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                t = datetime.fromisoformat(r["ts"]).timestamp()
            except (KeyError, ValueError):
                continue
            n += 1
            if detect and mode_state(r.get("mode")) and eng.s["state"] != "HOLD":
                eng.s["state"] = eng.prev_mode = mode_state(r.get("mode"))
            lw = max([w for w in writes if w <= t] + [d["t"] for d in decisions
                                                       if d["kind"] in ("demote", "promote", "reboot", "refresh", "heal")] + [0])
            for d in eng.step(t, r, {"last_write": lw}):
                eng.commit(d)
                decisions.append(d)
            if prev_t is not None and t - prev_t <= GAP_S and eng.s["state"] in time_in:
                time_in[eng.s["state"]] += t - prev_t
            prev_t = t
    total = sum(time_in.values()) or 1
    return {"samples": n, "decisions": [_brief(d) for d in decisions],
            "time_pct": {k: round(100.0 * v / total, 1) for k, v in time_in.items()},
            "counts": {k: sum(1 for d in decisions if d["kind"] == k)
                       for k in ("demote", "promote", "reboot", "refresh", "heal", "heal_limit", "adopt", "freeze")}}


def _brief(d):
    keep = ("mode", "network_type", "anchor", "last_nr", "nr_flaps_60s", "bad_nr_s", "anchor_bad_s",
            "anchor_good_s", "loss_30s", "loss_5m", "p95_5m", "no_service_s", "ul_mbps", "busy",
            "nr_pci", "weak_nr_s", "weak_nr_sinr", "stall_s", "stall_rx_bps", "drops")
    return {"ts": datetime.fromtimestamp(d["t"]).astimezone().isoformat(timespec="seconds"), "kind": d["kind"],
            "reason": d["reason"], "state_before": d["state"], "signals": {k: d["signals"].get(k) for k in keep}}
