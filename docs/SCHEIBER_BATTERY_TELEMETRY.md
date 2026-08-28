# Scheiber IBS battery telemetry

This document records the live validation performed on 2026-08-28 against the
vessel's Scheiber control-panel readings. It supersedes the earlier hypothesis
that bytes 4-5 of the six primary battery frames contain state of charge.

## Result

Each of the six Scheiber IBS battery sensors publishes a pair of six-byte CAN
messages:

| Logical sensor | Primary measurement frame | Companion capacity/status frame |
|---:|---:|---:|
| 1 | `0x06020580` | `0x06040580` |
| 2 | `0x06060580` | `0x06080580` |
| 3 | `0x060A0580` | `0x060C0580` |
| 4 | `0x060E0580` | `0x06100580` |
| 5 | `0x06120580` | `0x06140580` |
| 6 | `0x06160580` | `0x06180580` |

The primary frame carries voltage, current and temperature. The companion
frame carries SoC and capacity information. The logical numbers above describe
the CAN sequence; they are not all proven physical battery labels.

## Primary frame

Example:

```text
06120580#4105C84E4700
```

| Bytes | Decode | Meaning | Confidence |
|---:|---|---|---|
| 0-1 | `uint16LE * 0.01` | Battery voltage in V | confirmed |
| 2-3 | `(uint16LE - 0x4E00) * 0.1` | Battery current in A | sign and zero confirmed; x0.1 scale remains a calibration candidate |
| 4-5 | `uint16LE - 40` | Battery temperature in degrees Celsius | confirmed by the simultaneous 31 degrees Celsius panel reading |

For the example above, `0x0541` is 13.45 V and `0x0047` is 71. Applying the
temperature offset gives `71 - 40 = 31 degrees Celsius`, exactly matching the
Scheiber display. The value previously published as approximately 70 percent
SoC was therefore temperature encoded with a minus-40-degree offset.

## Companion frame

Example captured while the Scheiber panel displayed House Battery 1 at 59
percent:

```text
06140580#3A64528C0AF1
```

| Byte | Raw | Interpretation | Confidence |
|---:|---:|---|---|
| 0 | `0x3A` = 58 | Coarse SoC percent | confirmed |
| 1 | `0x64` = 100 | State of health percent candidate | medium; the Battery Viewer supports SoH, but this byte has not yet been varied |
| 2 | `0x52` = 82 | Remaining/available capacity in Ah | high |
| 3 | `0x8C` = 140 | Configured C/20 battery capacity in Ah | high |
| 4 | `0x0A` = 10 | Unknown configuration/status value | unresolved |
| 5 | `0xF1` = 241 | Unknown flags/status value | unresolved |

The capacity ratio explains the displayed value:

```text
82 Ah / 140 Ah * 100 = 58.57 percent -> panel displays 59 percent
```

An earlier simultaneous observation produced:

```text
panel:       House Battery 1 = 58 percent
CAN:         06140580#3A64518C0AF1
calculation: 81 Ah / 140 Ah * 100 = 57.86 percent -> 58 percent
```

The byte-0 coarse percentage and the bytes-2/3 capacity ratio therefore agree
with two consecutive controlled panel observations. The exact internal panel
rounding may use greater precision than the whole-Ah byte, but these fields are
now sufficient for an authoritative SoC decode.

## Six-frame live snapshot

The following companion frames were captured during the same passive session:

| Companion ID | Payload | Byte-0 SoC | Available / configured | Calculated SoC |
|---:|---|---:|---:|---:|
| `0x06040580` | `3C64548C0AF1` | 60% | 84 / 140 Ah | 60.00% |
| `0x06080580` | `37644D8C0AF1` | 55% | 77 / 140 Ah | 55.00% |
| `0x060C0580` | `2D643F8C0AF1` | 45% | 63 / 140 Ah | 45.00% |
| `0x06100580` | `3064438C0AF1` | 48% | 67 / 140 Ah | 47.86% |
| `0x06140580` | `3A64528C0AF1` | 58% | 82 / 140 Ah | 58.57%, displayed as 59% |
| `0x06180580` | `3C64548C0AF1` | 60% | 84 / 140 Ah | 60.00% |

The paired `0x06120580` / `0x06140580` sensor is confirmed as the sensor used
for the observed House Battery 1 panel page. The remaining physical sensor and
battery-bank assignments still require simultaneous panel readings or a
controlled per-battery load test. A prior House Battery 2 reading of 53 percent
is consistent with the second pair subsequently rising to 55 percent while it
was charging, but that assignment is not yet considered confirmed.

## Configuring battery capacity

### Vessel-specific status

The vessel now has six 280 Ah house batteries/banks. They were upgraded from
six 140 Ah units, but every Scheiber IBS remains configured for 140 Ah. This was
confirmed both by the companion capacity byte and by a separate configuration
frame family read while the OEM display's settings page was open.

