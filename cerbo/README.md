# Cerbo GX integration package

This directory contains the active Venus OS integration for the Scheiber
Multibloc V8 network. The passive analysis tools elsewhere in the repository
remain read-only.

The installer deploys two independent runit services that share the same
SocketCAN interface:

| Service | D-Bus service | Purpose |
|---|---|---|
| `scheiber-gx` | `com.victronenergy.genset.scheiber` plus tank/battery services | Existing field-tested generator and telemetry bridge |
| `scheiber-switch` | `com.victronenergy.switch.scheiber` | Native GX switchboard controls and pump-running feedback |

Keeping the switch service separate avoids destabilising the generator bridge
while the newly decoded control-panel path is field-validated.

## Native GX switchboard

The switch service publishes ten logical controls:

- Electronics
- Deck Floodlight
- Navigation Lights
- Anchor Light
- Steaming Light
- Port Bilge Pump
- Starboard Bilge Pump
- Fresh Water Pump
- Fridge Unit
- General Lighting

Anchor Light and both bilges use the native three-state GX control.

For each bilge the physical modes are:

```text
OFF     AUTO=0  MANUAL=0
AUTO    AUTO=1  MANUAL=0
MANUAL  AUTO=1  MANUAL=1
```

The GX row presents **OFF / AUTO / ON**, where `ON` is Scheiber MANUAL/forced
pumping. The ON segment also acts as the physical pump-activity lamp:

```text
OFF, stopped       Off
AUTO, idle         Auto
AUTO, pumping      Auto + On
MANUAL             On
```

A bilge is not left out of AUTO: the switch service returns it to AUTO after
30 minutes OFF, 15 minutes MANUAL, or 2 minutes when it is found OFF after a
service start, Cerbo reboot or panel reconnect. It presses the AUTO key only
on a freshly confirmed state, and Node-RED shows a notification for every
restore or failure. Pause it for maintenance with
`dbus -y com.victronenergy.switch.scheiber /Scheiber/BilgeAutoRestore/PauseMinutes SetValue 120`
(minutes; ends by itself); install with `SWITCH_BILGE_AUTO_RESTORE=0` to
disable it. Details: [`../docs/SWITCH_SERVICE_HANDOVER.md`](../docs/SWITCH_SERVICE_HANDOVER.md)
section 6.1.

Actual activity comes from `0x02141808`, not from the selected mode. It is also
published as a separate read-only activity card for each bilge.

Fresh Water Pump is a simple **OFF / ON** enable. When ON, the existing pressure
switch automatically starts the motor as taps are opened. A separate activity
card displays `Standby` or `ACTIVE` from `0x02141808` bit 0.

The service never assumes an output is OFF. At startup every physical state is
`UNKNOWN`; the service listens for the six paired state frames and issues CAN
RTR state requests. Writes are rejected until the relevant state is known.

The physical keys are momentary events rather than explicit ON/OFF commands. A
requested state is implemented by comparing desired state with synchronized CAN
feedback, transmitting one captured-style `0x04001808` press/release pair, and
waiting for authoritative output-state feedback. No direct `CMD_S_TOR` output
forcing is used, so Scheiber interlocks remain authoritative.

## Stable USB-CAN discovery

The Linux name assigned to the candleLight/`gs_usb` adapter is not stable. The
same physical adapter may be `can0`, `can1`, or `can2` after a reboot. The
integration therefore does not persist a boot-specific `canN` name by default.

`resolve_can_interface.py` discovers the current interface using:

1. driver `gs_usb`;
2. exact USB serial number when configured;
3. optional USB vendor/product IDs;
4. a fail-closed rule if more than one device matches.

The main service is the single owner of discovery and CAN configuration. After
bringing the interface up, it atomically publishes the selected name to:

```text
/run/scheiber-can-if
```

The switch service waits for that file and uses the same interface. It never
independently guesses a device.

Observed adapter identity on this vessel:

```text
driver:       gs_usb
USB VID:PID:  1d50:606f
USB serial:   0025003C5457530220383638
```

The native Cerbo CAN controller is `sun4i_can` and is deliberately excluded
from automatic `gs_usb` selection.

