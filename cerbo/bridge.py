#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scheiber CAN <-> Victron connected-genset bridge

Version 5.12.4

Design rules:
  * /Start is COMMAND state owned by Victron's generator manager.
    CAN feedback NEVER writes /Start locally.
  * /StatusCode is ACTUAL generator feedback derived from Scheiber CAN.
  * A physical Scheiber START is adopted into Victron by setting the
    generator manager's /ManualStart=1. The manager then writes our /Start=1;
    that write is accepted without retransmitting START on CAN.
  * A physical Scheiber STOP clears /ManualStart only when manual start is
    actually active. Automatic Victron conditions are not silently disabled.
  * No AC-panel commands are sent.
  * No automatic START/STOP retries are sent.
  * SocketCAN kernel filters allow only generator/battery telemetry IDs.
  * Generator telemetry: frequency, gated AC voltage, starter voltage.
  * Battery telemetry: six house-bank IBS channels plus confirmed
    Starboard and Port engine-battery voltage channels (60A charger B1/B3)
    and the generator starter battery (25A charger).
  * House-bank voltage and Celsius temperature decodes are confirmed for this
    installation. Per-IBS SoC remains unavailable because its companion frames
    are not consumed and their configured capacity is stale after a battery upgrade.
    House-bank current sign/offset are strong; the x0.1 A scale remains a candidate.
  * Engine starter battery voltages (Starboard 12.6V, Port 12.8V) are confirmed
    via the 60A multi-output charger telemetry (0x00501008 / 0x00561008 x 0.1V).
  * Tank telemetry: fresh water, diesel tank 1, diesel tank 2 from
    confirmed Scheiber frame 0x02040580.
  * Startup resynchronization detects a generator that was already running
    when this bridge process starts.
  * Scheiber AC/House applied-source flags are receive-only diagnostics and
    are used to gate generator-voltage publication. No AC-panel CAN commands
    are transmitted. Because the panels only send them on a selector change,
    the bridge re-queries them with a payload-free RTR every 5 s while the
    House source is unknown and every 60 s afterwards. Remote requests from
    other nodes and out-of-range values are never decoded as a source.
  * The generator frequency 0x005A1020 is measured on the House bus, so 0 Hz
    confirms STOPPED only while the House selector is on GENERATOR; otherwise
    the generator state frames decide (STOPPING, then OFF_IDLE).
  * The same House-bus charger reports 0x00501020 AC volts.  Nominal frequency
    and charger AC count as generator running evidence (startup resync and
    the normal RUNNING confirmation) only while the House selector is on
    GENERATOR: on SHORE they measure shore power (5.12.1).
  * A /Start=1 that Victron carries over a bridge restart (a manual run that
    existed when the bridge started, or an automatic condition) is held
    without CAN TX for the startup resync.  Generator seen running: nothing
    is sent.  Not seen: a stale manual run is cleared (/ManualStart=0, no
    START, no STOP); an automatic condition gets its START then (5.12.1).
  * bridge.log is capped at 25 MB plus three older files (5.12.2).
  * With the House on SHORE, the House-bus AC shows whether shore voltage
    really arrives: no voltage for 60 s publishes a LOST event and alarm
    (/Scheiber/ShorePower/*), and the shore meter shows the measured
    voltage instead of the panel's fixed 230 V (5.12.3).
  * The Overview's Inverter/Charger tile (acsystem /State) shows Off instead
    of Pass-thru while that shore loss is confirmed, and the House-bus
    voltages use the measured value (5.12.4).
  * A House selector left on GENERATOR is published as the active Generator
    input only while the generator is confirmed RUNNING/RUNNING_SETTLED (or,
    during the startup resync window, while its state is still UNKNOWN).
  * Victron AC-input configuration is NOT rewritten by this bridge. Configure
    AC input 1 = Shore power and AC input 2 = Generator in Venus OS.
  * A receive-only com.victronenergy.acsystem service maps the House selector
    into Venus GUI-v2 as Shore / Generator and publishes the active bus voltage.
    The independent A/C selector remains available as a diagnostic path.
  * Generator-manager restart recovery: if dbus-generator/startstop1 disappears
    while the physical genset is starting/running, its replacement manager's
    initialization /Start=0 is suppressed. Manual ownership and any numeric
    ManualStartTimer are restored before normal STOP commands are accepted.
    The 30 s guard counts from the replacement manager's appearance, however
    long the manager was gone.  It ends early when the generator physically
    stops.  If it expires with the generator still running and no Victron
    manual start or condition claiming the run, the run is adopted as a
    manual run (ManualStart=1): the bridge cannot tell a real STOP request
    from the replacement manager's initialisation /Start=0, so it never
    sends a STOP of its own, but leaves the run visible and stoppable.
  * A Victron STOP that cannot be sent (CAN down, TX error) is accepted and
    sent once CAN works again, but only within DEFERRED_STOP_MAX_AGE and
    unless Victron asks for START in the meantime.  A START that cannot be
    sent is rejected and never replayed.
"""

import json
import os
import socket
import struct
import subprocess
import sys
import time
import traceback
from datetime import datetime
from decimal import Decimal

# ---------------------------------------------------------------------------
# Find Victron velib_python
# ---------------------------------------------------------------------------

for p in (
    "/opt/victronenergy/dbus-systemcalc-py/ext/velib_python",
    "/opt/victronenergy/dbus_generator/ext/velib_python",
    "/opt/victronenergy/dbus-generator/ext/velib_python",
    "/opt/victronenergy/velib_python",
):
    if os.path.isfile(os.path.join(p, "vedbus.py")):
        sys.path.insert(0, p)
        break
else:
    for root, dirs, files in os.walk("/opt/victronenergy"):
        if "vedbus.py" in files:
            sys.path.insert(0, root)
            break

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from vedbus import VeDbusService

DBusGMainLoop(set_as_default=True)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CAN_IF = os.environ.get("CAN_IF", "can2")

SERVICE_NAME = "com.victronenergy.genset.scheiber"
DEVICE_INSTANCE = 40
PRODUCT_ID = 0xFFFF
PRODUCT_NAME = "Scheiber Generator"
BRIDGE_VERSION = "5.12.4"

# Synthetic, receive-only AC-system service used to describe the vessel's
# physical House source selector to Venus OS.  Venus otherwise sees the Shore
# meter and genset as two unrelated sources and assumes Grid has priority.
AC_SYSTEM_SERVICE_NAME = "com.victronenergy.acsystem.scheiber_house"
AC_SYSTEM_DEVICE_INSTANCE = 42

LOGFILE = "/data/scheiber-gx/bridge.log"
# bridge.log is capped: the current file plus LOG_BACKUPS older ones
# (bridge.log.1 is the newest), at most LOG_MAX_BYTES each.  Up to 5.12.1 it
# grew without limit (663 MB on /data by 2026-12-04).
LOG_MAX_BYTES = 25 * 1024 * 1024
LOG_BACKUPS = 3
STATUSFILE = "/data/scheiber-gx/status.json"

# Confirmed generator command ID
GEN_CONTROL_ID = 0x02460B88
GEN_START = b"\x01"
GEN_STOP = b"\x02"

# Observed generator state-machine ID
GEN_STATE_ID = 0x02440B88

# Generator-associated frequency ID; bytes 0..1 are uint16 LE x 0.1 Hz
GEN_FREQ_ID = 0x005A1020

# Shared Generator/AC module telemetry; bytes 0..1 BE voltage (V),
# 2..3 BE frequency (Hz).  This is kept as a diagnostic/fallback because it can
# represent another AC source while the generator is off.
GEN_AC_ID = 0x02040898

# Confirmed Scheiber source selector feedback. RECEIVE ONLY.
# byte 0 enum: 0x01 OFF, 0x02 SHORE, 0x04 GENERATOR, 0x08 INVERTER.
AC_PANEL_APPLIED_ID = 0x02400B90
HOUSE_PANEL_APPLIED_ID = 0x02400B88

# Confirmed panel telemetry and continuous 1Hz heartbeat status frames.
# Heartbeats (0x00000B88 / 0x00000B90): bytes 2..3 uint16 BE AC line voltage.
# Byte 0 is NOT the applied-source enum: both panels emit 0x08 continuously,
# including the A/C panel, which has no inverter source.  Only the confirmed
# 0x02400B88 / 0x02400B90 applied-state frames may update source selection.
HOUSE_PANEL_STATUS_ID = 0x00000B88
AC_PANEL_STATUS_ID = 0x00000B90
AC_MODULE_STATUS_ID = 0x00000898
AC_PANEL_TELEMETRY_ID = 0x02040B90
HOUSE_PANEL_TELEMETRY_ID = 0x02040B88

# Shared AC ramp transition marker (0x02140898).
# byte 0: 0x02 = Ramp-Down, 0x03 = Ramp-Up. External-source transfers also
# emit it, so it is accepted as Mastervolt enable evidence only when the House
# is not on Shore or Generator.
AC_RAMP_MARKER_ID = 0x02140898
AC_RAMP_DOWN = 0x02
AC_RAMP_UP = 0x03

# Installation default supplied by the vessel owner: the Mastervolt inverter
# is normally left enabled as a fallback, but it has a physical OFF switch.
# Ramp markers are accepted as enable/disable evidence only while the House is
# not on Shore or Generator, because external-source transfers emit the same
# markers. House applied-source feedback independently determines whether the
# inverter is actually feeding the House bus.
MASTERVOLT_DEFAULT_ENABLED = True

SOURCE_OFF = 0x01
SOURCE_SHORE = 0x02
SOURCE_GENERATOR = 0x04
SOURCE_INVERTER = 0x08
VALID_APPLIED_SOURCES = (
    SOURCE_OFF,
    SOURCE_SHORE,
    SOURCE_GENERATOR,
    SOURCE_INVERTER,
)
SOURCE_NAMES = {
    SOURCE_OFF: "OFF",
    SOURCE_SHORE: "SHORE",
    SOURCE_GENERATOR: "GENERATOR",
    SOURCE_INVERTER: "INVERTER",
}

# Applied-source frames (0x02400B88 / 0x02400B90) are edge-triggered: a panel
# only sends one when its selector changes.  The bridge therefore re-queries
# them with a payload-free RTR: quickly while the House source is unknown
# (e.g. the panel missed the query at connect), then slowly to recover any
# lost edge.  The RTR carries no selection payload and changes nothing.
APPLIED_SOURCE_QUERY_UNKNOWN_INTERVAL = 5.0
APPLIED_SOURCE_QUERY_INTERVAL = 60.0
APPLIED_SOURCE_UNANSWERED_LOG_EVERY = 12

# With the House selector left on GENERATOR, the generator itself may be
# cranking, stopping, stopped or dropped out (Scheiber-side shutdown).  Only a
# confirmed running generator feeds the House bus, so only these states let a
# GENERATOR selection become the published active input.  During the startup
# resync window an UNKNOWN state still trusts the selector, so a generator that
# was already running when the bridge restarted is not hidden while resync
# looks for running evidence.
GENERATOR_FEEDING_STATES = ("RUNNING", "RUNNING_SETTLED")

# Unexpected exceptions in the CAN receive path or the 100 ms timer are logged
# (with traceback) at most once per this many seconds per context.
EXCEPTION_LOG_INTERVAL = 60.0

# Generator starter-battery / 0x1020 charger telemetry.
# bytes 0..1: uint16 LE x 0.1 V (strong starter-battery correlation)
# bytes 2..3: uint16 LE x 0.1 A (charger-output-current candidate; diagnostic only)
# bytes 4..5: uint16 LE x 0.1 V (AC input voltage; strong generator-specific
#             candidate because it rises from 0 to ~230 V during generator
#             startup and returns to 0 after shutdown)
GEN_STARTER_ID = 0x00501020

# Six established house-bank IBS-like battery frames.
# bytes 0..1: uint16 LE x 0.01 V  -- CONFIRMED
# bytes 2..3: uint16 LE, offset 0x4E00, x 0.1 A -- CANDIDATE
# bytes 4..5: uint16 LE, raw - 40 degC -- CONFIRMED against panel
HOUSE_BATTERY_IDS = (
    0x06020580,
    0x06060580,
    0x060A0580,
    0x060E0580,
    0x06120580,
    0x06160580,
)
HOUSE_CURRENT_ZERO = 0x4E00
HOUSE_CURRENT_SCALE = 0.1
HOUSE_VOLTAGE_SCALE = 0.01
HOUSE_TEMPERATURE_OFFSET_C = -40.0

# 60A Multi-Output Charger Telemetry (Starboard starter B1, House B2, Port starter B3)
# bytes 0..1: uint16 LE x 0.1 V -> B1: Starboard Engine Starter
CHARGER_60A_TELEMETRY_ID = 0x00501008
# bytes 0..1: uint16 LE x 0.1 V -> B2: House Bank (on 60A charger)
# bytes 2..3: uint16 LE x 0.1 V -> B3: Port Engine Starter
CHARGER_60A_DYNAMIC_ID = 0x00561008
CHARGER_60A_VOLTAGE_SCALE = 0.1

# Confirmed tank-level frame.
#   bytes 0..1: fresh water level, uint16 BE x 1 %
#   bytes 2..3: diesel tank 1 level, uint16 BE x 1 %
#   bytes 4..5: diesel tank 2 level, uint16 BE x 1 %
TANK_LEVEL_ID = 0x02040580

# Victron tank FluidType values:
#   0 = Fuel
#   1 = Fresh water
#
# Vessel capacities are known independently of the CAN mapping and kept here
# in litres for readability. Victron tank D-Bus /Capacity and /Remaining use m3,
# so setup_tank_services() converts litres to cubic metres at publication.
FRESH_WATER_CAPACITY_L = 600.0
DIESEL1_CAPACITY_L = 520.0
DIESEL2_CAPACITY_L = 520.0

TANK_DEFS = (
    # key, service suffix, device instance, custom name, FluidType,
    # word index, optional capacity litres
    (
        "fresh",
        "scheiber_fresh",
        90,
        "Fresh Water Tank",
        1,
        0,
        FRESH_WATER_CAPACITY_L,
    ),
    (
        "diesel1",
        "scheiber_diesel1",
        91,
        "Port Diesel Tank",
        0,
        1,
        DIESEL1_CAPACITY_L,
    ),
    (
        "diesel2",
        "scheiber_diesel2",
        92,
        "Starboard Diesel Tank",
        0,
        2,
        DIESEL2_CAPACITY_L,
    ),
)

# Stale telemetry handling. House/generator frames are expected frequently;
# engine experimental frames were sparse in the capture, so allow much longer.
FAST_TELEMETRY_STALE_SECONDS = 15.0
ENGINE_TELEMETRY_STALE_SECONDS = 180.0
STATUS_SNAPSHOT_INTERVAL = 5.0

# Victron's automatic system-battery selection may choose any connected
# com.victronenergy.battery service if more than one exists.  To protect the
# existing SmartShunt from being displaced, native per-bank battery services
# are registered only when the GX system battery is explicitly selected.
REQUIRE_EXPLICIT_SYSTEM_BATTERY = True

RUNNING_FREQ_MIN = 47.0
RUNNING_FREQ_MAX = 53.0
STOPPED_FREQ_MAX = 1.0

# Startup resynchronization:
# 005A1020 nominal frequency is authoritative if seen.
# 00501020 charger AC is a secondary fast hint. Require two consecutive
# high-AC samples before using it to recover an already-running generator
# after a bridge restart.
STARTUP_RESYNC_SECONDS = 30.0
STARTUP_CHARGER_AC_MIN = 170.0
STARTUP_CHARGER_AC_MAX = 300.0
STARTUP_CHARGER_AC_CONFIRM_SAMPLES = 2
# Shore power presence (5.12.3).  The House selector on SHORE only says shore
# is *selected*; the House panel's status frame carries a fixed 230 V.  The
# House-bus charger (0x00501020 AC every ~1.5 s, 0x005A1020 Hz on change)
# measures whether shore voltage really arrives: on 2026-11-07 and at six
# outages on 2026-12-03/04 it dropped to 0 while the selector stayed on SHORE.
SHORE_PRESENT_AC_MIN = 170.0
SHORE_ABSENT_AC_MAX = 20.0
SHORE_ABSENT_HZ_MAX = 5.0
# A 1-s blip is no outage: report LOST after 60 s without shore voltage, and
# RESTORED after 10 s with it back.
SHORE_LOST_CONFIRM_SECONDS = 60.0
SHORE_RESTORED_CONFIRM_SECONDS = 10.0
# After clearing a stale manual run, the manager's /Start=0 is expected within
# this time.  /Start still 1 afterwards means an automatic condition wants the
# run too.
STALE_MANUAL_CLEAR_SECONDS = 5.0

# 50 Hz was first seen about 9.3 s after START in the controlled capture.
# Once nominal frequency is seen, wait a little longer before declaring RUNNING.
RUNNING_CONFIRM_DELAY = 3.0
START_CONFIRM_TIMEOUT = 35.0

# Normal STOP -> 0 Hz was about 0.9 s.  An aborted start produced a much longer
# transition, so keep this diagnostic timeout generous.  It does NOT trigger a
# retry or any additional CAN command.
STOP_CONFIRM_TIMEOUT = 75.0

# If a physical Scheiber command is adopted by Victron, Victron will shortly
# write the matching value to our /Start path.  Suppress that duplicate CAN TX.
ADOPTION_SUPPRESS_SECONDS = 10.0

# Prevent accidental identical command retransmission from repeated D-Bus writes.
SAME_COMMAND_GUARD = 2.0

# D-Bus generator-manager service prefix created by Victron dbus_generator.
MANAGER_PREFIX = "com.victronenergy.generator.startstop"
BUSITEM_IFACE = "com.victronenergy.BusItem"

# dbus-generator can be restarted by runit. Its newly created startstop service
# initially writes /Start=0. If the physical generator is already running,
# treating that initialization write as a genuine STOP would be unsafe.
MANAGER_CACHE_INTERVAL = 0.5
MANAGER_RECOVERY_SECONDS = 30.0

# A Victron STOP accepted while CAN was down is sent after reconnect only if
# it is this recent: after a longer outage the generator may have been stopped
# and restarted at the Scheiber panel, which the bridge could not see.
DEFERRED_STOP_MAX_AGE = 60.0

# Linux SocketCAN constants
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_EFF_MASK = 0x1FFFFFFF
SOL_CAN_RAW = getattr(socket, "SOL_CAN_RAW", 101)
CAN_RAW_FILTER = getattr(socket, "CAN_RAW_FILTER", 1)
CAN_RAW_RECV_OWN_MSGS = getattr(socket, "CAN_RAW_RECV_OWN_MSGS", 4)

# Connected-genset StatusCode values used by Victron integrations.
STATUS_STOPPED = 0
STATUS_STARTING = 1
STATUS_RUNNING = 8
STATUS_STOPPING = 9

# Native Victron battery services.  Keep the existing SmartShunt selected as
# the system battery; these are intended as additional per-battery telemetry.
BATTERY_DEFS = (
    # key, service suffix, device instance, custom name, CAN ID, mode
    ("house1", "scheiber_house1", 80, "Scheiber House Bank 1", 0x06020580, "house"),
    ("house2", "scheiber_house2", 81, "Scheiber House Bank 2", 0x06060580, "house"),
    ("house3", "scheiber_house3", 82, "Scheiber House Bank 3", 0x060A0580, "house"),
    ("house4", "scheiber_house4", 83, "Scheiber House Bank 4", 0x060E0580, "house"),
    ("house5", "scheiber_house5", 84, "Scheiber House Bank 5", 0x06120580, "house"),
    ("house6", "scheiber_house6", 85, "Scheiber House Bank 6", 0x06160580, "house"),
    ("engine_starboard", "scheiber_engine_starboard", 86, "Starboard Engine Starter Battery", CHARGER_60A_TELEMETRY_ID, "engine_starboard"),
    ("engine_port", "scheiber_engine_port", 87, "Port Engine Starter Battery", CHARGER_60A_DYNAMIC_ID, "engine_port"),
    ("generator", "scheiber_generator_starter", 88, "Generator Starter Battery", GEN_STARTER_ID, "generator"),
)
BATTERY_KEY_BY_CAN = {row[4]: row[0] for row in BATTERY_DEFS}
HOUSE_KEY_BY_CAN = {
    row[4]: row[0] for row in BATTERY_DEFS if row[5] == "house"
}

# Smart Starter Battery Low-Voltage Alarm Configuration
# Prevents false alarms during engine / generator cranking dips (< 15s transient)
STARTER_LOW_VOLTAGE_WARN = 12.2   # Warning threshold in Volts
STARTER_LOW_VOLTAGE_ALARM = 11.8  # Critical Alarm threshold in Volts
STARTER_VOLTAGE_HYSTERESIS = 0.3  # Recovery hysteresis in Volts (clears warning at >= 12.5V)
STARTER_ALARM_HOLD_SECONDS = 15.0 # Sustained low voltage duration required to trigger
CAN_FILTER_IDS = tuple(sorted(set(
    (
        GEN_CONTROL_ID,
        GEN_STATE_ID,
        GEN_FREQ_ID,
        GEN_AC_ID,
        GEN_STARTER_ID,
        TANK_LEVEL_ID,
        AC_PANEL_APPLIED_ID,
        HOUSE_PANEL_APPLIED_ID,
        AC_PANEL_TELEMETRY_ID,
        HOUSE_PANEL_TELEMETRY_ID,
        HOUSE_PANEL_STATUS_ID,
        AC_PANEL_STATUS_ID,
        AC_MODULE_STATUS_ID,
        AC_RAMP_MARKER_ID,
        CHARGER_60A_TELEMETRY_ID,
        CHARGER_60A_DYNAMIC_ID,
    )
    + HOUSE_BATTERY_IDS
)))
_UNSET = object()


def rotate_log(path, backups=None):
    """Shift path -> path.1 -> ... -> path.<backups>; the oldest is dropped."""
    backups = LOG_BACKUPS if backups is None else backups
    for index in range(backups - 1, 0, -1):
        older = "{}.{}".format(path, index)
        if os.path.exists(older):
            os.replace(older, "{}.{}".format(path, index + 1))
    os.replace(path, path + ".1")


def append_log_line(path, line, max_bytes=None, backups=None):
    """Append one line, rotating first once the file has reached max_bytes."""
    max_bytes = LOG_MAX_BYTES if max_bytes is None else max_bytes
    try:
        if os.path.getsize(path) >= max_bytes:
            rotate_log(path, backups)
    except OSError:
        pass
    with open(path, "a") as f:
        f.write(line)


class Bridge:
    def __init__(self):
        self.bus = dbus.SystemBus()

        self.can = None
        self.can_watch_id = None
        self.can_retry_id = None

        self.service = None

        # Victron generator-manager service controlling this genset.
        self.manager_service = None
        self.manager_discovery_id = None
        self.queued_manual_value = None
        self.external_manual_adopted = False

        # Cache the live Victron manager state so it survives a manager-process
        # restart. In particular, ManualStartTimer is in-memory state inside
        # dbus-generator and otherwise disappears when that process restarts.
        self.manager_cache_next = 0.0
        self.cached_manager_manual_start = None
        self.cached_manager_manual_timer = None
        self.cached_manager_running_by_code = None
        self.cached_manager_running_by = None
        self.cached_manager_state = None
        self.cached_manager_updated = None

        # Recovery guard. It is entered only when a generator manager
        # disappears while the physical generator is STARTING/RUNNING, or an
        # external/startup running condition is detected before a manager is
        # available.
        self.manager_recovery_active = False
        self.manager_recovery_until = 0.0
        self.manager_recovery_reason = None
        self.manager_recovery_restore_manual = False
        self.manager_recovery_timer = 0
        self.manager_recovery_running_by_code = None

        # Victron STOP accepted while CAN could not send it.
        self.deferred_stop_since = None
        self.deferred_stop_last_attempt = 0.0

        # When an external CAN command is adopted into /ManualStart, the
        # generator manager will write the same state to our /Start path.
        # That write is command synchronization, not a request for another
        # physical CAN command.
        self.expected_start_write = None
        self.expected_start_write_until = 0.0

        # Physical generator state.
        self.actual_state = "UNKNOWN"
        self.state_reason = "bridge startup"
        self.last_state_code = None
        self.last_frequency = None
        self.last_ac_module_voltage = None
        self.last_ac_module_frequency = None
        self.last_starter_voltage = None
        self.last_generator_charger_current = None
        self.last_generator_charger_ac_voltage = None
        self.gen_ac_last_update = None
        self.gen_starter_last_update = None
        self.gen_charger_ac_last_update = None

        # Scheiber source-selection and panel telemetry.
        self.ac_panel_applied_source = None
        self.house_panel_applied_source = None
        self.last_applied_source_query = None
        self.applied_source_unanswered_queries = 0
        self.last_exception_log = {}
        self.mastervolt_inverter_state = 1 if MASTERVOLT_DEFAULT_ENABLED else 0
        self.last_ac_panel_voltage = None
        self.last_house_panel_voltage = None
        self.last_ac_panel_freq_status = None
        self.last_house_panel_freq_status = None
        self.ac_panel_last_update = None
        self.house_panel_last_update = None

        # Startup resynchronization for bridge restarts while genset is running.
        self.startup_resync_active = True
        self.startup_resync_started = time.monotonic()
        self.startup_charger_ac_samples = 0
        # Selector value for which House-bus AC was last logged as ignored.
        self._house_bus_ac_ignored_for = -1  # -1: nothing logged yet
        # Shore power presence measured on the House bus (House on SHORE).
        self.shore_evidence = None  # True/False: latest House-bus reading
        self.shore_evidence_since = None
        self.shore_evidence_why = ""
        self.shore_power_present = None  # confirmed; None: not measurable
        self.shore_lost_at = None
        self.shore_ac_voltage = None
        self.startup_running_adoption_pending = False
        # Startup START hold (5.12.1): a run Victron already wanted when this
        # bridge started is not turned into a CAN START before the physical
        # state is known.  See hold_carried_over_start / resolve_held_start.
        self.startup_manager_manual = None
        self.startup_start_held_since = None
        self.startup_start_held_reason = None
        self.stale_manual_clear_until = None

        self.last_status_snapshot = time.monotonic()

        # Additional Victron battery services and freshness timestamps.
        self.battery_services = {}
        self.battery_last_update = {}
        # Each exported Victron service needs its own private D-Bus connection.
        # D-Bus object paths are connection-scoped; reusing one connection for
        # multiple VeDbusService instances that all export "/" and "/Mgmt/..."
        # causes an immediate registration collision.
        self.battery_buses = {}
        self.starter_voltages = {}
        self.battery_low_voltage_warn_start = {}
        self.battery_low_voltage_alarm_start = {}
        self.battery_alarm_state = {}

        # Native Victron tank services. Each gets its own private D-Bus
        # connection for the same reason as the per-battery services.
        self.tank_services = {}
        self.tank_buses = {}
        self.tank_last_update = {}

        # Native Victron Grid/Shore power service (receive-only).
        self.shore_service = None
        self.shore_bus = None

        # Native Victron AC-system topology for the receive-only House source
        # selector.  This is deliberately separate from the two physical
        # source meters and exposes no control paths.
        self.acsystem_service = None
        self.acsystem_bus = None

        # Native Victron Inverter service for MasterVolt 2000W.
        self.mastervolt_service = None
        self.mastervolt_bus = None

        # Transition tracking.  Diagnostic only: timeouts never retry commands.
        self.running_candidate_since = None
        self.pending = None
        self.pending_since = None
        self.pending_origin = None

        # Command de-duplication.
        self.last_tx_command = None
        self.last_tx_time = 0.0

        self.log("================================================")
        self.log("Scheiber connected-genset bridge V{}".format(BRIDGE_VERSION))
        self.log("D-Bus service : {}".format(SERVICE_NAME))
        self.log("CAN interface : {}".format(CAN_IF))
        self.log("START         : 02460B88#01")
        self.log("STOP          : 02460B88#02")
        self.log("AC control    : DISABLED")
        self.log("Auto retries  : DISABLED")
        self.log("================================================")

        self.setup_dbus()
        self.setup_grid_service()
        self.setup_acsystem_service()
        self.setup_mastervolt_inverter_service()
        self.setup_battery_services()
        self.setup_tank_services()
        self.setup_name_owner_watch()
        self.log_victron_ac_configuration()
        self.schedule_manager_discovery(immediate=True)
        self.connect_can()

        GLib.timeout_add(100, self.timer_tick)
        self.write_status()

    # ------------------------------------------------------------------
    # Logging/status
    # ------------------------------------------------------------------

    def log(self, msg):
        line = "{} {}\n".format(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg
        )
        print(line, end="", flush=True)
        try:
            append_log_line(LOGFILE, line)
        except Exception:
            pass

    def log_rate_limited(self, key, msg):
        """Log msg at most once per EXCEPTION_LOG_INTERVAL for this key."""
        now = time.monotonic()
        last = self.last_exception_log.get(key)
        if last is not None and now - last < EXCEPTION_LOG_INTERVAL:
            return
        self.last_exception_log[key] = now
        self.log(msg)

    def log_exception(self, context, exc):
        """Log an unexpected exception without killing the GLib callback."""
        self.log_rate_limited(
            context,
            "ERROR: unexpected exception in {}: {!r}\n{}".format(
                context, exc, traceback.format_exc().rstrip()
            ),
        )

    def write_status(self):
        try:
            command_start = self.service["/Start"] if self.service else None
            status_code = self.service["/StatusCode"] if self.service else None
            connected = self.service["/Connected"] if self.service else 0
        except Exception:
            command_start = None
            status_code = None
            connected = 0

        batteries = {}
        for key, svc in self.battery_services.items():
            try:
                batteries[key] = {
                    "name": str(svc["/CustomName"]),
                    "voltage_v": svc["/Dc/0/Voltage"],
                    "current_a": svc["/Dc/0/Current"],
                    "temperature_c": svc["/Dc/0/Temperature"],
                    "soc_percent": svc["/Soc"],
                    "power_w": svc["/Dc/0/Power"],
                    "can_id": svc["/Scheiber/CanId"],
                    "decode": str(svc["/Scheiber/Decode"]),
                    "last_update_monotonic": self.battery_last_update.get(key),
                }
            except Exception:
                pass

        tanks = {}
        for key, svc in self.tank_services.items():
            try:
                tanks[key] = {
                    "name": str(svc["/CustomName"]),
                    "level_percent": svc["/Level"],
                    "fluid_type": svc["/FluidType"],
                    "capacity_m3": svc["/Capacity"],
                    "remaining_m3": svc["/Remaining"],
                    "raw_value": svc["/Scheiber/RawValue"],
                    "last_update_monotonic": self.tank_last_update.get(key),
                }
            except Exception:
                pass

        data = {
            "actual_state": self.actual_state,
            "state_reason": self.state_reason,
            "victron_command_start": command_start,
            "status_code": status_code,
            "connected": connected,
            "last_frequency_hz": self.last_frequency,
            "last_ac_module_voltage_v": self.last_ac_module_voltage,
            "last_ac_module_frequency_hz": self.last_ac_module_frequency,
            "last_starter_voltage_v": self.last_starter_voltage,
            "last_generator_charger_current_a": self.last_generator_charger_current,
            "last_generator_charger_ac_voltage_v": self.last_generator_charger_ac_voltage,
            "ac_panel_applied_source": self.ac_panel_applied_source,
            "ac_panel_applied_source_text": (
                self.service["/Scheiber/AcPanelAppliedSourceText"]
                if self.service
                else None
            ),
            "house_panel_applied_source": (
                self.service["/Scheiber/HousePanelAppliedSource"]
                if self.service
                else None
            ),
            "house_panel_applied_source_text": (
                self.service["/Scheiber/HousePanelAppliedSourceText"]
                if self.service
                else None
            ),
            "house_panel_selector_source": self.house_panel_applied_source,
            "house_panel_selector_source_text": SOURCE_NAMES.get(
                self.house_panel_applied_source
            ),
            "mastervolt_inverter_state": self.mastervolt_inverter_state,
            "mastervolt_inverter_state_text": (
                "ON" if self.mastervolt_inverter_state == 1 else "OFF"
            ),
            "ac_panel_voltage_v": self.last_ac_panel_voltage,
            "house_panel_voltage_v": self.last_house_panel_voltage,
            "startup_resync_active": self.startup_resync_active,
            "startup_charger_ac_samples": self.startup_charger_ac_samples,
            "shore_power_present": self.shore_power_present,
            "shore_ac_voltage_v": self.shore_ac_voltage,
            "last_scheiber_state_code": self.last_state_code,
            "pending": self.pending,
            "pending_origin": self.pending_origin,
            "manager_service": self.manager_service,
            "external_manual_adopted": self.external_manual_adopted,
            "manager_cache": {
                "manual_start": self.cached_manager_manual_start,
                "manual_start_timer": self.cached_manager_manual_timer,
                "running_by_code": self.cached_manager_running_by_code,
                "running_by": self.cached_manager_running_by,
                "state": self.cached_manager_state,
                "updated_monotonic": self.cached_manager_updated,
            },
            "manager_recovery": {
                "active": self.manager_recovery_active,
                "reason": self.manager_recovery_reason,
                "restore_manual": self.manager_recovery_restore_manual,
                "timer": self.manager_recovery_timer,
                "running_by_code": self.manager_recovery_running_by_code,
            },
            "deferred_stop_pending": self.deferred_stop_since is not None,
            "batteries": batteries,
            "tanks": tanks,
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        tmp = STATUSFILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write("\n")
            os.replace(tmp, STATUSFILE)
        except Exception as e:
            self.log("WARNING: could not write status.json: {}".format(e))

    # ------------------------------------------------------------------
    # Victron D-Bus service
    # ------------------------------------------------------------------

    def setup_dbus(self):
        self.service = VeDbusService(SERVICE_NAME, register=False)
        self.service.add_mandatory_paths(
            processname=os.path.abspath(__file__),
            processversion=BRIDGE_VERSION,
            connection="Scheiber CAN on {}".format(CAN_IF),
            deviceinstance=DEVICE_INSTANCE,
            productid=PRODUCT_ID,
            productname=PRODUCT_NAME,
            firmwareversion=BRIDGE_VERSION,
            hardwareversion=None,
            connected=0,
        )

        self.service.add_path("/CustomName", PRODUCT_NAME)
        self.service.add_path("/Serial", "scheiber-can-{}".format(CAN_IF))
        self.service.add_path("/Model", "Scheiber CAN bridge")
        self.service.add_path("/Role", "genset")
        self.service.add_path("/NrOfPhases", 1)

        # Required by Victron's connected-genset driver.
        self.service.add_path("/RemoteStartModeEnabled", 1)

        # IMPORTANT: /Start is COMMAND state.  It is changed only by an
        # external D-Bus SetValue (normally Victron dbus_generator).
        # Physical CAN feedback must never locally assign this path.
        self.service.add_path(
            "/Start",
            0,
            writeable=True,
            onchangecallback=self.on_start_write,
        )

        # Initialize StatusCode to a valid numeric value so dbus_generator
        # recognizes this genset as providing feedback from the moment it is
        # discovered.  CAN observations will immediately replace it as needed.
        self.service.add_path("/StatusCode", STATUS_STOPPED)

        # Victron genset integrations commonly expose /Ac/Frequency.  Keep
        # /Ac/L1/Frequency too for compatibility with existing V5.1 consumers.
        self.service.add_path(
            "/Ac/Frequency",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} Hz".format(float(v))
            ),
        )
        self.service.add_path(
            "/Ac/L1/Frequency",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} Hz".format(float(v))
            ),
        )
        self.service.add_path(
            "/Ac/L1/Voltage",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.0f} V".format(float(v))
            ),
        )
        self.service.add_path(
            "/StarterVoltage",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} V".format(float(v))
            ),
        )
        self.service.add_path("/StarterVoltageAlarm", 0)
        self.service.add_path("/Alarms/StarterVoltage", 0)

        # Diagnostic paths.  They are ignored by normal Victron generator code.
        self.service.add_path("/Scheiber/State", self.actual_state)
        self.service.add_path("/Scheiber/StateCode", None)
        self.service.add_path("/Scheiber/StateReason", self.state_reason)
        self.service.add_path("/Scheiber/AcModuleVoltage", None)
        self.service.add_path("/Scheiber/AcModuleFrequency", None)
        self.service.add_path("/Scheiber/GeneratorChargerCurrent", None)
        self.service.add_path("/Scheiber/GeneratorChargerAcVoltage", None)
        # Shore power really present while the House selector is on SHORE
        # (1/0; empty when not measurable), its House-bus voltage, an alarm
        # level (0 ok, 2 lost) and the last "<time> LOST/RESTORED: ..." event.
        self.service.add_path("/Scheiber/ShorePower/Present", None)
        self.service.add_path("/Scheiber/ShorePower/Voltage", None)
        self.service.add_path("/Scheiber/ShorePower/Alarm", 0)
        self.service.add_path("/Scheiber/ShorePower/Event", "")
        self.service.add_path("/Scheiber/AcPanelAppliedSource", None)
        self.service.add_path("/Scheiber/AcPanelAppliedSourceText", None)
        self.service.add_path("/Scheiber/HousePanelAppliedSource", None)
        self.service.add_path("/Scheiber/HousePanelAppliedSourceText", None)
        # Raw House selector position (HousePanelAppliedSource is the source
        # actually feeding the bus, e.g. INVERTER with the selector on a
        # stopped generator).
        self.service.add_path("/Scheiber/HousePanelSelectorSource", None)
        self.service.add_path("/Scheiber/HousePanelSelectorSourceText", None)
        self.service.add_path(
            "/Scheiber/MastervoltInverterState",
            1 if MASTERVOLT_DEFAULT_ENABLED else 0,
        )
        self.service.add_path(
            "/Scheiber/MastervoltInverterStateText",
            "ON" if MASTERVOLT_DEFAULT_ENABLED else "OFF",
        )
        self.service.add_path("/Scheiber/MastervoltSupplyingHouse", 0)
        self.service.add_path("/Scheiber/MastervoltSupplyingHouseText", "NO")
        self.service.add_path("/Scheiber/AcPanelVoltage", None)
        self.service.add_path("/Scheiber/HousePanelVoltage", None)
        self.service.add_path("/Scheiber/AcPanelFrequencyStatus", None)
        self.service.add_path("/Scheiber/HousePanelFrequencyStatus", None)
        self.service.add_path("/Scheiber/StartupResyncActive", 1)

        self.service.register()
        self.log("Registered {}".format(SERVICE_NAME))

    def setup_grid_service(self):
        """Create native Victron grid/shore power telemetry service (receive-only)."""
        service_name = "com.victronenergy.grid.scheiber_shore"
        self.shore_bus = dbus.Bus.get_system(private=True)
        svc = VeDbusService(
            service_name,
            bus=self.shore_bus,
            register=False,
        )
        svc.add_mandatory_paths(
            processname=os.path.abspath(__file__),
            processversion=BRIDGE_VERSION,
            connection="Scheiber CAN on {}".format(CAN_IF),
            deviceinstance=41,
            productid=PRODUCT_ID,
            productname="Scheiber Shore Power",
            firmwareversion=BRIDGE_VERSION,
            hardwareversion=None,
            connected=0,
        )
        svc.add_path("/CustomName", "Shore Power")
        # GUI-v2 reads /NrOfPhases for grid/genset meter services.  Keep the
        # newer /Ac/NumberOfPhases path as well for other consumers.
        svc.add_path("/NrOfPhases", 1)
        svc.add_path("/Ac/NumberOfPhases", 1)
        svc.add_path(
            "/Ac/L1/Voltage",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} V".format(float(v))
            ),
        )
        svc.add_path(
            "/Ac/L1/Current",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} A".format(float(v))
            ),
        )
        svc.add_path(
            "/Ac/L1/Power",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.0f} W".format(float(v))
            ),
        )
        svc.add_path("/Ac/L1/Energy/Forward", None)
        svc.add_path("/Ac/L1/Energy/Reverse", None)
        svc.register()
        self.shore_service = svc
        self.log("Registered {}".format(service_name))

    def setup_acsystem_service(self):
        """Describe the receive-only House source selector to Venus OS.

        Venus AC-system input types use 3 for Shore and 2 for Generator.  The
        physical Scheiber applied-state feedback selects input 0 or 1.  No
        writable paths are exposed: this service reports topology and
        measurements only and cannot operate either selector panel.
        """
        self.acsystem_bus = dbus.Bus.get_system(private=True)
        svc = VeDbusService(
            AC_SYSTEM_SERVICE_NAME,
            bus=self.acsystem_bus,
            register=False,
        )
        svc.add_mandatory_paths(
            processname=os.path.abspath(__file__),
            processversion=BRIDGE_VERSION,
            connection="Scheiber CAN on {} (receive-only)".format(CAN_IF),
            deviceinstance=AC_SYSTEM_DEVICE_INSTANCE,
            productid=PRODUCT_ID,
            productname="Scheiber House AC Selector",
            firmwareversion=BRIDGE_VERSION,
            hardwareversion=None,
            connected=0,
        )
        svc.add_path("/CustomName", "House AC Source Selector")
        svc.add_path("/Serial", "scheiber-house-selector-{}".format(CAN_IF))
        svc.add_path("/Ac/NumberOfAcInputs", 2)
        svc.add_path("/Ac/NumberOfPhases", 1)
        svc.add_path("/State", 0)
        svc.add_path("/Ac/In/1/Type", 3)  # Shore
        svc.add_path("/Ac/In/2/Type", 2)  # Generator
        svc.add_path("/Ac/ActiveIn/ActiveInput", 0xF0)

        for input_number in (1, 2):
            prefix = "/Ac/In/{}/L1".format(input_number)
            svc.add_path(
                prefix + "/V",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.0f} V".format(float(v))
                ),
            )
            svc.add_path(prefix + "/I", None)
            svc.add_path(prefix + "/P", None)
            svc.add_path(prefix + "/F", None)

        svc.add_path(
            "/Ac/Out/L1/V",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.0f} V".format(float(v))
            ),
        )
        svc.add_path("/Ac/Out/L1/I", None)
        svc.add_path("/Ac/Out/L1/P", None)
        svc.add_path("/Scheiber/HousePanelAppliedSource", None)
        svc.add_path("/Scheiber/HousePanelAppliedSourceText", None)
        svc.add_path("/Scheiber/SelectorStateText", "House source unknown")
        svc.add_path("/Scheiber/AcPanelAppliedSource", None)
        svc.add_path("/Scheiber/AcPanelAppliedSourceText", None)
        svc.add_path("/Scheiber/HousePanelVoltage", None)
        svc.add_path("/Scheiber/AcPanelVoltage", None)
        svc.register()
        self.acsystem_service = svc
        self.log("Registered {} (receive-only)".format(AC_SYSTEM_SERVICE_NAME))

    def setup_mastervolt_inverter_service(self):
        """Create native Victron inverter telemetry service for MasterVolt 2000W."""
        service_name = "com.victronenergy.inverter.scheiber_mastervolt"
        self.mastervolt_bus = dbus.Bus.get_system(private=True)
        svc = VeDbusService(
            service_name,
            bus=self.mastervolt_bus,
            register=False,
        )
        svc.add_mandatory_paths(
            processname=os.path.abspath(__file__),
            processversion=BRIDGE_VERSION,
            connection="Scheiber CAN on {}".format(CAN_IF),
            deviceinstance=270,
            productid=PRODUCT_ID,
            productname="MasterVolt 2000W Inverter",
            firmwareversion=BRIDGE_VERSION,
            hardwareversion=None,
            connected=1,
        )
        svc.add_path("/CustomName", "MasterVolt 2000W")
        svc.add_path("/State", 0)
        svc.add_path("/Mode", 4)
        svc.add_path(
            "/Ac/Out/L1/V",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} V".format(float(v))
            ),
        )
        svc.add_path(
            "/Ac/Out/L1/P",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.0f} W".format(float(v))
            ),
        )
        svc.add_path(
            "/Ac/Out/L1/I",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.1f} A".format(float(v))
            ),
        )
        svc.add_path(
            "/Dc/0/Voltage",
            None,
            gettextcallback=lambda p, v: (
                "---" if v is None else "{:.2f} V".format(float(v))
            ),
        )
        svc.add_path("/Alarms/LowVoltage", 0)
        svc.add_path("/Alarms/HighVoltage", 0)
        svc.add_path("/Alarms/Overload", 0)
        svc.add_path("/Alarms/HighTemperature", 0)
        svc.register()
        self.mastervolt_service = svc
        self.log("Registered {}".format(service_name))

    def setup_battery_services(self):
        """Create native Victron battery telemetry services.

        House-bank voltage and temperature are confirmed for this installation.
        SoC is carried by adjacent companion frames that are not yet consumed;
        never publish the primary temperature word as SoC.
        House-bank current sign/offset are strong; the x0.1 A scale remains
        a candidate and is intentionally kept easy to change.

        Engine Battery A/B source IDs and voltage scale are explicitly
        experimental. The raw word and scale are also exported so the mapping
        can be validated without losing the original data.
        """
        if REQUIRE_EXPLICIT_SYSTEM_BATTERY:
            try:
                selected = str(
                    self.dbus_get(
                        "com.victronenergy.settings",
                        "/Settings/SystemSetup/BatteryService",
                    )
                )
            except Exception as e:
                self.log(
                    "SAFETY: could not read GX system battery selection ({}); "
                    "native Scheiber battery services will NOT be registered"
                    .format(e)
                )
                return

            if selected in ("default", "None", ""):
                self.log(
                    "SAFETY: GX system battery is not explicitly selected "
                    "(value={!r}). Native Scheiber battery services are NOT "
                    "registered to avoid displacing the SmartShunt. Select "
                    "the SmartShunt explicitly, then restart this bridge."
                    .format(selected)
                )
                return

            self.log(
                "GX system battery selection is explicit: {}; enabling "
                "Scheiber per-battery services".format(selected)
            )

        for key, suffix, instance, custom_name, can_id, mode in BATTERY_DEFS:
            service_name = "com.victronenergy.battery.{}".format(suffix)

            # IMPORTANT: use a separate private D-Bus connection per exported
            # battery service. VeDbusService exports identical object paths
            # (/, /Mgmt/..., /Dc/0/...) for every service. Those paths are
            # connection-scoped in dbus-python, so sharing the process-wide
            # SystemBus connection makes the second service collide and crash.
            battery_bus = dbus.Bus.get_system(private=True)
            svc = VeDbusService(
                service_name,
                bus=battery_bus,
                register=False,
            )
            svc.add_mandatory_paths(
                processname=os.path.abspath(__file__),
                processversion=BRIDGE_VERSION,
                connection="Scheiber CAN on {}".format(CAN_IF),
                deviceinstance=instance,
                productid=PRODUCT_ID,
                productname=custom_name,
                firmwareversion=BRIDGE_VERSION,
                hardwareversion=None,
                connected=0,
            )
            svc.add_path("/CustomName", custom_name)
            svc.add_path("/Serial", "{}-{:08X}".format(suffix, can_id))
            svc.add_path(
                "/Dc/0/Voltage",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.2f} V".format(float(v))
                ),
            )
            svc.add_path(
                "/Dc/0/Current",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.1f} A".format(float(v))
                ),
            )
            svc.add_path(
                "/Dc/0/Power",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.0f} W".format(float(v))
                ),
            )
            svc.add_path(
                "/Dc/0/Temperature",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.1f} C".format(float(v))
                ),
            )
            svc.add_path(
                "/Soc",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.0f}%".format(float(v))
                ),
            )
            svc.add_path("/Alarms/LowVoltage", 0)

            # Transparent diagnostic metadata.
            svc.add_path("/Scheiber/CanId", "{:08X}".format(can_id))
            svc.add_path("/Scheiber/Mode", mode)
            if mode == "house":
                decode = (
                    "V=LE16*0.01 confirmed; "
                    "I=(LE16-0x4E00)*0.1 candidate; "
                    "T=LE16-40 degC confirmed; SoC unavailable"
                )
            elif mode == "engine_starboard":
                decode = "V=LE16[0..1]*0.1 confirmed (60A charger B1 Starboard starter)"
            elif mode == "engine_port":
                decode = "V=LE16[2..3]*0.1 confirmed (60A charger B3 Port starter)"
            else:
                decode = "V=LE16*0.1 generator-starter correlation"

            svc.add_path("/Scheiber/Decode", decode)
            svc.add_path("/Scheiber/RawWord0", None)
            svc.add_path("/Scheiber/RawWord1", None)
            svc.add_path("/Scheiber/RawWord2", None)

            svc.register()
            # Keep both the service and its private connection alive explicitly.
            self.battery_buses[key] = battery_bus
            self.battery_services[key] = svc
            self.battery_last_update[key] = None
            self.log(
                "Registered battery telemetry {} ({}, CAN {:08X})".format(
                    service_name, custom_name, can_id
                )
            )

    def setup_tank_services(self):
        """Create native Victron tank services for the confirmed Scheiber levels.

        The source frame is 0x02040580:
          word 0 BE = fresh water %
          word 1 BE = diesel tank 1 %
          word 2 BE = diesel tank 2 %

        Tank telemetry is sample-and-hold: the last valid percentage remains
        published until a newer valid CAN sample arrives.
        """
        for (
            key,
            suffix,
            instance,
            custom_name,
            fluid_type,
            word_index,
            capacity_l,
        ) in TANK_DEFS:
            service_name = "com.victronenergy.tank.{}".format(suffix)

            # Each VeDbusService gets a private connection because all services
            # export common object paths such as "/" and "/Mgmt/...".
            tank_bus = dbus.Bus.get_system(private=True)
            svc = VeDbusService(
                service_name,
                bus=tank_bus,
                register=False,
            )
            svc.add_mandatory_paths(
                processname=os.path.abspath(__file__),
                processversion=BRIDGE_VERSION,
                connection="Scheiber CAN on {}".format(CAN_IF),
                deviceinstance=instance,
                productid=PRODUCT_ID,
                productname="Scheiber Tank Sensor",
                firmwareversion=BRIDGE_VERSION,
                hardwareversion=None,
                connected=0,
            )

            svc.add_path("/CustomName", custom_name)
            svc.add_path("/FluidType", int(fluid_type))
            svc.add_path(
                "/Level",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.0f} %".format(float(v))
                ),
            )
            svc.add_path("/Status", 0)

            # Capacity/Remaining are optional. The configuration is in litres,
            # while Victron D-Bus stores tank volumes in cubic metres.
            svc.add_path(
                "/Capacity",
                None if capacity_l is None else float(capacity_l) / 1000.0,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.1f} L".format(float(v) * 1000.0)
                ),
            )
            svc.add_path(
                "/Remaining",
                None,
                gettextcallback=lambda p, v: (
                    "---" if v is None else "{:.1f} L".format(float(v) * 1000.0)
                ),
            )

            # Diagnostics.
            svc.add_path("/Scheiber/CanId", int(TANK_LEVEL_ID))
            svc.add_path("/Scheiber/WordIndex", int(word_index))
            svc.add_path("/Scheiber/RawValue", None)
            svc.add_path("/Scheiber/Decode", "uint16 BE x 1 % confirmed")

            svc.register()
            self.tank_buses[key] = tank_bus
            self.tank_services[key] = svc
            self.tank_last_update[key] = None

            self.log(
                "Registered tank telemetry {} ({}, FluidType {}, "
                "0x{:08X} word {})".format(
                    service_name,
                    custom_name,
                    fluid_type,
                    TANK_LEVEL_ID,
                    word_index,
                )
            )

    def update_tank_service(self, key, raw_level):
        svc = self.tank_services.get(key)
        if svc is None:
            return

        raw_level = int(raw_level)
        svc["/Scheiber/RawValue"] = raw_level

        # Keep the previous good sample if an invalid/sentinel value arrives.
        if not 0 <= raw_level <= 100:
            return

        level = float(raw_level)
        svc["/Level"] = level

        capacity = svc["/Capacity"]
        if capacity is not None:
            svc["/Remaining"] = round(float(capacity) * level / 100.0, 3)
        else:
            svc["/Remaining"] = None

        svc["/Status"] = 0
        self.tank_last_update[key] = time.monotonic()

    def set_all_connected(self, value):
        value = int(bool(value))
        self.service["/Connected"] = value
        for svc in self.battery_services.values():
            svc["/Connected"] = value
        for svc in self.tank_services.values():
            svc["/Connected"] = value
        if value == 0 and self.shore_service:
            self.shore_service["/Connected"] = 0
        if self.acsystem_service:
            self.acsystem_service["/Connected"] = value
            if value == 0:
                self.acsystem_service["/Ac/ActiveIn/ActiveInput"] = 0xF0
                self.acsystem_service["/Ac/In/1/L1/V"] = None
                self.acsystem_service["/Ac/In/2/L1/V"] = None
                self.acsystem_service["/Ac/Out/L1/V"] = None

    def update_battery_service(
        self,
        key,
        voltage=_UNSET,
        current=_UNSET,
        temperature=_UNSET,
        soc=_UNSET,
        raw_words=None,
    ):
        svc = self.battery_services.get(key)
        if svc is None:
            return

        if voltage is not _UNSET:
            svc["/Dc/0/Voltage"] = (
                None if voltage is None else float(voltage)
            )
        if current is not _UNSET:
            svc["/Dc/0/Current"] = (
                None if current is None else float(current)
            )
        if temperature is not _UNSET:
            svc["/Dc/0/Temperature"] = (
                None if temperature is None else float(temperature)
            )
        if soc is not _UNSET:
            svc["/Soc"] = None if soc is None else float(soc)

        v = svc["/Dc/0/Voltage"]
        i = svc["/Dc/0/Current"]
        svc["/Dc/0/Power"] = (
            round(float(v) * float(i), 1)
            if v is not None and i is not None
            else None
        )

        if raw_words is not None:
            for idx, raw in enumerate(raw_words[:3]):
                svc["/Scheiber/RawWord{}".format(idx)] = int(raw)

        self.battery_last_update[key] = time.monotonic()

    def invalidate_battery_service(self, key):
        svc = self.battery_services.get(key)
        if svc is None:
            return
        svc["/Dc/0/Voltage"] = None
        svc["/Dc/0/Current"] = None
        svc["/Dc/0/Power"] = None
        svc["/Dc/0/Temperature"] = None
        svc["/Soc"] = None

    def update_smart_starter_battery_alarm(self, key, voltage):
        """Smart low-voltage alarm evaluation for engine and generator starter batteries.

        Rejects momentary cranking voltage dips (< 15 seconds) and applies a 0.3V
        recovery hysteresis to prevent alarm flapping.
        """
        now = time.monotonic()
        current_state = self.battery_alarm_state.get(key, 0)
        self.starter_voltages[key] = voltage

        if voltage is None or voltage <= 0.0:
            self.battery_low_voltage_warn_start[key] = None
            self.battery_low_voltage_alarm_start[key] = None
            return

        v = float(voltage)

        # 1. Critical Alarm evaluation (<= 11.8V sustained)
        if v <= STARTER_LOW_VOLTAGE_ALARM:
            if self.battery_low_voltage_alarm_start.get(key) is None:
                self.battery_low_voltage_alarm_start[key] = now
            if now - self.battery_low_voltage_alarm_start[key] >= STARTER_ALARM_HOLD_SECONDS:
                current_state = 2
        else:
            # Check recovery from alarm state (must rise >= 12.1V to clear alarm)
            if current_state == 2 and v >= (STARTER_LOW_VOLTAGE_ALARM + STARTER_VOLTAGE_HYSTERESIS):
                current_state = 1 if v <= STARTER_LOW_VOLTAGE_WARN else 0
            if v > STARTER_LOW_VOLTAGE_ALARM:
                self.battery_low_voltage_alarm_start[key] = None

        # 2. Warning evaluation (<= 12.2V sustained)
        if v <= STARTER_LOW_VOLTAGE_WARN:
            if self.battery_low_voltage_warn_start.get(key) is None:
                self.battery_low_voltage_warn_start[key] = now
            if current_state < 2 and now - self.battery_low_voltage_warn_start[key] >= STARTER_ALARM_HOLD_SECONDS:
                current_state = 1
        else:
            # Check recovery from warning state (must rise >= 12.5V to clear warning)
            if current_state == 1 and v >= (STARTER_LOW_VOLTAGE_WARN + STARTER_VOLTAGE_HYSTERESIS):
                current_state = 0
            if v > STARTER_LOW_VOLTAGE_WARN:
                self.battery_low_voltage_warn_start[key] = None

        self.battery_alarm_state[key] = current_state

        # Publish to native battery service if registered
        svc = self.battery_services.get(key)
        if svc is not None:
            svc["/Alarms/LowVoltage"] = current_state

        # For generator starter battery, also publish to genset service
        if key == "generator" and self.service is not None:
            self.service["/StarterVoltageAlarm"] = current_state
            self.service["/Alarms/StarterVoltage"] = current_state

    def effective_house_source(self):
        """Return the source actually feeding the House bus.

        The Mastervolt is normally enabled as a fallback.  Its enabled state
        must not override explicit SHORE or GENERATOR applied-state feedback.

        A GENERATOR selection only counts while generator_feeding_house():
        with the selector left on GENERATOR and the engine cranking, stopping
        or stopped, the House bus falls back to the Mastervolt (or is off).
        """
        now = time.monotonic()
        has_voltage = (
            self.last_house_panel_voltage is not None
            and self.house_panel_last_update is not None
            and now - self.house_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_house_panel_voltage) <= 300.0
        )

        applied = self.house_panel_applied_source
        if applied == SOURCE_GENERATOR and not self.generator_feeding_house():
            applied = SOURCE_OFF

        if applied in (
            SOURCE_SHORE,
            SOURCE_GENERATOR,
            SOURCE_INVERTER,
        ):
            return applied
        if self.mastervolt_inverter_state == 1 and has_voltage:
            return SOURCE_INVERTER
        return applied

    def house_bus_measures_generator(self):
        """True when House-bus AC (0x005A1020 Hz, 0x00501020 charger V) is the generator.

        The charger that reports both sits on the House bus, so it measures
        whatever the House selector applies: shore power on SHORE, nothing on
        OFF and only on GENERATOR the generator.  Unknown selector: no.
        """
        return self.house_panel_applied_source == SOURCE_GENERATOR

    def log_house_bus_ac_ignored(self, what):
        """Log once per selector value that House-bus AC is not generator evidence."""
        selector = self.house_panel_applied_source
        if self._house_bus_ac_ignored_for == selector:
            return
        self._house_bus_ac_ignored_for = selector
        self.log(
            "House-bus {} not treated as generator running evidence: House "
            "selector is {}".format(what, SOURCE_NAMES.get(selector, "UNKNOWN"))
        )

    def note_shore_evidence(self, present, why, voltage=None):
        """A House-bus reading while the House selector is on SHORE."""
        if self.house_panel_applied_source != SOURCE_SHORE:
            return
        if voltage is not None:
            self.shore_ac_voltage = round(voltage, 1)
            if self.service:
                self.service["/Scheiber/ShorePower/Voltage"] = self.shore_ac_voltage
        if present is None or present == self.shore_evidence:
            return
        self.shore_evidence = present
        self.shore_evidence_since = time.monotonic()
        self.shore_evidence_why = why

    def reset_shore_detection(self):
        """House selector changed: earlier House-bus readings belong to another source."""
        if self.shore_power_present is False:
            self.log("Shore power watch ended: House selector left SHORE")
        self.shore_evidence = None
        self.shore_evidence_since = None
        self.shore_evidence_why = ""
        self.shore_power_present = None
        self.shore_lost_at = None
        self.shore_ac_voltage = None
        if self.service:
            self.service["/Scheiber/ShorePower/Present"] = None
            self.service["/Scheiber/ShorePower/Voltage"] = None
            self.service["/Scheiber/ShorePower/Alarm"] = 0

    def shore_event(self, text):
        stamped = "{} {}".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text)
        self.log("SHORE POWER " + text)
        if self.service:
            self.service["/Scheiber/ShorePower/Event"] = stamped

    def update_shore_presence(self, now=None):
        """Confirm shore power lost/restored from the House-bus readings."""
        if self.house_panel_applied_source != SOURCE_SHORE or self.shore_evidence is None:
            return
        now = time.monotonic() if now is None else now
        was_present = self.shore_power_present
        held = now - self.shore_evidence_since
        if (
            self.shore_evidence is False
            and self.shore_power_present is not False
            and held >= SHORE_LOST_CONFIRM_SECONDS
        ):
            self.shore_power_present = False
            self.shore_lost_at = self.shore_evidence_since
            self.shore_event(
                "LOST: House selector on SHORE but no shore voltage on the "
                "House bus for {:.0f} s ({})".format(held, self.shore_evidence_why)
            )
            if self.service:
                self.service["/Scheiber/ShorePower/Alarm"] = 2
        elif self.shore_evidence is True and self.shore_power_present is None:
            self.shore_power_present = True
            self.log("Shore power present on the House bus ({})".format(self.shore_evidence_why))
        elif (
            self.shore_evidence is True
            and self.shore_power_present is False
            and held >= SHORE_RESTORED_CONFIRM_SECONDS
        ):
            self.shore_power_present = True
            lost_for = now - self.shore_lost_at if self.shore_lost_at is not None else 0.0
            self.shore_lost_at = None
            self.shore_event(
                "RESTORED: shore voltage back on the House bus ({}) after "
                "{:.0f} min".format(self.shore_evidence_why, lost_for / 60.0)
            )
            if self.service:
                self.service["/Scheiber/ShorePower/Alarm"] = 0
        if self.service:
            present = self.shore_power_present
            self.service["/Scheiber/ShorePower/Present"] = None if present is None else int(present)
        if self.shore_power_present != was_present:
            self.update_acsystem_publication()

    def generator_feeding_house(self):
        """True when a GENERATOR House selection is really powered."""
        if self.actual_state in GENERATOR_FEEDING_STATES:
            return True
        return self.actual_state == "UNKNOWN" and self.startup_resync_active

    def update_ac_sources(self):
        """Update applied AC source telemetry and Mastervolt inverter state."""
        house_source_effective = self.effective_house_source()
        is_enabled = self.mastervolt_inverter_state == 1
        is_supplying_house = house_source_effective == SOURCE_INVERTER

        ac_name = {
            SOURCE_OFF: "OFF",
            SOURCE_SHORE: "SHORE",
            SOURCE_GENERATOR: "GENERATOR",
        }.get(
            self.ac_panel_applied_source,
            "UNKNOWN" if self.ac_panel_applied_source is not None else None,
        )

        house_name = {
            SOURCE_OFF: "OFF",
            SOURCE_SHORE: "SHORE",
            SOURCE_GENERATOR: "GENERATOR",
            SOURCE_INVERTER: "INVERTER",
        }.get(
            house_source_effective,
            "UNKNOWN" if house_source_effective is not None else None,
        )

        if self.service:
            self.service["/Scheiber/AcPanelAppliedSource"] = self.ac_panel_applied_source
            self.service["/Scheiber/AcPanelAppliedSourceText"] = ac_name
            self.service["/Scheiber/HousePanelAppliedSource"] = house_source_effective
            self.service["/Scheiber/HousePanelAppliedSourceText"] = house_name
            self.service["/Scheiber/HousePanelSelectorSource"] = (
                self.house_panel_applied_source
            )
            self.service["/Scheiber/HousePanelSelectorSourceText"] = (
                SOURCE_NAMES.get(self.house_panel_applied_source)
            )
            self.service["/Scheiber/MastervoltInverterState"] = 1 if is_enabled else 0
            self.service["/Scheiber/MastervoltInverterStateText"] = (
                "ON" if is_enabled else "OFF"
            )
            self.service["/Scheiber/MastervoltSupplyingHouse"] = (
                1 if is_supplying_house else 0
            )
            self.service["/Scheiber/MastervoltSupplyingHouseText"] = (
                "YES" if is_supplying_house else "NO"
            )

        self.update_acsystem_publication()

    def update_acsystem_publication(self):
        """Publish House selector topology and measurements for GUI-v2."""
        if not self.acsystem_service:
            return

        now = time.monotonic()
        house_voltage = None
        if (
            self.last_house_panel_voltage is not None
            and self.house_panel_last_update is not None
            and now - self.house_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_house_panel_voltage) <= 300.0
        ):
            house_voltage = float(self.last_house_panel_voltage)

        ac_voltage = None
        if (
            self.last_ac_panel_voltage is not None
            and self.ac_panel_last_update is not None
            and now - self.ac_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_ac_panel_voltage) <= 300.0
        ):
            ac_voltage = float(self.last_ac_panel_voltage)

        house_source = self.effective_house_source()
        house_name = {
            SOURCE_OFF: "OFF",
            SOURCE_SHORE: "SHORE",
            SOURCE_GENERATOR: "GENERATOR",
            SOURCE_INVERTER: "INVERTER",
        }.get(house_source, "UNKNOWN" if house_source is not None else None)
        ac_name = {
            SOURCE_OFF: "OFF",
            SOURCE_SHORE: "SHORE",
            SOURCE_GENERATOR: "GENERATOR",
        }.get(
            self.ac_panel_applied_source,
            "UNKNOWN" if self.ac_panel_applied_source is not None else None,
        )

        connected = int(self.acsystem_service["/Connected"] or 0) == 1
        active_input = 0xF0
        if connected and house_source == SOURCE_SHORE:
            active_input = 0
        elif connected and house_source == SOURCE_GENERATOR:
            active_input = 1

        # The House panel's status "voltage" is a fixed 230 V.  On SHORE the
        # House-bus charger AC is the real measurement: during a marina cut
        # the House bus is dead although the selection stays Shore, so the
        # Overview's Inverter/Charger tile shows Off instead of Pass-thru.
        bus_voltage = house_voltage
        shore_lost = (
            house_source == SOURCE_SHORE and self.shore_power_present is False
        )
        if (
            house_source == SOURCE_SHORE
            and self.shore_ac_voltage is not None
            and self.gen_charger_ac_last_update is not None
            and now - self.gen_charger_ac_last_update <= FAST_TELEMETRY_STALE_SECONDS
        ):
            bus_voltage = float(self.shore_ac_voltage)

        self.acsystem_service["/Ac/ActiveIn/ActiveInput"] = active_input
        self.acsystem_service["/State"] = (
            0
            if shore_lost
            else 8
            if active_input in (0, 1) and bus_voltage is not None
            else 9
            if house_source == SOURCE_INVERTER and bus_voltage is not None
            else 0
        )
        self.acsystem_service["/Ac/In/1/L1/V"] = (
            bus_voltage if active_input == 0 else None
        )
        self.acsystem_service["/Ac/In/2/L1/V"] = (
            bus_voltage if active_input == 1 else None
        )
        self.acsystem_service["/Ac/Out/L1/V"] = bus_voltage
        self.acsystem_service["/Scheiber/HousePanelAppliedSource"] = house_source
        self.acsystem_service["/Scheiber/HousePanelAppliedSourceText"] = house_name
        self.acsystem_service["/Scheiber/SelectorStateText"] = {
            SOURCE_SHORE: "Shore feeding House bus",
            SOURCE_GENERATOR: "Generator feeding House bus",
            SOURCE_INVERTER: "MasterVolt inverter feeding House bus",
            SOURCE_OFF: "House bus off",
        }.get(house_source, "House source unknown")
        self.acsystem_service["/Scheiber/AcPanelAppliedSource"] = (
            self.ac_panel_applied_source
        )
        self.acsystem_service["/Scheiber/AcPanelAppliedSourceText"] = ac_name
        self.acsystem_service["/Scheiber/HousePanelVoltage"] = house_voltage
        self.acsystem_service["/Scheiber/AcPanelVoltage"] = ac_voltage

    def update_genset_ac_voltage_publication(self):
        """Publish generator voltage only when the source evidence fits."""
        now = time.monotonic()
        active = self.actual_state in (
            "STARTING",
            "RUNNING",
            "RUNNING_SETTLED",
            "STOPPING",
        )

        if not active:
            self.service["/Ac/L1/Voltage"] = None
            return

        # Preferred: the House-bus voltage, because the House selector is the
        # system Overview's authoritative input.  The independent A/C panel can
        # legitimately report a different voltage and must not replace it.
        if (
            self.house_panel_applied_source == SOURCE_GENERATOR
            and self.last_house_panel_voltage is not None
            and self.house_panel_last_update is not None
            and now - self.house_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_house_panel_voltage) <= 300.0
        ):
            self.service["/Ac/L1/Voltage"] = float(self.last_house_panel_voltage)
            return

        if (
            self.ac_panel_applied_source == SOURCE_GENERATOR
            and self.last_ac_panel_voltage is not None
            and self.ac_panel_last_update is not None
            and now - self.ac_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_ac_panel_voltage) <= 300.0
        ):
            self.service["/Ac/L1/Voltage"] = float(self.last_ac_panel_voltage)
            return

        # Restart fallback: shared AC module is accepted only after RUNNING is
        # independently established and its own frequency is nominal.
        if (
            self.actual_state in ("RUNNING", "RUNNING_SETTLED")
            and self.last_ac_module_voltage is not None
            and self.last_ac_module_frequency is not None
            and self.gen_ac_last_update is not None
            and now - self.gen_ac_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_ac_module_voltage) <= 300.0
            and RUNNING_FREQ_MIN
            <= float(self.last_ac_module_frequency)
            <= RUNNING_FREQ_MAX
        ):
            self.service["/Ac/L1/Voltage"] = float(self.last_ac_module_voltage)
            return

        self.service["/Ac/L1/Voltage"] = None

    def update_shore_power_publication(self):
        """Publish shore power telemetry only when Scheiber feedback confirms SHORE is applied."""
        if not self.shore_service:
            return

        now = time.monotonic()
        shore_applied = (
            self.house_panel_applied_source == SOURCE_SHORE
            or self.ac_panel_applied_source == SOURCE_SHORE
        )

        voltage = None
        if (
            self.house_panel_applied_source == SOURCE_SHORE
            and self.shore_ac_voltage is not None
            and self.gen_charger_ac_last_update is not None
            and now - self.gen_charger_ac_last_update <= FAST_TELEMETRY_STALE_SECONDS
        ):
            # Measured on the House bus (0 V when the marina cuts power); the
            # panel's status-frame "voltage" below is a fixed 230 V.
            voltage = float(self.shore_ac_voltage)
        elif (
            self.house_panel_applied_source == SOURCE_SHORE
            and self.last_house_panel_voltage is not None
            and self.house_panel_last_update is not None
            and now - self.house_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_house_panel_voltage) <= 300.0
        ):
            voltage = float(self.last_house_panel_voltage)
        elif (
            self.ac_panel_applied_source == SOURCE_SHORE
            and self.last_ac_panel_voltage is not None
            and self.ac_panel_last_update is not None
            and now - self.ac_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_ac_panel_voltage) <= 300.0
        ):
            voltage = float(self.last_ac_panel_voltage)

        if shore_applied and voltage is not None:
            self.shore_service["/Connected"] = 1
            self.shore_service["/Ac/L1/Voltage"] = voltage
        else:
            self.shore_service["/Connected"] = 0
            self.shore_service["/Ac/L1/Voltage"] = None
            self.shore_service["/Ac/L1/Power"] = None
            self.shore_service["/Ac/L1/Current"] = None

    def update_mastervolt_inverter_publication(self):
        """Update native MasterVolt 2000W inverter telemetry service."""
        if not self.mastervolt_service:
            return

        now = time.monotonic()
        has_voltage = (
            self.last_house_panel_voltage is not None
            and self.house_panel_last_update is not None
            and now - self.house_panel_last_update <= FAST_TELEMETRY_STALE_SECONDS
            and 80.0 <= float(self.last_house_panel_voltage) <= 300.0
        )
        is_enabled = self.mastervolt_inverter_state == 1
        is_supplying_house = self.effective_house_source() == SOURCE_INVERTER

        self.mastervolt_service["/State"] = 9 if is_enabled else 0
        self.mastervolt_service["/Mode"] = 2 if is_enabled else 4

        if is_supplying_house and has_voltage:
            self.mastervolt_service["/Ac/Out/L1/V"] = float(self.last_house_panel_voltage)
        else:
            self.mastervolt_service["/Ac/Out/L1/V"] = None

        house_bat = self.battery_services.get("house_combined")
        if house_bat and house_bat["/Dc/0/Voltage"] is not None:
            self.mastervolt_service["/Dc/0/Voltage"] = house_bat["/Dc/0/Voltage"]


    # ------------------------------------------------------------------
    # Victron generator-manager discovery/adoption
    # ------------------------------------------------------------------

    def setup_name_owner_watch(self):
        self.bus.add_signal_receiver(
            self.on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
            bus_name="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
        )

    @staticmethod
    def victron_ac_input_name(value):
        try:
            value = int(value)
        except Exception:
            return "unknown"
        return {
            0: "Not available",
            1: "Grid",
            2: "Generator",
            3: "Shore power",
        }.get(value, "Unknown({})".format(value))

    def log_victron_ac_configuration(self):
        try:
            ac1 = self.dbus_get(
                "com.victronenergy.settings",
                "/Settings/SystemSetup/AcInput1",
            )
            ac2 = self.dbus_get(
                "com.victronenergy.settings",
                "/Settings/SystemSetup/AcInput2",
            )
            self.log(
                "Victron AC configuration (read-only): Input1={} ({}), "
                "Input2={} ({})".format(
                    int(ac1),
                    self.victron_ac_input_name(ac1),
                    int(ac2),
                    self.victron_ac_input_name(ac2),
                )
            )
            if int(ac1) != 3 or int(ac2) != 2:
                self.log(
                    "NOTE: expected vessel configuration is AC input 1 = Shore "
                    "power (3), AC input 2 = Generator (2); the bridge does not "
                    "change these settings"
                )
        except Exception as e:
            self.log("Could not read Victron AC input configuration: {}".format(e))

    def refresh_manager_cache(self, force=False):
        """Snapshot generator-manager state without changing anything."""
        if self.manager_service is None:
            return False

        now = time.monotonic()
        if not force and now < self.manager_cache_next:
            return True
        self.manager_cache_next = now + MANAGER_CACHE_INTERVAL

        try:
            manual = int(self.dbus_get(self.manager_service, "/ManualStart"))
            timer = int(self.dbus_get(self.manager_service, "/ManualStartTimer"))
            running_code = int(
                self.dbus_get(self.manager_service, "/RunningByConditionCode")
            )
            running_by = str(
                self.dbus_get(self.manager_service, "/RunningByCondition")
            )
            state = int(self.dbus_get(self.manager_service, "/State"))
        except Exception:
            # Keep the last good snapshot. A disappearing manager can race this
            # read; overwriting the cache with guessed zeros would defeat
            # recovery.
            return False

        if manual == 0 and self.external_manual_adopted and not self.manager_recovery_active:
            # Manual run ended in Victron (GUI stop, timer expiry).
            self.external_manual_adopted = False
        self.cached_manager_manual_start = manual
        if manual == 0:
            # Any later ManualStart=1 is a fresh request, not a carried-over one.
            self.startup_manager_manual = 0
        elif self.startup_manager_manual is None and self.in_startup_period():
            # ManualStart as this bridge found it: 1 here means a manual run
            # requested before the restart, not a fresh user request.
            self.startup_manager_manual = manual
        self.cached_manager_manual_timer = max(0, timer)
        self.cached_manager_running_by_code = running_code
        self.cached_manager_running_by = running_by
        self.cached_manager_state = state
        self.cached_manager_updated = now
        return True

    def begin_manager_recovery(self, reason, force_manual=None):
        """Protect a physically running generator while manager state recovers.

        The guard expires MANAGER_RECOVERY_SECONDS after the replacement
        manager has been matched (see discover_manager), never while no
        manager exists.  See finish_manager_recovery_on_timeout.
        """
        if self.actual_state not in (
            "STARTING",
            "RUNNING",
            "RUNNING_SETTLED",
        ) and force_manual is None:
            return False

        now = time.monotonic()

        try:
            local_start = int(self.service["/Start"])
        except Exception:
            local_start = 0

        code = self.cached_manager_running_by_code
        manual = self.cached_manager_manual_start

        if force_manual is None:
            if manual == 1 or code == 1 or self.external_manual_adopted:
                restore_manual = True
            elif code not in (None, 0, 1):
                # Preserve an automatic/test-run owner as automatic; do not
                # silently turn it into a ManualStart run.
                restore_manual = False
            else:
                # Fallback if the manager vanished before our first cache
                # refresh. /Start=1 proves that the old manager was commanding
                # the remote genset to run.
                restore_manual = local_start == 1
        else:
            restore_manual = bool(force_manual)

        timer = 0
        if restore_manual and self.cached_manager_manual_timer is not None:
            timer = max(0, int(self.cached_manager_manual_timer))

        self.manager_recovery_active = True
        self.manager_recovery_until = now + MANAGER_RECOVERY_SECONDS
        self.manager_recovery_reason = str(reason)
        self.manager_recovery_restore_manual = restore_manual
        self.manager_recovery_timer = timer
        self.manager_recovery_running_by_code = code

        self.log(
            "MANAGER RECOVERY armed: reason='{}', restore_manual={}, "
            "timer={}s, cached_running_by_code={}".format(
                self.manager_recovery_reason,
                int(self.manager_recovery_restore_manual),
                self.manager_recovery_timer,
                self.manager_recovery_running_by_code,
            )
        )
        self.write_status()
        return True

    def complete_manager_recovery(self, reason):
        if not self.manager_recovery_active:
            return
        self.log("MANAGER RECOVERY complete: {}".format(reason))
        self.manager_recovery_active = False
        self.manager_recovery_until = 0.0
        self.manager_recovery_reason = None
        self.manager_recovery_restore_manual = False
        self.manager_recovery_timer = 0
        self.manager_recovery_running_by_code = None
        self.write_status()

    def finish_manager_recovery_on_timeout(self):
        """Guard expired with the replacement manager present: settle ownership.

        A running generator that no Victron manual start or condition has
        claimed is adopted as a manual run.  The suppressed /Start=0 is NOT
        sent as a STOP: the bridge cannot tell a real stop request from the
        replacement manager's initialisation value, and a manager that is
        slow to re-claim an automatic run would otherwise get a STOP/START
        cycle.  As a manual run it stays visible and one GUI tap stops it.
        """
        running = self.actual_state in ("STARTING", "RUNNING", "RUNNING_SETTLED")
        fresh = self.refresh_manager_cache(force=True)
        claimed = (
            self.cached_manager_manual_start == 1
            or self.cached_manager_running_by_code not in (None, 0)
        )
        self.log(
            "WARNING: MANAGER RECOVERY guard timed out after {:.0f}s "
            "(manager snapshot {}: ManualStart={}, RunningByConditionCode={})".format(
                MANAGER_RECOVERY_SECONDS,
                "fresh" if fresh else "stale",
                self.cached_manager_manual_start,
                self.cached_manager_running_by_code,
            )
        )
        self.complete_manager_recovery("recovery timeout")

        if running and fresh and not claimed:
            self.log(
                "MANAGER RECOVERY: no Victron manual start or condition claims "
                "the running generator; adopting it as a manual run (no CAN "
                "command is sent)"
            )
            self.set_manager_manual_start(1)

    def restore_manager_after_restart(self):
        """Restore the old manager's ownership after startstop1 is recreated."""
        if not self.manager_recovery_active or self.manager_service is None:
            return False

        if self.manager_recovery_restore_manual:
            # Victron's native timed-start UI writes the timer first, then
            # ManualStart=1. Reproduce that exact ordering. dbus_set() wraps
            # values in dbus.Int32 so the timer cannot become a string.
            if self.manager_recovery_timer > 0:
                try:
                    ok = self.dbus_set(
                        self.manager_service,
                        "/ManualStartTimer",
                        self.manager_recovery_timer,
                    )
                except Exception as e:
                    self.log(
                        "MANAGER RECOVERY: could not restore ManualStartTimer: "
                        "{}".format(e)
                    )
                    ok = False

                if ok:
                    self.log(
                        "MANAGER RECOVERY: restored ManualStartTimer={}s".format(
                            self.manager_recovery_timer
                        )
                    )

            # If an external-start queue contains the same request, this
            # recovery path supersedes it and preserves timer-before-start
            # ordering.
            if self.queued_manual_value == 1:
                self.queued_manual_value = None

            ok = self.set_manager_manual_start(1)
            if ok:
                self.log(
                    "MANAGER RECOVERY: restored manual ownership; waiting for "
                    "replacement manager /Start=1 synchronization"
                )
            return ok

        # For an automatic/test-run owner, let the replacement dbus-generator
        # re-evaluate its own conditions. Its initial /Start=0 is blocked by
        # on_start_write while this recovery guard is active. A subsequent
        # /Start=1 proves ownership has been re-established.
        self.log(
            "MANAGER RECOVERY: prior owner was not manual; waiting for Victron "
            "to re-evaluate automatic conditions"
        )
        return True

    def on_name_owner_changed(self, name, old_owner, new_owner):
        name = str(name)
        if not name.startswith(MANAGER_PREFIX):
            return

        if self.manager_service == name and not str(new_owner):
            self.log("Victron generator manager disappeared: {}".format(name))

            # Preserve the last cached ownership instead of immediately
            # forgetting it. A replacement startstop service initializes its
            # remote switch to zero; that is NOT a trustworthy user STOP while
            # the physical generator is already running.
            if self.actual_state in (
                "STARTING",
                "RUNNING",
                "RUNNING_SETTLED",
            ):
                self.begin_manager_recovery(
                    "generator manager disappeared while physical genset "
                    "was {}".format(self.actual_state)
                )

            self.manager_service = None
            self.schedule_manager_discovery(immediate=False)
            self.write_status()
            return

        if str(new_owner):
            self.schedule_manager_discovery(immediate=False)

    def schedule_manager_discovery(self, immediate=False):
        if self.manager_service is not None:
            return
        if self.manager_discovery_id is not None:
            return

        delay_ms = 100 if immediate else 1000
        self.manager_discovery_id = GLib.timeout_add(
            delay_ms, self.discover_manager
        )

    def discover_manager(self):
        # One discovery attempt per timer invocation.  If the manager is not
        # present yet, reschedule at 1 Hz rather than polling D-Bus rapidly.
        self.manager_discovery_id = None

        try:
            names = self.bus.list_names()
        except Exception as e:
            self.log("Generator-manager discovery failed: {}".format(e))
            self.schedule_manager_discovery(immediate=False)
            return False

        for raw_name in names:
            name = str(raw_name)
            if not name.startswith(MANAGER_PREFIX):
                continue

            try:
                controlled_service = self.dbus_get(name, "/GensetService")
            except Exception:
                continue

            if str(controlled_service) == SERVICE_NAME:
                self.manager_service = name
                self.log(
                    "Matched Victron generator manager {} -> {}".format(
                        name, SERVICE_NAME
                    )
                )
                self.write_status()

                # Snapshot the newly-created manager before deciding what to
                # restore. During manager recovery, preserve the OLD cached
                # timer/owner until restore_manager_after_restart() has used it.
                if not self.manager_recovery_active:
                    self.refresh_manager_cache(force=True)

                if self.manager_recovery_active:
                    # The guard counts from the replacement manager's
                    # appearance, not from the old manager's disappearance.
                    self.manager_recovery_until = (
                        time.monotonic() + MANAGER_RECOVERY_SECONDS
                    )
                    self.restore_manager_after_restart()

                if self.queued_manual_value is not None:
                    value = self.queued_manual_value
                    self.queued_manual_value = None
                    self.set_manager_manual_start(value)

                if self.startup_running_adoption_pending:
                    self.startup_running_adoption_pending = False
                    self.adopt_existing_running_generator()

                return False

        self.schedule_manager_discovery(immediate=False)
        return False

    def dbus_iface(self, service_name, path):
        obj = self.bus.get_object(service_name, path, introspect=False)
        return dbus.Interface(obj, dbus_interface=BUSITEM_IFACE)

    def dbus_get(self, service_name, path):
        return self.dbus_iface(service_name, path).GetValue()

    def dbus_set(self, service_name, path, value):
        rc = self.dbus_iface(service_name, path).SetValue(
            dbus.Int32(int(value), variant_level=1)
        )
        return int(rc) == 0

    def arm_expected_start_write(self, value):
        self.expected_start_write = int(value)
        self.expected_start_write_until = (
            time.monotonic() + ADOPTION_SUPPRESS_SECONDS
        )

    def expected_start_write_matches(self, value):
        if self.expected_start_write is None:
            return False
        if time.monotonic() > self.expected_start_write_until:
            self.expected_start_write = None
            self.expected_start_write_until = 0.0
            return False
        return int(value) == int(self.expected_start_write)

    def clear_expected_start_write(self):
        self.expected_start_write = None
        self.expected_start_write_until = 0.0

    def set_manager_manual_start(self, value):
        value = int(value)

        if self.manager_service is None:
            self.queued_manual_value = value
            self.schedule_manager_discovery(immediate=False)
            self.log(
                "Victron generator manager not available yet; queued "
                "/ManualStart={}".format(value)
            )
            return False

        try:
            current = int(self.dbus_get(self.manager_service, "/ManualStart"))
        except Exception as e:
            self.log("Could not read manager /ManualStart: {}".format(e))
            self.manager_service = None
            self.queued_manual_value = value
            self.schedule_manager_discovery(immediate=False)
            return False

        # Arm BEFORE changing ManualStart.  The manager may react quickly and
        # write our /Start path during the same GLib event cycle.
        self.arm_expected_start_write(value)

        if current == value:
            self.log(
                "Victron manager /ManualStart already {}; waiting for "
                "command synchronization".format(value)
            )
            self.external_manual_adopted = bool(value)
            self.write_status()
            return True

        try:
            ok = self.dbus_set(self.manager_service, "/ManualStart", value)
        except Exception as e:
            self.log("Could not set manager /ManualStart={}: {}".format(value, e))
            self.clear_expected_start_write()
            return False

        if not ok:
            self.log("Victron manager rejected /ManualStart={}".format(value))
            self.clear_expected_start_write()
            return False

        self.external_manual_adopted = bool(value)
        self.log(
            "Adopted external generator {} into Victron manual control "
            "(/ManualStart={})".format(
                "START" if value else "STOP", value
            )
        )
        self.write_status()
        return True

    def adopt_external_start(self):
        # A physical Scheiber START is a manual start from Victron's point of
        # view. Do NOT touch our /Start path here; the manager owns that path.
        #
        # If dbus-generator is temporarily absent, protect this physical start
        # from the replacement manager's initialization /Start=0.
        if self.manager_service is None:
            self.begin_manager_recovery(
                "external Scheiber START while generator manager unavailable",
                force_manual=True,
            )
        self.set_manager_manual_start(1)

    def adopt_existing_running_generator(self):
        """Adopt a generator discovered already running after bridge startup."""
        if self.manager_service is None:
            self.startup_running_adoption_pending = True
            self.schedule_manager_discovery(immediate=False)
            self.log(
                "Generator is already running; Victron manager not available "
                "yet, startup adoption queued"
            )
            return False

        try:
            manual = int(self.dbus_get(self.manager_service, "/ManualStart"))
        except Exception:
            manual = 0

        try:
            running_by = int(
                self.dbus_get(
                    self.manager_service,
                    "/RunningByConditionCode",
                )
            )
        except Exception:
            running_by = 0

        if manual == 1:
            self.external_manual_adopted = True
            self.log(
                "Startup resync: Victron ManualStart is already active; "
                "no additional CAN command required"
            )
            return True

        # A nonzero, non-manual condition means Victron already owns the run.
        if running_by not in (0, 1):
            self.log(
                "Startup resync: Victron already owns generator run via "
                "condition code {}; not forcing ManualStart".format(running_by)
            )
            return True

        self.log(
            "Startup resync: adopting already-running physical generator "
            "into Victron manual control"
        )
        return self.set_manager_manual_start(1)

    def resync_running_generator(self, reason, settled=False):
        if not self.startup_resync_active and self.actual_state in (
            "RUNNING",
            "RUNNING_SETTLED",
        ):
            return

        self.startup_resync_active = False
        self.service["/Scheiber/StartupResyncActive"] = 0
        self.startup_charger_ac_samples = 0

        # Adopt first so the running state cannot be mistaken for an unowned
        # run by the Victron generator manager. If the manager does not exist
        # yet, arm the same recovery guard used for a manager crash so its
        # eventual initialization /Start=0 cannot stop the physical genset.
        if self.manager_service is None:
            # Owner unknown: an automatic condition may own this run.  Guard
            # it and let the replacement manager claim it; an unclaimed run is
            # adopted as manual when the guard ends.
            self.begin_manager_recovery(
                "startup resync found physical generator already running",
                force_manual=False,
            )
            self.schedule_manager_discovery(immediate=False)
        else:
            self.adopt_existing_running_generator()

        self.running_candidate_since = None
        self.pending = None
        self.pending_since = None
        self.pending_origin = None

        self.set_state(
            "RUNNING_SETTLED" if settled else "RUNNING",
            "startup resync: " + reason,
        )
        self.log(
            "STARTUP RESYNC: generator already running ({})".format(reason)
        )

    def adopt_external_stop(self):
        # Only clear ManualStart when manual start is actually active.
        # If an automatic Victron condition wants the generator running, we do
        # not silently disable that condition; Victron may legitimately restart.
        if self.manager_service is None:
            if self.external_manual_adopted:
                self.queued_manual_value = 0
                self.schedule_manager_discovery(immediate=False)
            return

        try:
            manual = int(self.dbus_get(self.manager_service, "/ManualStart"))
        except Exception as e:
            self.log("Could not read manager /ManualStart during STOP: {}".format(e))
            if self.external_manual_adopted:
                self.queued_manual_value = 0
            return

        if manual == 1 or self.external_manual_adopted:
            self.set_manager_manual_start(0)
        else:
            self.log(
                "External STOP observed while Victron ManualStart=0; "
                "actual status will update, automatic conditions are left intact"
            )

    # ------------------------------------------------------------------
    # SocketCAN
    # ------------------------------------------------------------------

    def connect_can(self):
        self.can_retry_id = None

        if self.can is not None:
            return False

        try:
            s = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)

            filters = b"".join(
                struct.pack(
                    "=II",
                    can_id | CAN_EFF_FLAG,
                    # RTR flag in the mask: accept data frames only.  Another
                    # node's remote request carries no payload and must never
                    # be decoded as telemetry or applied-source feedback.
                    CAN_EFF_MASK | CAN_EFF_FLAG | CAN_RTR_FLAG,
                )
                for can_id in CAN_FILTER_IDS
            )
            s.setsockopt(SOL_CAN_RAW, CAN_RAW_FILTER, filters)

            # Be explicit: do not receive frames transmitted by THIS raw socket.
            # This prevents our own Victron-triggered command from being mistaken
            # for a physical/external Scheiber command.
            s.setsockopt(SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 0)

            s.setblocking(False)
            s.bind((CAN_IF,))

            self.can = s
            self.set_all_connected(1)

            self.can_watch_id = GLib.io_add_watch(
                s.fileno(),
                GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP,
                self.on_can_event,
            )

            self.log(
                "SocketCAN connected to {} with {} kernel-filtered CAN IDs".format(
                    CAN_IF, len(CAN_FILTER_IDS)
                )
            )
            self.log(
                "Telemetry filters include generator AC/starter, Scheiber applied "
                "AC-source feedback, panel voltages, 6 house banks, experimental "
                "Engine Battery A/B, fresh water and 2 diesel tanks"
            )
            self.request_applied_source_state()
            self.write_status()
            return False

        except Exception as e:
            self.set_all_connected(0)
            try:
                s.close()
            except Exception:
                pass
            self.can = None
            self.log("CAN connection failed: {}; retrying in 2s".format(e))
            self.schedule_can_retry()
            self.write_status()
            return False

    def request_applied_source_state(self, verbose=True):
        """Query both panels for their current applied source.

        These are remote-transmission requests for the receive-only applied
        state IDs.  They contain no source-selection payload.  Both installed
        panels were live-verified to answer with their current
        0x01/0x02/0x04 applied-source enum.  Sent once at connect and then
        re-sent by maybe_requery_applied_source().
        """
        if self.can is None:
            return

        self.last_applied_source_query = time.monotonic()
        for can_id, label in (
            (HOUSE_PANEL_APPLIED_ID, "House"),
            (AC_PANEL_APPLIED_ID, "A/C"),
        ):
            try:
                frame = struct.pack(
                    "=IB3x8s",
                    can_id | CAN_EFF_FLAG | CAN_RTR_FLAG,
                    0,
                    b"",
                )
                self.can.send(frame)
                if verbose:
                    self.log(
                        "TX RTR applied-source state query: {} panel {:08X}".format(
                            label, can_id
                        )
                    )
            except OSError as e:
                self.log_rate_limited(
                    "applied-source query " + label,
                    "Applied-source state query failed for {} panel: {}".format(
                        label, e
                    ),
                )

    def maybe_requery_applied_source(self, now):
        """Re-send the applied-source RTR query on a schedule.

        Every APPLIED_SOURCE_QUERY_UNKNOWN_INTERVAL seconds while the House
        source is still unknown, otherwise every APPLIED_SOURCE_QUERY_INTERVAL
        seconds so a lost edge frame cannot leave a stale source forever.
        """
        if self.can is None:
            return

        house_unknown = self.house_panel_applied_source is None
        interval = (
            APPLIED_SOURCE_QUERY_UNKNOWN_INTERVAL
            if house_unknown
            else APPLIED_SOURCE_QUERY_INTERVAL
        )
        if (
            self.last_applied_source_query is not None
            and now - self.last_applied_source_query < interval
        ):
            return

        if house_unknown:
            self.applied_source_unanswered_queries += 1
            if (
                self.applied_source_unanswered_queries
                % APPLIED_SOURCE_UNANSWERED_LOG_EVERY
                == 1
            ):
                self.log(
                    "WARNING: House panel applied source still unknown; "
                    "re-sending RTR query (attempt {})".format(
                        self.applied_source_unanswered_queries
                    )
                )
        self.request_applied_source_state(verbose=False)

    def schedule_can_retry(self):
        if self.can_retry_id is None:
            self.can_retry_id = GLib.timeout_add_seconds(2, self.connect_can)

    def disconnect_can(self, reason):
        self.log("CAN disconnected: {}".format(reason))
        self.set_all_connected(0)

        if self.can is not None:
            try:
                self.can.close()
            except Exception:
                pass

        self.can = None
        self.can_watch_id = None
        self.write_status()
        self.schedule_can_retry()

    def send_can(self, can_id, data):
        if self.can is None:
            self.log("CONTROL REJECTED: CAN interface is not connected")
            return False

        now = time.monotonic()
        command = (can_id, bytes(data))

        if (
            command == self.last_tx_command
            and now - self.last_tx_time < SAME_COMMAND_GUARD
        ):
            self.log("Duplicate CAN command suppressed")
            return True

        frame = struct.pack(
            "=IB3x8s",
            can_id | CAN_EFF_FLAG,
            len(data),
            data.ljust(8, b"\x00"),
        )

        try:
            self.can.send(frame)
        except OSError as e:
            self.log("CAN TX failed: {}".format(e))
            return False

        self.last_tx_command = command
        self.last_tx_time = now
        self.log("TX {:08X}#{}".format(can_id, data.hex().upper()))
        return True

    # ------------------------------------------------------------------
    # D-Bus /Start command handling
    # ------------------------------------------------------------------

    def on_start_write(self, path, value):
        try:
            desired = int(value)
        except Exception:
            return False

        if desired not in (0, 1):
            return False

        # A replacement dbus-generator/startstop service initializes its
        # remote switch to zero. If its predecessor disappeared while the
        # physical genset was running, that zero is initialization state, not
        # a trustworthy user STOP. Suppress it until ownership is restored.
        if (
            desired == 0
            and self.manager_recovery_active
            and self.actual_state in (
                "STARTING",
                "RUNNING",
                "RUNNING_SETTLED",
            )
        ):
            self.log(
                "MANAGER RECOVERY: suppressed replacement-manager /Start=0 "
                "while physical generator is {}".format(self.actual_state)
            )
            self.write_status()
            return True

        # A /Start=0 ends a held startup START, or follows our own clearing
        # of a stale manual run.  Neither ever sent a START.
        held_start_withdrawn = False
        if desired == 0:
            self.startup_manager_manual = 0
            if self.startup_start_held_since is not None:
                held_start_withdrawn = True
                self.startup_start_held_since = None
                self.startup_start_held_reason = None
            if self.stale_manual_clear_until is not None:
                held_start_withdrawn = True
                self.stale_manual_clear_until = None

        # This is the crucial loop-prevention rule.  When a physical Scheiber
        # command is adopted via /ManualStart, dbus_generator writes the matching
        # command state to /Start.  Accept it, but DO NOT transmit CAN again.
        if self.expected_start_write_matches(desired):
            self.log(
                "Victron synchronized /Start={} after external CAN command; "
                "duplicate CAN TX suppressed".format(desired)
            )
            self.clear_expected_start_write()
            if desired == 1 and self.manager_recovery_active:
                self.complete_manager_recovery(
                    "replacement manager synchronized /Start=1"
                )
            self.write_status()
            return True

        # Physical state can also make a duplicate command unnecessary even if
        # the adoption window has expired.
        if desired == 1 and self.actual_state in (
            "STARTING",
            "RUNNING",
            "RUNNING_SETTLED",
        ):
            self.log(
                "Victron /Start=1 accepted without CAN TX because generator "
                "is already {}".format(self.actual_state)
            )
            if self.manager_recovery_active:
                self.complete_manager_recovery(
                    "replacement manager reasserted /Start=1"
                )
            return True

        if desired == 0 and self.actual_state in (
            "STOPPING",
            "STOPPED",
            "OFF_IDLE",
        ):
            self.log(
                "Victron /Start=0 accepted without CAN TX because generator "
                "is already {}".format(self.actual_state)
            )
            return True

        if desired == 1 and self.hold_carried_over_start():
            return True

        if desired == 0 and held_start_withdrawn:
            # Nothing was sent for the held request, and a run that may be
            # going on is not visible (it would be STARTING/RUNNING above).
            self.log(
                "Victron /Start=0 for a held/cleared startup run accepted "
                "without CAN TX (no START was sent)"
            )
            self.write_status()
            return True

        # Genuine Victron control request.
        if desired == 1:
            if self.deferred_stop_since is not None:
                self.log("Deferred Victron STOP dropped: Victron now requests START")
                self.deferred_stop_since = None
            self.log("Victron requested START via {}".format(SERVICE_NAME))
            if not self.send_can(GEN_CONTROL_ID, GEN_START):
                return False
            self.begin_transition("START", "victron")
            self.set_state("STARTING", "Victron /Start=1")
        else:
            self.log("Victron requested STOP via {}".format(SERVICE_NAME))
            self.send_victron_stop("Victron /Start=0")

        # VeDbusService stores the new /Start value after this returns True.
        return True

    def in_startup_period(self):
        return time.monotonic() - self.startup_resync_started < STARTUP_RESYNC_SECONDS

    def hold_carried_over_start(self):
        """Hold a /Start=1 that Victron carried over a bridge restart.

        A bridge restart (deploy, crash) does not restart dbus-generator: a run
        it still wants is written to the new bridge about a second later,
        before the physical state is known.  Sending START then would start a
        generator that is off -- e.g. a false manual run.  So during the
        startup period (the first STARTUP_RESYNC_SECONDS) such a request is
        accepted without CAN TX and decided by resolve_held_start once the
        startup resync has ended (evidence, state 00, or the window's end).
        A START the user requests after the bridge came up is not held.
        """
        if not self.in_startup_period() or self.manager_recovery_active:
            return False
        if self.manager_service is None:
            # After a Cerbo reboot the manager's first write can come before
            # discovery has matched it: decide when its state is readable.
            reason = "Victron generator manager not identified yet"
        else:
            self.refresh_manager_cache(force=True)
            manual = self.cached_manager_manual_start
            code = self.cached_manager_running_by_code
            if manual == 1 and self.startup_manager_manual == 1:
                reason = "manual run requested before this bridge started"
            elif manual != 1 and code not in (None, 0, 1):
                reason = "automatic condition {} ({})".format(
                    code, self.cached_manager_running_by
                )
            else:
                return False
        self.startup_start_held_since = time.monotonic()
        self.startup_start_held_reason = reason
        self.log(
            "STARTUP: Victron /Start=1 held without CAN TX until the generator "
            "state is known ({})".format(reason)
        )
        self.write_status()
        return True

    def victron_start_is_set(self):
        try:
            return int(self.service["/Start"]) == 1
        except Exception:
            return False

    def send_start_for_victron(self, why):
        """Send a START Victron asked for earlier (held or after a clear)."""
        self.log("STARTUP: {}: sending START".format(why))
        if self.deferred_stop_since is not None:
            self.deferred_stop_since = None
        if self.send_can(GEN_CONTROL_ID, GEN_START):
            self.begin_transition("START", "victron")
            self.set_state("STARTING", "Victron /Start=1 (held at startup)")
        else:
            self.log("WARNING: START could not be sent; Victron shows /Start=1")

    def resolve_held_start(self):
        """Decide a held startup /Start=1 once the startup resync has ended."""
        reason = self.startup_start_held_reason
        self.startup_start_held_since = None
        self.startup_start_held_reason = None

        if self.actual_state in ("STARTING", "RUNNING", "RUNNING_SETTLED"):
            self.log(
                "Held startup /Start=1: generator is {}; no CAN START "
                "needed".format(self.actual_state)
            )
            return
        if not self.victron_start_is_set():
            return

        if not self.refresh_manager_cache(force=True):
            self.log(
                "WARNING: held startup /Start=1 ({}) but the generator "
                "manager is not readable; no CAN START sent".format(reason)
            )
            self.write_status()
            return
        manual = self.cached_manager_manual_start
        code = self.cached_manager_running_by_code
        if manual == 1 and self.startup_manager_manual == 1:
            # The generator was not seen running: the manual run is stale (a
            # false adoption, or stopped while the bridge was down).  Clear it
            # instead of starting the generator.  With the House on Shore/OFF a
            # real run is invisible here; it is left alone, no STOP is sent.
            self.log(
                "STARTUP: generator not seen running ({}): clearing the stale "
                "Victron manual run (/ManualStart=0); no CAN START sent".format(
                    self.actual_state
                )
            )
            self.stale_manual_clear_until = (
                time.monotonic() + STALE_MANUAL_CLEAR_SECONDS
            )
            try:
                cleared = self.dbus_set(self.manager_service, "/ManualStart", 0)
            except Exception as e:
                # The manager may still have applied it: keep the (time-
                # limited) window so its /Start=0 sends no STOP.
                self.log("ManualStart clear: {}".format(e))
                cleared = True
            if not cleared:
                self.stale_manual_clear_until = None
                self.log(
                    "WARNING: could not clear /ManualStart; Victron shows a run "
                    "the generator is not doing -- press Stop on the Generator page"
                )
        elif manual == 1 or code not in (None, 0, 1):
            # A fresh manual request, or a live automatic condition (re-
            # evaluated every second by the manager), not a stale flag.
            self.send_start_for_victron(
                "Victron still wants the generator ({}) and it was not seen "
                "running".format(
                    "manual run" if manual == 1 else self.cached_manager_running_by
                )
            )
        else:
            self.log(
                "WARNING: held startup /Start=1 ({}) but the manager shows no "
                "run request; no CAN START sent".format(reason)
            )
        self.write_status()

    def finish_stale_manual_clear(self):
        """The manager kept /Start=1 after its manual run was cleared."""
        self.stale_manual_clear_until = None
        if not self.victron_start_is_set():
            return
        if self.actual_state in ("STARTING", "RUNNING", "RUNNING_SETTLED"):
            return
        self.refresh_manager_cache(force=True)
        self.send_start_for_victron(
            "/Start is still 1 after clearing the stale manual run, so an "
            "automatic condition ({}) wants the generator".format(
                self.cached_manager_running_by
            )
        )
        self.write_status()

    def send_victron_stop(self, reason):
        """Send a Victron-requested STOP, or keep it until CAN can send it.

        A STOP is always accepted: rejecting it would leave /Start=1 while the
        manager believes the generator is stopped, and nothing would ever send
        the STOP later.
        """
        if not self.send_can(GEN_CONTROL_ID, GEN_STOP):
            if self.deferred_stop_since is None:
                self.deferred_stop_since = time.monotonic()
                self.log(
                    "STOP could not be sent ({}); it will be sent as soon as "
                    "CAN works again".format(reason)
                )
            self.write_status()
            return False
        self.deferred_stop_since = None
        self.begin_transition("STOP", "victron")
        self.set_state("STOPPING", reason)
        return True

    def maybe_send_deferred_stop(self, now):
        if self.deferred_stop_since is None or self.can is None:
            return
        if now - self.deferred_stop_last_attempt < 2.0:
            return
        self.deferred_stop_last_attempt = now
        age = now - self.deferred_stop_since
        if age > DEFERRED_STOP_MAX_AGE:
            self.log(
                "WARNING: deferred Victron STOP dropped after {:.0f}s: CAN was "
                "down too long to know the generator's state; Victron shows "
                "/Start=0, stop the generator at the panel if it is running".format(age)
            )
            self.deferred_stop_since = None
            return
        if self.actual_state in ("STOPPING", "STOPPED", "OFF_IDLE"):
            self.log("Deferred Victron STOP dropped: generator is already {}".format(
                self.actual_state))
            self.deferred_stop_since = None
            return
        try:
            start = int(self.service["/Start"])
        except Exception:
            start = 0
        if start != 0:
            self.log("Deferred Victron STOP dropped: /Start is {} again".format(start))
            self.deferred_stop_since = None
            return
        self.log("Sending deferred Victron STOP (requested {:.0f}s ago)".format(age))
        self.send_victron_stop("deferred Victron /Start=0")

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    def begin_transition(self, kind, origin):
        self.pending = kind
        self.pending_since = time.monotonic()
        self.pending_origin = origin
        self.running_candidate_since = None
        self.write_status()

    def clear_transition(self):
        self.pending = None
        self.pending_since = None
        self.pending_origin = None
        self.running_candidate_since = None
        self.write_status()

    @staticmethod
    def status_for_state(state):
        if state in ("STOPPED", "OFF_IDLE"):
            return STATUS_STOPPED
        if state == "STARTING":
            return STATUS_STARTING
        if state in ("RUNNING", "RUNNING_SETTLED"):
            return STATUS_RUNNING
        if state == "STOPPING":
            return STATUS_STOPPING
        return None

    def set_state(self, new_state, reason):
        old_state = self.actual_state
        self.actual_state = new_state
        self.state_reason = reason

        self.service["/Scheiber/State"] = new_state
        self.service["/Scheiber/StateReason"] = reason

        status = self.status_for_state(new_state)
        if status is not None:
            self.service["/StatusCode"] = status

        # Keep generator AC voltage tied to actual generator state.  The raw
        # 0x02040898 value may represent another AC source while the genset is
        # stopped, so never leave that voltage published as genset voltage.
        self.update_genset_ac_voltage_publication()
        if new_state in ("STOPPED", "OFF_IDLE"):
            self.service["/Ac/Frequency"] = 0.0
            self.service["/Ac/L1/Frequency"] = 0.0

        if new_state in ("STOPPING", "STOPPED", "OFF_IDLE"):
            if self.manager_recovery_active:
                # Nothing left to protect, and restoring ManualStart=1 later
                # would make the replacement manager start it again.
                self.complete_manager_recovery(
                    "generator {} during manager recovery".format(new_state)
                )
            if self.queued_manual_value == 1:
                self.log("Queued /ManualStart=1 dropped: generator is {}".format(new_state))
                self.queued_manual_value = None
            self.startup_running_adoption_pending = False
        if new_state in ("STOPPED", "OFF_IDLE"):
            self.external_manual_adopted = False

        # IMPORTANT: there is intentionally NO assignment to /Start here.
        # /StatusCode is feedback; /Start is command state owned by Victron.

        if new_state != old_state:
            self.log(
                "ACTUAL GENERATOR STATE: {} -> {} ({})".format(
                    old_state, new_state, reason
                )
            )

        self.write_status()

    def confirm_running(self, reason):
        self.running_candidate_since = None
        self.pending = None
        self.pending_since = None
        self.pending_origin = None
        self.set_state("RUNNING", reason)

    def confirm_stopped(self, reason, settled=False):
        self.running_candidate_since = None
        self.pending = None
        self.pending_since = None
        self.pending_origin = None
        self.set_state("OFF_IDLE" if settled else "STOPPED", reason)

    # ------------------------------------------------------------------
    # CAN receive path
    # ------------------------------------------------------------------

    def on_can_event(self, source, condition):
        if condition & (GLib.IO_ERR | GLib.IO_HUP):
            self.disconnect_can("GLib IO error/hangup")
            return False

        try:
            while True:
                try:
                    frame = self.can.recv(16)
                except BlockingIOError:
                    break

                if len(frame) != 16:
                    continue

                try:
                    self.process_can(frame)
                except OSError:
                    raise
                except Exception as e:
                    # A decode bug must not remove this GLib watch: that would
                    # silently freeze every CAN-derived value while /Connected
                    # stays 1.
                    self.log_exception("CAN frame processing", e)

        except OSError as e:
            self.disconnect_can(str(e))
            return False

        return True

    def process_can(self, frame):
        can_id_raw, dlc, payload = struct.unpack("=IB3x8s", frame)
        if can_id_raw & CAN_RTR_FLAG:
            # Remote request from another node: its DLC is the requested
            # length and its payload is empty, so it carries no state.
            return
        can_id = can_id_raw & CAN_EFF_MASK
        data = payload[:dlc]

        # --------------------------------------------------------------
        # Generator command observed from another CAN participant.
        # CAN_RAW_RECV_OWN_MSGS=0 means this socket does not receive its
        # own transmitted commands.
        # --------------------------------------------------------------
        if can_id == GEN_CONTROL_ID and len(data) >= 1:
            command = data[0]

            if command == 0x01:
                self.log("RX external generator command 02460B88#01 (START)")
                self.begin_transition("START", "external-can")
                self.set_state("STARTING", "external Scheiber START command")
                self.adopt_external_start()

            elif command == 0x02:
                self.log("RX external generator command 02460B88#02 (STOP)")
                self.begin_transition("STOP", "external-can")
                self.set_state("STOPPING", "external Scheiber STOP command")
                self.adopt_external_stop()

            return

        # --------------------------------------------------------------
        # Scheiber generator state-machine feedback
        # --------------------------------------------------------------
        if can_id == GEN_STATE_ID and len(data) >= 1:
            code = data[0]
            self.last_state_code = code
            self.service["/Scheiber/StateCode"] = code
            self.log("RX generator state 02440B88#{:02X}".format(code))

            # Observed normal START transition.
            if code in (0x02, 0x03):
                if self.actual_state not in (
                    "RUNNING",
                    "RUNNING_SETTLED",
                    "STOPPING",
                ):
                    self.set_state(
                        "STARTING", "Scheiber state {:02X}".format(code)
                    )

            # Observed normal STOP transition.
            elif code in (0x05, 0x04):
                if self.actual_state not in ("STOPPED", "OFF_IDLE"):
                    self.set_state(
                        "STOPPING", "Scheiber state {:02X}".format(code)
                    )

            # Newly observed when a START was interrupted by STOP.
            # Treat only as a stop/abort transition; exact semantics remain
            # intentionally unnamed.
            elif code in (0x07, 0x06):
                if self.pending == "STOP" or self.actual_state in (
                    "STARTING",
                    "STOPPING",
                ):
                    self.set_state(
                        "STOPPING",
                        "Scheiber abort/stop transition {:02X}".format(code),
                    )
                else:
                    self.log(
                        "Scheiber state {:02X} observed outside known "
                        "abort/stop context; not changing state".format(code)
                    )

            # Strong settled-running candidate.  Use it as a fallback only when
            # the state machine already indicates a start/run context.  Normal
            # confirmation still comes from generator-specific nominal frequency.
            elif code == 0x01:
                if self.startup_resync_active:
                    self.resync_running_generator(
                        "Scheiber settled-running state 01",
                        settled=True,
                    )
                elif self.actual_state in (
                    "STARTING",
                    "RUNNING",
                    "RUNNING_SETTLED",
                ) or self.pending == "START":
                    self.clear_transition()
                    self.set_state(
                        "RUNNING_SETTLED",
                        "Scheiber settled-running state 01",
                    )
                    self.log("Generator reached settled RUNNING state 01")
                else:
                    self.log(
                        "State 01 observed without an established start/run "
                        "context; not promoting state"
                    )

            # Strong settled-off state.  This is especially useful after an
            # aborted start where a separate 0-Hz event may never be emitted.
            elif code == 0x00:
                if self.startup_resync_active:
                    self.startup_resync_active = False
                    self.service["/Scheiber/StartupResyncActive"] = 0
                self.clear_transition()
                self.confirm_stopped(
                    "Scheiber settled-off state 00", settled=True
                )
                self.log("Generator reached settled OFF / IDLE state 00")

            self.write_status()
            return

        # --------------------------------------------------------------
        # Scheiber source selector APPLIED feedback -- RECEIVE ONLY
        # --------------------------------------------------------------
        if can_id in (AC_PANEL_APPLIED_ID, HOUSE_PANEL_APPLIED_ID) and len(data) >= 1:
            source = int(data[0])
            label = "AC" if can_id == AC_PANEL_APPLIED_ID else "House"

            if source not in VALID_APPLIED_SOURCES:
                self.log(
                    "RX {} panel applied source ignored: invalid value "
                    "{:02X}".format(label, source)
                )
                return

            if can_id == AC_PANEL_APPLIED_ID:
                previous = self.ac_panel_applied_source
                self.ac_panel_applied_source = source
            else:
                previous = self.house_panel_applied_source
                self.house_panel_applied_source = source
                self.applied_source_unanswered_queries = 0
                if source != previous:
                    self.reset_shore_detection()
                if source != SOURCE_GENERATOR:
                    if self.running_candidate_since is not None:
                        self.log(
                            "House selector left GENERATOR: dropping the "
                            "pending nominal-frequency RUNNING confirmation"
                        )
                    self.running_candidate_since = None
                    self.startup_charger_ac_samples = 0

            # Periodic RTR re-queries return the unchanged state every minute;
            # only log real changes (and the first answer).
            if source != previous:
                self.log(
                    "RX {} panel applied source: {} ({:02X})".format(
                        label, SOURCE_NAMES[source], source
                    )
                )

            self.update_ac_sources()
            self.update_genset_ac_voltage_publication()
            self.update_shore_power_publication()
            self.write_status()
            return

        # --------------------------------------------------------------
        # Shared AC ramp transition marker (0x02140898)
        # --------------------------------------------------------------
        if can_id == AC_RAMP_MARKER_ID and len(data) >= 1:
            marker = int(data[0])
            external_source_selected = self.house_panel_applied_source in (
                SOURCE_SHORE,
                SOURCE_GENERATOR,
            )
            if marker == AC_RAMP_UP:  # 0x03
                if external_source_selected:
                    self.log(
                        "RX shared AC transition: RAMP-UP (0x03); "
                        "Mastervolt enable state unchanged while external source is selected"
                    )
                else:
                    self.mastervolt_inverter_state = 1
                    self.log("RX Mastervolt-context ramp-up: inverter enabled")
            elif marker == AC_RAMP_DOWN:  # 0x02
                if external_source_selected:
                    self.log(
                        "RX shared AC transition: RAMP-DOWN (0x02); "
                        "Mastervolt enable state unchanged while external source is selected"
                    )
                else:
                    self.mastervolt_inverter_state = 0
                    self.log("RX Mastervolt-context ramp-down: inverter disabled")
            else:
                self.log("RX AC ramp transition marker: 0x{:02X}".format(marker))

            self.update_ac_sources()
            self.update_mastervolt_inverter_publication()
            self.write_status()
            return

        # --------------------------------------------------------------
        # Scheiber AC/House panel voltage telemetry
        # --------------------------------------------------------------
        if can_id in (AC_PANEL_TELEMETRY_ID, HOUSE_PANEL_TELEMETRY_ID) and len(data) >= 6:
            voltage = float((data[4] << 8) | data[5])
            freq_status = (
                float((data[6] << 8) | data[7])
                if len(data) >= 8
                else None
            )
            now = time.monotonic()

            if can_id == AC_PANEL_TELEMETRY_ID:
                self.last_ac_panel_voltage = voltage
                self.last_ac_panel_freq_status = freq_status
                self.ac_panel_last_update = now
                self.service["/Scheiber/AcPanelVoltage"] = voltage
                self.service["/Scheiber/AcPanelFrequencyStatus"] = freq_status
            else:
                self.last_house_panel_voltage = voltage
                self.last_house_panel_freq_status = freq_status
                self.house_panel_last_update = now
                self.service["/Scheiber/HousePanelVoltage"] = voltage
                self.service["/Scheiber/HousePanelFrequencyStatus"] = freq_status

            self.update_genset_ac_voltage_publication()
            self.update_shore_power_publication()
            self.update_mastervolt_inverter_publication()
            self.update_acsystem_publication()
            return

        # --------------------------------------------------------------
        # Scheiber AC/House panel 1Hz continuous status heartbeat frames
        # --------------------------------------------------------------
        if can_id in (HOUSE_PANEL_STATUS_ID, AC_PANEL_STATUS_ID) and len(data) >= 4:
            voltage = float((data[2] << 8) | data[3])
            now = time.monotonic()

            if can_id == HOUSE_PANEL_STATUS_ID:
                self.last_house_panel_voltage = voltage
                self.house_panel_last_update = now
                if self.service:
                    self.service["/Scheiber/HousePanelVoltage"] = voltage
            else:
                self.last_ac_panel_voltage = voltage
                self.ac_panel_last_update = now
                if self.service:
                    self.service["/Scheiber/AcPanelVoltage"] = voltage

            self.update_ac_sources()
            self.update_genset_ac_voltage_publication()
            self.update_shore_power_publication()
            self.update_mastervolt_inverter_publication()
            return

        # --------------------------------------------------------------
        # Generator/AC module voltage + coarse frequency
        # --------------------------------------------------------------
        if can_id == GEN_AC_ID and len(data) >= 4:
            voltage = (data[0] << 8) | data[1]
            coarse_frequency = (data[2] << 8) | data[3]

            self.last_ac_module_voltage = float(voltage)
            self.last_ac_module_frequency = float(coarse_frequency)
            self.gen_ac_last_update = time.monotonic()
            self.service["/Scheiber/AcModuleVoltage"] = float(voltage)
            self.service["/Scheiber/AcModuleFrequency"] = float(coarse_frequency)
            self.update_genset_ac_voltage_publication()
            return

        # --------------------------------------------------------------
        # Generator starter-battery / charger telemetry
        # --------------------------------------------------------------
        if can_id == GEN_STARTER_ID and len(data) >= 2:
            raw0 = data[0] | (data[1] << 8)
            raw1 = (
                data[2] | (data[3] << 8)
                if len(data) >= 4
                else None
            )
            raw2 = (
                data[4] | (data[5] << 8)
                if len(data) >= 6
                else None
            )

            starter_voltage = raw0 * 0.1
            self.gen_starter_last_update = time.monotonic()
            if 5.0 <= starter_voltage <= 18.5:
                self.last_starter_voltage = round(starter_voltage, 2)
                self.service["/StarterVoltage"] = self.last_starter_voltage
                self.update_battery_service(
                    "generator",
                    voltage=self.last_starter_voltage,
                    raw_words=[raw0, raw1 or 0, raw2 or 0],
                )
                self.update_smart_starter_battery_alarm("generator", self.last_starter_voltage)
            else:
                # Keep obviously invalid/off values out of the native UI, but
                # retain raw words for diagnostics.
                self.last_starter_voltage = None
                self.service["/StarterVoltage"] = None
                self.update_smart_starter_battery_alarm("generator", None)
                svc = self.battery_services.get("generator")
                if svc is not None:
                    svc["/Dc/0/Voltage"] = None
                    svc["/Scheiber/RawWord0"] = int(raw0)
                    if raw1 is not None:
                        svc["/Scheiber/RawWord1"] = int(raw1)
                    if raw2 is not None:
                        svc["/Scheiber/RawWord2"] = int(raw2)

            if raw1 is not None:
                charger_current = raw1 * 0.1
                if 0.0 <= charger_current <= 200.0:
                    self.last_generator_charger_current = round(charger_current, 1)
                    self.service["/Scheiber/GeneratorChargerCurrent"] = (
                        self.last_generator_charger_current
                    )

            if raw2 is not None:
                charger_ac_voltage = raw2 * 0.1
                self.gen_charger_ac_last_update = time.monotonic()
                if 0.0 <= charger_ac_voltage <= 300.0:
                    self.last_generator_charger_ac_voltage = round(
                        charger_ac_voltage, 1
                    )
                    self.service["/Scheiber/GeneratorChargerAcVoltage"] = (
                        self.last_generator_charger_ac_voltage
                    )
                else:
                    self.last_generator_charger_ac_voltage = None
                    self.service["/Scheiber/GeneratorChargerAcVoltage"] = None

                if SHORE_PRESENT_AC_MIN <= charger_ac_voltage <= 300.0:
                    self.note_shore_evidence(
                        True, "charger AC {:.0f} V".format(charger_ac_voltage), charger_ac_voltage
                    )
                elif 0.0 <= charger_ac_voltage < SHORE_ABSENT_AC_MAX:
                    self.note_shore_evidence(
                        False, "charger AC {:.0f} V".format(charger_ac_voltage), charger_ac_voltage
                    )

                if self.startup_resync_active:
                    if (
                        STARTUP_CHARGER_AC_MIN
                        <= charger_ac_voltage
                        <= STARTUP_CHARGER_AC_MAX
                        and not self.house_bus_measures_generator()
                    ):
                        # Same House-bus charger as the frequency: on SHORE it
                        # measures shore power (field 2026-12-04, generator
                        # off), so it is no running evidence.
                        self.startup_charger_ac_samples = 0
                        self.log_house_bus_ac_ignored(
                            "charger AC {:.1f} V".format(charger_ac_voltage)
                        )
                    elif (
                        STARTUP_CHARGER_AC_MIN
                        <= charger_ac_voltage
                        <= STARTUP_CHARGER_AC_MAX
                    ):
                        self.startup_charger_ac_samples += 1
                        if (
                            self.startup_charger_ac_samples
                            >= STARTUP_CHARGER_AC_CONFIRM_SAMPLES
                        ):
                            self.resync_running_generator(
                                "generator-charger AC present on consecutive samples"
                            )
                    elif charger_ac_voltage < 20.0:
                        self.startup_charger_ac_samples = 0

                self.update_genset_ac_voltage_publication()
            return

        # --------------------------------------------------------------
        # Confirmed tank levels: fresh water, diesel 1, diesel 2
        # --------------------------------------------------------------
        if can_id == TANK_LEVEL_ID and len(data) >= 6:
            fresh = (data[0] << 8) | data[1]
            diesel1 = (data[2] << 8) | data[3]
            diesel2 = (data[4] << 8) | data[5]

            self.update_tank_service("fresh", fresh)
            self.update_tank_service("diesel1", diesel1)
            self.update_tank_service("diesel2", diesel2)
            return

        # --------------------------------------------------------------
        # Six house-bank battery sensor frames
        # --------------------------------------------------------------
        if can_id in HOUSE_KEY_BY_CAN and len(data) >= 6:
            key = HOUSE_KEY_BY_CAN[can_id]
            raw_v = data[0] | (data[1] << 8)
            raw_i = data[2] | (data[3] << 8)
            raw_temperature = data[4] | (data[5] << 8)

            voltage = raw_v * HOUSE_VOLTAGE_SCALE
            current = (raw_i - HOUSE_CURRENT_ZERO) * HOUSE_CURRENT_SCALE
            temperature = raw_temperature + HOUSE_TEMPERATURE_OFFSET_C

            voltage_out = round(voltage, 2) if 5.0 <= voltage <= 18.5 else None
            current_out = (
                round(current, 1)
                if -500.0 <= current <= 500.0
                else None
            )
            temperature_out = (
                round(temperature, 1)
                if -40.0 <= temperature <= 115.0
                else None
            )

            self.update_battery_service(
                key,
                voltage=voltage_out,
                current=current_out,
                temperature=temperature_out,
                soc=None,
                raw_words=[raw_v, raw_i, raw_temperature],
            )
            return

        # --------------------------------------------------------------
        # 60A Multi-Output Charger B1: Starboard Engine Starter Battery
        # --------------------------------------------------------------
        if can_id == CHARGER_60A_TELEMETRY_ID and len(data) >= 2:
            raw0 = data[0] | (data[1] << 8)
            raw1 = (
                data[2] | (data[3] << 8)
                if len(data) >= 4
                else None
            )
            raw2 = (
                data[4] | (data[5] << 8)
                if len(data) >= 6
                else None
            )

            voltage = raw0 * CHARGER_60A_VOLTAGE_SCALE
            voltage_out = round(voltage, 2) if 5.0 <= voltage <= 18.5 else None

            self.update_battery_service(
                "engine_starboard",
                voltage=voltage_out,
                raw_words=[raw0, raw1 or 0, raw2 or 0],
            )
            self.update_smart_starter_battery_alarm("engine_starboard", voltage_out)
            return

        # --------------------------------------------------------------
        # 60A Multi-Output Charger B3: Port Engine Starter Battery (& B2 House)
        # --------------------------------------------------------------
        if can_id == CHARGER_60A_DYNAMIC_ID and len(data) >= 4:
            raw0 = data[0] | (data[1] << 8)  # House bank on charger (B2)
            raw1 = data[2] | (data[3] << 8)  # Port starter voltage (B3)
            raw2 = (
                data[4] | (data[5] << 8)
                if len(data) >= 6
                else None
            )

            voltage_port = raw1 * CHARGER_60A_VOLTAGE_SCALE
            voltage_port_out = (
                round(voltage_port, 2)
                if 5.0 <= voltage_port <= 18.5
                else None
            )

            self.update_battery_service(
                "engine_port",
                voltage=voltage_port_out,
                raw_words=[raw0, raw1, raw2 or 0],
            )
            self.update_smart_starter_battery_alarm("engine_port", voltage_port_out)
            return

        # --------------------------------------------------------------
        # Generator-associated frequency feedback
        # --------------------------------------------------------------
        if can_id == GEN_FREQ_ID and len(data) >= 2:
            raw = data[0] | (data[1] << 8)
            frequency = raw / 10.0
            self.last_frequency = frequency
            self.service["/Ac/Frequency"] = frequency
            self.service["/Ac/L1/Frequency"] = frequency

            self.log("RX generator frequency {:.1f} Hz".format(frequency))

            if RUNNING_FREQ_MIN <= frequency <= RUNNING_FREQ_MAX:
                self.note_shore_evidence(True, "House-bus {:.1f} Hz".format(frequency))
            elif frequency < SHORE_ABSENT_HZ_MAX:
                self.note_shore_evidence(False, "House-bus {:.1f} Hz".format(frequency))

            if (
                RUNNING_FREQ_MIN <= frequency <= RUNNING_FREQ_MAX
                and not self.house_bus_measures_generator()
            ):
                # Measured on the House bus: with the selector on SHORE this is
                # shore power (field 2026-12-04, generator off).  Neither start
                # nor running evidence; state frames still are.
                if self.running_candidate_since is not None:
                    self.running_candidate_since = None
                self.log_house_bus_ac_ignored("{:.1f} Hz".format(frequency))

            elif RUNNING_FREQ_MIN <= frequency <= RUNNING_FREQ_MAX:
                if self.startup_resync_active:
                    self.resync_running_generator(
                        "generator-specific nominal frequency {:.1f} Hz".format(
                            frequency
                        )
                    )
                # If already confirmed running, this is just fresh telemetry.
                elif self.actual_state in ("RUNNING", "RUNNING_SETTLED"):
                    self.running_candidate_since = None
                elif self.running_candidate_since is None:
                    self.running_candidate_since = time.monotonic()
                    self.log(
                        "Nominal generator frequency seen; starting {:.1f}s "
                        "RUNNING confirmation delay".format(
                            RUNNING_CONFIRM_DELAY
                        )
                    )

            elif (
                frequency <= STOPPED_FREQ_MAX
                and self.house_panel_applied_source != SOURCE_GENERATOR
            ):
                # 0x005A1020 (and the 0x00501020 charger AC) is measured by a
                # charger on the House bus: it reads 0 Hz whenever the House
                # selector is not on GENERATOR, even with the engine running
                # (capture 144.5-168.9 s).  Not stop evidence; the state frames
                # (04/05 STOPPING, 00 OFF_IDLE ~60 s later) still are.
                self.log(
                    "0 Hz not treated as a stop: House selector is {}, so the "
                    "House-bus frequency cannot see the generator".format(
                        SOURCE_NAMES.get(self.house_panel_applied_source, "UNKNOWN")
                    )
                )

            elif frequency <= STOPPED_FREQ_MAX:
                if self.startup_resync_active:
                    self.startup_resync_active = False
                    self.service["/Scheiber/StartupResyncActive"] = 0
                self.confirm_stopped(
                    "generator-specific frequency {:.1f} Hz".format(frequency)
                )
                self.log("GENERATOR STOPPED CONFIRMED at {:.1f} Hz".format(frequency))

            else:
                if self.running_candidate_since is not None:
                    self.log(
                        "Frequency left nominal range before RUNNING "
                        "confirmation: {:.1f} Hz".format(frequency)
                    )
                self.running_candidate_since = None

            self.write_status()
            return

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    def timer_tick(self):
        # Always return True: an exception escaping a GLib timeout callback
        # would cancel the 100 ms timer for the rest of the process lifetime.
        try:
            self._timer_tick()
        except Exception as e:
            self.log_exception("timer tick", e)
        return True

    def _timer_tick(self):
        now = time.monotonic()

        # Own try: a persistent failure here must not skip every later
        # publication step of the tick.
        try:
            self.maybe_requery_applied_source(now)
        except Exception as e:
            self.log_exception("applied-source re-query", e)

        # Keep a numeric snapshot of ManualStart/ManualStartTimer and ownership
        # while the manager is healthy. This is what lets a timed/manual run
        # survive a dbus-generator process restart.
        self.refresh_manager_cache()

        if (
            self.manager_recovery_active
            and self.manager_service is not None
            and now >= self.manager_recovery_until
        ):
            self.finish_manager_recovery_on_timeout()

        self.maybe_send_deferred_stop(now)

        if (
            self.startup_resync_active
            and now - self.startup_resync_started >= STARTUP_RESYNC_SECONDS
        ):
            self.startup_resync_active = False
            self.service["/Scheiber/StartupResyncActive"] = 0
            self.startup_charger_ac_samples = 0
            self.log(
                "Startup resync window ended without positive running evidence"
            )
            self.write_status()

        if (
            self.startup_start_held_since is not None
            and not self.startup_resync_active
            and self.manager_service is not None
        ):
            self.resolve_held_start()
        elif (
            self.startup_start_held_since is not None
            and now - self.startup_start_held_since > 2 * STARTUP_RESYNC_SECONDS
        ):
            # No manager to ask: never send a START we cannot attribute.
            self.log("Held startup /Start=1 dropped: no generator manager")
            self.startup_start_held_since = None
            self.startup_start_held_reason = None

        if (
            self.stale_manual_clear_until is not None
            and now >= self.stale_manual_clear_until
        ):
            self.finish_stale_manual_clear()

        # Nominal-frequency confirmation hold.
        if self.running_candidate_since is not None:
            held = now - self.running_candidate_since
            if held >= RUNNING_CONFIRM_DELAY:
                total = (
                    now - self.pending_since
                    if self.pending_since is not None
                    else None
                )

                self.confirm_running(
                    "generator-specific nominal frequency confirmed"
                )

                if total is None:
                    self.log("GENERATOR RUNNING CONFIRMED")
                else:
                    self.log(
                        "GENERATOR RUNNING CONFIRMED after {:.1f}s".format(total)
                    )

        # Diagnostic-only transition timeouts.  Do not invent an opposite
        # physical state and do not send retries.  Keep the last observed state
        # until real CAN feedback arrives.
        if self.pending is not None and self.pending_since is not None:
            elapsed = now - self.pending_since

            if self.pending == "START" and elapsed >= START_CONFIRM_TIMEOUT:
                self.log(
                    "WARNING: START transition has not reached RUNNING within "
                    "{:.1f}s; keeping STARTING status and sending no retry".format(
                        START_CONFIRM_TIMEOUT
                    )
                )
                self.pending = None
                self.pending_since = None
                self.pending_origin = None
                self.running_candidate_since = None
                self.write_status()

            elif self.pending == "STOP" and elapsed >= STOP_CONFIRM_TIMEOUT:
                self.log(
                    "WARNING: STOP transition has not reached STOPPED within "
                    "{:.1f}s; keeping STOPPING status and sending no retry".format(
                        STOP_CONFIRM_TIMEOUT
                    )
                )
                self.pending = None
                self.pending_since = None
                self.pending_origin = None
                self.write_status()

        # Battery telemetry is sample-and-hold.
        #
        # Do NOT invalidate voltage, current, or temperature simply
        # because a sensor has not repeated its frame recently. Scheiber
        # battery frames can be sparse / change-driven, and blanking them
        # makes the Venus UI devices disappear and reappear.
        #
        # Fresh frames always overwrite the last published value. Tank levels
        # use the same sample-and-hold policy and are never blanked solely
        # because no new frame has arrived. Generator-specific telemetry below
        # still has its own freshness handling.

        if (
            self.gen_starter_last_update is not None
            and now - self.gen_starter_last_update > FAST_TELEMETRY_STALE_SECONDS
        ):
            self.last_starter_voltage = None
            self.service["/StarterVoltage"] = None

        # Re-evaluate preferred/fallback generator AC voltage freshness.
        self.update_genset_ac_voltage_publication()
        self.update_shore_presence(now)
        self.update_shore_power_publication()
        self.update_mastervolt_inverter_publication()
        # update_ac_sources() also refreshes the acsystem publication.  It runs
        # every tick because the effective House source depends on the
        # generator state, not only on applied-source frames.
        self.update_ac_sources()

        # Periodic starter-battery smart low-voltage alarm evaluation
        for k in ("generator", "engine_port", "engine_starboard"):
            if k in self.starter_voltages:
                self.update_smart_starter_battery_alarm(k, self.starter_voltages[k])

        # Keep status.json useful without writing it for every battery frame.
        if now - self.last_status_snapshot >= STATUS_SNAPSHOT_INTERVAL:
            self.write_status()
            self.last_status_snapshot = now

        # Expire stale adoption suppression even if no /Start write arrives.
        if (
            self.expected_start_write is not None
            and now > self.expected_start_write_until
        ):
            self.log(
                "External-command adoption window expired before matching "
                "Victron /Start write"
            )
            self.clear_expected_start_write()

        return True


def main():
    Bridge()
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
