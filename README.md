# hook-5g

Monitor and steer outdoor 5G/4G modems (currently ZTE MC889 and MC888) from a small Python daemon with a mobile-friendly web UI.

- Polls each modem every 5 s: serving cell, carrier aggregation, RSRP/RSRQ/SINR, 5G NSA status, neighbours.
- Measures ping and loss through each modem's own path, and checks which modem the probes actually used.
- Logs everything to plain CSV/JSONL per modem; charts, a best-cells table and a working-hours stability report.
- Counts each modem's data usage itself from the modem's byte counters, per billing period, with a soft limit
  and a cap ([docs/traffic.md](docs/traffic.md)).
- Guarded actions: network mode, LTE band mask, cell lock, reboot. Each one needs confirmation, is rate-limited and
  logged with before/after values, and can auto-revert.
- Guided cell trial: lock a candidate cell, measure, then keep or revert.
- A conservative strategy switches each modem between 4G-only and 4G+5G when 5G starts flapping,
  with dry-run, replay and hold/force controls ([docs/STRATEGY.md](docs/STRATEGY.md)).
- Proxies each modem's own web UI through the daemon's single login session.

## Setup

```sh
pip3 install requests
cp config/settings.example.json config/settings.json     # edit: server, modems
cp .env.example .env && chmod 600 .env                     # passwords
python3 -m hook5g                                          # foreground; logs in logs/
sudo launchd/install.sh                                    # macOS: run as a LaunchDaemon
```

Per modem in `settings.json`: `model` is `MC889` (outdoor; web user name `admin` or `user`) or `MC888`
(indoor; web user name `user`); the older `"driver": "zte_mc889"` still means `MC889`. Set `"enabled": false`
to keep a modem's entry, data and strategy without polling it. Two enabled modems may not share an address.
`"ping": {"via": "modem"}` pings from the modem itself (its Network Tools page) instead of from this host,
which measures each modem's own link whatever route the router picks ([docs/dual-wan.md](docs/dual-wan.md)).

Each modem's strategy starts in `dry_run` from `config/strategy.example.json` (copied to
`config/strategy.<id>.json`); list your known-good anchor cells there before switching it to `demote` or `full`.

Two modems behind one router: see [docs/two-modems.md](docs/two-modems.md) for a tested setup and tuning notes,
and [docs/dual-wan.md](docs/dual-wan.md)
for pinning each modem's measurements to its own WAN.

Design notes: [docs/SPEC.md](docs/SPEC.md).

The web UI has no login: it relies on device pairing and is meant for the home LAN only.
Do not expose it to the internet.

License: MIT.
