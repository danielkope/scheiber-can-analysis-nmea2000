# Future-engineer handoff

## Evidence baseline

The original passive evidence package remains unchanged:

- raw capture: `data/raw/d5175281-0a41-493a-ae0d-fb84baba6d2f.log.xz`
- uncompressed SHA-256: `47296d01c77acc01bc32621e8b0bbdb7c6f7e4837da1c207342baba30a281641`
- frames: 4,401
- unique extended CAN IDs: 45
- duration: 228.962155 s
- UTC interval: 2026-08-17 15:13:45.028287 to 15:17:33.990442

The baseline reconstructs START through RUNNING_SETTLED and STOP through 0 Hz / STOPPED. It does not contain `02440B88#00`; that state was confirmed later.

## Current Cerbo production integration

Tested environment:

```text
Cerbo GX / Venus OS v3.75
kernel 6.12.90-venus-2, armv7l
DSD TECH SH-C30A / gs_usb, auto-resolved (currently can0)
NMEA 2000 / VE.Can on built-in can1 @ 250000 bit/s
service /service/scheiber-gx
persistent app /data/scheiber-gx
```

Bridge:

```text
version 5.12.4
canonical source cerbo/bridge.py
D-Bus service com.victronenergy.genset.scheiber
Victron manager com.victronenergy.generator.startstop1
SHA-256 84661dc6bc75868cac5dcdd9071f385392876b51d71a7f4956123ab31944727f
field-tested v5.4.1 source SHA-256 b7acb294467147a50166ac1468fe64de37c8a0facca920f3d0e8f2f89ee5a5c1
```

Version 5.12.4 makes the Overview's Inverter/Charger tile follow that measurement: Off instead of Pass-thru during a confirmed shore loss. Version 5.12.3 warns when shore power is selected but not arriving: with the House on Shore, no House-bus voltage for 60 s publishes a LOST event (`/Scheiber/ShorePower/*`) that the AC power flow turns into a Venus "Shore Power Lost" alarm, and the shore meter shows the measured voltage instead of the House panel's fixed 230 V (the marina cut on 2026-11-07 went unnoticed until the house batteries were flat; see `data/derived/field-2026-11-12/summary.md`). Version 5.12.2 (with switch service 0.2.1) caps `bridge.log` and `switch.log` at 25 MB plus three older files each (`.1` newest); up to 5.12.1 `bridge.log` grew without limit, to 663 MB on `/data` by 2026-12-04. A field test on 2026-12-04 showed that the generator answers an RTR for its state frame `02440B88` (generator off: reply `00` within 2 ms); the reply during a run is still to be confirmed before the bridge uses it at startup (see `docs/GENERATOR_LIFECYCLE.md`). Version 5.12.1 stops reading shore power as a running generator: the House-bus frequency and charger AC count as running evidence only while the House selector is on Generator (on 2026-12-04 a Cerbo restart on Shore with the generator off was adopted as a Victron manual run), and no longer sends START for a run Victron carries over a bridge restart before it knows the generator's state: a run seen on the bus is kept, a stale manual run is cleared, an automatic condition is started after the 30 s startup resync (see `docs/GENERATOR_LIFECYCLE.md`). `scripts/deploy_cerbo.sh` refuses to deploy while Victron has a generator run active (`--allow-generator-run` overrides). Version 5.12.0 fixes generator-manager restart recovery (the guard counts from the replacement manager's appearance, a physical stop ends it, a run nobody re-claims is adopted as a manual run instead of running with `/Start=0`, startup resync lets an automatic condition claim the run first) and sends a Victron STOP that arrived while CAN was down once CAN is back (within 60 s). The NMEA 2000 gateway now maps the Zeus switch bank to the real `/SwitchableOutput/<id>/State` paths (bank 1 only, bilges status-only), keeps the data-page bit in PGN 126464 replies, answers weaker address claims, refuses the Scheiber interface, sends channels the switch service does not know as unavailable, pauses instead of spinning when `can1` goes down (resuming at most every 2 s) and exits for a runit restart if the interface disappears. Zeus tiles set up from the old channel table must be relabelled (indicator 0 is now Electronics). The house-charger flow no longer writes Relay 2 on a Node-RED restart before all inputs are known, and ends an automatic cycle it started even when the override is switched on during it (unless the House moves to Shore), repeating that OFF until Relay 2 reports it; empty input values (e.g. during a systemcalc restart) are ignored instead of being read as 0. The bilge alarm flow now reads the real Scheiber mode, debounces the OFF anomaly by 10 s, and ticks both pumps. Switch service 0.2.0 adds a bilge AUTO watchdog: a bilge OFF for 30 min, MANUAL for 15 min, or found OFF 2 min after a service/panel (re)start is returned to AUTO, pressing a key only on a freshly confirmed state; Node-RED notifies each restore or failure, and `/Scheiber/BilgeAutoRestore/PauseMinutes` pauses it for maintenance (see `docs/SWITCH_SERVICE_HANDOVER.md` 6.1; the field check in section 10 is still to be done). Version 5.11.0 hardens House AC source detection: it re-queries the edge-triggered applied-source frames (every 5 s while unknown, then every 60 s), ignores remote requests and out-of-range values, publishes Generator as the active input only while the generator is confirmed RUNNING/RUNNING_SETTLED (or still UNKNOWN during the 30 s startup resync window), treats 0 Hz on the House-bus generator frequency as stop evidence only while the House selector is on Generator, and logs unexpected exceptions instead of silently stopping CAN processing or the timer. `scripts/scheiber_sim.py` replays these cases against the real bridge. Version 5.10.4 published the corrected vessel capacities of 600 L fresh water and 520 L for each diesel tank and the corrected Scheiber house-battery temperature. The repository stores the complete production Python source directly; there is no encoded source, assembler, or install-time source patching.

