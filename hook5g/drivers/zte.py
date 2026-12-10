"""ZTE 5G CPEs with the goform web API: one shared driver, one small subclass per model.

Login (WEB_ATTR_IF_SUPPORT_SHA256=2 on both MC889 and MC888):
    password = SHA256(SHA256(pw) + LD)          LD from cmd=LD
    the user name goes in a model-specific form field ("username" on the MC889, "user" on the MC888)
Set commands (ACCESSIBLE_ID_SUPPORT=1, every goformId except LOGIN):
    AD = SHA256(SHA256(wa_inner_version + cr_version) + RD)   RD from cmd=RD, fresh per call
SHA256 is rendered as uppercase hex, as in the modem's util.js.
"""
import hashlib
import threading
import time

import requests

from ..lte import band_of, fnum, hex2dec, parse_ngbr, parse_scells
from ..util import parse_ping
from ..traffic import counters
from .base import Driver, DriverError, LoginBlocked

READ_FIELDS = [
    "loginfo", "ppp_status", "network_type", "net_select",
    "wan_active_channel", "wan_active_band", "lte_ca_pcell_band", "lte_ca_pcell_bandwidth",
    "lte_pci", "cell_id", "rmcc", "rmnc", "lte_rsrp", "lte_rsrq", "lte_snr",
    "lte_multi_ca_scell_info", "ngbr_cell_info",
    "nr5g_action_channel", "nr5g_action_band", "nr5g_pci", "Z5g_rsrp", "Z5g_rsrq", "Z5g_SINR",
    "lte_band_lock", "nr5g_band_lock", "lte_pci_lock", "lte_earfcn_lock",
    "realtime_time", "realtime_rx_thrpt", "realtime_tx_thrpt",
    # byte counters for data usage (hook5g/traffic.py)
    "realtime_rx_bytes", "realtime_tx_bytes", "monthly_rx_bytes", "monthly_tx_bytes",
    "total_rx_bytes", "total_tx_bytes", "traffic_clear_date",
]
CONFIG_FIELDS = ["net_select", "lte_band_lock", "lte_pci_lock", "lte_earfcn_lock", "nr5g_band_lock"]


def sha256u(s):
    return hashlib.sha256(s.encode()).hexdigest().upper()


def lte_bits(*bands):
    """{band: bit} in the ZTE lte_band_lock mask: band n is bit n-1."""
    return {b: 1 << (b - 1) for b in bands}


def presets(bands):
    full = sum(bands.values())
    return {"all": hex(full), "no_b3": hex(full & ~bands.get(3, 0))}