## Canonical runtime files

```text
cerbo/bridge.py                     existing generator/telemetry bridge
cerbo/resolve_can_interface.py      stable USB-CAN identity resolver
cerbo/scheiber_switch_protocol.py   pure switch protocol and state planner
cerbo/switch_service.py             native D-Bus/SocketCAN switch service
cerbo/service/run                   telemetry runit wrapper and CAN owner
cerbo/service-switch/run            switch-service runit wrapper
cerbo/install.sh                    transactional installer/updater
cerbo/uninstall.sh                  disables both services
```

The telemetry bridge is version `5.12.4`, with canonical SHA-256:

```text
84661dc6bc75868cac5dcdd9071f385392876b51d71a7f4956123ab31944727f
```

## Deploy from this checkout (recommended)

From a Mac or Linux machine on the boat's network, run:

```sh
scripts/deploy_cerbo.sh              # check, confirm, back up, upload, install, verify
scripts/deploy_cerbo.sh --status     # health report only
scripts/deploy_cerbo.sh --dry-run    # show what would run on the Cerbo
```

The script deploys exactly the files in this checkout's `cerbo/` folder,
including uncommitted changes. It shows the branch, commit and number of
uncommitted files before asking to continue, and records them on the Cerbo in
`/data/scheiber-gx/DEPLOYED_FROM`. In order it:

1. runs local checks and the unit tests, then refuses to go on while Victron
   has a generator run active (genset `/Start=1` or `ManualStart=1`), because
   the installer restarts the bridge (see "Startup resynchronization" in
   `docs/GENERATOR_LIFECYCLE.md`). For a false run, press Stop on the Victron
   Generator page first; `--allow-generator-run` deploys during a real run
   anyway;
2. backs up the installed package and the Node-RED flows to
   `/data/scheiber-gx-backups` (the newest 5 are kept);
3. uploads `cerbo/` to `/data/scheiber-gx-installer`;
4. runs `install.sh` with this vessel's settings (pinned USB serial,
   250 kbit/s, switch TX/RTR on, bilge watchdog on). The installer never falls
   back to downloading from GitHub;
5. prints service status, D-Bus health and recent log lines.

Authentication uses one SSH connection for all steps. It tries, in order:

- an SSH key;
- the password in `ssh.pass` at the repository root;
- typing the password once.

`ssh.pass` is git-ignored and should be readable only by you:

```sh
chmod 600 ssh.pass
```

The password reaches `ssh` through `SSH_ASKPASS`, so it never appears on a
command line or in the environment. No `sshpass` is needed. A key is still
better than a stored password. Add your public key to
`/data/home/root/.ssh/authorized_keys` on the Cerbo, and the password file is
then no longer used.

Override the host or vessel settings with environment variables, for example
`CERBO_HOST=192.168.1.50` or `SWITCH_BILGE_AUTO_RESTORE=0` (see
`scripts/deploy_cerbo.sh --help`).

## Fresh installation or update with curl

SSH to the Cerbo as `root`. For a pinned PR/commit build:

```sh
mkdir -p /data/scheiber-gx-installer
cd /data/scheiber-gx-installer

REF="<commit-sha>"
RAW_BASE="https://raw.githubusercontent.com/danielkope/scheiber-can-analysis-nmea2000/${REF}/cerbo"

curl -fL "${RAW_BASE}/install.sh" -o install.sh
chmod 755 install.sh

CAN_IF=auto \
CAN_USB_SERIAL=0025003C5457530220383638 \
CAN_USB_VENDOR_ID=1d50 \
CAN_USB_PRODUCT_ID=606f \
CAN_BITRATE=250000 \
SWITCH_TX_ENABLED=1 \
SWITCH_RTR_ENABLED=1 \
RAW_BASE="${RAW_BASE}" \
./install.sh
```

`CAN_IF=auto` is preferred. If exactly one `gs_usb` device is connected and no
serial is supplied, the installer auto-enrols its USB serial. Pinning the serial
is still recommended because it remains unambiguous if another USB-CAN adapter
is added later.

