# Scheiber CAN mapping register

> Status labels are intentional. The original passive capture is preserved as evidence; follow-on live tests are called out separately. Generator START/STOP transmission is validated only for the specific installation described here. AC/House source-selection transmission remains disabled.

## Confirmed / high-confidence mappings

| CAN ID | Bytes | Signal | Type / endian | Scale / enum | Current status |
|---|---|---|---|---|---|
| `0x02040580` | 0-1 | Fresh-water level | `uint16` BE | x1 % | confirmed |
| `0x02040580` | 2-3 | Diesel tank 1 level | `uint16` BE | x1 % | confirmed |
| `0x02040580` | 4-5 | Diesel tank 2 level | `uint16` BE | x1 % | confirmed |
| derived | n/a | Fresh-water remaining | derived | 600 L x level/100 | confirmed capacity + confirmed level |
| derived | n/a | Diesel 1 remaining | derived | 520 L x level/100 | confirmed capacity + confirmed level |
| derived | n/a | Diesel 2 remaining | derived | 520 L x level/100 | confirmed capacity + confirmed level |
| `0x02420B90` | 0 | AC-panel requested source | `uint8 enum` | `01=OFF,02=SHORE,04=GENERATOR` | confirmed semantics; bridge never transmits |
| `0x02400B90` | 0 | AC-panel applied source | `uint8 enum` | same | confirmed; bridge receive-only |
| `0x02420B88` | 0 | House-panel requested source | `uint8 enum` | same | confirmed semantics; bridge never transmits |
| `0x02400B88` | 0 | House-panel applied source | `uint8 enum` | same | confirmed; bridge receive-only |
| `0x02040B90` | 4-5 | AC-panel voltage | `uint16` BE | x1 V | confirmed |
| `0x02040B88` | 4-5 | House-panel voltage | `uint16` BE | x1 V | confirmed |
| `0x02460B88` | 0 | Generator command | `uint8 enum` | `01=START,02=STOP` | confirmed; both payloads live-tested TX |
| `0x02440B88` | 0 | Generator lifecycle | `uint8 enum` | `00=OFF_IDLE,01=RUNNING_SETTLED,02/03=STARTING,04/05=STOPPING` | confirmed grouping |
| `0x005A1020` | 0-1 | Generator-specific frequency | `uint16` LE | x0.1 Hz | confirmed physical field and generator-specific in follow-on test |
| `0x02040898` | 0-1 | Shared/common AC voltage | `uint16` BE | x1 V | confirmed field; not generator-specific |
| `0x02040898` | 2-3 | Shared/common AC frequency | `uint16` BE | x1 Hz | confirmed field; can remain live on shore with generator off |
| `0x00501020` | 0-1 | Generator starter voltage | `uint16` LE | x0.1 V | confirmed; published to both genset `/StarterVoltage` and battery `scheiber_generator_starter` with smart alarm |
| `0x00501008` | 0-1 | Starboard Engine starter voltage | `uint16` LE | x0.1 V | confirmed (60A Charger B1); published by bridge with smart alarm |
| `0x00561008` | 2-3 | Port Engine starter voltage | `uint16` LE | x0.1 V | confirmed (60A Charger B3); published by bridge with smart alarm |
| `0x00000B88` | 2-3 | House Panel Line Voltage (Heartbeat) | `uint16` BE | x1 V | confirmed 1 Hz continuous heartbeat; state-aware on startup |
| `0x00000B90` | 2-3 | A/C Panel Line Voltage (Heartbeat) | `uint16` BE | x1 V | confirmed 1 Hz continuous heartbeat |
| `0x02140898` | 0 | Shared AC ramp transition | `uint8 enum` | `03=Ramp-up, 02=Ramp-down` | observed transition direction; not sufficient to infer MasterVolt ON/OFF state |
| `0x02141808` | 0-7 | Multibloc V8 Relay Active Status | `bitfield` | 15 channels | confirmed; published as native Victron switch service |
| `0x02140808` | 0-7 | Multibloc V8 Relay Mode / Key Feedback | `bitfield` | 15 channels | confirmed; bidirectional switch control |
| six primary house IBS IDs | 0-1 | House battery voltage | `uint16` LE | x0.01 V | confirmed |
| six primary house IBS IDs | 2-3 | House battery current | offset `uint16` LE | `(raw-0x4E00) * 0.1 A` candidate | zero/sign strong; scale pending calibration |
| six primary house IBS IDs | 4-5 | House battery temperature | `uint16` LE | raw minus 40 degrees Celsius | confirmed against panel |
| six companion house IBS IDs | 0 | House battery coarse SoC | `uint8` | x1 % | confirmed against panel |
| six companion house IBS IDs | 2 | Remaining/available capacity | `uint8` | x1 Ah | high; ratio matches displayed SoC |
| six companion house IBS IDs | 3 | Configured C/20 capacity | `uint8` | x1 Ah | high; 140 Ah live and panel-configurable |

