# hook-5g — spec

A local daemon that monitors one or more outdoor 5G/4G modems, logs signal and latency per modem,
steers each modem between 4G-only and 4G+5G with a conservative strategy, and serves a light web UI
for live diagnostics and safe, reversible actions.

## Environment

- Host: an always-on Mac (or any Unix box) on the same LAN as the modems, behind the home router.
- Modems: one entry per modem in `config/settings.json`. Supported driver: `zte_mc889`
  (ZTE MC889, firmware `BD_IRLH3GMC889V1.0.0B04`, goform API). Other models get their own driver module.
- **Each modem's LAN must use its own subnet.** Two modems in router mode both default to 192.168.254.1,
  so change the second one before connecting it, e.g. `192.168.253.1/24`.
  The home router sees each modem as a separate WAN (see [dual-wan.md](dual-wan.md)).
- Credentials: `.env`, secrets only: `MODEM_<ID>_PASSWORD=…` per modem. Never log, print or commit it.
- No database: CSV / JSONL / JSON files only.
- Python 3 (stdlib + `requests`).

## Configuration

| File | Committed | Contents |
|---|---|---|
| `config/settings.example.json` | yes | template |
| `config/settings.json` | no | server bind/port/user, host names, work hours, speed-test URLs, modem list |
| `config/strategy.example.json` | yes | strategy defaults (dry run, no anchors) |
| `config/strategy.<id>.json` | no | per-modem strategy; created from the example on first start |
| `.env.example` / `.env` | yes / no | passwords |

A modem entry:

```json
{"id": "m1", "name": "ZTE-S", "side": "south", "azimuth": 180, "driver": "zte_mc889",
 "base_url": "http://192.168.254.1", "username": "admin", "password_env": "MODEM_M1_PASSWORD",
 "ping": {"targets": ["1.1.1.1", "8.8.8.8"], "source_ip": "", "expect_hop": "192.168.254.1"}}
```

- `id`: `a-z0-9_`, used in URLs and under `data/<id>/`. `name`: a short nickname shown on tabs and titles.
- `ping.source_ip`: a local address that the router policy-routes out through this modem; ping,
  path check and speed tests are bound to it. Empty = the default route (fine with a single modem).
- `ping.expect_hop`: the modem's LAN address. Every 5 min a TTL-2 ping reveals which modem the probes
  actually left through; a mismatch logs `path_wrong` and shows in red on the Overview.

## Code layout

```
hook5g/
  app.py            entry point: settings, one Modem per entry, web server, data migration
  config.py         paths, settings and .env loading
  modem.py          per-modem poller, ping/path loop, survey, actions, cell trial, strategy runner, read APIs
  web.py            HTTP server: UI, JSON API, modem-UI proxy, device pairing
  strategy.py       the strategy engine (pure; also used for replays)
  cells.py          best-cells tracker
  report.py         stability report, work hours
  lte.py            EARFCN → band, CA / neighbour parsing
  access.py         device pairing (cookie)
  util.py           ping, path check, speed test, event log, ntfy
  drivers/base.py   driver interface and common vocabulary
  drivers/zte_mc889.py
templates/ static/  UI
config/             settings and strategies (only *.example.json committed)
data/<id>/          per-modem CSV, neighbours, cells.json, events, state
data/events.jsonl   daemon-wide events (start, pairing); data/devices.json paired devices
monitor.py          launcher (same as `python3 -m hook5g`)
launchd/            LaunchDaemon template + install script
```

### Drivers

A driver translates one modem model into a common vocabulary (taken from the ZTE firmware):
modes `Only_LTE | 4G_AND_5G | LTE_AND_5G`, network types `LTE | LTE-NSA | ENDC | SA | NO_SERVICE`,
`ppp_status == "ppp_connected"` when the data link is up, and the config keys `net_select`,
`lte_band_lock`, `lte_pci_lock`, `lte_earfcn_lock`, `nr5g_band_lock`. It provides `read()`
(one sample with the CSV fields, CA list, neighbours and config), the writes (network mode, band mask,
cell lock, reboot), session handling, and hooks for the modem-UI proxy.

ZTE goform specifics: reads use `GET /goform/goform_get_cmd_process?multi_data=1&cmd=…`;
login is `SHA256(SHA256(pw) + LD)`, set commands carry `AD = SHA256(SHA256(wa_inner_version + cr_version) + RD)`
(uppercase hex); the modem ends a session 600 s after login, so the driver re-logs in at 540 s;
the band is derived from the PCC EARFCN because `lte_ca_pcell_band` lags behind PCC changes.

## Components (per modem)

1. **Poller**: every 5 s one read → `data/<id>/YYYY-MM-DD.csv`; neighbours once a minute →
   `YYYY-MM-DD-ngbr.jsonl`; events (PCC/band change, 5G attach/detach, disconnect, relogin, high loss)
   → `data/<id>/events.jsonl`.
2. **Ping**: every 10 s, 3 pings to each target from `ping.source_ip`; path check every 5 min.
3. **Actions**: reboot, network mode, LTE band mask, cell lock. Every write: confirmation dialog, logged with
   before/after values; at most one write per 10 minutes per modem unless forced; optional auto-revert.
4. **Cell trial**: baseline → lock + reboot → verify → measure → keep/revert, with safety reverts.
   Started only by the user from the UI.
5. **Strategy**: see [STRATEGY.md](STRATEGY.md). One instance and state file per modem.
6. **Reports**: best cells seen, daytime stability (working hours from settings).

## Web UI

- Top bar: **Overview** | one tab per modem. Overview shows the modems side by side: state, mode, strategy
  state/phase, PCC, SINR/RSRQ, 5G, ping, loss, measurement path, traffic.
- Per modem: Now, Charts, Cells, Strategy, Stability, Events, Actions, Survey.
- API: `/api/meta`, `/api/overview`, `/api/m/<id>/{now,history,neighbours,events,strategy,…}`;
  POSTs need the `X-Hook: 1` header and same origin.
- `/modem/<id>/` opens that modem's own web UI through the daemon, using the daemon's session
  (these modems allow a single login).
- Access: paired devices only (cookie); `/devices` and pairing codes only from the host itself.
  Never expose the panel to the internet; use a VPN (e.g. Tailscale) for remote access.

## Deployment

- `sudo launchd/install.sh` generates a LaunchDaemon from `launchd/hook-5g.plist.in`. It starts as root only to
  bind port 80 on `server.bind_ip`, then drops to `server.run_as_user`. It runs a renamed, ad-hoc signed copy of
  `python3` (`/usr/local/libexec/hook-5g`), so Login Items and Activity Monitor show `hook-5g` instead of the
  developer who signed the interpreter; re-run the installer after upgrading Python.
- A dedicated LAN IP for the web UI with a DNS name pointing at it (`server.hostnames`, informational) gives a
  short URL without a port.
