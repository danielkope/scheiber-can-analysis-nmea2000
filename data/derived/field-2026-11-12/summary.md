# Field logs, September - 4 December 2026

Sources (copied 2026-12-04, kept locally in the git-ignored `cerbo-logs/`):
full `bridge.log` (663 MB, from 2026-08-17), `switch.log` (from 2026-08-19),
and the Venus OS logs of dbus-generator, Node-RED, systemcalc and scheiber-n2k
(these only reach back to 2026-11-19 or less). Times are UTC; local time on
board is UTC+1. Bridge 5.10.4 and switch service 0.1.1 were installed until the
5.12.0 deploy at 2026-12-04 17:45.

With the House selector on SHORE, the "generator" frequency `0x005A1020`
measures shore power on the House bus (see `docs/GENERATOR_LIFECYCLE.md`), so
5.10.4's "RX generator frequency 0.0 / 50.0 Hz" lines are shore power lost /
back, and its "GENERATOR RUNNING/STOPPED CONFIRMED" lines are false.

## Last 48 hours (2026-12-02 19:40 - 2026-12-04 19:40)

Nothing was logged from 2026-11-24 09:53 until the owner arrived on
2026-12-03 (house batteries flat on arrival).

### Shore power (House on SHORE throughout)

| lost       | back       | duration |
|------------|------------|----------|
| 12-03 15:56:05 | 16:01:14 | 5 min 9 s |
| 12-03 16:07:41 | 16:12:04 | 4 min 23 s |
| 12-03 17:23:05 | 17:58:25 | 35 min 20 s |
| 12-03 21:42:49 | 21:45:16 | 2 min 27 s |
| 12-04 09:44:23 | 09:44:24 | 1 s |
| 12-04 13:42:56 | 13:45:25 | 2 min 29 s |

Field signature of a shore drop: frequency 0 Hz at once; both panels re-send
their applied source at once, after ~6 s and ~16 s; node `0x0B88` re-sends its
generator state (`00`) with the later two; a shared-AC RAMP-DOWN marker ~7 s in.

A/C panel: OFF -> SHORE 12-03 21:56:56, OFF 12-04 08:33:27, SHORE 14:54:51.

### Generator

| run | START (panel) | settled `01` | STOP (panel) | settled off `00` |
|-----|---------------|--------------|--------------|------------------|
| 1 | 12-04 09:44:40 | 09:45:10 | 09:59:33 | 10:00:33 |
| 2 | 12-04 13:00:54 | 13:01:24 | 13:08:07 | 13:09:07 |

Start states `02 03 02 03 01` (run 1 at +0/+1/+3/+21/+30 s, run 2 at
+0/+1/+2/+13/+30 s); stop `05 04`, then `00` 60 s later. The House stayed on
SHORE and the A/C panel on OFF during both runs. The bridge adopted both into
Victron as manual runs and sent no CAN command. Victron made no automatic start.

False Victron manual runs (no CAN START was sent in either):

- 12-03 16:53:35 - 17:41: services restarted with the House on SHORE; 5.10.4
  took the shore AC on the House-bus charger for a running generator. The
  17:41 restart cleared it.
- 12-04 17:46:07 - 19:29:34: the same at the 5.12.0 deploy; cleared by hand.
  Fixed in 5.12.1.

### Bilges (port AUTO = output 6, MANUAL = 7; starboard 8/9)

- Both OFF from 2026-11-17 11:37 (every output OFF) until 12-03 15:40:18-27,
  when the panel came on: starboard AUTO, port AUTO, a 1-s starboard MANUAL
  test (pump ran), OFF, AUTO.
- Port pump runs (22-36 s each): 12-03 16:33, 16:44, 16:51, 17:20, 17:29,
  18:12, 18:27, 18:44, 19:09, 20:33, 22:24; 12-04 08:53, 16:42. Eleven runs in
  six hours on 12-03 afternoon, then about one per half-day. The log holds one
  other run (2026-09-09) since August.
- Port set AUTO -> MANUAL -> OFF by hand twice: 12-03 16:52:01-03 (back to AUTO
  at 17:20:56, 29 min) and 22:49:16-17 (back at 23:30:23, 41 min). Switch
  service 0.2.x would have restored AUTO at 16:55 (found OFF 81 s later at a
  restart, 2-min grace) and at 23:19:17 (30 min).

## Longer-term findings

- **Restart loop, 2026-09-17 - 11-20.** The bridge and the switch service
  started together about every 27 min (median gap on 10-01: 27.6 min, range
  3-44 min), 50-77 times a day, around the clock. From 09-15 to 11-07 the
  panels' applied-source frames were also logged at ~340 lines/min
  (390,000-430,000 lines a day), which is what made `bridge.log` 663 MB. The
  restarts continued after the flood stopped (11-08), and ended by 11-24: the
  Cerbo has been up since 2026-11-24 09:52 (uptime on 12-04). Cause not
  identified: the Venus logs of that period are gone. `/Settings/Watchdog/
  VrmTimeout` (reboot without VRM contact) is 0 now.
- **Power loss.** Shore power dropped on 11-07 15:11. The logs stop on 11-10
  07:02 and resume 11-17 11:37 (Cerbo without power for a week; the owner
  reports the house batteries flat, PV charging a little). 20 zero-filled
  blocks in `bridge.log` between 11-06 and 11-19 mark unclean power-offs.
  Shore power flickered back on 11-23 13:42.
- **SmartShunt state of charge.** The Victron SmartShunt (`battery/277`,
  "Unbound SmartShunt", the GX system battery and the charger flow's SoC input)
  reported 100 % at 12-03 16:50, an hour after the batteries were found flat,
  and 40.9 % (13.42 V, +10 A) at 12-04 19:56. It most likely lost power and
  restarted "synchronised" at 100 %. SoC-based logic (Victron generator
  auto-start, the charger flow's automatic cycle) has used a wrong value since.
- **No VRM contact.** The Cerbo has no internet; `/data/db/vrmlogger-backlog.
  sqlite3` is 338 MB and may hold battery history for this period.
- **CPU load.** Load average 7.7 on 12-04 19:57; signalk-server alone used 36 %
  CPU.

## Simulator scenarios from these logs

- `scripts/scheiber_sim.py`: `field_20261203_shore_outages_generator_off`,
  `field_20261204_panel_runs_house_on_shore` (pass on 5.12.3; against 5.11.0
  both fail the way the field log shows: a manual run adopted at the restart on
  shore, and RUNNING after shore returns). They also check the 5.12.3 shore
  power warnings: LOST for each outage of 60 s or more, RESTORED after each,
  nothing for the 1-s blip on 12-04 09:44.
- `scripts/bilge_sim.py`: `field_20261203_panel_power_on_with_pump_test`,
  `field_20261203_port_off_then_cerbo_restart`,
  `field_20261203_port_off_late_evening`.
