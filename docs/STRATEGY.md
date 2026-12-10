# hook-5g — control strategy (v1)

Goal: **stability first** (video calls, SSH), throughput second. The daemon switches between two
network modes automatically, demotes fast when 5G starts flapping, and promotes back slowly and only
when it is safe. Everything else (band mask, cell locks) stays manual.

Each modem runs its own instance of this strategy, configured in `config/strategy.<modem id>.json`
(template: `config/strategy.example.json`). The cell numbers below are made-up examples of the right format
(LTE `earfcn:pci`, n78 `arfcn/pci`); list your own anchors and carriers in the config.

Evidence this is based on: a cell survey on 2026-11-25 and the incident of 2026-11-26 20:12
(network moved the anchor 100:123 → 300:456; with that anchor NSA paired the poor n78 629000/77,
which attached/detached every 5–15 s with 100 % loss bursts; switching to 4G-only fixed it at once).

## States

| State | Modem config | Used when |
|---|---|---|
| `AUTO` | `net_select = 4G_AND_5G` | Anchor is a known-good one and the link has been stable |
| `LTE_SAFE` | `net_select = Only_LTE` | Default fallback; any sign of NSA trouble |
| `HOLD` | whatever the user set | User override from the UI for N hours; strategy only observes |

Band mask (no B3) and cell locks are not touched by the strategy.

## Signals (computed from the 5 s samples)

- `nr_flaps_60s` — number of `nr_attach` + `nr_detach` events in the last 60 s
- `nr_arfcn` — current n78 carrier; `636666` = good, `629000` = bad (config list)
- `anchor` — PCC `earfcn:pci`; good anchors (config): `100:123`
- `loss_30s`, `loss_5m` — ping loss %; `p95_5m` — ping p95
- `no_service_s` — seconds with `network_type = NO_SERVICE` or ppp disconnected
- `busy` — sustained traffic that looks like a call: upload ≥ 1 Mbps for ≥ 60 s (configurable)

## Transitions

### AUTO → LTE_SAFE (demote: fast)
Any of:
- `nr_flaps_60s ≥ 3`
- NSA on a bad n78 carrier (`nr_arfcn in bad_nr`) for ≥ 10 s
- anchor not in `good_anchors` for ≥ 30 s **and** `loss_30s ≥ 10 %`
- `loss_30s ≥ 20 %` while `network_type` is ENDC / LTE-NSA

Demotion is allowed even when `busy` (it fixes an ongoing outage).

### LTE_SAFE → AUTO (promote: slow, with backoff)
All of:
- not `busy`
- outside protected windows, or inside them only if `allow_promote_in_protected = true`
  (default protected windows: Mon–Fri 09:00–19:00 and every day 18:00–23:00 — tune from data)
- anchor in `good_anchors` continuously for ≥ 15 min
- `loss_5m < 1 %` and `p95_5m < 150 ms`
- backoff since last demotion has expired: 1 h, then 2 h, 4 h, 8 h, capped at 24 h;
  reset to 1 h after 24 h without a demotion

After promotion: **probation 10 min**. Any demote condition during probation → demote and double the backoff.

### Recovery (any state)
- `no_service_s ≥ 120` or `loss_5m ≥ 50 %` with ppp connected → reboot modem
- At most 1 reboot per hour, 3 per day; above that, stop acting and notify

### Refresh (5G stuck on a weak cell)
The modem sometimes settles its n78 leg on a weak cell (SINR 1–6 dB) and stays there for hours, while the
anchor is fine and there is no loss, so none of the rules above fire. A reboot makes it pick its 5G cell again.
- 5G (NSA) on a cell whose PCI is not in `good_nr_pci` for `weak_nr_s` (20 min), with median 5G SINR over
  that time below `weak_nr_sinr` (7 dB) → reboot the modem (`strategy_refresh` event)
- After the 1st, 2nd, 3rd... refresh of the day wait `refresh_gap_h` (1, 2, 4 h); at most `refresh_per_day` (4)
- No check for an active call: the router fails over during the ~1 min reboot, and "Hold" suppresses it
- Off while `good_nr_pci` is empty. Real in phase `full`, or in any phase with `refresh_live: true`

### Heal (radio up, no data)
Sometimes the modem stays attached with good signal and reports "connected", but nothing comes back: no
ping is answered and the download counter barely moves (seen on the MC888/EE: 11 min, ~27 MB up, ~70 KB down).
Or the data connection drops and redials every few minutes. The router cannot see either from outside.
- Stall: connected, no ping answered for `heal_stall_s` (180 s) and mean download below `heal_stall_rx_bps`
  (2000 B/s) → reboot the modem (`strategy_heal`). The download guard keeps a broken ping tool from
  rebooting a link that carries data. Needs pings (`ping.via`) to have answered at least once.
- Drops: `heal_drops` (3) drops of the data connection within `heal_drops_window_s` (30 min), not counting
  drops caused by our own writes → reboot
- After the 1st, 2nd, 3rd... heal of the day wait `heal_gap_h` (0.5, 1, 2, 4 h); at most `heal_per_day` (4).
  When blocked by these limits it logs `heal_limit` (at most once an hour) and notifies; nothing freezes.
- Runs before every other rule and also when the strategy is frozen or on hold; not while an action runs or
  monitoring is paused. Off while both `heal_stall_s` and `heal_drops` are 0. Real in phase `full`, or in any
  phase with `heal_live: true`

## Safety rails
- Rate limits: ≤ 1 mode change per 10 min (demotion during active failure may bypass, but ≤ 1 per 2 min);
  ≤ 8 automatic actions per day, then freeze in `LTE_SAFE` and notify.
- Every action → `events.jsonl` with reason, signals snapshot, before/after config.
- Notify on every action (pick a simple channel: ntfy.sh / Pushover / macOS notification).
- UI: current strategy state, last decision and why, next possible promotion time,
  buttons "Hold 1 h / 4 h / until tomorrow", "Force LTE_SAFE", "Force AUTO", "Resume strategy".
- Config in a JSON file per modem (good anchors, good/bad n78 carriers, thresholds, windows), editable without
  code changes and re-read on change. The defaults list no anchors; the daemon refuses the `demote`/`full`
  phases until `good_anchors` is filled in, so a new modem always starts in `dry_run`.

## Rollout
1. **Dry run** for 2–3 days: evaluate the rules on live data and log `would_demote` / `would_promote`
   events without writing to the modem. Also replay the 2026-11-25/26 CSVs and show what it would have done.
2. Enable demotion only.
3. Enable promotion.

## Metrics to judge the strategy (daily, shown on the report page)
- Working hours: minutes with loss > 5 %, number of outages > 10 s, p95 ping
- Time share in AUTO vs LTE_SAFE; number of actions; number of reboots

## Separate manual experiment (not part of the strategy)
NR cell lock to `636666 / 512` (`NR5G_LOCK_CELL_SET` / `setCellLock5gSetting`) while in Auto:
check whether, with anchor 456, the modem then simply stays on LTE instead of attaching the bad 629000/77.
If it works, `AUTO` becomes much safer and the promotion rules can be relaxed.
Run it as a "cell trial" outside working hours.
