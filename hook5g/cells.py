"""Running table of every LTE cell seen as PCC, SCC or neighbour (data/cells.json)."""
import csv
import glob
import json
import os
import threading
from datetime import datetime

from .lte import band_of, fnum

KEEP = 240                  # recent values per metric kept for the median
GOOD_PCC_SINR = 8.0         # dB, when the cell was PCC
GOOD_NGBR_RSRP = -80.0      # dBm, when the cell was not PCC
GOOD_EVENT_GAP_S = 6 * 3600  # re-announce the same good cell at most this often


def _median(v):
    v = sorted(v)
    n = len(v)
    return None if not n else v[n // 2] if n % 2 else round((v[n // 2 - 1] + v[n // 2]) / 2, 1)


class CellTracker:
    def __init__(self, path, on_good=None):
        self.path = path
        self.on_good = on_good      # callback(cell_summary, reason) for live sightings
        self.lock = threading.Lock()
        self.cells = {}
        self.dirty = False
        try:
            with open(path) as f:
                self.cells = json.load(f)
        except (OSError, ValueError):
            pass

    def observe(self, ts, pcc, scells, ngbr, live=True):
        """One poll: pcc = {earfcn, pci, rsrp, rsrq, sinr}; scells = [{earfcn, pci}]; ngbr = parse_ngbr()."""
        seen = {}
        for c in ngbr:
            if c["earfcn"] and c["pci"]:
                seen[(c["earfcn"], c["pci"])] = {"role": "ngbr", "rsrp": c["rsrp"], "rsrq": c["rsrq"], "sinr": None}
        for s in scells:
            if s["earfcn"] and s["pci"]:
                seen.setdefault((s["earfcn"], s["pci"]), {"rsrp": None, "rsrq": None, "sinr": None})["role"] = "scc"
        if pcc and pcc.get("earfcn") and pcc.get("pci"):
            seen[(pcc["earfcn"], pcc["pci"])] = {"role": "pcc", "rsrp": fnum(pcc.get("rsrp")),
                                                 "rsrq": fnum(pcc.get("rsrq")), "sinr": fnum(pcc.get("sinr"))}
        good = []
        with self.lock:
            for (earfcn, pci), m in seen.items():
                key = "%s:%s" % (earfcn, pci)
                c = self.cells.get(key)
                if not c:
                    c = self.cells[key] = {"earfcn": earfcn, "pci": pci, "band": band_of(earfcn), "first": ts,
                                           "count": 0, "roles": {}, "best": {}, "recent": {}}
                c["last"] = ts
                c["count"] += 1
                c["roles"][m["role"]] = c["roles"].get(m["role"], 0) + 1
                for k in ("rsrp", "rsrq", "sinr"):
                    v = m[k]
                    if v is None or (k == "sinr" and m["role"] != "pcc"):
                        continue
                    if c["best"].get(k) is None or v > c["best"][k]:
                        c["best"][k] = v
                    r = c["recent"].setdefault(k, [])
                    r.append(v)
                    del r[:-KEEP]
                why = ""
                if m["role"] == "pcc" and m["sinr"] is not None and m["sinr"] >= GOOD_PCC_SINR:
                    why = "PCC SINR %+.1f dB" % m["sinr"]
                elif m["role"] != "pcc" and m["rsrp"] is not None and m["rsrp"] >= GOOD_NGBR_RSRP:
                    why = "neighbour RSRP %.0f dBm" % m["rsrp"]
                if why:
                    prev = c.get("good")
                    c["good"] = {"ts": ts, "why": why, "rsrp": m["rsrp"], "sinr": m["sinr"]}
                    if live and (not prev or _age(prev["ts"], ts) > GOOD_EVENT_GAP_S):
                        good.append((self._summary(key, c), why))
            self.dirty = True
        if self.on_good:
            for s, why in good:
                self.on_good(s, why)

    def _summary(self, key, c):
        med = {k: _median(c["recent"].get(k, [])) for k in ("rsrp", "rsrq", "sinr")}
        return {"cell": key, "earfcn": c["earfcn"], "pci": c["pci"], "band": c["band"], "first": c["first"],
                "last": c["last"], "count": c["count"], "roles": c["roles"], "best": c["best"], "median": med,
                "good": c.get("good")}

    def list(self):
        with self.lock:
            out = [self._summary(k, c) for k, c in self.cells.items()]
        out.sort(key=lambda c: (not c["good"], -(c["median"]["rsrp"] if c["median"]["rsrp"] is not None else -999)))
        return out

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            data = json.dumps(self.cells, separators=(",", ":"))
            self.dirty = False
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            f.write(data)
        os.replace(tmp, self.path)

    def backfill(self, data_dir):
        """Build the table from existing CSV and neighbour logs (no events). Neighbours were logged once a
        minute there, so their counts are lower than for live tracking."""
        rows = []
        for p in sorted(glob.glob(os.path.join(data_dir, "????-??-??.csv"))):
            with open(p, newline="") as f:
                for r in csv.DictReader(f):
                    scells = [{"earfcn": x.split(":")[1], "pci": x.split(":")[2]}
                              for x in (r.get("scells") or "").split() if x.count(":") == 2]
                    rows.append((r["ts"], {"earfcn": r["earfcn"], "pci": r["pci"], "rsrp": r["rsrp"],
                                           "rsrq": r["rsrq"], "sinr": r["sinr"]}, scells, []))
        for p in sorted(glob.glob(os.path.join(data_dir, "????-??-??-ngbr.jsonl"))):
            with open(p) as f:
                for ln in f:
                    try:
                        o = json.loads(ln)
                    except ValueError:
                        continue
                    rows.append((o["ts"], None, [], o.get("ngbr") or []))
        rows.sort(key=lambda x: x[0])
        for ts, pcc, scells, ngbr in rows:
            self.observe(ts, pcc, scells, ngbr, live=False)
        self.save()
        return len(rows)


def _age(a, b):
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except ValueError:
        return 1e9