An explicit interface such as `CAN_IF=can0` is supported for diagnostics, but
it reintroduces boot-order dependence and should not be the normal vessel
configuration.

`SWITCH_TX_ENABLED=1` enables active panel-key CAN commands. Set it to `0` for
receive-only UI validation. `SWITCH_RTR_ENABLED=1` permits startup state-query
frames.

The installer stages and compiles all Python sources, validates the pinned
bridge hash, replaces the runtime files, persists the selector and USB identity,
and starts both runit services. A failed fetch, compile, or checksum happens
before the live files are replaced.

## Verify the services

```sh
cat /run/scheiber-can-if
ip -details -statistics link show "$(cat /run/scheiber-can-if)"
sv status /service/scheiber-gx /service/scheiber-switch

tail -n 100 /data/scheiber-gx/bridge.log
tail -n 100 /data/scheiber-gx/switch.log

dbus -y com.victronenergy.switch.scheiber /Connected GetValue
dbus -y com.victronenergy.switch.scheiber \
  /Scheiber/SynchronizedOutputCount GetValue
dbus -y com.victronenergy.switch.scheiber \
  /SwitchableOutput/deck_floodlight/State GetValue
dbus -y com.victronenergy.switch.scheiber \
  /GenericInput/bilge_port_running/Value GetValue
```

The expected synchronized output count is `12`. The current switch-service
snapshot is written to:

```text
/data/scheiber-gx/switch-status.json
```

## Existing generator and tank verification

```sh
dbus -y com.victronenergy.genset.scheiber /Connected GetValue

for s in \
  com.victronenergy.tank.scheiber_fresh \
  com.victronenergy.tank.scheiber_diesel1 \
  com.victronenergy.tank.scheiber_diesel2
do
  echo "===== $s ====="
  for p in Level Capacity Remaining FluidType CustomName; do
    printf '%-12s ' "$p:"
    dbus -y "$s" "/$p" GetValue
  done
done
```

## Node-RED Automations & Alarms

The repository includes ready-to-use Node-RED flows installed automatically when Node-RED is present:

### 1. Anchor Light Sunset/Sunrise Automation (`node-red-anchor-light-flow.json`)
- Listens to `/SwitchableOutput/anchor_light/Auto` on `com.victronenergy.switch.scheiber`.
- When `Auto = 0` (Manual), the flow is inactive and preserves manual switch control.
- When `Auto = 1` (Auto mode):
  - Reads GPS position from `com.victronenergy.gps` (`/Position/Latitude`, `/Position/Longitude`) with fallback coordinates.
  - Computes astronomical sunrise and sunset times (NOAA solar algorithm).
  - Automatically commands `/SwitchableOutput/anchor_light/State` to `1` (ON) at sunset (15 min buffer) and `0` (OFF) at sunrise (30 min buffer).
  - Prevents command loops by only writing to D-Bus when state changes are needed.

