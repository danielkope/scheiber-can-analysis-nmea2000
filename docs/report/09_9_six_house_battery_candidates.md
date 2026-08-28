# 9. Six house-battery candidates

Exactly six similarly structured primary six-byte streams exist, matching the
known six house batteries. Follow-on live validation found a second companion
stream for every primary frame. The primary carries voltage, current and
temperature; the companion carries SoC and capacity information. Logical CAN
order does not by itself imply physical battery order.

| **Candidate** | **Primary ID** | **Companion ID** | **V min** | **V median** | **V max** | **Code min** | **Code median** | **Code max** | **Temperature raw** |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | `0x06020580` | `0x06040580` | 13.32 | 13.34 | 13.36 | -24 | 24 | 65 | 72 |
| 2 | `0x06060580` | `0x06080580` | 13.33 | 13.35 | 13.36 | -20 | 25 | 59 | 73 |
| 3 | `0x060A0580` | `0x060C0580` | 13.33 | 13.34 | 13.35 | -3 | 24 | 48 | 72 |
| 4 | `0x060E0580` | `0x06100580` | 13.33 | 13.34 | 13.35 | -9 | 15 | 50 | 72 |
| 5 | `0x06120580` | `0x06140580` | 13.32 | 13.33 | 13.35 | -22 | 14 | 66 | 74 |
| 6 | `0x06160580` | `0x06180580` | 13.32 | 13.33 | 13.35 | -26 | 16 | 72 | 74 |

## 9.1 Byte layout

```text
Example: 06020580#35050A4E4800

bytes 0-1: 35 05 -> 0x0535 little-endian = 1333 -> 13.33 V
bytes 2-3: 0A 4E -> 0x4E0A little-endian - 0x4E00 = +10 current code
bytes 4-5: 48 00 -> 0x0048 little-endian = 72 -> 32 degrees Celsius
```

| **Bytes** | **Datatype** | **Equation** | **Interpretation** | **Confidence** |
|---|---|---|---|---|
| 0-1 | uint16 LE | raw x 0.01 | Voltage in V | high |
| 2-3 | offset uint16 LE | raw - 0x4E00 | Signed current-like code | medium for sign |
| 2-3 derived | float guess | (raw - 0x4E00) x 0.1 | Current in A working guess | low-medium |
| 4-5 | uint16 LE | raw - 40 | Temperature in degrees Celsius | high; live raw 71 matched panel 31 degrees Celsius |

## 9.2 Companion capacity/status frame

The paired companion frame is six single-byte fields. The controlled House
Battery 1 observation was:

```text
06140580#3A64528C0AF1
byte 0: 58 percent coarse SoC
byte 1: 100, likely SoH percent
byte 2: 82 Ah remaining/available
byte 3: 140 Ah configured C/20 capacity
byte 4: 10, unresolved
byte 5: 241, unresolved flags/status
```

`82 / 140 * 100 = 58.57 percent`, which the panel displayed as 59 percent.
At the same time the paired primary temperature decoded to 31 degrees Celsius,
also matching the panel. See `docs/SCHEIBER_BATTERY_TELEMETRY.md` for the full
six-sensor snapshot and capacity configuration notes.

> **Physical assignment remains partly open:** the `0x06120580` / `0x06140580`
> pair is confirmed as the sensor used for the observed House Battery 1 page.
> Do not assign the other five pairs without simultaneous panel readings or a
> controlled per-battery load test.
