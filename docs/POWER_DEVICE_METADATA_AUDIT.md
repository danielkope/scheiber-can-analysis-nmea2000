# Power-device metadata audit

Audit basis: repository captures plus a receive-only live CAN/D-Bus sample on
2026-08-23. Candidate values are not promoted to authoritative control inputs
without a labelled isolation test.

## Generator

Confirmed and currently published:

- operating state and remote start/stop;
- active House-bus AC voltage (230 V in the live Generator-selected sample);
- generator-associated AC frequency when the sparse `0x005A1020` frame is seen;
- starter-battery voltage (14.3 V live);
- Victron-calculated run time and accumulated run time.

Available but still candidate:

- `0x00501020` bytes 2..3, x0.1: charger DC output current (about 9.7–11.5 A live);
- `0x00501020` bytes 4..5, x0.1: charger AC input voltage (about 229–230 V live).

Not decoded from the available Scheiber traffic: generator AC current, AC
power, load percentage, engine RPM, coolant/oil/exhaust temperature, oil
pressure, engine-supplied operating hours, or fuel-flow/consumption rate. The
diesel tank levels are available, but they are tank levels rather than generator
fuel usage.

## MasterVolt 2000 W inverter

The installation normally keeps the inverter enabled as a fallback, but it has
a physical OFF switch. House selector feedback establishes whether it is
actually supplying the House bus. Venus OS therefore exposes enabled/running
and supplying-House as separate states. Shared ramp markers are used for the
enable state only outside Shore/Generator transfers; a labelled OFF/ON capture
would further strengthen startup-state detection.

The available Scheiber evidence does not include confirmed inverter output
current, output watts, load percentage, DC current, temperature, or energy. The
House panel supplies bus voltage only; that voltage is attributed to the
MasterVolt output only while the House selector is on inverter. The shared
`0x02140898` ramp marker is not a reliable inverter ON/OFF signal.

## YPOWER charger families

Three charger device families are visible:

| Family | Rating signature | Live output | Live AC input | Role confidence |
|---|---|---|---|---|
| `0x1008` | 12 V / 60 A | 13.6 V, roughly 18–20 A | 230–232 V | 60 A multi-output unit; starter-output voltage assignments confirmed |
| `0x1010` | 12 V / 40 A | 13.6 V, roughly 10–11 A | 230–232 V | physical bank/channel role still unconfirmed |
| `0x1020` | 12 V / 25 A | 14.3 V, roughly 9.7–11.5 A | 229–230 V | best and installation-confirmed generator-starter charger family |

All three also expose 50 Hz AC-frequency frames and rating/configuration
payloads. Output-current scaling is physically plausible at x0.1 A but still
requires comparison with an independent ammeter. `0x00521008/1010` includes an
unresolved counter/temperature candidate; the current live raw value is not a
credible direct temperature, so it must not be displayed as temperature.

The current bridge publishes the confirmed starter voltages and exposes the
`0x1020` current/AC voltage as diagnostics. It does not yet create native
Victron charger services for all three candidate current streams.

## Charger control safety

No charger enable/disable or per-output-channel command has been identified or
live-validated. The observed `0x0054/0x0056` frames are device telemetry or
configuration/status evidence, not proven commands. Do not transmit guessed
charger frames. A safe control decode requires a labelled capture while one
manufacturer-supported charger setting or channel is changed at a time.
