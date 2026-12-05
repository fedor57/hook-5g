"""Modem driver interface.

A driver talks to one modem model and translates its API into a common vocabulary, so the poller,
strategy, reports and UI never see model-specific field names.

Common vocabulary (taken from the ZTE firmware, which was the first driver):
- mode (network mode setting):  Only_LTE | 4G_AND_5G | LTE_AND_5G | Only_5G | WL_AND_5G (MC888 factory Auto)
- network_type:                 LTE | LTE-NSA | ENDC | SA | NO_SERVICE | ...
- ppp_status:                   ppp_connected means the data connection is up; anything else is down
- config keys:                  net_select, lte_band_lock (hex mask), lte_pci_lock, lte_earfcn_lock, nr5g_band_lock
"""

# modes in which the modem may use 5G NSA on its own ("Auto" for the strategy and reports)
AUTO_MODES = ("4G_AND_5G", "LTE_AND_5G", "WL_AND_5G")


class DriverError(Exception):
    pass


class LoginBlocked(DriverError):
    """Wrong password or close to a lockout: never retry automatically."""


class Driver:
    model = "generic"
    # {native mode value: label}; keys must use the common vocabulary above
    NET_MODES = {}
    # {LTE band number: bit in lte_band_lock}
    LTE_BANDS = {}
    BAND_PRESETS = {}
    # log in again this long after a login (0 = only when the session is lost)
    session_refresh_s = 0

    def __init__(self, base_url, username, password, timeout=8):
        self.base = base_url.rstrip("/")
        self.username = username
        self._password = password
        self.timeout = timeout

    # --- session ---
    def login(self):
        raise NotImplementedError

    def ensure_login(self):
        raise NotImplementedError

    def logout(self):
        raise NotImplementedError

    # --- reads ---
    def read(self):
        """One status read. Returns (logged_in, sample) where sample has the CSV fields (without ts/ping),
        plus 'scells' (list), 'ngbr' (list), 'config' (dict) and 'traffic' (byte counters, see
        hook5g.traffic.counters; absent if the model has none)."""
        raise NotImplementedError

    def config(self):
        raise NotImplementedError

    # --- writes: each returns the modem's response; ok(response) says whether it was accepted ---
    def set_network_mode(self, mode):
        raise NotImplementedError

    def set_band_mask(self, mask):
        raise NotImplementedError

    def set_cell_lock(self, pci, earfcn):
        raise NotImplementedError

    def reboot(self):
        raise NotImplementedError

    # --- measurements on the modem itself ---
    def ping(self, host):
        """Ping `host` from the modem over its own mobile link: {sent, recv, avg, max}, or None when the
        modem could not run it (a failed API call is no measurement, not packet loss)."""
        raise NotImplementedError

    @staticmethod
    def ok(response):
        return True

    # --- band mask helpers ---
    @property
    def all_lte_mask(self):
        return sum(self.LTE_BANDS.values())

    def mask_bands(self, mask):
        try:
            m = int(mask, 16)
        except (TypeError, ValueError):
            return []
        return [b for b, bit in self.LTE_BANDS.items() if m & bit]

    # --- modem web UI proxy ---
    def session_cookies(self):
        """Cookies that make a proxied request part of the driver's own session."""
        return {}

    def proxy_intercept(self, method, path, form):
        """Answer a proxied request locally instead of forwarding it (e.g. the UI's own login), or None."""
        return None

    def proxy_write_name(self, method, path, form):
        """Name of the setting a proxied request changes, for the event log, or None if it is not a write."""
        return None