class ZteGoform(Driver):
    """Shared by all ZTE goform models; subclasses set the model's modes, bands and login field."""
    model = "ZTE"
    LOGIN_USER_FIELD = "username"
    # The MC889 ends a session 600 s after login no matter how often we read (relogins came every
    # 600-605 s while polling every 5 s), so log in again shortly before that.
    session_refresh_s = 540

    def __init__(self, base_url, username, password, timeout=8):
        super().__init__(base_url, username or "admin", password, timeout)
        self.lock = threading.RLock()
        self.s = requests.Session()
        self.s.headers.update({"Referer": self.base + "/index.html", "X-Requested-With": "XMLHttpRequest"})
        self._rd_prefix = None

    # --- low level ---
    def get(self, *fields):
        # Always multi_data=1: a single-field loginfo query without it answers "ok"
        # even when this session (stok cookie) is not logged in.
        params = {"isTest": "false", "multi_data": "1", "cmd": ",".join(fields)}
        with self.lock:
            r = self.s.get(self.base + "/goform/goform_get_cmd_process", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def _post(self, data):
        with self.lock:
            r = self.s.post(self.base + "/goform/goform_set_cmd_process", data=data, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def _ad(self):
        if self._rd_prefix is None:
            v = self.get("wa_inner_version", "cr_version")
            self._rd_prefix = sha256u(v.get("wa_inner_version", "") + v.get("cr_version", ""))
        return sha256u(self._rd_prefix + self.get("RD")["RD"])

    def set(self, goform_id, **params):
        with self.lock:
            data = {"isTest": "false", "goformId": goform_id}
            data.update({k: str(v) for k, v in params.items()})
            if goform_id != "LOGIN":
                data["AD"] = self._ad()
            return self._post(data)

    # --- session ---
    def login(self):
        with self.lock:
            st = self.get("psw_fail_num_str", "login_lock_time")
            left = st.get("psw_fail_num_str", "")
            if left not in ("", None) and left.isdigit() and int(left) <= 1:
                raise LoginBlocked("refusing to log in: only %s attempt(s) left before lockout" % left)
            ld = self.get("LD")["LD"]
            res = self._post({"isTest": "false", "goformId": "LOGIN", self.LOGIN_USER_FIELD: self.username,
                              "password": sha256u(sha256u(self._password) + ld)})
            result = str(res.get("result"))
            if result == "3":
                raise LoginBlocked("login failed, result=3 (bad password)")
            if result not in ("0", "4"):
                raise DriverError("login failed, result=%s (2=duplicate user, 1=fail)" % result)
            self._rd_prefix = None

    def ensure_login(self):
        if self.get("loginfo").get("loginfo") != "ok":
            self.login()

    def logout(self):
        return self.set("LOGOUT")

    # --- reads ---
    def read(self):
        try:
            r = self.get(*READ_FIELDS)
        except (requests.RequestException, ValueError) as e:
            raise DriverError(str(e)) from e
        return r.get("loginfo") == "ok", self.normalize(r)

    def config(self):
        return self.get(*CONFIG_FIELDS)

    @staticmethod
    def normalize(r):
        nr_sinr = r.get("Z5g_SINR", "")
        if fnum(nr_sinr) is not None and fnum(nr_sinr) <= -3276:
            nr_sinr = ""     # -3276.8 = invalid
        scells = parse_scells(r.get("lte_multi_ca_scell_info"))
        return {
            "mode": r.get("net_select", ""), "network_type": r.get("network_type", ""),
            "ppp_status": r.get("ppp_status", ""),
            # band from the PCC EARFCN of this same response; lte_ca_pcell_band lags behind PCC changes
            "earfcn": r.get("wan_active_channel", ""),
            "band": band_of(r.get("wan_active_channel")) or r.get("lte_ca_pcell_band", ""),
            "bw": r.get("lte_ca_pcell_bandwidth", ""), "pci": hex2dec(r.get("lte_pci", "")),
            "cell_id": r.get("cell_id", ""), "rsrp": r.get("lte_rsrp", ""), "rsrq": r.get("lte_rsrq", ""),
            "sinr": r.get("lte_snr", ""),
            "nr_arfcn": r.get("nr5g_action_channel", "") if r.get("Z5g_rsrp") else "",
            "nr_band": r.get("nr5g_action_band", ""), "nr_pci": hex2dec(r.get("nr5g_pci", "")),
            "nr_rsrp": r.get("Z5g_rsrp", ""), "nr_rsrq": r.get("Z5g_rsrq", ""), "nr_sinr": nr_sinr,
            "rx_bps": r.get("realtime_rx_thrpt", ""), "tx_bps": r.get("realtime_tx_thrpt", ""),
            "link_s": r.get("realtime_time", ""),
            "scells": scells, "ngbr": parse_ngbr(r.get("ngbr_cell_info")),
            "config": {k: r.get(k, "") for k in CONFIG_FIELDS},
            "traffic": counters(r),
        }

    # --- writes ---
    def set_band_mask(self, mask):
        return self.set("BAND_SELECT", is_gw_band=0, gw_band_mask=0, is_lte_band=1, lte_band_mask=mask)

    def set_cell_lock(self, pci, earfcn):
        """Applies only after reboot. pci=0, earfcn=0 clears the lock."""
        return self.set("LTE_LOCK_CELL_SET", lte_pci_lock=pci, lte_earfcn_lock=earfcn)

    def set_network_mode(self, mode):
        return self.set("SET_BEARER_PREFERENCE", BearerPreference=mode)

    def reboot(self):
        return self.set("REBOOT_DEVICE")

    def data_off(self):
        """Drop the mobile data connection; the modem stays up and reachable on its LAN."""
        return self.set("DISCONNECT_NETWORK", notCallback="true")

    def data_on(self):
        return self.set("CONNECT_NETWORK", notCallback="true")

    # --- measurements on the modem itself ---
    def ping(self, host, timeout=12):
        """The UI's Network Tools page: DIAGLOG starts a busybox ping (4 packets, ~3-4 s) whose output
        grows line by line at /PingMessages; done once the "packet loss" summary for this host is there."""
        try:
            with self.lock:
                if not self.ok(self.set("DIAGLOG", DIAG_URL=host, DIAG_CHECK="0")):
                    return None
            t_end = time.time() + timeout
            while time.time() < t_end:
                time.sleep(1)
                with self.lock:
                    r = self.s.get(self.base + "/PingMessages", params={"_": int(time.time() * 1000)},
                                   timeout=self.timeout)
                txt = r.text if r.status_code == 200 else ""
                if "packet loss" in txt and "PING %s " % host in txt:
                    res = parse_ping(txt[txt.rfind("PING %s " % host):], sent_default=4)
                    # a modem clock step mid-run gives absurd round trips (seen: 1860 s): no measurement
                    return None if (res["max"] or 0) > 60000 else res
        except (requests.RequestException, ValueError, DriverError):
            return None
        return None

    @staticmethod
    def ok(response):
        return isinstance(response, dict) and str(response.get("result")) in ("success", "0")

    # --- modem web UI proxy ---
    def session_cookies(self):
        for c in self.s.cookies:
            if c.name == "stok":
                return {"stok": c.value}
        return {}

    def proxy_intercept(self, method, path, form):
        if path != "/goform/goform_set_cmd_process":
            return None
        gid = form.get("goformId", [""])[0]
        if gid == "LOGIN":
            # the daemon owns the single modem session; make sure it is live and report success
            try:
                self.ensure_login()
                return {"result": "0"}
            except Exception as e:
                return {"result": "1", "error": str(e)}
        if gid == "LOGOUT":
            return {"result": "success"}
        return None

    def proxy_write_name(self, method, path, form):
        if method == "POST" and path == "/goform/goform_set_cmd_process":
            return form.get("goformId", [""])[0] or "?"
        return None


class ZteMC889(ZteGoform):
    """Outdoor CPE, firmware BD_IRLH3GMC889V1.0.0B04."""
    model = "ZTE MC889"
    NET_MODES = {"Only_LTE": "4G only", "4G_AND_5G": "Auto (4G+5G)", "LTE_AND_5G": "5G NSA"}
    # LTE bands offered by the modem's own UI (js/config/cpe/MC889/config.js)
    LTE_BANDS = lte_bits(1, 3, 7, 8, 20, 28, 32, 38, 40)
    BAND_PRESETS = presets(LTE_BANDS)          # all 0xa0880800c5, no_b3 0xa0880800c1


class ZteMC888(ZteGoform):
    """Indoor CPE, firmware BD_H3GUKMC888V1.0.0B02 (Three UK build)."""
    model = "ZTE MC888"
    LOGIN_USER_FIELD = "user"
    # The UI offers only Auto and 4G only; WL_AND_5G is the factory setting (behaves as Auto, shows ENDC).
    NET_MODES = {"4G_AND_5G": "Auto (4G+5G)", "Only_LTE": "4G only", "WL_AND_5G": "Auto (factory)"}
    # LTE bands offered by the modem's own UI (js/config/cpe/MC888/config.js); its "all" is 0xA3E2AB0908DF.
    # The factory mask 0x87e2bb0f38df also has bands 13, 14, 18, 19, 29, 43, unused in the UK.
    LTE_BANDS = lte_bits(1, 2, 3, 4, 5, 7, 8, 12, 17, 20, 25, 26, 28, 30, 32, 34, 38, 39, 40, 41, 42, 46, 48)
    BAND_PRESETS = presets(LTE_BANDS)
