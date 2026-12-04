# Scheiber CAN analysis summary

- Source: `scheiber_generator_20260902T193600Z.log`
- SHA-256: `7efc007371659b3020ed54967a5958aa2bf1c050d1562d5cbe87ba16d539bd52`
- Frames: 13437
- Unique CAN IDs: 38
- Duration: 609.92797 s
- Start UTC: 2026-09-02T19:35:48.316658+00:00
- End UTC: 2026-09-02T19:45:58.244628+00:00

## Latest tank readings in capture

- water_level: 79 %
- diesel_1_level: 53 %
- diesel_2_level: 79 %

## Confirmed generator lifecycle mapping

- `0x02460B88#01` = external START command -> `STARTING`
- `0x02440B88#02/#03` = `STARTING` status confirmation
- `0x005A1020` first little-endian word `500` = 50.0 Hz -> `RUNNING` within an active START transaction
- `0x02440B88#01` = `RUNNING_SETTLED`
- `0x02460B88#02` = external STOP command -> `STOPPING`
- `0x02440B88#05/#04` = `STOPPING` status confirmation
- `0x005A1020` first little-endian word `0` = 0.0 Hz -> `STOPPED` within an active STOP transaction
- `0x02440B88#00` = `OFF_IDLE` (confirmed in follow-on work; not observed in this baseline capture)

The frequency frame is context-gated because 0x005A1020 also changes during AC source switching. It is not used as a global engine-state signal outside an active START/STOP transaction.

### Lifecycle events reconstructed from this capture

| t (s) | Frame | Signal | State before | State after | Accepted |
|---:|---|---|---|---|---|
| 17.454956 | `0x02440B88#01` | RUNNING_SETTLED_STATUS | UNKNOWN | RUNNING_SETTLED | yes |

## Most frequent IDs

| CAN ID | Frames | DLC | Unique payloads |
|---|---:|---:|---:|
| `0x02060580` | 1923 | 6 | 156 |
| `0x1CEFFFE7` | 1692 | 8 | 57 |
| `0x02040580` | 1223 | 8 | 3 |
| `0x00001808` | 612 | 5 | 1 |
| `0x00000305` | 610 | 8 | 1 |
| `0x00000307` | 610 | 8 | 1 |
| `0x00000898` | 610 | 5 | 1 |
| `0x00000B88` | 608 | 5 | 1 |
| `0x00000B90` | 608 | 5 | 1 |
| `0x00000580` | 608 | 5 | 1 |
| `0x00001008` | 607 | 5 | 1 |
| `0x00001020` | 604 | 5 | 1 |
| `0x00001010` | 603 | 5 | 1 |
| `0x00000F80` | 597 | 5 | 1 |
| `0x00501008` | 404 | 8 | 149 |
| `0x00501020` | 403 | 8 | 111 |
| `0x00501010` | 402 | 8 | 92 |
| `0x02041808` | 285 | 2 | 12 |
| `0x00521008` | 84 | 8 | 54 |
| `0x00521010` | 57 | 8 | 38 |

## Interpretation policy

- `confirmed`: directly correlated with known operator state or an unambiguous physical scale.
- `candidate`: strong engineering inference but needs one controlled validation run.
- `guess`: useful working hypothesis only.
- `unresolved`: preserved as raw data without invented semantics.
