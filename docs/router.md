# Router tab: policy routes and Escape

## What SRM does (RT6600ax, SRM 1.3)

Each Smart WAN **Policy Route** becomes an `ip rule from <source> lookup <source>-table`, and that table holds a single
`default via <modem> dev <wan>`. Household traffic uses `main`, where failover switches the default route.

Tested on 2026-12-10 with the Mac pinned to EE (LAN 1, `eth4`):

| EE failure | Smart WAN | Pinned devices |
|---|---|---|
| Mobile data off, cable up (like a stall) | LAN 1 "Failed" | **stay on EE**: their table is never touched |
| Modem reboot (cable link down) | LAN 1 down | **move to Smarty within ~12 s**: `dhcpcd` drops the address, the kernel deletes the table's route, the lookup falls through to `main` |

So a pinned device leaves a WAN only when that WAN loses its address. Interface Check, including its Gateway option,
does not release Policy Routes.

## Escape

The Router tab's **Escape** does on purpose what a lost link does: for every source pinned to `escape_dev` it replaces
the table's route with `throw default`, so the lookup falls through to `main` (household WAN, normal failover).
**Restore** puts `default via <gateway> dev <escape_dev>` back. Only the router's memory changes, never SRM's saved
settings. A router reboot or a WAN reconnect rebuilds SRM's routes; while an escape is on, the daemon checks every
`poll_s` (30 s) and escapes again, and when the time is up it restores. Escaped tables found while not escaping
(a daemon that died mid-escape) are restored too.

## Automatic escape (`router.auto`)

The daemon watches the modem behind `escape_dev` (from `wans[].modem`, here m2) every 5 s. It counts as **dead** while
it is unreachable, its data connection is down, or no ping is answered; as **healthy** when connected and pings come
back. Dead for `bad_s` (60 s) → escape, marked `auto`, for at most `max_h` (12 h). Healthy for `good_s` (5 min) →
restore. The 5 minutes keep pinned devices off a link that has just come back and may die again.

- It runs alongside heal: on a stall, escape and the heal reboot both come after about 60 s. During the reboot the
  WAN's routes vanish; the daemon remembers which tables belong to it (`known`) and escapes them again as soon as SRM
  rebuilds them (checked every 10 s while escaped).
- Restore by hand during an automatic escape pauses the automation for `pause_min` (30 min); "Pause automatic 1 h"
  does the same on purpose. A manual escape is never ended by the automation, only by its timer or by hand.
- Monitoring paused on the modem (you are in its web UI) counts as "unknown": nothing changes.

## Access

The daemon logs in as `root` with its own key, `~/.ssh/zte-router`. On the router the key is limited by one line in
`/etc/ssh/keys/root/authorized_keys` (SRM keeps keys there, not in home folders):

- `from="<Mac>"`: only from the Mac's address (`router.allowed_from`)
- `command="…"`: runs only `status`, `escape <tables>`, `restore <tables>`; table names must look like SRM's
  per-source tables (`<address>-table`), so `main` and the WAN tables cannot be touched; no eval
- `restrict`: no shell, no forwarding, no terminal

Print the line with `python3 -m hook5g.router authorized-key`.

### Installing or reinstalling the key (also after a router reset)

In the Mac's terminal (also under Router tab → **Key setup**):

```
cd ~/workspace/zte && python3 -m hook5g.router install
```

It forgets the router's old host key (a reset makes a new one), logs in with your admin
account (`router.admin_user`; SSH must be enabled in SRM Control Panel → Services), asks for your password, then once
more for `sudo`, writes the key line, and finally logs in with the key to check it ("Key works"). Nothing is stored.
`install-command` prints the shell command it runs.

Whether `/etc/ssh/keys` survives SRM updates is unknown; if the key is gone the Router tab shows "unreachable" and the
event log `router_unreachable`. The heal reboot on m2 does not depend on the router.

## Settings (`config/settings.json`)

```json
"router": {
  "enabled": true, "name": "Synology RT6600ax", "host": "192.168.57.1",
  "user": "root", "admin_user": "<your SRM admin>", "key": "~/.ssh/zte-router", "allowed_from": "192.168.57.16",
  "wans": [{"dev": "eth0", "gateway": "192.168.254.1", "name": "Smarty", "modem": "m1"},
           {"dev": "eth4", "gateway": "192.168.0.1", "name": "EE", "modem": "m2"}],
  "escape_dev": "eth4"
}
```

Optional: `lan_prefix` (default `192.168.57.`), `poll_s` (30), `max_escape_h` (24). After changing `wans`,
`escape_dev` or `allowed_from`, reinstall the key line: the gateway and the address are part of it.
