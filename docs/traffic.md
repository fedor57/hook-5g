# Data usage

Some plans have no usable usage meter: Lyca Mobile's "Unlimited" on EE shows nothing, yet reportedly causes
problems past 450 GB. hook-5g therefore counts each modem's data itself, in two levels:

1. **Facts from the modem.** The poller's normal status read (same request, same login session as the cell
   status) includes all three byte counter families the ZTE firmware keeps, and once a minute a sample is kept:
   this connection (`realtime_*`), the modem's own month (`monthly_*`) and its lifetime (`total_*`). Each
   sample goes unchanged into `data/<modem>/traffic/raw-YYYY-MM-DD.csv`. Nothing is ever reset on the modem.
2. **Increments, aggregated here.** Between two samples only increases count:
   - normally the increase of the connection counter;
   - after a reconnect, a modem reboot or a gap (daemon down, modem unreachable), the largest plausible
     increase among the three families, each a lower bound of what really moved;
   - a counter that goes down is never counted (the last good sample stays the reference for 3 samples,
     so a one-sample blip costs nothing; a real reset becomes the new baseline);
   - an increase faster than 3 Gbit/s is a glitch (e.g. a 32-bit wrap) and is dropped.

   Increments go to `ledger-YYYY-MM.csv`: one line per minute, one line per gap over its whole length.
   Any range (the billing period, a day, an hour) is summed from the ledger on demand; an interval that
   crosses a boundary is split in proportion to time.

On the very first sample the modem's own month so far is added once as an `opening` line, spread
evenly from the start of that month, so a period that began before tracking still counts it.

## Settings

Per modem in `config/settings.json`:

```json
"traffic": {"soft_gb": 300, "limit_gb": 450, "period": "monthly", "start_day": 1}
```

| key | meaning |
|---|---|
| `soft_gb` | where to start limiting this link (0 = none) |
| `limit_gb` | the plan's cap (0 = none) |
| `period` | `monthly` (from `start_day`, clamped to short months) or `days` (`length_days` from `anchor`, a first day such as `"2026-12-03"`) |
| `count` | `both` (download + upload, the default) or `rx` |
| `rolling_days` | also watch the last N days, rolling (default 30, 0 = off) |

The soft limit and the cap apply to whichever is higher: this period or the rolling window. Lyca states no
window for its 450 GB, so the rolling 30 days is the safe reading; the calendar period gives the daily budget.

GB are decimal (10^9 bytes), as operators count.

Status on the Usage tab and the overview: `ok`, `pace` (on pace to pass the soft limit by the period
end, judged after the first day), `limit_now` (soft limit passed), `over` (cap passed). Events
`traffic_threshold` are logged at 80 % of the soft limit, the soft limit, 90 % of the cap and the cap,
plus once when the pace first heads past the soft limit; each goes to ntfy if the modem's strategy file
sets `notify_ntfy_url`.

## Rebuilding

After changing the rules, derive the ledger again from the raw samples (the old files are kept as `.bak-*`;
stop the daemon first):

```sh
python3 -m hook5g.traffic rebuild data/m2
python3 -m hook5g.traffic summary data/m2
```
