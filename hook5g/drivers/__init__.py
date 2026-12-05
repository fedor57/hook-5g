"""Modem drivers by model, as given in the "model" field of a modem in config/settings.json."""
from .base import Driver, DriverError, LoginBlocked
from .zte import ZteMC888, ZteMC889

MODELS = {"MC889": ZteMC889, "MC888": ZteMC888}
# the older "driver" setting, still accepted
LEGACY_DRIVERS = {"zte_mc889": "MC889"}


def make(model, base_url, username, password):
    if model not in MODELS:
        raise ValueError("unknown modem model %r (known: %s)" % (model, ", ".join(MODELS)))
    return MODELS[model](base_url, username, password)