Installation and debugging are in `docs/CERBO_GX_INTEGRATION.md`; the installer is `cerbo/install.sh`. Fresh installation and update both use that same direct-from-repository installer.

## Proven generator control

```text
02460B88#01 = START
02460B88#02 = STOP
```

Both commands were live-tested. Production behavior is one CAN transmission per accepted Victron transition, with no automatic retries.

Feedback:

```text
02440B88#01       RUNNING_SETTLED
02440B88#00       OFF_IDLE
02440B88#02/#03   STARTING
02440B88#04/#05   STOPPING
005A1020 LE16*0.1 generator-specific Hz
```

Live tests also established that `02040898` can show shore/common 235 V / 50 Hz while generator-specific `005A1020` remains 0 Hz with the generator off.

## Victron behavior validated

- connected-genset `/Start` is manager-owned command state;
- physical feedback updates `/StatusCode`, never `/Start`;
- external Scheiber START can be adopted through manager `/ManualStart=1` without duplicate CAN TX;
- native timed runs count down `/ManualStartTimer`, count up `/Runtime`, and stop with one CAN STOP at expiry;
- manager restart recovery suppresses the replacement manager's initialization STOP and restores manual/timed ownership;
- the old gui-v2 live +/- timer controls are no longer present in current UI source; do not add fake D-Bus flags to the bridge to chase that UI behavior.

## Important current limitation

After STOP, 0 Hz / `STOPPED` occurs before `02440B88#00` / `OFF_IDLE`. The settling delay was around one minute in a live test. A START sent during that window was ignored by Scheiber; a START from `OFF_IDLE` succeeded.

A future bridge version may queue a Victron `/Start=1` received while recently `STOPPED`, send exactly one physical START upon `#00`, and cancel the queued action if Victron returns `/Start=0` first. Do not implement retries and do not alter `/ManualStartTimer` semantics.

## Current telemetry

### Tanks

`02040580` BE words: fresh %, diesel1 %, diesel2 %. Vessel capacities: 600 L, 520 L, 520 L.

Published native Victron tank services use the Victron D-Bus volume unit:

```text
/Level      percent
/Capacity   cubic metres
/Remaining  cubic metres
```

Therefore the configured capacities are published as `0.600`, `0.520`, and `0.520 m3`. The service text formatter presents those values as litres for the GX UI.

### Signal K / NMEA 2000 tanks

The tank path is now live, not merely proposed.

Venus-derived Signal K sources:

```text
tanks.freshWater.90
tanks.fuel.91
tanks.fuel.92
```

Native Venus NMEA 2000-out mappings (the Signal K tank converter is disabled):

```text
tanks.freshWater.90 -> PGN 127505 instance 0 Water
tanks.fuel.91       -> PGN 127505 instance 0 Fuel
tanks.fuel.92       -> PGN 127505 instance 1 Fuel
```

