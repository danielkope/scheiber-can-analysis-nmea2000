# Live integration results

This page shows what a successful Scheiber -> Cerbo GX -> NMEA 2000 -> B&G Zeus3 installation can look like in practice.

The screenshots and field photo below are from the live-tested installation documented in this repository. Values naturally change with tank use and electrical load; use the labels, topology and consistency between displays as the acceptance criteria rather than expecting identical numbers.

## End-to-end tank result on B&G Zeus3

![B&G Zeus3 showing fresh water and both fuel tank values](images/integration/zeus3-tank-dashboard.jpg)

The Zeus3 can display the native Venus NMEA 2000 tank data after the correct incoming Fluid Level sources are selected in the B&G Network/Sources advanced data-source selection UI.

The live NMEA representation is PGN 127505 with Venus-assigned tank instances:

```text
Water 0 = Fresh Water
Fuel 0  = Diesel Tank 1 / Fuel Port
Fuel 1  = Diesel Tank 2 / Fuel STBD
```

The fluid type is part of the NMEA 2000 identity, so Water 0 and Fuel 0 are distinct. Once PGN 127505 is visible in Signal K loopback, the remaining step is B&G source selection.

## Cerbo GX tank integration

![Cerbo GX tank page showing Diesel Tank 1, Diesel Tank 2 and Fresh Water](images/integration/cerbo-tank-levels.jpg)

The bridge publishes native Victron tank services for all three Scheiber tanks. The Cerbo page should show three separate tanks with the configured capacities:

```text
Fresh Water    600 L
Diesel Tank 1  520 L
Diesel Tank 2  520 L
```

The screenshot above predates the 2026-08-24 capacity correction and therefore shows the diesel tanks as 500 L. With the corrected 520 L configuration, the same observed percentages correspond to approximately:

```text
Diesel Tank 1  62%   322 / 520 L
Diesel Tank 2  79%   411 / 520 L
Fresh Water    74%   444 / 600 L
```

The exact level may differ slightly from the Zeus3 picture because the photographs were not all captured at the exact same instant.

## Cerbo GX generator integration

![Cerbo GX native generator control backed by the Scheiber connected-genset bridge](images/integration/cerbo-generator-control.jpg)

A successful generator integration appears as a normal Victron generator device rather than a custom control screen. The bridge publishes `com.victronenergy.genset.scheiber`, which Victron's connected-genset manager uses for native manual start, autostart conditions, runtime and status handling.

Only the live-validated Scheiber command frames are transmitted by the production bridge:

```text
02460B88#01  START
02460B88#02  STOP
```

## Cerbo GX Scheiber house batteries

![Cerbo GX battery list showing individual Scheiber house-bank services](images/integration/cerbo-house-batteries.jpg)

The bridge can also expose the individual Scheiber house-battery streams as
native Victron battery services. The screenshot demonstrates the UI integration,
but its per-battery SoC values predate the 2026-08-28 decoder correction and are
invalid. Bridge v5.10.4 publishes the primary-frame temperature correctly and
leaves per-IBS SoC unavailable; it does not yet consume the companion
SoC/capacity frames. See `docs/SCHEIBER_BATTERY_TELEMETRY.md`.

Keep the vessel's intended SmartShunt/system battery explicitly selected in Venus OS; the bridge deliberately avoids displacing the system-battery source when configuration is ambiguous.

## Acceptance checklist

A new installation should be considered end-to-end healthy when the following layers agree:

1. The interface named in `/run/scheiber-can-if` receives the proprietary Scheiber frames at 250 kbit/s without bus errors (currently `can0`).
2. `/service/scheiber-gx` is up and its log/status file show fresh data.
3. The three native Victron tank services exist and expose sensible `/Level`, `/Capacity` and `/Remaining` values.
4. Signal K shows `tanks.freshWater.90`, `tanks.fuel.91` and `tanks.fuel.92` from `venus.*` sources.
5. Signal K also receives PGN 127505 loopback through `n2k-on-ve.can-socket` as `freshWater.0`, `fuel.0`, and `fuel.1`.
6. The Zeus3 has the correct incoming Fluid Level sources selected and displays the fresh-water and two fuel tanks.
7. The Cerbo UI presents generator control and the desired tank/battery devices through normal Victron pages.

If steps 1-5 pass but the Zeus3 is blank, do not immediately change the gateway. Check the B&G data-source selection first.

For the exact commands and troubleshooting decision tree, see [`SIGNALK_NMEA2000.md`](SIGNALK_NMEA2000.md) and [`CERBO_GX_INTEGRATION.md`](CERBO_GX_INTEGRATION.md).