| Logical sensor | Configuration ID | Live payload | Capacity decode |
|---:|---:|---|---:|
| 1 | `0x061A0580` | `8C000101` | `uint16LE(8C 00)` = 140 Ah |
| 2 | `0x061E0580` | `8C000101` | 140 Ah |
| 3 | `0x06220580` | `8C000101` | 140 Ah |
| 4 | `0x06260580` | `8C000101` | 140 Ah |
| 5 | `0x062A0580` | `8C000101` | 140 Ah |
| 6 | `0x062E0580` | `8C000101` | 140 Ah |

Bytes 0-1 are a 16-bit little-endian configured-capacity value. Bytes 2-3 are
likely battery type, enable/group or related IBS configuration, but their exact
meaning is not yet established. The OEM display caused an RTR/read sweep and
these responses; it generated no observed capacity write.

Because the physical banks are now 280 Ah while the IBS model still says 140
Ah, the Scheiber SoC and remaining-Ah results are not authoritative for the new
batteries. This is separate from the Cerbo decoding bug: even a corrected Cerbo
decoder would faithfully reproduce an IBS calculation based on the stale 140
Ah configuration.

### Generic Battery Viewer procedure

The Scheiber Battery Viewer user manual documents capacity as an installer
setting rather than a fixed IBS measurement:

1. Open the control panel's system/IBS settings.
2. Enter installer code `1965`.
3. Select the relevant IBS sensor.
4. Set the battery capacity using the battery manufacturer's C/20 Ah rating.
5. Set the battery type (gel, flooded/liquid, or AGM) and validate.
6. Repeat for each IBS sensor.

The vessel's OEM Scheiber display does not expose this generic capacity/type
workflow; its visible battery settings contain alarms only. The `1965`
procedure therefore applies to the standalone/generic Battery Viewer manual,
not necessarily to this OEM Navicolor configuration or firmware.

Scheiber documents several supported configuration routes for Multibloc/IBS
installations: an appropriately configured Navicolor, a PC running MULTICOM
with a Scheiber CAN/USB interface, the Scheiber WiFi-server configuration
interface, or a CAN/CAN-SD interface loaded with a Scheiber configuration. The
appropriate supported route for this vessel is likely MULTICOM or the original
installer configuration rather than the end-user display.

The documented Battery Viewer maximum is 249 Ah per IBS (rounded to 250 Ah in
current product material). This creates an unresolved compatibility issue for
the new 280 Ah banks. The live configuration frame uses a 16-bit field, so 280
is representable at the protocol-storage level (`0x0118`, bytes `18 01`), but
that does not prove the installed IBS firmware accepts 280 Ah or that its
battery model is valid above the published 249 Ah limit.

For two 140 Ah batteries connected in parallel and fitted with separate IBS
sensors, do not change either sensor to 280 Ah. Keep each sensor configured at
140 Ah and assign both batteries the same battery-bank pictogram. Scheiber's
manual explicitly states that identical pictograms cause the Battery Viewer to
sum the capacities, producing a 280 Ah bank in the user interface.

Changing capacity affects the IBS battery model and SoC calculation. Verify the
physical battery arrangement and the C/20 nameplate rating before changing it.
Do not use 280 Ah merely because two batteries are visible in a panel group if
each IBS still measures only one 140 Ah battery.

That parallel-pair procedure does not describe this vessel's present layout:
the reported installation is six individual 280 Ah house batteries/banks, each
replacing a former 140 Ah unit.

## CAN write status

The live traffic proves that configured capacity is echoed in byte 3 of the
companion frame and is reported authoritatively as `uint16LE` bytes 0-1 of the
third configuration frame. It does not identify the proprietary write
transaction used to change that value. No capacity-setting command has been
transmitted or validated from the Cerbo, and exploratory `cansend` writes are
not appropriate for an IBS configuration value.

The passive settings-page capture is preserved on the Cerbo at
`/tmp/scheiber-capacity-change-20260828.log` until the next reboot. It contains
the RTR/read sweep and all six `8C000101` responses, but no write transaction.

If direct CAN configuration is ever required, capture a before/during/after
capacity change made from the panel and compare all traffic. A write command
must not be implemented until its target addressing, acknowledgement, range,
persistence and rollback behaviour have all been established.

## Current Cerbo implementation

Bridge v5.10.4 decodes primary bytes 4-5 as Celsius temperature using
`raw - 40`, publishes the result at `/Dc/0/Temperature`, and deliberately leaves
the individual battery `/Soc` paths unavailable. It preserves sample-and-hold
behaviour because IBS frames are sparse. The explicitly selected SmartShunt
remains the authoritative GX system-battery SoC.

Future work is to subscribe to the six companion IDs and expose their SoC and
capacity metadata. They must not become authoritative SoC until the stale 140
Ah IBS configurations have been corrected for the six physical 280 Ah banks.

## References

- Scheiber Battery Viewer product information: https://www.scheiber.com/battery-viewer
- Scheiber Battery Viewer user manual, especially “System and IBS Settings”:
  https://www.manualslib.com/manual/2781073/Scheiber-Battery-Viewer.html
- Scheiber Bloc 9 manual, configuration routes and IBS monitoring:
  https://www.manualslib.com/manual/2127433/Scheiber-Bloc-9.html?page=8