Observed loopback from the Cerbo VE.Can/NMEA 2000 connection:

```text
tanks.freshWater.0  source n2k-on-ve.can-socket.<dynamic> (127505)
tanks.fuel.0        source n2k-on-ve.can-socket.<dynamic> (127505)
tanks.fuel.1        source n2k-on-ve.can-socket.<dynamic> (127505)
```

The looped-back values matched the Venus values. Numeric suffixes after `n2k-on-ve.can-socket` are NMEA source addresses, not tank instances, and should not be treated as stable configuration identifiers.

The custom `scheiber-n2k` gateway deliberately excludes PGN 127505. Its former encoder reversed the PGN's type and instance nibbles, causing fresh-water data to appear as Fuel 1 and diesel-2 data to appear as Water 0. Removing that publisher leaves the correctly encoded native Venus Water 0 / Fuel 0 / Fuel 1 sources for the Zeus3.

B&G Zeus3 published specifications include PGN 127505 as a receive PGN, so the standard on-bus representation is compatible with the plotter. See `docs/SIGNALK_NMEA2000.md` for display/source setup guidance and troubleshooting.

On 2026-08-23 the NMEA interface `can1` temporarily entered `ERROR-PASSIVE`: the chartplotter and all other NMEA 2000 devices had intentionally been powered off, leaving the Cerbo as the only active physical CAN node. A CAN controller cannot acknowledge its own transmission, so the Cerbo accumulated ACK errors until another NMEA node was powered again at about 11:01 UTC. It never went bus-off and recovered without a software restart. This is an expected consequence of the vessel's NMEA power topology, not evidence of a charger-induced voltage spike. The proprietary Scheiber interface is separate; `/run/scheiber-can-if` records its auto-resolved name.

The custom `scheiber-n2k` service pauses its own transmissions on SocketCAN error-passive or `ENOBUFS`, rate-limits that diagnostic, and resumes when valid traffic returns. This prevents its four periodic frames per second from adding log noise or more queued data while the NMEA network is off. Venus native NMEA output remains independent, so `can1` itself may still show error-passive until another physical node is powered.

### House batteries

Six paired IBS streams:

```text
primary     companion
06020580    06040580
06060580    06080580
060A0580    060C0580
060E0580    06100580
06120580    06140580
06160580    06180580
```

- primary bytes 0-1 LE x0.01 V: confirmed;
- primary bytes 2-3 `(raw-0x4E00)*0.1 A`: sign/offset strong, scale candidate;
- primary bytes 4-5 LE minus 40: temperature in degrees Celsius, confirmed;
- companion byte 0: coarse SoC percent, confirmed;
- companion bytes 2/3: remaining Ah / configured C/20 capacity Ah, confirmed.

The live `0612/0614` pair matched House Battery 1 at both 58% and 59%, and its
temperature matched 31 degrees Celsius. The detailed evidence and the supported
capacity configuration workflow are in `docs/SCHEIBER_BATTERY_TELEMETRY.md`.

The physical installation was upgraded from six 140 Ah house batteries/banks
to six 280 Ah units, but all six IBS configuration frames still report 140 Ah.
The OEM display exposes alarm settings only, not the generic Battery Viewer
capacity menu. Supported reconfiguration likely requires Scheiber MULTICOM,
the installer configuration, or another supported Scheiber configuration
interface. The published IBS capacity limit is 249/250 Ah, so 280 Ah support
must be confirmed before changing anything.

Bridge v5.10.4 publishes primary bytes 4-5 at `/Dc/0/Temperature` using the
confirmed minus-40 Celsius offset and leaves per-IBS `/Soc` unavailable. It
does not yet consume the companion messages, whose 140 Ah configuration is
stale after the battery upgrade.

Keep the existing SmartShunt explicitly selected as the GX system battery. The bridge intentionally refuses to register extra battery services while the selection is `default`.

### Engine batteries

Do not use `06140580` or `06180580` as engine-battery channels: they are the
capacity/status companions for house IBS sensors 5 and 6. Engine-starter
voltage candidates come from the 60 A charger family and retain the validation
requirements described in the integration guide.

### Generator starter

`00501020` bytes 0-1 LE x0.1 V is published as starter voltage. Charger current and AC input are diagnostic/candidate fields.

