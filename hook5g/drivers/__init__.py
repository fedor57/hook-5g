"""Modem drivers by name, as used in the "driver" field of a modem in config/settings.json."""
from .base import Driver, DriverError, LoginBlocked
from .zte_mc889 import ZteMC889

DRIVERS = {"zte_mc889": ZteMC889}


def make(name, base_url, username, password):
    if name not in DRIVERS:
        raise ValueError("unknown driver %r (known: %s)" % (name, ", ".join(DRIVERS)))
    return DRIVERS[name](base_url, username, password)
