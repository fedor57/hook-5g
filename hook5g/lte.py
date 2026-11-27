"""LTE parsing helpers shared by the poller, the cell tracker and the reports."""

# Downlink EARFCN ranges of the bands the MC889 supports (3GPP TS 36.101)
EARFCN_BANDS = [(0, 599, 1), (1200, 1949, 3), (2750, 3449, 7), (3450, 3799, 8), (6150, 6449, 20),
                (9210, 9659, 28), (9920, 10359, 32), (37750, 38249, 38), (38650, 39649, 40)]


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def hex2dec(v):
    try:
        return str(int(v, 16)) if v else ""
    except ValueError:
        return v


def band_of(earfcn):
    """LTE band derived from the downlink EARFCN. The modem's own band fields
    (lte_ca_pcell_band, scell band) lag behind PCC changes, so never trust them."""
    e = fnum(earfcn)
    if e is None:
        return ""
    for lo, hi, b in EARFCN_BANDS:
        if lo <= e <= hi:
            return str(b)
    return ""


def parse_scells(s):
    """lte_multi_ca_scell_info: idx,pci,?,band,earfcn,bw;..."""
    out = []
    for part in (s or "").split(";"):
        f = part.split(",")
        if len(f) >= 6 and f[1]:
            out.append({"pci": f[1], "band": band_of(f[4]) or f[3], "earfcn": f[4], "bw": f[5]})
    return out


def parse_ngbr(s):
    """ngbr_cell_info: earfcn,pci,rsrq,rsrp,rssi;..."""
    out = []
    for part in (s or "").split(";"):
        f = part.split(",")
        if len(f) >= 5 and f[0]:
            out.append({"earfcn": f[0], "pci": f[1], "band": band_of(f[0]),
                        "rsrq": fnum(f[2]), "rsrp": fnum(f[3]), "rssi": fnum(f[4])})
    out.sort(key=lambda c: -(c["rsrp"] if c["rsrp"] is not None else -999))
    return out
