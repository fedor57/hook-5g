# Two modems behind one router: measuring each path

With two modems, each one is a WAN on the home router (here a Synology RT6600ax running SRM 1.3).
The daemon must measure latency and loss **through each modem's own path**, otherwise both rows
in the Overview would show whichever WAN the router happens to pick.

## Router side (SRM)

- Each modem in router mode needs its own LAN subnet (e.g. modem 1 `192.168.254.1/24`,
  modem 2 `192.168.253.1/24`). Connect each to a different router port configured as WAN
  (the RT6600ax can use a LAN port as a second WAN).
- SRM **Network Center → Internet** offers Dual WAN in two modes:
  - *Failover*: everything on WAN 1, WAN 2 only when WAN 1 is down.
  - *Load balancing*: connections spread over both by weight.
- **Smart WAN** (in the same place) adds *policy routes*: traffic matching a source IP / destination /
  port is pinned to one WAN, with an option to fall back to the other when it is down. This is what
  the measurements need. (Menu names are from SRM 1.3 and may differ slightly between versions.)

> **Tested 2026-12-10 (SRM 1.3, RT6600ax):** a Policy Route is not released when Interface Check marks its WAN
> "Failed". Pinned devices leave a WAN only when the WAN loses its address (cable link down, modem rebooting).
> There is no per-rule failover option. See [router.md](router.md) for how the daemon moves them (Escape).

## Options for the daemon

1. **Source-IP policy routes (recommended).** Give the Mac one extra address per modem
   (aliases on the same interface, outside the DHCP pool, e.g. `.18` → modem 1 and `.19` → modem 2) and add a
   Smart WAN policy route per address: source `.18` → WAN 1, source `.19` → WAN 2, *without* failover for
   these two rules, so a dead modem shows as loss instead of silently measuring the other one.
   Set `ping.source_ip` per modem. The daemon then pings with `ping -S`, checks the path with a TTL-limited
   `ping -S`, and binds speed-test sockets to that address. Ordinary traffic from the Mac is unaffected.
2. **Destination policy routes.** Pin different probe targets to different WANs (modem 1: `1.1.1.1`, `8.8.8.8`;
   modem 2: `1.0.0.1`, `8.8.4.4`) and set `ping.targets` accordingly. No extra IPs, but speed tests
   can't be pinned this way (the test servers are shared CDNs), and every device on the LAN reaching those
   addresses is pinned too.
3. **Static routes in SRM** for probe targets: like option 2, but without automatic failover handling;
   no advantage over policy routes.
4. **A second NIC (e.g. USB Ethernet) directly on the modem's LAN.** Bypasses the router, so it measures
   the modem alone, but the Mac then sits on two networks and needs care with its routing table and DNS.

## Pinging from the modem itself (simplest)

ZTE MC889 / MC888 firmware has a ping tool (web UI: Advanced Settings → Others → Network Tools). With
`"ping": {"via": "modem"}` the daemon uses it: the modem pings each target over its own mobile link
(4 packets, ~3 s per target, one target at a time), so the router's WAN choice does not matter and no
policy routes or extra IPs are needed. It measures the mobile link only, not the LAN/router hop.
API: `goformId=DIAGLOG, DIAG_URL=<host>, DIAG_CHECK=0` (a set command with AD), output at `/PingMessages`;
it needs the daemon's own login session. Speed tests still go through the Mac's route.

## Verifying the path

Behind the router, hop 1 is the router and hop 2 is the LAN address of the modem the packet left through.
A ping with TTL 2 is answered by that hop with "Time to live exceeded":

```
ping -n -c 1 -m 2 -S 192.168.1.19 1.1.1.1    # macOS; expect "from 192.168.253.1: Time to live exceeded"
```

(`traceroute -s` refuses alias addresses on macOS; `ping -S` accepts them.)
The daemon does this every 5 minutes per modem and compares the result with `ping.expect_hop`
(default: the host in `base_url`). On a mismatch it logs `path_wrong` and marks the path red on the Overview.
While the path is wrong, that modem's pings are left out of its samples (empty ping/loss), so the other
modem's latency and loss are never counted against it, and the strategy sees no loss for it.
