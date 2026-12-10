"""One monitored modem: poller, ping path, survey, guarded actions, cell trial and strategy.
Everything lives under data/<modem id>/."""
import csv
import glob
import json
import logging
import os
import re
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta

from . import strategy, traffic
from .cells import CellTracker
from .config import DATA, strategy_path, STRATEGY_EXAMPLE
from .drivers import DriverError, LoginBlocked, make as make_driver
from .lte import band_of, fnum
from .report import in_work, stability
from .util import EventLog, downsample, notify, now_iso, path_hop, pctl, ping, speed_test

log = logging.getLogger("hook5g")

POLL_S = 5
PING_S = 10
NGBR_S = 60
TRAFFIC_S = 60          # byte counters come with every read (same session); one sample a minute is kept
PATH_CHECK_S = 300
WRITE_GAP_S = 600
LOSS_EVENT_PCT = 20
# cell trial
TRIAL_DEFAULTS = {"minutes": 5, "dl_mb": 10, "ul_mb": 2}
TRIAL_VERIFY_S = 180        # the locked cell must be PCC within this long after the modem is back
TRIAL_DECIDE_S = 600        # no decision -> revert
TRIAL_LOSS_PCT = 10         # over the last minute -> revert at once
TRIAL_NO_SERVICE_S = 60

CSV_COLS = [
    "ts", "mode", "network_type", "ppp_status", "earfcn", "band", "bw", "pci", "cell_id",
    "rsrp", "rsrq", "sinr", "scells", "nr_arfcn", "nr_band", "nr_pci", "nr_rsrp", "nr_rsrq", "nr_sinr",
    "rx_bps", "tx_bps", "link_s", "ping_avg", "ping_max", "loss",
]


def hist_entry(t, row):
    return (t, fnum(row["sinr"]), fnum(row["rsrq"]), fnum(row["rsrp"]), fnum(row["ping_avg"]), fnum(row["loss"]),
            "%s:%s" % (row["earfcn"], row["pci"]) if row["earfcn"] else "", fnum(row["nr_sinr"]))


