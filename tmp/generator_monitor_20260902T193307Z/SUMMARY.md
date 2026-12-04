# Passive generator monitoring summary

All timestamps below are remote Cerbo UTC timestamps (`Z`). Local time was UTC+02:00.

## Capture scope

- Status/bridge-log capture: 2026-09-02 19:34:33Z through 19:44:41Z (10m08s).
- Full D-Bus `GetItems` capture: 2026-09-02 19:35:27Z through the completed sample at 19:45:27Z (10m00s).
- Remote access was read-only: `cat`, `tail`, and D-Bus `GetItems`/`GetValue` only.
- No CAN frames were transmitted, no D-Bus values were set, no Cerbo files were modified, no services were controlled, and the generator was not started/stopped by this monitor.

## Shutdown and restart

- 19:34:31Z initial status snapshot: `RUNNING_SETTLED`, `/StatusCode=8`, command `/Start=1`, 50.0 Hz.
- 19:35:10Z bridge received generator frequency falling to 45.0 Hz.
- 19:35:17Z bridge received state `02440B88#00`, changing `RUNNING_SETTLED -> OFF_IDLE`.
- 19:35:18Z frequency reached 0.0 Hz and bridge confirmed `STOPPED`.
- No `/Start` transition occurred: it remained `1` throughout shutdown.
- No `02460B88#02` STOP was received or transmitted around the event.
- No generator states `#04`, `#05`, `#06`, or `#07` appeared around the event.
- 19:35:27Z D-Bus: genset state `STOPPED`, `/StatusCode=0`, `/Start=1`; manager still `State=Running`, `/ManualStart=1`, `/RunningByCondition=manual` (code 1), `/Runtime=0`, `/Error=0` (`No error`).
- 19:35:35Z an external `02460B88#01` START was received; the monitor itself did not send it.
- 19:35:35-37Z starting states `#02/#03`; 19:35:44Z frequency reached 50.0 Hz; 19:35:47Z bridge confirmed `RUNNING`; 19:36:05Z state `#01` confirmed `RUNNING_SETTLED`.
- Final 19:45:27Z D-Bus sample: `RUNNING_SETTLED`, 50.0 Hz, `/StatusCode=8`, `/Start=1`, starter 14.3 V and alarm 0; manager `State=Running`, `/ManualStart=1`, `/ManualStartTimer=0`, `/RunningByCondition=manual` code 1, `/Runtime=540s`, accumulated runtime 513126s, today runtime 29979s, `/Error=0`; all exposed generator-manager alarms were 0.

The evidence rules out a Cerbo/Victron-requested stop for this event. The generator/Scheiber side dropped to normal OFF state while Cerbo continued requesting run. No exposed fault code identifies the internal cause.

Two earlier events in the bridge tail show the same signature: 19:24:42-51Z and 19:28:39-48Z each went 45 Hz -> state `#00` -> 0 Hz without a STOP command. A normal commanded stop at 06:29:23Z provides the contrast: it logged Victron `/Start=0`, TX `02460B88#02`, and states `#05/#04`.

## Evidence files

- `dbus_items.log`: valid full-service D-Bus snapshots.
- `monitor.log`: status.json snapshots and initial/final bridge-log tails. Its attempted individual D-Bus calls show `timeout: command not found`; ignore those calls and use `dbus_items.log` for valid D-Bus evidence.
- `urgent_bridge_tail_1937Z.log`: focused read-only bridge tail taken immediately after the reported shutdown.

SHA-256:

- `dbus_items.log`: `f849184747e4401413765e1ecaf02c6775c8ee5ac3a3bee26e65857fb371e083`
- `monitor.log`: `249f15283f15edd7b46050020d891e8c980bbe87cbd4b886cc1921a2d8ccbc61`
- `urgent_bridge_tail_1937Z.log`: `c34cc338216ad4a9716af775d75d85ea1f300c33119b7b56e287c1caa9d21166`