This is the recommended next NMEA 2000 battery value, using PGN 127508 with a deliberate unused battery instance.

### Source panels

Applied source: `02400B90` AC and `02400B88` House; enum `01 OFF / 02 SHORE / 04 GENERATOR`. Panel voltage is bytes 4-5 BE of `02040B90` / `02040B88`.

Request IDs `02420B90` / `02420B88` are documented but not transmitted by the bridge.

The receive-only `com.victronenergy.acsystem.scheiber_house` service maps the
House selector into Venus OS as input 1 = Shore and input 2 = Generator. Its
`/Ac/ActiveIn/ActiveInput` follows only confirmed House applied-state feedback;
the always-enabled Mastervolt fallback does not displace an applied external
source. The independent A/C selector is retained on `/Scheiber/AcPanel*`
diagnostic paths because stock GUI-v2 supports only one system active-input
selector on Overview.

## Deferred work

1. Post-stop queued START until `OFF_IDLE`.
2. Labelled HVAC/air-conditioning CAN capture now that the units can be operated one at a time.
3. Engine A/B physical identity and scale validation.
4. Physical assignment of the remaining five house IBS pairs; the `0612/0614` pair is confirmed as the observed House Battery 1 page.
5. Additional NMEA 2000 telemetry, starting with generator-starter voltage. Do not publish candidate house current or experimental engine-battery data as authoritative values.
6. **Next task: water heater smart plug (waiting for its local key).** The electric water heater is switched by a Tuya-based Wi-Fi plug (paired in the Hombli app, used only over the boat Wi-Fi). The plug sits on shore/generator power only: not on the A/C circuit, never on the MasterVolt inverter, so "plug unreachable" means no shore or generator power at the socket, not a fault. Found 2026-12-04 at 192.168.1.171 (DHCP; the router cannot reserve it): device ID `bf0fadd7ef0df8aaad4frw`, product key `keym9qkuywghyrvs`, local protocol 3.3, TCP 6668 open. It broadcasts its ID and current IP on UDP 6667 every few seconds, encrypted only with Tuya's public discovery key (MD5 of `yGAdlopoPVldABfn`); the Cerbo hears and decodes it with the stock `cryptography` 42 module, so the service finds the plug by device ID. State, switching and metering need the device's local key. Getting it needs the boat Wi-Fi online once: move the plug from Hombli to Smart Life (re-pairing issues a new key), link Smart Life to a free iot.tuya.com cloud project (Central Europe), and run `python3 -m tinytuya wizard` on the Mac. The owner puts the key on the Cerbo themselves in a git-ignored file; it never goes into the repo. Planned service: discovery by device ID, a Water Heater on/off output in the Venus switch controls, power/voltage/current/energy if the plug reports them (typical Tuya DPs 1 switch, 17 energy, 18 mA, 19 W×10, 20 V×10; confirm on the first reply), Offline rather than a fault without shore/generator, and a warning when the bridge confirms shore present but the plug stays unreachable. Do not flash custom firmware without the owner's go-ahead.

## Service/debug commands

```bash
svc -d /service/scheiber-gx
svc -u /service/scheiber-gx

tail -n 100 /data/scheiber-gx/bridge.log
cat /data/scheiber-gx/status.json
cat /run/scheiber-can-if
ip -details -statistics link show "$(cat /run/scheiber-can-if)"
ip -details -statistics link show can1

dbus -y com.victronenergy.genset.scheiber /Connected GetValue
dbus -y com.victronenergy.genset.scheiber /Start GetValue
dbus -y com.victronenergy.genset.scheiber /StatusCode GetValue

dbus -y com.victronenergy.generator.startstop1 /ManualStart GetValue
dbus -y com.victronenergy.generator.startstop1 /ManualStartTimer GetValue
dbus -y com.victronenergy.generator.startstop1 /RunningByCondition GetValue
```

Tank verification:

```bash
for s in \
  com.victronenergy.tank.scheiber_fresh \
  com.victronenergy.tank.scheiber_diesel1 \
  com.victronenergy.tank.scheiber_diesel2
do
  echo "===== $s ====="
  for p in Level Capacity Remaining; do
    printf '%-12s ' "$p:"
    dbus -y "$s" "/$p" GetValue
  done
done
```

Use `svc`, not `sv`, on the tested Venus image.