House-battery IDs:

```text
primary       companion
0x06020580    0x06040580
0x06060580    0x06080580
0x060A0580    0x060C0580
0x060E0580    0x06100580
0x06120580    0x06140580
0x06160580    0x06180580
```

## Smart Starter Battery Low-Voltage Alarm Policy

The bridge implements a smart low-voltage alarm evaluation for the generator and engine starter batteries:

* **Warning Threshold**: `< 12.2 V` sustained continuously for **15.0 seconds** (`/Alarms/LowVoltage = 1`).
* **Critical Alarm Threshold**: `< 11.8 V` sustained continuously for **15.0 seconds** (`/Alarms/LowVoltage = 2`).
* **Transient Cranking Rejection**: Voltage dips lasting `< 15.0 seconds` (e.g. 10.5V during engine/generator starter motor engagement) are ignored and do not trigger alarms.
* **Recovery Hysteresis**: Voltage must rise above `12.5 V` (threshold + 0.3V) to clear warnings/alarms, preventing alarm flapping.

---

## Generator lifecycle and Victron mapping

| Input | Physical interpretation | Bridge/Victron result |
|---|---|---|
| `02460B88#01` | START request | one CAN START; `STARTING`; Victron `/StatusCode=1` |
| `02440B88#02/#03` | startup status | remain `STARTING` |
| `005A1020` 47-53 Hz held 3 s | generator AC stable | `RUNNING`; `/StatusCode=8` |
| `02440B88#01` | settled running | `RUNNING_SETTLED`; `/StatusCode=8` |
| `02460B88#02` | STOP request | one CAN STOP; `STOPPING`; `/StatusCode=9` |
| `02440B88#05/#04` | shutdown status | remain `STOPPING` |
| `005A1020=0.0 Hz` | engine/frequency stopped | `STOPPED`; `/StatusCode=0` |
| `02440B88#00` | controller settled/ready | `OFF_IDLE`; `/StatusCode=0` |

`02440B88#06/#07` were observed as abort/error candidates but remain unresolved.

### Post-stop restart caveat

A live test showed that 0 Hz (`STOPPED`) can precede `02440B88#00` (`OFF_IDLE`) by roughly a minute. A START sent during that settling interval was ignored by the Scheiber controller; a later START from `OFF_IDLE` succeeded.

---

## Source-control boundary

The bridge consumes applied source state and panel voltage only. It intentionally does **not** transmit:

```text
0x02420B90   AC-panel source request
0x02420B88   House-panel source request
0x02160B88   unresolved companion frame
0x02140B88   unresolved companion state
0x02440B88   generator feedback/state
```

Bridge v5.11.0 transmits only the live-validated generator START/STOP and switch momentary-actuation commands. It also sends a payload-free RTR state query for each applied AC-source ID (`0x02400B88` / `0x02400B90`) when SocketCAN connects, then repeats it every 5 s while the House source is unknown and every 60 s afterwards, because the panels only send these frames on a selector change. The queries return the current panel selection and change nothing. Remote requests from other nodes are filtered out and never decoded as a source. No automatic control-command retries are sent.
