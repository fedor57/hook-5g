# Two modems: setup and tuning notes

A working setup with two ZTE modems on different networks behind one dual-WAN router
(tested with a Synology RT6600ax).

| | m1 | m2 |
|---|---|---|
| Modem | ZTE MC889 (outdoor) | ZTE MC888 (indoor) |
| LAN address | 192.168.254.1 (factory) | 192.168.0.1 (factory) |
| Web user name | `user` (or `admin`) | `user` |
| Router port | main WAN | secondary WAN |

## Monitor settings

`config/settings.example.json` has both modems. The parts that matter:

- `"model"`: `MC889` or `MC888`. The two firmwares differ in the login form and the network modes.
- `"ping": {"via": "modem"}`: each modem pings from itself (its Network Tools page), so the readings
  belong to that modem's mobile link whatever WAN the router uses. No policy routes or extra
  addresses are needed. Pinging from the host instead needs per-WAN routing (see [dual-wan.md](dual-wan.md)).
- The two modems must have different LAN addresses: the monitor refuses two enabled modems on one host.
- Turn off the MC888's own Wi-Fi if the router provides Wi-Fi.

## Router

- Dual WAN in **failover** mode, not load balancing: with load balancing one session's connections
  leave from two public addresses, and some services (speed test servers among them) fail.
- Routing a single device through the secondary WAN (a policy route by source address) keeps
  one modem for the household and the other for, say, video calls.
- A modem that carries no traffic drops its 5G leg and extra carriers: its idle readings look
  much worse than what it delivers under load. Judge a position with traffic on that modem.

## Finding a position

1. Put the modem in 4G only with all bands, and use the Survey page with **Re-select cells first**
   at each angle. Label scans by angle or compass heading.
2. Look up the masts (eNB ID = cell ID >> 8) on CellMapper. Some eNB IDs are reused elsewhere in
   the country, and not every mast is mapped.
3. Pointing straight at a distant mast often gains nothing in a city: the signal arrives by
   reflection. What matters is SINR, which depends on how loud the *other* cells on the same
   channel are. While locked to one cell, the neighbour list shows exactly those rivals.
4. Block the bands of nearby congested masts (LTE band mask), keep the bands of the mast that
   offers 5G, and switch to Auto (4G+5G).
5. Confirm under traffic for 30–60 minutes: 5G attached, ping and loss under load, no handovers to
   the blocked bands. A blocked band only stops the modem choosing it; the network can still hand
   the connection over to it.

## Lessons

- A strong signal can come from a congested mast: one cell at SINR +5 gave 14 Mbit/s and 300–500 ms
  under load, while a weaker cell with 5G gave 130 Mbit/s at 14 ms.
- Moving outdoors raises every cell, the rivals included; it helps only if the wanted cell gains
  more than its rivals.
- Upload saturation shows as large latency (450+ ms) even when download latency stays low. Cap
  upload on the router a little below the link's speed if calls share that link.
- Never change band masks or modes while the household depends on that modem: switch traffic to
  the other WAN first.