class Modem:
    def __init__(self, cfg, settings, password):
        self.cfg = cfg
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.settings = settings
        self.work_hours = settings["_work_hours"]
        self.dir = os.path.join(DATA, self.id)
        os.makedirs(self.dir, exist_ok=True)
        self.event = EventLog(os.path.join(self.dir, "events.jsonl"), self.id)
        self.drv = make_driver(cfg["model"], cfg["base_url"], cfg["username"], password)
        self.has_password = bool(password)
        # state
        self.lock = threading.RLock()
        self.raw_ok = False       # last read succeeded
        self.sample = {}          # last CSV row
        self.extra = {}           # last scells / ngbr / config from the driver
        self.sample_ts = 0
        self.modem_ok = None      # None until the first read
        self.login_ok = False
        self.login_error = ""
        self.ping = {}
        self.ping_ts = 0
        self.path = {"ok": None, "hop": None, "expect": cfg["ping"]["expect_hop"], "ts": 0}
        self.history = deque(maxlen=int(26 * 3600 / POLL_S))
        self.survey = None
        self.trial_state = None   # current or last cell trial (public state for the UI)
        self.action = {"busy": False}
        self.revert = None
        self.paused_until = 0
        self.persist = {"last_write": 0}
        self._load_persist()
        # poller
        self.backoff = 0
        self.next_login = 0
        self.prev = None
        self.high_loss = False
        self.last_ngbr = 0
        self.login_blocked = False
        self.login_at = 0
        self.last_cells_save = 0
        self.last_traffic = 0
        self.cells = CellTracker(os.path.join(self.dir, "cells.json"),
                                 on_good=lambda c, why: self.event("good_cell", cell=c["cell"], band=c["band"],
                                                                   why=why, best=c["best"], count=c["count"]))
        if not os.path.exists(self.cells.path):
            n = self.cells.backfill(self.dir)
            log.info("[%s] cells.json: backfilled from %d logged samples", self.id, n)
        self.actions = Actions(self)
        self.trial = Trial(self)
        self.strategy = StrategyRunner(self)
        self.traffic = traffic.Meter(self.dir, cfg["traffic"], on_event=self._traffic_event)
        self._load_history()

    # --- persistence ---
    def _load_persist(self):
        try:
            with open(os.path.join(self.dir, "state.json")) as f:
                self.persist.update(json.load(f))
        except (OSError, ValueError):
            pass

    def save_persist(self):
        tmp = os.path.join(self.dir, "state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.persist, f)
        os.replace(tmp, os.path.join(self.dir, "state.json"))

    def _load_history(self):
        for d in (datetime.now() - timedelta(days=1), datetime.now()):
            p = os.path.join(self.dir, d.strftime("%Y-%m-%d") + ".csv")
            if not os.path.exists(p):
                continue
            with open(p, newline="") as f:
                for row in csv.DictReader(f):
                    try:
                        self.history.append(hist_entry(datetime.fromisoformat(row["ts"]).timestamp(), row))
                    except (KeyError, ValueError):
                        continue

    def start(self):
        threading.Thread(target=self.ping_loop, daemon=True, name="ping-" + self.id).start()
        threading.Thread(target=self.poll_loop, daemon=True, name="poll-" + self.id).start()
        self.trial.recover()

    # --- pause (the user logs in to the modem directly) ---
    def is_paused(self):
        return time.time() < self.paused_until

    def pause(self, minutes):
        with self.lock:
            if self.action.get("busy"):
                raise ValueError("an action is in progress")
            self.paused_until = time.time() + minutes * 60
        try:
            self.drv.logout()
        except Exception as e:
            log.warning("[%s] logout on pause failed: %s", self.id, e)
        self.event("paused", minutes=minutes)

    def resume(self):
        with self.lock:
            was = self.is_paused()
            self.paused_until = 0
        if was:
            self.event("resumed")

    # --- poller ---
    def _login(self, reason, quiet=False):
        if self.login_blocked or time.time() < self.next_login:
            return
        try:
            self.drv.login()
            age = time.time() - self.login_at if self.login_at else None
            self.login_at = time.time()
            self.login_ok, self.login_error = True, ""
            self.backoff = 0
            if quiet:
                log.info("[%s] session refreshed after %.0f s", self.id, age)
            else:
                self.event("relogin", reason=reason, session_age=round(age) if age else None)
        except LoginBlocked as e:
            # bad password / near lockout: stop until restart, never burn the attempts
            self.login_ok, self.login_error = False, str(e)
            self.login_blocked = True
            self.event("login_blocked", error=str(e))
        except Exception as e:
            self.login_ok, self.login_error = False, str(e)
            self.backoff = min(max(self.backoff * 2, 10), 600)
            self.next_login = time.time() + self.backoff
            self.event("login_failed", error=str(e)[:200], retry_in=self.backoff)

    def poll_once(self):
        if self.is_paused():
            return self.record(None, status="paused")
        try:
            refresh = self.drv.session_refresh_s
            if refresh and self.login_ok and self.login_at and time.time() - self.login_at > refresh:
                self._login("refresh", quiet=True)
            logged_in, s = self.drv.read()
            if not logged_in:
                self.login_ok = False
                self._login("startup" if self.prev is None else "session lost")
                if self.login_ok:
                    logged_in, s = self.drv.read()
            else:
                self.login_ok = True
            if self.modem_ok is False:
                self.event("modem_reachable")
            self.modem_ok = True
        except (DriverError, OSError, ValueError) as e:
            if self.modem_ok is not False:
                self.event("modem_unreachable", error=str(e)[:200])
            self.modem_ok = False
            s = None
        self.record(s)

    def record(self, s, status=None):
        t = time.time()
        with self.lock:
            # pings that leave through another modem say nothing about this one
            p = self.ping if t - self.ping_ts < PING_S * 1.6 and self.path["ok"] is not False else {}
        s = s or {}
        row = {k: s.get(k, "") for k in CSV_COLS}
        row["ts"] = now_iso()
        row["ppp_status"] = status or (s.get("ppp_status", "") if s else "unreachable")
        row["scells"] = " ".join("B%s:%s:%s" % (c["band"], c["earfcn"], c["pci"]) for c in s.get("scells", []))
        row.update(ping_avg=p.get("avg", ""), ping_max=p.get("max", ""), loss=p.get("loss", ""))
        for k, v in row.items():
            if v is None:
                row[k] = ""
        path = os.path.join(self.dir, datetime.now().strftime("%Y-%m-%d") + ".csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_COLS)
            if new:
                w.writeheader()
            w.writerow(row)
        with self.lock:
            self.raw_ok = bool(s)
            if s:
                self.extra = {"scells": s.get("scells", []), "ngbr": s.get("ngbr", []), "config": s.get("config", {})}
            self.sample, self.sample_ts = row, t
            self.history.append(hist_entry(t, row))
            sv = self.survey
        if not s:
            return
        if s.get("traffic") and t - self.last_traffic >= TRAFFIC_S and traffic.usable(s["traffic"]):
            self.last_traffic = t
            try:
                self.traffic.observe(s["traffic"], t)
            except Exception:
                log.error("[%s] traffic accounting failed\n%s", self.id, traceback.format_exc())
        if t - self.last_ngbr >= NGBR_S:
            self.last_ngbr = t
            with open(os.path.join(self.dir, datetime.now().strftime("%Y-%m-%d") + "-ngbr.jsonl"), "a") as f:
                f.write(json.dumps({"ts": row["ts"], "pcc": "%s:%s" % (row["earfcn"], row["pci"]),
                                    "ngbr": s.get("ngbr", [])}, separators=(",", ":")) + "\n")
        if sv:
            self.survey_feed(row)
        self.cells.observe(row["ts"], row, s.get("scells", []), s.get("ngbr", []))
        try:
            self.strategy.tick(row)
        except Exception:
            log.error("[%s] strategy tick failed\n%s", self.id, traceback.format_exc())
        if t - self.last_cells_save >= 60:
            self.last_cells_save = t
            self.cells.save()
        self.detect(row)

    def _traffic_event(self, kind, **kw):
        self.event(kind, **kw)
        if kind == "traffic_threshold":
            notify("%s: data usage" % self.name, "%s (%s GB used)" % (kw["message"], kw["used_gb"]),
                   (self.strategy.cfg or {}).get("notify_ntfy_url"))

    def detect(self, row):
        prev, self.prev = self.prev, row
        if prev is None:
            return
        pcc, ppcc = (row["earfcn"], row["pci"]), (prev["earfcn"], prev["pci"])
        if pcc != ppcc and all(pcc) and all(ppcc):
            self.event("pcc_change", **{"from": "%s:%s" % ppcc, "to": "%s:%s" % pcc,
                                        "band": row["band"], "rsrp": row["rsrp"], "sinr": row["sinr"]})
        if row["band"] != prev["band"] and row["band"] and prev["band"]:
            self.event("band_change", **{"from": prev["band"], "to": row["band"]})
        if bool(row["nr_rsrp"]) != bool(prev["nr_rsrp"]) and row["ppp_status"] == "ppp_connected":
            self.event("nr_attach" if row["nr_rsrp"] else "nr_detach", arfcn=row["nr_arfcn"], pci=row["nr_pci"])
        if (row["ppp_status"] == "ppp_connected") != (prev["ppp_status"] == "ppp_connected"):
            self.event("connected" if row["ppp_status"] == "ppp_connected" else "disconnected",
                       ppp_status=row["ppp_status"])
        for k in ("mode", "network_type"):
            if row[k] != prev[k] and row[k] and prev[k]:
                self.event(k + "_change", **{"from": prev[k], "to": row[k]})

    def poll_loop(self):
        while True:
            t0 = time.time()
            try:
                self.poll_once()
            except Exception:
                log.error("[%s] poll error\n%s", self.id, traceback.format_exc())
            time.sleep(max(0.5, POLL_S - (time.time() - t0)))

    # --- ping through this modem's own path ---
    def check_path(self):
        pc = self.cfg["ping"]
        hop = path_hop(pc["targets"][0], pc["source_ip"])
        ok = None if hop is None else hop == pc["expect_hop"]
        with self.lock:
            was = self.path["ok"]
            self.path = {"ok": ok, "hop": hop, "expect": pc["expect_hop"], "ts": time.time()}
        if ok is False and was is not False:
            self.event("path_wrong", hop=hop, expected=pc["expect_hop"], source_ip=pc["source_ip"])
        elif ok and was is False:
            self.event("path_ok", hop=hop)

    def ping_loop(self):
        pc = self.cfg["ping"]
        targets = [h.strip() for h in pc["targets"]]
        last_path = 0
        on_modem = pc["via"] == "modem"
        if on_modem:
            with self.lock:     # the modem pings over its own link: the LAN route does not matter
                self.path = {"ok": None, "hop": None, "expect": "", "via": "modem", "ts": time.time()}
        while True:
            t0 = time.time()
            if not on_modem and t0 - last_path >= PATH_CHECK_S:
                last_path = t0
                try:
                    self.check_path()
                except Exception:
                    log.error("[%s] path check failed\n%s", self.id, traceback.format_exc())
            if on_modem:
                # one at a time: the modem keeps a single ping log; skipped while paused or busy writing
                res = [] if self.is_paused() or self.action.get("busy") else [self.drv.ping(h) for h in targets]
                done = [(h, x) for h, x in zip(targets, res) if x]
                if not done:
                    time.sleep(max(1, PING_S - (time.time() - t0)))
                    continue
                targets_now, res = [h for h, _ in done], [x for _, x in done]
            else:
                targets_now = targets
                res = [None] * len(targets)
                def run(i, h):
                    res[i] = ping(h, pc["source_ip"])
                ths = [threading.Thread(target=run, args=(i, h)) for i, h in enumerate(targets)]
                for th in ths:
                    th.start()
                for th in ths:
                    th.join()
            sent = sum(x["sent"] for x in res)
            recv = sum(x["recv"] for x in res)
            avgs = [x["avg"] for x in res if x["avg"] is not None]
            maxs = [x["max"] for x in res if x["max"] is not None]
            p = {"avg": round(sum(avgs) / len(avgs), 1) if avgs else None,
                 "max": round(max(maxs), 1) if maxs else None,
                 "loss": round(100.0 * (sent - recv) / sent, 1) if sent else 100.0,
                 "targets": dict(zip(targets_now, res))}
            with self.lock:
                self.ping, self.ping_ts = p, time.time()
                wrong_path = self.path["ok"] is False
            if wrong_path:
                pass
            elif p["loss"] >= LOSS_EVENT_PCT and not self.high_loss:
                self.high_loss = True
                self.event("high_loss", loss=p["loss"], ping_avg=p["avg"])
            elif p["loss"] < 5 and self.high_loss:
                self.high_loss = False
                self.event("loss_recovered", loss=p["loss"], ping_avg=p["avg"])
            time.sleep(max(1, PING_S - (time.time() - t0)))

    # --- metrics over the in-memory history ---
    def metrics_window(self, seconds):
        """Average SINR/RSRQ/RSRP/ping and loss over the last `seconds`."""
        t = time.time()
        with self.lock:
            rows = [h for h in self.history if t - seconds <= h[0] <= t]
        def avg(i):
            v = [r[i] for r in rows if r[i] is not None]
            return round(sum(v) / len(v), 2) if v else None
        return {"n": len(rows), "sinr": avg(1), "rsrq": avg(2), "rsrp": avg(3), "ping": avg(4), "loss": avg(5)}

    def measure(self, seconds, target=None):
        """Trial metrics over the last `seconds`: averages, ping p95, share of time on `target` (earfcn:pci)."""
        t = time.time()
        with self.lock:
            rows = [h for h in self.history if t - seconds <= h[0] <= t]
        def col(i):
            return [r[i] for r in rows if r[i] is not None]
        def avg(v):
            return round(sum(v) / len(v), 1) if v else None
        pccs = [r[6] for r in rows if r[6]]
        out = {"samples": len(rows), "sinr": avg(col(1)), "sinr_min": min(col(1), default=None),
               "rsrq": avg(col(2)), "rsrp": avg(col(3)), "ping": avg(col(4)), "ping_p95": pctl(col(4), 95),
               "loss": avg(col(5)), "nr_pct": round(100.0 * len(col(7)) / len(rows)) if rows else None,
               "pcc": max(set(pccs), key=pccs.count) if pccs else "",
               "pcc_changes": sum(1 for a, b in zip(pccs, pccs[1:]) if a != b)}
        if target:
            out["on_target_pct"] = round(100.0 * pccs.count(target) / len(rows)) if rows else 0
        return out

    def speed_test(self, dl_bytes, ul_bytes):
        st = self.settings["speed_test"]
        return speed_test(st["dl_url"], st["ul_url"], dl_bytes, ul_bytes, self.cfg["ping"]["source_ip"])

    # --- survey ---
    SURVEY_NUM = ["rsrp", "rsrq", "sinr", "nr_rsrp", "nr_sinr", "ping_avg", "loss"]

    def survey_start(self, label, n, reselect=False):
        """Sample n polls for a survey point. reselect: first make the modem pick its cells afresh
        (connected, it keeps the cell from the previous position), then sample once the PCC is steady."""
        with self.lock:
            if self.survey:
                raise ValueError("survey sample already in progress")
            if reselect and self.action.get("busy"):
                raise ValueError("another action is in progress")
            self.survey = {"label": label + (" (re-selected)" if reselect else ""), "n": n, "rows": [],
                           "started": now_iso(), "phase": "reselecting" if reselect else "sampling"}
            sv = self.survey
        if reselect:
            threading.Thread(target=self._survey_reselect, args=(sv,), daemon=True).start()

    def _survey_reselect(self, sv):
        """Re-write the current LTE band mask: the modem then re-selects its cells (the data session
        stays up; tested on the MC889, 2026-12-05). Wait for the PCC to hold for 15 s, at most 90 s."""
        def cancel(why):
            with self.lock:
                if self.survey is sv:
                    self.survey = None
            self.event("survey_cancelled", label=sv["label"], reason=why)
        mask = self.extra.get("config", {}).get("lte_band_lock")
        if not mask:
            return cancel("current band mask unknown")
        try:
            self.actions.start("band_mask", {"mask": mask}, force=True, origin="survey")
        except ValueError as e:
            return cancel(str(e))
        t_end = time.time() + 300
        while time.time() < t_end and self.action.get("busy"):
            time.sleep(1)
        last = self.action.get("last", {})
        if not last.get("ok"):
            return cancel("re-select write failed: %s" % (last.get("error") or "rejected"))
        steady_since, pcc, t_end = time.time(), None, time.time() + 90
        while time.time() < t_end:
            with self.lock:
                r = dict(self.sample)
            now = (r.get("earfcn"), r.get("pci")) if r.get("ppp_status") == "ppp_connected" else None
            if now != pcc:
                pcc, steady_since = now, time.time()
            elif pcc and all(pcc) and time.time() - steady_since >= 15:
                break
            time.sleep(1)
        with self.lock:
            if self.survey is not sv:
                return
            sv.update(phase="sampling", started=now_iso(), rows=[])

    def survey_feed(self, row):
        with self.lock:
            sv = self.survey
            if sv.get("phase", "sampling") != "sampling":
                return
            sv["rows"].append(row)
            if len(sv["rows"]) < sv["n"]:
                return
            self.survey = None
        rows = sv["rows"]
        def avg(k):
            v = [fnum(r[k]) for r in rows if fnum(r[k]) is not None]
            return round(sum(v) / len(v), 1) if v else ""
        def common(k):
            vals = [r[k] for r in rows if r[k]]
            return max(set(vals), key=vals.count) if vals else ""
        out = {"ts": sv["started"], "label": sv["label"], "samples": len(rows), "mode": common("mode"),
               "pcc": common("earfcn") + ":" + common("pci"), "band": common("band"),
               "scells": common("scells"), "nr": (common("nr_arfcn") + "/" + common("nr_pci")).strip("/"),
               "pcc_changes": len(set((r["earfcn"], r["pci"]) for r in rows)) - 1}
        for k in self.SURVEY_NUM:
            out[k] = avg(k)
        vals = [fnum(r["sinr"]) for r in rows if fnum(r["sinr"]) is not None]
        out["sinr_min"], out["sinr_max"] = (min(vals), max(vals)) if vals else ("", "")
        path = self.survey_path()
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(out))
            if new:
                w.writeheader()
            w.writerow(out)
        self.event("survey_point", **out)

    def survey_path(self):
        return os.path.join(self.dir, "survey-" + datetime.now().strftime("%Y-%m-%d") + ".csv")

    def survey_rows(self):
        p = self.survey_path()
        if not os.path.exists(p):
            return []
        with open(p, newline="") as f:
            return list(csv.DictReader(f))

    # --- read APIs ---
    def api_meta(self):
        d = self.drv
        return {"id": self.id, "name": self.name, "model": d.model, "modes": d.NET_MODES, "presets": d.BAND_PRESETS,
                "bands": {b: hex(m) for b, m in d.LTE_BANDS.items()}, "write_gap": WRITE_GAP_S,
                "modem": self.cfg["base_url"],
                "trial": dict(TRIAL_DEFAULTS, verify_s=TRIAL_VERIFY_S, decide_s=TRIAL_DECIDE_S,
                              loss_pct=TRIAL_LOSS_PCT, no_service_s=TRIAL_NO_SERVICE_S)}

    def api_now(self):
        with self.lock:
            row, ping_, extra = dict(self.sample), dict(self.ping), dict(self.extra)
            action = dict(self.action)
            rv, sv = self.revert, self.survey
            trial = json.loads(json.dumps(self.trial_state)) if self.trial_state else None
            info = {
                "sample_age": round(time.time() - self.sample_ts, 1) if self.sample_ts else None,
                "modem_ok": self.modem_ok, "login_ok": self.login_ok, "login_error": self.login_error,
                "has_password": self.has_password,
                "last_write": self.persist.get("last_write", 0), "last_write_name": self.persist.get("last_write_name"),
                "paused_until": self.paused_until if self.is_paused() else 0, "path": dict(self.path),
            }
        if info["path"].get("ok") is False:
            ping_ = {}    # the probes left through another modem: their numbers are not this modem's
        info["write_gap_left"] = max(0, int(WRITE_GAP_S - (time.time() - info["last_write"])))
        info["work_now"] = in_work(datetime.now(), self.work_hours)
        if trial and trial.get("until"):
            trial["left"] = max(0, int(trial["until"] - time.time()))
        cfg = extra.get("config", {})
        return {
            "row": row, "ping": ping_, "info": info, "scells": extra.get("scells", []), "config": cfg,
            "bands_enabled": self.drv.mask_bands(cfg.get("lte_band_lock")), "action": action,
            "revert": {"name": rv["name"], "due_in": int(rv["due"] - time.time()), "inverse": rv["inverse"]} if rv else None,
            "survey": {"label": sv["label"], "got": len(sv["rows"]), "n": sv["n"],
                       "phase": sv.get("phase", "sampling")} if sv else None,
            "trial": trial, "ngbr_count": len(extra.get("ngbr", [])),
        }

    def api_overview(self):
        n = self.api_now()
        r, st = n["row"], self.strategy.status()
        keep = ("mode", "network_type", "ppp_status", "earfcn", "pci", "band", "bw", "cell_id", "rsrp", "rsrq",
                "sinr", "nr_arfcn", "nr_pci", "nr_rsrp", "nr_sinr", "rx_bps", "tx_bps", "link_s")
        return {"id": self.id, "name": self.name, "side": self.cfg["side"], "azimuth": self.cfg["azimuth"],
                "model": self.drv.model, "row": {k: r.get(k, "") for k in keep},
                "mode_label": self.drv.NET_MODES.get(r.get("mode"), r.get("mode", "")),
                "ping": {k: n["ping"].get(k) for k in ("avg", "max", "loss")}, "info": n["info"],
                "busy": n["action"].get("busy"), "trial": bool(n["trial"] and not n["trial"].get("outcome")),
                "strategy": {k: st[k] for k in ("phase", "state", "frozen", "last", "config_error", "hold_until",
                                                "hold_reason", "probation_left", "next_promote", "protected_now", "quiet_until",
                                                "actions_today", "max_actions")},
                "promote_blockers": st["signals"].get("promote_blockers") or [],
                "traffic": self.traffic.brief()}

    def api_history(self, hours):
        since = time.time() - hours * 3600
        with self.lock:
            rows = [h for h in self.history if h[0] >= since]
        rows = downsample(rows, 720)
        marks = [{"t": datetime.fromisoformat(e["ts"]).timestamp(), "type": e["type"],
                  "label": e.get("to") or e.get("action") or e["type"]}
                 for e in self.event.read(2000, since)
                 if e["type"] in ("pcc_change", "write", "auto_revert", "disconnected", "nr_attach", "nr_detach")]
        return {"t": [r[0] for r in rows], "sinr": [r[1] for r in rows], "rsrq": [r[2] for r in rows],
                "rsrp": [r[3] for r in rows], "ping": [r[4] for r in rows], "loss": [r[5] for r in rows],
                "nr_sinr": [r[7] for r in rows], "marks": marks}

    def api_neighbours(self):
        with self.lock:
            row, extra = dict(self.sample), dict(self.extra)
        cells = [dict(c) for c in extra.get("ngbr", [])]
        sc = {(s["earfcn"], s["pci"]) for s in extra.get("scells", [])}
        enabled = self.drv.mask_bands(extra.get("config", {}).get("lte_band_lock"))
        for c in cells:
            c["role"] = "PCC" if (c["earfcn"], c["pci"]) == (row.get("earfcn"), row.get("pci")) else \
                "SCC" if (c["earfcn"], c["pci"]) in sc else ""
            c["band_enabled"] = (not c["band"]) or int(c["band"]) in enabled
        cfg = extra.get("config", {})
        return {"cells": cells, "lock": {"pci": cfg.get("lte_pci_lock", ""), "earfcn": cfg.get("lte_earfcn_lock", "")}}

    def api_stability(self):
        acts = {}
        for e in self.event.read(20000, time.time() - 8 * 86400):
            if e["type"] in ("strategy_demote", "strategy_promote", "strategy_reboot", "strategy_refresh"):
                a = acts.setdefault(e["ts"][:10], {"actions": 0, "reboots": 0})
                a["actions"] += 1
                a["reboots"] += e["type"] in ("strategy_reboot", "strategy_refresh")
        return stability(self.dir, self.work_hours, days=7, poll_s=POLL_S, actions=acts)

    def days(self):
        return sorted(os.path.basename(p)[:10] for p in glob.glob(os.path.join(self.dir, "????-??-??.csv")))

    def replay(self, day, detect=False):
        p = os.path.join(self.dir, day + ".csv")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not os.path.exists(p):
            raise ValueError("no data for %s" % day)
        writes = [datetime.fromisoformat(e["ts"]).timestamp() for e in self.event.read(20000)
                  if e["type"] in ("write", "proxy_write")]
        return strategy.replay(p, self.strategy.cfg, writes, detect=detect)


# --- actions -----------------------------------------------------------------
class Actions:
    def __init__(self, modem):
        self.m = modem

    @property
    def drv(self):
        return self.m.drv

    def config(self):
        try:
            return self.drv.config()
        except Exception as e:
            return {"error": str(e)}

    def validate(self, name, p):
        d = self.drv
        if name == "reboot":
            return {}
        if name == "data_pause":
            # failover test: mobile data off for a few minutes, the modem itself stays reachable
            try:
                minutes = float(p.get("minutes", 3))
            except (TypeError, ValueError):
                raise ValueError("minutes must be a number")
            return {"minutes": max(1.0, min(10.0, minutes))}
        if name == "network_mode":
            if p.get("mode") not in d.NET_MODES:
                raise ValueError("unknown mode")
            return {"mode": p["mode"]}
        if name == "band_mask":
            mask = d.BAND_PRESETS.get(p.get("preset"), p.get("mask", ""))
            try:
                m = int(mask, 16)
            except (TypeError, ValueError):
                raise ValueError("bad mask")
            if not m or m & ~d.all_lte_mask:
                raise ValueError("mask must be a non-empty subset of supported bands (%s)" % hex(d.all_lte_mask))
            return {"mask": "0x%010x" % m}
        if name == "cell_lock":
            pci, earfcn = str(p.get("pci", "")), str(p.get("earfcn", ""))
            if not (pci.isdigit() and earfcn.isdigit()):
                raise ValueError("pci and earfcn must be numbers (0/0 = clear)")
            return {"pci": pci, "earfcn": earfcn, "reboot": bool(p.get("reboot", True))}
        raise ValueError("unknown action")

    def apply(self, name, params):
        """Perform the write. Returns the modem's response(s)."""
        d, res = self.drv, []
        if name == "reboot":
            res.append(d.reboot())
        elif name == "data_pause":
            res.append(d.data_off())
            try:
                time.sleep(params["minutes"] * 60)
            finally:
                res.append(d.data_on())
        elif name == "network_mode":
            res.append(d.set_network_mode(params["mode"]))
        elif name == "band_mask":
            res.append(d.set_band_mask(params["mask"]))
        elif name == "cell_lock":
            res.append(d.set_cell_lock(params["pci"], params["earfcn"]))
            if params.get("reboot"):
                time.sleep(2)
                res.append(d.reboot())
        return res

    def inverse(self, name, before):
        """Parameters that restore the pre-write configuration, or None."""
        if name == "network_mode" and before.get("net_select") in self.drv.NET_MODES:
            return {"mode": before["net_select"]}
        if name == "band_mask" and before.get("lte_band_lock"):
            return {"mask": before["lte_band_lock"]}
        if name == "cell_lock":
            return {"pci": before.get("lte_pci_lock") or "0", "earfcn": before.get("lte_earfcn_lock") or "0",
                    "reboot": True}
        return None

    def start(self, name, raw, force=False, revert_min=0, origin="user", extra=None):
        m = self.m
        params = self.validate(name, raw)
        with m.lock:
            if m.action.get("busy"):
                raise ValueError("another action is in progress")
            if m.is_paused() and origin != "auto_revert":
                raise ValueError("daemon is paused; resume it first")
            gap = time.time() - m.persist.get("last_write", 0)
            if gap < WRITE_GAP_S and not force:
                raise ValueError("last write was %d s ago; wait %d s or force" % (gap, WRITE_GAP_S - gap))
            m.action = {"busy": True, "name": name, "params": params, "phase": "starting",
                        "started": time.time(), "origin": origin}
        threading.Thread(target=self._run, args=(name, params, revert_min, origin, extra or {}), daemon=True).start()
        return params

    def _phase(self, phase):
        with self.m.lock:
            self.m.action["phase"] = phase
        log.info("[%s] action phase: %s", self.m.id, phase)

    def _run(self, name, params, revert_min, origin, extra):
        ok, err, before, before_m = self.write(name, params, origin, **extra)
        rv = None
        if ok and revert_min > 0:
            inv = self.inverse(name, before)
            if inv:
                rv = {"name": name, "inverse": inv, "before": before_m, "minutes": revert_min,
                      "due": time.time() + revert_min * 60, "applied_at": time.time()}
                threading.Thread(target=self._revert_watch, args=(rv,), daemon=True).start()
        with self.m.lock:
            self.m.action = {"busy": False, "last": {"name": name, "ok": ok, "error": err, "ts": now_iso()}}
            if rv:
                self.m.revert = rv

    def write(self, name, params, origin, **extra):
        """One write, synchronously: apply, wait for the link, log it with before/after config.
        The caller owns m.action (busy) and the rate limit."""
        m = self.m
        ok, err, res, after = False, "", [], {}
        before = self.config()
        before_m = m.metrics_window(300)
        try:
            self._phase("writing")
            if name != "reboot" and not m.login_ok:
                self.drv.ensure_login()
            res = self.apply(name, params)
            ok = all(self.drv.ok(r) for r in res) or name == "reboot"
            with m.lock:
                m.persist["last_write"] = time.time()
                m.persist["last_write_name"] = name
                m.save_persist()
            self._phase("waiting for link (30–90 s)")
            time.sleep(15)
            if name == "reboot" or params.get("reboot"):
                # the modem may still answer for a few seconds after accepting a reboot
                t_end = time.time() + 60
                while time.time() < t_end and m.modem_ok and time.time() - m.sample_ts < 10:
                    time.sleep(2)
            t_end = time.time() + 240
            while time.time() < t_end:
                with m.lock:
                    up = m.modem_ok and m.sample.get("ppp_status") == "ppp_connected" and time.time() - m.sample_ts < 10
                if up:
                    break
                time.sleep(3)
            time.sleep(10)
            after = self.config()
        except Exception as e:
            err = str(e)
            log.error("[%s] action %s failed\n%s", m.id, name, traceback.format_exc())
        m.event("write", action=name, params=params, origin=origin, ok=ok, error=err, response=res,
                before=before, after=after, before_metrics=before_m, **extra)
        return ok, err, before, before_m

    def _revert_watch(self, rv):
        m = self.m
        while time.time() < rv["due"] or m.is_paused():   # never log in over the user's own session
            time.sleep(5)
            with m.lock:
                if m.revert is not rv:
                    return  # cancelled ("keep") or superseded
        window = min(rv["minutes"] * 60, max(60, time.time() - rv["applied_at"] - 120))
        now_m = m.metrics_window(window)
        b = rv["before"]
        worse = []
        if b["sinr"] is not None and now_m["sinr"] is not None and now_m["sinr"] < b["sinr"] - 1.0:
            worse.append("sinr %.1f < %.1f" % (now_m["sinr"], b["sinr"]))
        if b["loss"] is not None and now_m["loss"] is not None and now_m["loss"] > b["loss"] + 2.0:
            worse.append("loss %.1f%% > %.1f%%" % (now_m["loss"], b["loss"]))
        with m.lock:
            if m.revert is not rv:
                return
            m.revert = None
        if worse:
            m.event("auto_revert", action=rv["name"], reason=", ".join(worse), before=b, after=now_m)
            try:
                self.start(rv["name"], rv["inverse"], force=True, origin="auto_revert")
            except ValueError as e:
                m.event("auto_revert_failed", error=str(e))
        else:
            m.event("auto_revert_kept", action=rv["name"], before=b, after=now_m)


# --- cell trial --------------------------------------------------------------
class Trial:
    """Baseline -> lock + reboot -> verify -> measure -> keep/revert. Holds the modem's action slot (busy)
    throughout, so no other write can interleave. While the lock is applied its inverse is kept in
    state.json, so a daemon restart mid-trial still reverts."""

    def __init__(self, modem):
        self.m = modem
        self.decision = None
        self.cancel = threading.Event()
        self.down_since = None

    @property
    def a(self):
        return self.m.actions

    def start(self, raw, force=False, work_ok=False, origin="user"):
        m = self.m
        earfcn, pci = str(raw.get("earfcn", "")).strip(), str(raw.get("pci", "")).strip()
        if not (earfcn.isdigit() and pci.isdigit()) or earfcn == "0":
            raise ValueError("EARFCN and PCI must be numbers")
        band = band_of(earfcn)
        if not band:
            raise ValueError("EARFCN %s is not in a supported LTE band" % earfcn)
        p = {}
        for k, lo, hi in (("minutes", 1, 30), ("dl_mb", 0, 100), ("ul_mb", 0, 50)):
            try:
                p[k] = float(raw.get(k, TRIAL_DEFAULTS[k]))
            except (TypeError, ValueError):
                raise ValueError("%s must be a number" % k)
            if not lo <= p[k] <= hi:
                raise ValueError("%s must be between %s and %s" % (k, lo, hi))
        with m.lock:
            mask = m.extra.get("config", {}).get("lte_band_lock")
            pcc = "%s:%s" % (m.sample.get("earfcn"), m.sample.get("pci"))
        if int(band) not in m.drv.mask_bands(mask):
            raise ValueError("B%s is disabled in the band mask (%s); enable it first" % (band, mask))
        if pcc == "%s:%s" % (earfcn, pci):
            raise ValueError("%s:%s is already the PCC" % (earfcn, pci))
        if in_work(datetime.now(), m.work_hours) and not work_ok:
            raise ValueError("working hours (%s): confirm to start anyway" % m.settings["work_hours"])
        with m.lock:
            if m.action.get("busy"):
                raise ValueError("another action is in progress")
            if m.is_paused():
                raise ValueError("daemon is paused; resume it first")
            gap = time.time() - m.persist.get("last_write", 0)
            if gap < WRITE_GAP_S and not force:
                raise ValueError("last write was %d s ago; wait %d s or force" % (gap, WRITE_GAP_S - gap))
            self.decision = None
            self.cancel.clear()
            m.trial_state = {"id": datetime.now().strftime("%Y%m%d-%H%M%S"), "cell": "%s:%s" % (earfcn, pci),
                             "earfcn": earfcn, "pci": pci, "band": band, "params": p, "origin": origin,
                             "phase": "baseline", "until": time.time() + p["minutes"] * 60, "started": now_iso(),
                             "before": None, "after": None, "outcome": None, "reason": ""}
            m.action = {"busy": True, "name": "cell_trial", "phase": "baseline", "started": time.time(),
                        "origin": origin}
        threading.Thread(target=self._run, daemon=True, name="trial-" + m.id).start()
        return m.trial_state

    def decide(self, keep):
        with self.m.lock:
            t = self.m.trial_state
            if not t or t["outcome"]:
                raise ValueError("no trial in progress")
        self.decision = "keep" if keep else "revert"
        self.cancel.set()

    # --- internals ---
    def _phase(self, phase, seconds=None):
        m = self.m
        with m.lock:
            m.trial_state["phase"] = phase
            m.trial_state["until"] = time.time() + seconds if seconds else None
            m.action["phase"] = "trial: " + phase
        log.info("[%s] trial phase: %s", m.id, phase)

    def _wait(self, seconds, check=None):
        """Sleep up to `seconds`; returns early with a reason on cancel/decision or when check() returns one."""
        end = time.time() + seconds
        while time.time() < end:
            if self.cancel.wait(min(5, max(0.1, end - time.time()))):
                return self.decision or "cancelled"
            if check:
                why = check()
                if why:
                    return why
        return None

    def _safety(self):
        """Reason to revert at once, or None: loss over the last minute, or no service for 60 s."""
        m, now = self.m, time.time()
        with m.lock:
            recent = [h[5] for h in m.history if now - h[0] <= 60 and h[5] is not None]
            up = m.modem_ok and m.sample.get("ppp_status") == "ppp_connected" and m.sample.get("earfcn") \
                and now - m.sample_ts < 15
        if up:
            self.down_since = None
        else:
            self.down_since = self.down_since or now
            if now - self.down_since >= TRIAL_NO_SERVICE_S:
                return "no service for %d s" % TRIAL_NO_SERVICE_S
        if len(recent) >= 3 and sum(recent) / len(recent) > TRIAL_LOSS_PCT:
            return "loss %.0f%% > %d%% over the last minute" % (sum(recent) / len(recent), TRIAL_LOSS_PCT)
        return None

    def _measure(self, label):
        t = self.m.trial_state
        res = self.m.measure(t["params"]["minutes"] * 60, t["cell"])
        self._phase(label + ": throughput test", 90)
        res.update(self.m.speed_test(int(t["params"]["dl_mb"] * 1e6), int(t["params"]["ul_mb"] * 1e6)))
        return res

    def _run(self):
        m = self.m
        t = m.trial_state
        tid, origin = t["id"], "trial:" + t["origin"]
        self.down_since = None
        locked, outcome, reason = False, "error", ""
        cfg_before = self.a.config()
        m.event("trial_start", trial=tid, cell=t["cell"], band=t["band"], params=t["params"], before=cfg_before)
        try:
            # 1. baseline on the current setup
            if self._wait(t["params"]["minutes"] * 60):
                outcome, reason = "cancelled", "cancelled during baseline"
                return
            t["before"] = self._measure("baseline")
            m.event("trial_baseline", trial=tid, metrics=t["before"])
            if self.cancel.is_set():
                outcome, reason = "cancelled", "cancelled during baseline"
                return
            # 2. lock + reboot (the lock only applies after a full reboot)
            self._phase("locking + reboot", 150)
            inv = self.a.inverse("cell_lock", cfg_before)
            with m.lock:
                m.persist["trial"] = {"id": tid, "inverse": inv}
                m.save_persist()
            locked = True
            ok, err, _, _ = self.a.write("cell_lock", {"pci": t["pci"], "earfcn": t["earfcn"], "reboot": True},
                                         origin, trial=tid)
            if not ok:
                outcome, reason = "reverted", "lock write failed: %s" % (err or "modem rejected it")
                return
            # 3. verify the requested cell became PCC
            self._phase("verifying PCC", TRIAL_VERIFY_S)
            def on_target():
                with m.lock:
                    return "ok" if "%s:%s" % (m.sample.get("earfcn"), m.sample.get("pci")) == t["cell"] \
                        and m.sample.get("ppp_status") == "ppp_connected" else None
            why = self._wait(TRIAL_VERIFY_S, on_target)
            if why != "ok":
                outcome = "reverted"
                reason = "cell not available" if why is None else "reverted by user"
                return
            m.event("trial_locked", trial=tid, cell=t["cell"])
            # 4. measure on the new cell
            self._phase("measuring", t["params"]["minutes"] * 60)
            why = self._wait(t["params"]["minutes"] * 60, self._safety)
            if why:
                outcome, reason = ("kept", "kept by user before the measurement ended") if why == "keep" else \
                    ("reverted", "reverted by user" if why in ("revert", "cancelled") else why)
                return
            t["after"] = self._measure("measuring")
            m.event("trial_measured", trial=tid, metrics=t["after"])
            # 5. the user decides; safety checks keep running
            self._phase("waiting for your decision", TRIAL_DECIDE_S)
            why = self._wait(TRIAL_DECIDE_S, self._safety)
            if why == "keep":
                outcome, reason = "kept", "kept by user"
            else:
                outcome = "reverted"
                reason = {None: "no decision within %d min" % (TRIAL_DECIDE_S // 60),
                          "revert": "reverted by user"}.get(why, why)
        except Exception as e:
            log.error("[%s] trial failed\n%s", m.id, traceback.format_exc())
            outcome, reason = ("reverted" if locked else "error"), "error: %s" % e
        finally:
            if outcome == "reverted" and locked:
                self._phase("reverting: unlock + reboot", 150)
                self._revert(tid, origin)
            elif outcome == "kept":
                with m.lock:
                    m.persist.pop("trial", None)
                    m.save_persist()
            with m.lock:
                t["outcome"], t["reason"], t["phase"], t["until"] = outcome, reason, "done", None
                m.action = {"busy": False, "last": {"name": "cell_trial", "ok": outcome != "error",
                                                    "error": reason if outcome == "error" else "", "ts": now_iso()}}
            m.event("trial_end", trial=tid, cell=t["cell"], outcome=outcome, reason=reason,
                    baseline=t["before"], measured=t["after"], before=cfg_before, after=self.a.config())

    def _revert(self, tid, origin):
        m = self.m
        with m.lock:
            inv = (m.persist.get("trial") or {}).get("inverse") or {"pci": "0", "earfcn": "0", "reboot": True}
        # safety revert: not subject to the write rate limit
        ok, err, _, _ = self.a.write("cell_lock", inv, origin, trial=tid, revert=True)
        if ok:
            with m.lock:
                m.persist.pop("trial", None)
                m.save_persist()
        else:
            m.event("trial_revert_failed", trial=tid, error=err)

    def recover(self):
        """A trial lock left behind by a restart: revert it once the modem is reachable and logged in."""
        m = self.m
        with m.lock:
            pend = m.persist.get("trial")
        if not pend:
            return
        def run():
            for _ in range(60):
                if m.modem_ok and m.login_ok:
                    break
                time.sleep(5)
            with m.lock:
                if m.action.get("busy"):
                    return
                m.action = {"busy": True, "name": "cell_trial", "phase": "reverting interrupted trial",
                            "started": time.time(), "origin": "trial_recovery"}
            m.event("trial_recovery", trial=pend["id"], inverse=pend["inverse"])
            try:
                self._revert(pend["id"], "trial_recovery")
            finally:
                with m.lock:
                    m.action = {"busy": False, "last": {"name": "trial_recovery", "ok": True, "error": "",
                                                        "ts": now_iso()}}
        threading.Thread(target=run, daemon=True, name="trial-recover-" + m.id).start()


# --- strategy ----------------------------------------------------------------
class StrategyRunner:
    """Feeds live samples to the strategy Engine and carries out (or, in dry-run, only logs) its decisions."""

    def __init__(self, modem):
        self.m = modem
        self.path = strategy_path(modem.id)
        self.state_path = os.path.join(modem.dir, "strategy-state.json")
        self.lock = threading.Lock()
        self.cfg_mtime = None
        self.cfg_error = ""
        self.cfg = None
        self.eng = None
        self.resync = True
        self._load_cfg()
        state = None
        try:
            with open(self.state_path) as f:
                state = dict(strategy.fresh_state(), **json.load(f))
        except (OSError, ValueError):
            pass
        self.eng = strategy.Engine(self.cfg, state)

    def _load_cfg(self):
        try:
            mt = os.path.getmtime(self.path) if os.path.exists(self.path) else None
            if mt == self.cfg_mtime and self.cfg:
                return
            cfg = strategy.load_config(self.path, STRATEGY_EXAMPLE)
            self.cfg_mtime = os.path.getmtime(self.path)
            self.cfg, self.cfg_error = cfg, ""
            if self.eng:
                if self.eng.cfg.get("phase") != cfg["phase"]:
                    self.resync = True   # dry-run state is virtual; real phases start from the modem's mode
                self.eng.cfg = cfg
                self.m.event("strategy_config", phase=cfg["phase"])
        except (OSError, ValueError) as e:
            # keep running with the last good config; with none, observe only
            self.cfg_error = "%s: %s" % (os.path.basename(self.path), e)
            if not self.cfg:
                self.cfg = strategy.default_config()
            log.warning("[%s] %s", self.m.id, self.cfg_error)

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.eng.s, f)
        os.replace(tmp, self.state_path)

    def real(self, kind):
        phase = self.cfg["phase"]
        return phase == "full" or (phase == "demote" and kind == "demote") or \
            (kind == "refresh" and self.cfg.get("refresh_live")) or \
            (kind in ("heal", "heal_limit") and self.cfg.get("heal_live")) or \
            kind in ("freeze", "unfreeze", "adopt", "hold_end")

    def tick(self, row):
        """Called by the poller after every sample."""
        m = self.m
        self._load_cfg()
        with m.lock:
            blocked = bool(m.action.get("busy")) or m.is_paused()
            last_write = m.persist.get("last_write", 0)
        with self.lock:
            observed = strategy.mode_state(row.get("mode"))
            if self.resync and observed:
                self.resync = False
                s = self.eng.s
                if s["state"] not in ("HOLD", observed):
                    m.event("strategy_resync", **{"from": s["state"], "to": observed})
                    s.update(state=observed, pending=None, probation_until=0)
                self._save()
            decisions = self.eng.step(time.time(), row, {"blocked": blocked, "last_write": last_write})
            for d in decisions:
                self._carry_out(d)
            if decisions:
                self._save()

    def _notify(self, what, body):
        notify("%s: %s" % (self.m.name, what), body, self.cfg.get("notify_ntfy_url"))

    def _carry_out(self, d):
        m = self.m
        kind, real = d["kind"], self.real(d["kind"])
        snap = {k: v for k, v in d["signals"].items() if k != "promote_blockers"}
        if not real:
            m.event("would_" + kind, reason=d["reason"], state=d["state"], phase=self.cfg["phase"], signals=snap)
            self.eng.commit(d)   # dry-run: evolve as if done, so rate limits/backoff are realistic
            return
        if kind in ("demote", "promote", "reboot", "refresh", "heal"):
            name, params = ("reboot", {}) if kind in ("reboot", "refresh", "heal") else \
                ("network_mode", {"mode": strategy.MODE_FOR["LTE_SAFE" if kind == "demote" else "AUTO"]})
            try:
                m.actions.start(name, params, force=True, origin="strategy",
                                extra={"strategy": kind, "reason": d["reason"], "signals": snap})
            except ValueError as e:
                log.info("[%s] strategy %s deferred: %s", m.id, kind, e)
                return     # not committed: evaluated again on the next sample
            self.eng.commit(d)
            m.event("strategy_" + kind, reason=d["reason"], state=d["state"], signals=snap)
            self._notify({"demote": "switched to 4G only", "promote": "switched back to 4G+5G",
                          "reboot": "rebooting the modem",
                          "refresh": "rebooting the modem to leave a weak 5G cell",
                          "heal": "rebooting the modem: no data passes"}[kind], d["reason"])
            if d.get("then_freeze"):
                self._notify("strategy frozen", d["reason"])
        else:
            self.eng.commit(d)
            m.event("strategy_" + kind, reason=d["reason"], state=d["state"])
            if kind == "freeze":
                self._notify("strategy frozen", d["reason"])
            elif kind == "heal_limit":
                self._notify("link dead, heal limit reached", d["reason"])

    # --- user controls ---
    def hold(self, hours=None, until=None):
        t = time.time()
        if until == "tomorrow":
            end = datetime.combine(datetime.now().date() + timedelta(days=1), datetime.min.time()) + timedelta(hours=6)
            end, label = end.timestamp(), "until tomorrow 06:00"
        else:
            hours = max(0.25, min(48.0, float(hours or 1)))
            end, label = t + hours * 3600, "for %g h" % hours
        with self.lock:
            self.eng.hold(end, label)
            self._save()
        self.m.event("strategy_hold", until=datetime.fromtimestamp(end).isoformat(timespec="minutes"), label=label)

    def quiet(self, minutes, by):
        """Meeting: no return to 4G+5G for `minutes` (0 = end the block now)."""
        until = time.time() + minutes * 60 if minutes else 0
        with self.lock:
            self.eng.quiet(until)
            self._save()
        if until:
            self.m.event("strategy_quiet", until=datetime.fromtimestamp(until).isoformat(timespec="minutes"), by=by)
        else:
            self.m.event("strategy_quiet_end", by=by)

    def resume(self):
        with self.m.lock:
            mode = self.m.sample.get("mode")
        with self.lock:
            self.eng.resume(mode)
            self._save()
        self.m.event("strategy_resume", state=self.eng.s["state"])

    def force(self, to, origin):
        if to not in strategy.MODE_FOR:
            raise ValueError("state must be AUTO or LTE_SAFE")
        self.m.actions.start("network_mode", {"mode": strategy.MODE_FOR[to]}, force=True, origin=origin,
                             extra={"strategy": "force_" + to})
        with self.lock:
            self.eng.forced(to, time.time())
            self._save()
        self.m.event("strategy_force", to=to, by=origin)

    def status(self):
        t = time.time()
        with self.lock:
            s = json.loads(json.dumps(self.eng.s))
            sig = dict(self.eng.sig)
            nxt = self.eng.next_promote(t)
            acts = self.eng._count_today("actions", t)
            reboots = self.eng._count_today("reboots", t)
            refreshes = self.eng._count_today("refreshes", t)
            nxt_refresh = self.eng.next_refresh(t)
            heals = self.eng._count_today("heals", t)
            nxt_heal = self.eng.next_heal(t)
            prot = self.eng.protected(datetime.now())
        c = self.cfg
        return {"phase": c["phase"], "config_error": self.cfg_error, "config_file": os.path.basename(self.path),
                "state": s["state"], "hold_until": s["hold_until"] or None, "hold_reason": s["hold_reason"],
                "frozen": s["frozen"], "quiet_until": s.get("quiet_until") if s.get("quiet_until", 0) > t else None,
                "probation_left": max(0, int(s["probation_until"] - t)), "last": s["last"],
                "next_promote": nxt if nxt > t else None, "backoff_h": self.eng.backoff_s(t) / 3600,
                "actions_today": acts, "max_actions": c["max_actions_day"], "reboots_today": reboots,
                "refreshes_today": refreshes, "next_refresh": nxt_refresh if nxt_refresh > t else None,
                "heals_today": heals, "next_heal": nxt_heal if nxt_heal > t else None,
                "protected_now": prot, "signals": sig,
                "config": {k: v for k, v in c.items() if not k.startswith("_") and k != "notify_ntfy_url"},
                "notify": "ntfy" if c["notify_ntfy_url"] else "off"}