### 2. Bilge Alarms & Continuous Monitoring (`node-red-bilge-alarms-flow.json`)
- Tracks authoritative running status for Port & Starboard bilges via `/GenericInput/bilge_{port,starboard}_running/Value` (`0x02141808`).
- **2-Minute Warning**: Emits Venus GUI Warning if continuous pumping exceeds 2 minutes.
- **5-Minute Critical Alarm**: Emits Venus GUI Critical Alarm (potential water ingress) if continuous pumping exceeds 5 minutes. (Never stops the pump automatically).
- **Mode OFF Anomaly**: Critical alarm if a bilge pump keeps running for 10 s while its switch is `OFF` (or Scheiber reports an invalid mode). The 10 s hold avoids false alarms on a normal switch-off, where the mode changes before the running input drops. The mode comes from `/SwitchableOutput/bilge_{port,starboard}/Scheiber/Mode`: `State`/`Auto` alone cannot tell OFF-while-running from MANUAL (both are `State=1, Auto=0`).
- A 5 s tick re-checks both pumps, so the 2- and 5-minute alarms fire even when no new input arrives.
- **Frequent Cycling Warning**: Alerts if a bilge cycles 4 or more times within a 60-minute window.
- **AUTO watchdog events**: a warning when the switch service has returned a bilge to AUTO, a critical alarm when it could not (`/SwitchableOutput/bilge_{port,starboard}/Scheiber/AutoRestoreEvent`). A value arriving within 15 s of a deploy is treated as history and not notified.
### 3. AC Power & Inverter Routing Matrix (`node-red-ac-power-flow.json`)
- Tracks the vessel's 230V AC distribution topology (House Panel vs Air Conditioning Panel).
- Publishes the normally-enabled MasterVolt 2000W fallback separately from whether it is currently supplying the House bus. Shared `0x02140898` ramp markers update inverter enable state only outside Shore/Generator transfers.
- Monitors applied source selectors (Shore Power, Generator, MasterVolt Inverter, OFF) and live voltages.
- Emits real-time state object to Node-RED debug dashboard and automation logic.
- **Shore power watch** (bridge 5.12.3): the House selector on Shore only means shore is selected. With the House on Shore the bridge checks the House-bus charger AC and frequency; no shore voltage for 60 s (the marina cut the power) gives a "Shore Power Lost" alarm in the Venus notifications, and voltage back for 10 s a "Shore Power Restored" note. Shorter blips are not reported. The selection stays Shore; the shore meter shows the measured voltage (0 V during a cut) instead of the panel's fixed 230 V. From 5.12.4 the Overview's Inverter/Charger tile shows **Pass-thru** only while shore voltage is really arriving and **Off** while the loss is confirmed. The Shore tile itself stays "--W": gui-v2 only shows power there, and there is no shore power meter. Paths: `com.victronenergy.genset.scheiber` `/Scheiber/ShorePower/{Present,Voltage,Alarm,Event}`. Not measurable while the House is on Generator or OFF (an A/C-only Shore selection keeps the old panel voltage).

### 4. Third-Party House Charger (`node-red-house-charger-flow.json`)
- Automatic cycles run only on Generator (Victron `/Ac/ActiveIn/Source` = `2`): a cycle starts below 80% SoC and is retained to 92%. A non-Generator source ends it.
- An empty or invalid input value (SoC, Relay 1, Relay 2 or source, e.g. while systemcalc restarts) is ignored and the last valid value is kept. In particular an empty Relay 1 is never read as "override OFF", which would switch a manual charge off.
- Manual override (GX Relay 1) ON: the flow stops writing GX Relay 2, so the third-party charger is purely manual. Switch Relay 2 on to charge, regardless of AC source or SoC.
  - One exception: if the override is switched ON while an automatic cycle has Relay 2 ON, and nobody touches Relay 2 afterwards, the flow still ends that cycle when the generator is gone or SoC reaches 92% (after 10 s off Generator, re-checked every 5 s; the OFF is repeated every 10 s until Relay 2 reports it). Otherwise the charger would keep running from the inverter, that is from the battery it charges. If the House goes to Shore instead, Relay 2 is handed to the user and stays ON.
  - The flow tells its own Relay 2 writes from the user's through the Relay 2 state input (`/Relay/1/State`).
- Manual override OFF: the flow takes Relay 2 back and applies the automatic state, which normally switches the charger OFF unless an automatic Generator cycle is active. It writes Relay 2 only when it differs from that state.
- After a Node-RED (re)start or deploy, nothing is written to Relay 2 until SoC, Relay 1, Relay 2 and the AC source are all known (the output node has no initial value, and `initialize` clears the flow's stored values so a persistent context store cannot supply stale ones). Relay 2 found ON with the override OFF is taken as a running automatic cycle and kept while its rules allow.
- The node status shows `generator=` / `shore=` source detection for diagnostics; shore detection does not gate charging.

Read [`../docs/AC_POWER_AND_INVERTERS.md`](../docs/AC_POWER_AND_INVERTERS.md) for the complete 230V AC distribution, Scheiber transfer contactors, and inverter architecture.

Read [`../docs/SWITCH_SERVICE_HANDOVER.md`](../docs/SWITCH_SERVICE_HANDOVER.md)
for the architecture, safety rules, field evidence, rollback procedure, and
Node-RED alarm/automation plan.
