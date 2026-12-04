#!/usr/bin/env python3
"""Scripted Scheiber panel simulator for regression-testing cerbo/bridge.py.

Runs the real Bridge class off-device: D-Bus, GLib and vedbus are replaced by
in-memory stubs, time is a virtual clock, and SocketCAN is a simulated bus.
Simulated Scheiber nodes put the panel's known frames on that bus:

  * House / A/C source panels: edge-triggered applied-source frames
    (0x02400B88 / 0x02400B90), passing through OFF on a switch as captured,
    1 Hz heartbeats, and replies to the bridge's RTR state queries.
  * Generator: state frames (0x02440B88) and change-only frequency frames
    (0x005A1020) with the start / stop / dropout timing seen in the captures.
  * Optionally a replay of a real candump capture.

With with_manager=True a small model of Victron's dbus-generator
(startstop1) drives the bridge's /Start path: ManualStart, an automatic
condition, its startup /Start=0 write, and vedbus skipping unchanged writes.
The simulated generator then obeys the bridge's START/STOP frames.

The "Victron side" view shows what Venus OS would see: the acsystem
ActiveInput, the systemcalc /Ac/ActiveIn/Source it produces (via the
Scheiber systemcalc patch: Source = Type of the active input), the genset
state, and -- when Node.js is installed -- GX Relay 2 as driven by the real
third-party house-charger Node-RED function (cerbo/node-red-house-charger-flow.json).

Usage:
    python3 scripts/scheiber_sim.py --list
    python3 scripts/scheiber_sim.py                 # run every scenario
    python3 scripts/scheiber_sim.py shore_first_query_lost --log
"""

import argparse
import importlib.util
import json
import lzma
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
BRIDGE_PATH = REPO / "cerbo" / "bridge.py"
CHARGER_FLOW_PATH = REPO / "cerbo" / "node-red-house-charger-flow.json"
CAPTURE_PATH = REPO / "data" / "raw" / "d5175281-0a41-493a-ae0d-fb84baba6d2f.log.xz"

TICK = 0.1  # bridge timer_tick period (GLib.timeout_add(100, ...))


# ----------------------------------------------------------------------
# Loading the real bridge with Venus-only modules stubbed out
# ----------------------------------------------------------------------

def _stub_modules():
    dbus = types.ModuleType("dbus")

    class _Bus:
        def __init__(self, *a, **k):
            pass

        def add_signal_receiver(self, *a, **k):
            pass

        def list_names(self):
            return []

        def get_object(self, *a, **k):
            raise Exception("no D-Bus in simulator")

        def watch_name_owner(self, *a, **k):
            pass

        @staticmethod
        def get_system(private=False):
            return _Bus()

    dbus.SystemBus = _Bus
    dbus.Bus = _Bus
    dbus.Interface = lambda *a, **k: None
    dbus.exceptions = types.SimpleNamespace(DBusException=Exception)
    mainloop = types.ModuleType("dbus.mainloop")
    mainloop_glib = types.ModuleType("dbus.mainloop.glib")
    mainloop_glib.DBusGMainLoop = lambda **k: None

    class GLib:
        IO_IN = 1
        IO_ERR = 8
        IO_HUP = 16

        @staticmethod
        def timeout_add(*a, **k):
            return 1

        @staticmethod
        def timeout_add_seconds(*a, **k):
            return 1

        @staticmethod
        def io_add_watch(*a, **k):
            return 1

        @staticmethod
        def source_remove(*a):
            pass

        @staticmethod
        def idle_add(*a, **k):
            return 1

    gi = types.ModuleType("gi")
    gi_repository = types.ModuleType("gi.repository")
    gi_repository.GLib = GLib
    gi.repository = gi_repository

    vedbus = types.ModuleType("vedbus")

    class VeDbusService(dict):
        """Path store; like real vedbus, writes are plain value updates."""

        def __init__(self, name, *a, **k):
            super().__init__()
            self.name = name

        def add_mandatory_paths(self, **k):
            self["/Connected"] = k.get("connected")

        def add_path(self, path, value=None, **k):
            self[path] = value

        def register(self):
            pass

        def __getitem__(self, key):
            return dict.get(self, key)

    vedbus.VeDbusService = VeDbusService
    return {
        "dbus": dbus,
        "dbus.mainloop": mainloop,
        "dbus.mainloop.glib": mainloop_glib,
        "gi": gi,
        "gi.repository": gi_repository,
        "vedbus": vedbus,
    }


def load_bridge_module(name="scheiber_bridge_sim"):
    """Import cerbo/bridge.py with stubs, without touching global sys.modules."""
    with mock.patch.dict(sys.modules, _stub_modules()):
        spec = importlib.util.spec_from_file_location(name, BRIDGE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    tmp = Path(tempfile.mkdtemp(prefix="scheiber-sim-"))
    module.LOGFILE = str(tmp / "bridge.log")
    module.STATUSFILE = str(tmp / "status.json")
    return module


B = load_bridge_module()


class VirtualClock:
    """Stands in for the bridge module's `time`; it only uses monotonic()."""

    def __init__(self, start=1000.0):
        self.start = start
        self.now = start

    def monotonic(self):
        return self.now

    @property
    def elapsed(self):
        return self.now - self.start

    def sleep(self, seconds):
        """The switch service paces RTR frames with short sleeps; no-op here."""


B.time = VirtualClock()


# ----------------------------------------------------------------------
# Simulated CAN bus
# ----------------------------------------------------------------------

def pack_frame(can_id, data=b"", rtr=False):
    raw = can_id | B.CAN_EFF_FLAG | (B.CAN_RTR_FLAG if rtr else 0)
    data = bytes(data)
    return struct.pack("=IB3x8s", raw, len(data), data.ljust(8, b"\0"))


def unpack_frame(frame):
    raw, dlc, payload = struct.unpack("=IB3x8s", frame)
    return raw & B.CAN_EFF_MASK, bool(raw & B.CAN_RTR_FLAG), payload[:dlc]


class SimSocket:
    """The bridge's CAN socket: recv() drains delivered frames, send() hits the bus."""

    def __init__(self, bus):
        self.bus = bus
        self.rx = []

    def recv(self, size):
        if not self.rx:
            raise BlockingIOError()
        return self.rx.pop(0)

    def send(self, frame):
        self.bus.bridge_sent(frame)
        return len(frame)

    def close(self):
        pass

    def fileno(self):
        return -1


class SimBus:
    """Delivers node frames to the bridge (kernel-filter IDs only) and the
    bridge's frames to every node.  Like CAN_RAW_RECV_OWN_MSGS=0, the bridge
    never sees its own frames."""

    def __init__(self, sim):
        self.sim = sim
        self.nodes = []
        self.socket = SimSocket(self)
        self.tx_log = []  # (time, can_id, rtr, data) sent by the bridge

    def put(self, frame):
        can_id, _rtr, _data = unpack_frame(frame)
        # Frames sent while no bridge is listening are lost, as on a real bus.
        if (
            self.sim.bridge is not None
            and self.sim.bridge.can is not None
            and can_id in B.CAN_FILTER_IDS
        ):
            self.socket.rx.append(frame)
        for node in self.nodes:
            node.on_bus_frame(frame)

    def bridge_sent(self, frame):
        can_id, rtr, data = unpack_frame(frame)
        self.tx_log.append((self.sim.t, can_id, rtr, data))
        for node in self.nodes:
            node.on_bridge_frame(can_id, rtr, data)

    def rtr_queries(self, can_id=None):
        return [
            entry for entry in self.tx_log
            if entry[2] and (can_id is None or entry[1] == can_id)
        ]


# ----------------------------------------------------------------------
# Simulated Scheiber nodes
# ----------------------------------------------------------------------

SOURCE = {
    "OFF": B.SOURCE_OFF,
    "SHORE": B.SOURCE_SHORE,
    "GENERATOR": B.SOURCE_GENERATOR,
    "INVERTER": B.SOURCE_INVERTER,
}


class Node:
    def __init__(self, sim):
        self.sim = sim

    def on_bus_frame(self, frame):
        pass

    def on_bridge_frame(self, can_id, rtr, data):
        pass


class SourcePanel(Node):
    """One Scheiber source selector (House: 0x...B88, A/C: 0x...B90).

    Frames are captured behaviour: the applied-source frame is sent only on a
    change, a switch between two sources passes through OFF for ~0.6 s, the
    1 Hz heartbeat carries constant bytes, and an RTR on the applied ID is
    answered with the current state.
    """

    def __init__(self, sim, label, applied_id, heartbeat, source="OFF"):
        super().__init__(sim)
        self.label = label
        self.applied_id = applied_id
        self.heartbeat = bytes.fromhex(heartbeat)
        self.source = SOURCE[source]
        self.answer_rtr = True
        self.ignore_rtr_until = None  # sim time; e.g. panel still booting
        self.rtr_received = 0
        self.sim.every(1.0, self._heartbeat)

    def _heartbeat(self):
        status_id = B.HOUSE_PANEL_STATUS_ID if self.label == "House" else B.AC_PANEL_STATUS_ID
        self.sim.put(status_id, self.heartbeat)

    def _emit(self):
        self.sim.put(self.applied_id, [self.source])

    def select(self, source, via_off=True):
        """Turn the selector, as an operator would."""
        target = SOURCE[source]
        if target == self.source:
            return
        if via_off and self.source != B.SOURCE_OFF and target != B.SOURCE_OFF:
            self._apply(B.SOURCE_OFF)
            self.sim.after(0.6, lambda: self._apply(target))
        else:
            self._apply(target)
        self.sim.note("{} panel -> {}".format(self.label, source))

    def _apply(self, target):
        self.source = target
        self._emit()
        if self.label == "House" and self.sim.generator is not None:
            self.sim.generator.house_changed()

    def on_bridge_frame(self, can_id, rtr, data):
        if not (rtr and can_id == self.applied_id):
            return
        self.rtr_received += 1
        if not self.answer_rtr:
            return
        if self.ignore_rtr_until is not None and self.sim.t < self.ignore_rtr_until:
            return
        self.sim.after(0.02, self._emit)


class Generator(Node):
    """Scheiber generator controller plus the House-bus charger node (0x1020).

    Captured behaviour: state frames (0x02440B88) come from the generator
    controller.  The "generator" frequency (0x005A1020, change-only) and the
    charger AC voltage in 0x00501020 (every ~1.5 s) are measured by a charger
    on the House bus, so they show whatever feeds the House bus, not the
    engine: 0 while the selector is OFF -- even with the engine running
    (capture 144.5-168.9 s) -- and shore power (about 230 V / 50 Hz) while it
    is on SHORE (field log 2026-12-04, generator off).  Only on GENERATOR do
    they measure the generator.
    """

    def __init__(self, sim, starter_v=13.0):
        super().__init__(sim)
        self.engine_hz = 0.0
        self.sent_hz = None
        self.starter_v = starter_v
        self.epoch = 0  # a new start/stop cancels the previous one's pending events
        self.running = False  # controller's intent: started and not stopped
        self.last_state = None
        self.sim.every(1.5, self._charger_frame, start=0.05)

    def _later(self, dt, fn):
        epoch = self.epoch
        self.sim.after(dt, lambda: fn() if self.epoch == epoch else None)

    def on_bridge_frame(self, can_id, rtr, data):
        """The controller obeys the bridge's 02460B88 START/STOP commands."""
        if rtr or can_id != B.GEN_CONTROL_ID or not data:
            return
        if data[:1] == B.GEN_START and not self.running:
            self.start()
        elif data[:1] == B.GEN_STOP and self.running:
            self.stop()

    @property
    def house_on_generator(self):
        return self.sim.house is not None and self.sim.house.source == B.SOURCE_GENERATOR

    @property
    def observed_hz(self):
        """Frequency on the House bus, where the charger measures it."""
        if self.house_on_generator:
            return self.engine_hz
        if self.sim.house is not None and self.sim.house.source == B.SOURCE_SHORE:
            return 50.0 if self.sim.shore_present else 0.0
        return 0.0

    def _state(self, code):
        self.last_state = code
        self.sim.put(B.GEN_STATE_ID, [code])

    def resend_state(self):
        """Node 0x0B88 re-sends its last state when shore power drops (field 2026-12-03/04)."""
        if self.last_state is not None:
            self.sim.put(B.GEN_STATE_ID, [self.last_state])

    def _send_freq(self):
        hz = self.observed_hz
        if hz == self.sent_hz:
            return
        self.sent_hz = hz
        raw = int(round(hz * 10))
        self.sim.put(B.GEN_FREQ_ID, [raw & 0xFF, raw >> 8, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])

    def _engine(self, hz):
        self.engine_hz = hz
        self._send_freq()

    def house_changed(self):
        self._send_freq()

    def _charger_frame(self):
        starter = int(round(self.starter_v * 10))
        ac = 2350 if self.observed_hz >= 47.0 else 0
        self.sim.put(B.GEN_STARTER_ID, [starter & 0xFF, starter >> 8, 0, 0, ac & 0xFF, ac >> 8, 0xFF, 0xFF])

    def report_off(self):
        """Idle generator as seen on the bus (settled OFF, 0 Hz)."""
        self.epoch += 1
        self.running = False
        self._state(0x00)
        self.sent_hz = None
        self._engine(0.0)

    def start(self, freq_delay=8.8, settled_delay=29.9):
        """Timing from the captured start: 02, 03, 50 Hz after ~9 s, 01 after ~30 s."""
        self.sim.note("generator START")
        self.epoch += 1
        self.running = True
        self._state(0x02)
        self._later(0.7, lambda: self._state(0x03))
        self._later(freq_delay, lambda: self._engine(50.0))
        self._later(settled_delay, lambda: self._state(0x01))

    def start_without_running(self):
        """A start that cranks but never reaches running speed."""
        self.sim.note("generator START (fails to run)")
        self.epoch += 1
        self.running = True
        self._state(0x02)
        self._later(0.7, lambda: self._state(0x03))

    def stop(self):
        """Captured commanded stop: 05, 04, 40 Hz, 0 Hz; settled OFF (#00) ~60 s later."""
        self.sim.note("generator STOP")
        self.epoch += 1
        self.running = False
        self._state(0x05)
        self._later(0.2, lambda: self._state(0x04))
        self._later(0.8, lambda: self._engine(40.0))
        self._later(2.3, lambda: self._engine(0.0))
        self._later(60.0, lambda: self._state(0x00))

    def dropout(self):
        """Scheiber-side shutdown seen 2026-09-02: 45 Hz, state 00, 0 Hz."""
        self.sim.note("generator DROPOUT")
        self.epoch += 1
        self.running = False
        self._engine(45.0)
        self._later(7.0, lambda: self._state(0x00))
        self._later(8.0, lambda: self._engine(0.0))


class ForeignNode(Node):
    """Some other Scheiber node that queries a panel with an RTR."""

    def send_rtr(self, can_id, dlc=1):
        frame = struct.pack(
            "=IB3x8s", can_id | B.CAN_EFF_FLAG | B.CAN_RTR_FLAG, dlc, b"\0" * 8
        )
        self.sim.bus.put(frame)
        self.sim.note("foreign RTR on {:08X} (DLC {})".format(can_id, dlc))


# ----------------------------------------------------------------------
# Victron side: generator manager (dbus-generator startstop1), optional
# ----------------------------------------------------------------------

MANAGER_NAME = "com.victronenergy.generator.startstop1"


class VictronGeneratorManager:
    """Small model of dbus-generator's startstop1 driving the genset /Start.

    It wants the generator running while ManualStart=1 or an automatic
    condition is true, and writes /Start write_delay seconds after it
    re-evaluates.  Like vedbus, writing an unchanged value is a no-op that
    never reaches the bridge's callback.  A replacement manager starts with
    ManualStart=0 and writes /Start=0 shortly after it appears.
    """

    def __init__(self, sim, write_delay=1.0):
        self.sim = sim
        self.alive = False
        self.manual = 0
        self.timer = 0
        self.code = 0  # RunningByConditionCode: 0 none, 1 manual, 2+ automatic
        self.auto = False
        self.write_delay = write_delay

    def want(self):
        return 1 if (self.manual or self.auto) else 0

    def evaluate(self):
        if not self.alive:
            return
        wanted = self.want()
        self.code = 1 if self.manual else (2 if self.auto else 0)
        self.sim.after(self.write_delay, lambda: self.write_start(wanted))

    def write_start(self, value):
        if not self.alive:
            return
        bridge = self.sim.bridge
        if bridge.service["/Start"] == value:
            return
        if bridge.on_start_write("/Start", value):
            bridge.service["/Start"] = value

    def appear(self):
        """dbus-generator (re)starts: fresh state, initial /Start=0."""
        self.alive = True
        self.manual = self.timer = self.code = 0
        self.sim.note("Victron generator manager appears")
        self.sim.after(0.2, lambda: self.write_start(0))
        self.sim.bridge.on_name_owner_changed(MANAGER_NAME, "", ":1.99")

    def disappear(self):
        self.alive = False
        self.sim.note("Victron generator manager disappears")
        self.sim.bridge.on_name_owner_changed(MANAGER_NAME, ":1.98", "")

    def get(self, path):
        if not self.alive:
            raise Exception("org.freedesktop.DBus.Error.ServiceUnknown")
        return {
            "/ManualStart": self.manual,
            "/ManualStartTimer": self.timer,
            "/RunningByConditionCode": self.code,
            "/RunningByCondition": "manual" if self.manual else ("soc" if self.auto else ""),
            "/State": self.want(),
            "/GensetService": B.SERVICE_NAME,
        }[path]

    def set(self, path, value):
        if not self.alive:
            raise Exception("org.freedesktop.DBus.Error.ServiceUnknown")
        if path == "/ManualStart":
            self.manual = int(value)
            self.sim.note("bridge sets Victron ManualStart={}".format(int(value)))
            self.evaluate()
        elif path == "/ManualStartTimer":
            self.timer = int(value)
        return True

    def gui_manual(self, value):
        """User presses manual start/stop in the Victron GUI."""
        self.sim.note("Victron GUI manual {}".format("START" if value else "STOP"))
        self.manual = int(value)
        self.evaluate()

    def set_auto(self, value):
        """An automatic condition (e.g. SoC) becomes true/false."""
        self.sim.note("Victron automatic condition {}".format("TRUE" if value else "FALSE"))
        self.auto = bool(value)
        self.evaluate()


# ----------------------------------------------------------------------
# Victron side: Node-RED house-charger function (optional, needs node)
# ----------------------------------------------------------------------

FLOW_RUNNER_PATH = REPO / "scripts" / "nodered_flow_runner.js"
CHARGER_INPUTS = {
    "soc": ("com.victronenergy.battery/277", "/Soc"),
    "override": ("com.victronenergy.system/0", "/Relay/0/State"),
    "source": ("com.victronenergy.system/0", "/Ac/ActiveIn/Source"),
    "relay2": ("com.victronenergy.system/0", "/Relay/1/State"),
}
CHARGER_OUTPUT_ID = "9a7a7c1afa8c3653"   # victron-output-relay, GX Relay 2
CHARGER_TICK_ID = "e3f70b6c2d9a4158"


class ChargerFlow:
    """Runs the whole real house-charger Node-RED flow and models GX Relay 2.

    Victron input nodes are fed like D-Bus PropertiesChanged: SoC, Relay 1
    (manual override), /Ac/ActiveIn/Source and Relay 2's own state, which
    echoes every write and every manual flick back into the flow.  The 5 s
    re-check inject node is driven by the simulation.  The victron input
    nodes' 2 s debounce is not modelled: every Source change arrives at once.
    """

    def __init__(self, clock, relay2=0, inputs=None):
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("node not installed")
        self.clock = clock
        self.proc = subprocess.Popen(
            [node, str(FLOW_RUNNER_PATH), str(CHARGER_FLOW_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.relay2 = relay2
        self.values = {}
        self.writes = []  # (time, value) written by the flow to Relay 2
        self.drop_writes = 0  # this many next writes are lost (D-Bus error)
        flow_ids = {n["id"] for n in json.loads(CHARGER_FLOW_PATH.read_text(encoding="utf-8"))}
        self.has_tick = CHARGER_TICK_ID in flow_ids
        for name, value in (inputs or []):
            self.set(name, value)

    def _event(self, event):
        event["t"] = self.clock()
        self.proc.stdin.write(json.dumps(event) + "\n")
        self.proc.stdin.flush()
        out = []
        while True:
            line = json.loads(self.proc.stdout.readline())
            if line.get("done"):
                break
            out.append(line)
        for item in out:
            if item["node"] == CHARGER_OUTPUT_ID:
                value = 1 if int(item["msg"]["payload"]) == 1 else 0
                self.writes.append((self.clock(), value))
                if self.drop_writes > 0:
                    self.drop_writes -= 1
                    continue
                self._relay(value)

    def _relay(self, value):
        if value != self.relay2:
            self.relay2 = value
            self.set("relay2", value)  # D-Bus reports the change back

    def set(self, name, value):
        """A Victron input node reports a (changed) value."""
        self.values[name] = value
        service, path = CHARGER_INPUTS[name]
        self._event({"service": service, "path": path, "value": value})

    def user_relay2(self, value):
        """Someone switches GX Relay 2 by hand."""
        self._relay(1 if value else 0)

    def tick(self):
        if self.has_tick:
            self._event({"inject": CHARGER_TICK_ID})

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)


# ----------------------------------------------------------------------
# Simulation harness
# ----------------------------------------------------------------------

class Simulation:
    def __init__(self, charger=True, soc=70.0, house="OFF", ac="OFF",
                 house_answers_rtr=True, with_panels=True, with_generator=True,
                 with_manager=False):
        self.clock = B.time
        self.clock.now = self.clock.start
        self.events = []  # (time, seq, fn)
        self._seq = 0
        self.notes = []
        self.timeline = []
        self.checks = []
        self.bus = SimBus(self)
        self.bridge_log = []
        self._last_view = None

        self.house = self.ac = self.generator = None
        if with_panels:
            self.house = SourcePanel(self, "House", B.HOUSE_PANEL_APPLIED_ID, "080B00E68C", house)
            self.house.answer_rtr = house_answers_rtr
            self.ac = SourcePanel(self, "A/C", B.AC_PANEL_APPLIED_ID, "080B006E3F", ac)
            self.bus.nodes += [self.house, self.ac]
        if with_generator:
            self.generator = Generator(self)
            self.bus.nodes.append(self.generator)
        self.foreign = ForeignNode(self)
        self.manager = VictronGeneratorManager(self) if with_manager else None

        self.charger = None
        if charger:
            try:
                self.charger = ChargerFlow(
                    lambda: self.t, inputs=[("soc", soc), ("override", 0), ("relay2", 0)]
                )
            except RuntimeError:
                self.charger = None
            else:
                self.every(5.0, lambda: self.charger.tick(), start=1.0)
        self._last_source_sent = None

        self.bridge = None
        self.shore_present = True  # shore power reaches the shore inlet

    # -- time / events -------------------------------------------------

    @property
    def t(self):
        return round(self.clock.elapsed, 3)

    def at(self, t, fn):
        self._seq += 1
        self.events.append((t, self._seq, fn))
        self.events.sort(key=lambda e: (e[0], e[1]))

    def after(self, dt, fn):
        self.at(self.t + dt, fn)

    def every(self, period, fn, start=0.0):
        def tick():
            fn()
            self.after(period, tick)
        self.at(self.t + start, tick)

    def put(self, can_id, data, rtr=False):
        self.bus.put(pack_frame(can_id, data, rtr))

    def note(self, text):
        self.notes.append((self.t, text))
        self.timeline.append((self.t, "event", text))

    # -- bridge lifecycle ----------------------------------------------

    def start_bridge(self):
        sim = self

        class SimBridge(B.Bridge):
            def log(self, msg):
                sim.bridge_log.append((sim.t, msg))

            def connect_can(self):
                # Mirror connect_can() after a successful bind.
                self.can_retry_id = None
                self.can = sim.bus.socket
                self.set_all_connected(1)
                self.request_applied_source_state()
                self.write_status()
                return False

            def setup_name_owner_watch(self, *a, **k):
                pass

            def log_victron_ac_configuration(self, *a, **k):
                pass

            def schedule_manager_discovery(self, *a, **k):
                pass

            def refresh_manager_cache(self, *a, **k):
                pass

        self.note("bridge start")
        self.bridge = SimBridge()
        if self.manager is not None:
            self._attach_manager(self.bridge)
        self._record()
        return self.bridge

    def _attach_manager(self, bridge):
        mgr = self.manager
        bridge.dbus_get = lambda name, path: mgr.get(path)
        bridge.dbus_set = lambda name, path, value: mgr.set(path, value)
        bridge.bus.list_names = lambda: [MANAGER_NAME] if mgr.alive else []
        bridge.refresh_manager_cache = types.MethodType(B.Bridge.refresh_manager_cache, bridge)

        def schedule(self_, immediate=False):
            if self_.manager_service is not None or self_.manager_discovery_id is not None:
                return
            self_.manager_discovery_id = "sim"
            self.after(0.1 if immediate else 1.0, self_.discover_manager)

        bridge.schedule_manager_discovery = types.MethodType(schedule, bridge)
        if mgr.alive:
            bridge.schedule_manager_discovery(immediate=True)

    def can_down(self):
        """The bridge's CAN interface fails (socket error)."""
        self.note("CAN interface down")
        self.bus.socket.rx.clear()
        self.bridge.disconnect_can("simulated CAN failure")

    def can_up(self):
        self.note("CAN interface back")
        self.bridge.connect_can()

    def generator_commands(self):
        """(time, 'START'/'STOP') frames the bridge sent to the generator."""
        names = {B.GEN_START: "START", B.GEN_STOP: "STOP"}
        return [
            (t, names.get(data[:1], data.hex()))
            for t, can_id, rtr, data in self.bus.tx_log
            if can_id == B.GEN_CONTROL_ID and not rtr
        ]

    def restart_bridge(self):
        self.bus.socket.rx.clear()
        return self.start_bridge()

    def cerbo_reboot(self, manager_after=10.0):
        """Clean Cerbo reboot: the bridge and dbus-generator restart; the
        replacement manager forgets ManualStart."""
        self.note("Cerbo reboot")
        if self.manager is not None and self.manager.alive:
            self.manager.disappear()
        self.restart_bridge()
        if self.manager is not None:
            self.after(manager_after, self.manager.appear)

    # -- shore power -------------------------------------------------------

    def shore_lost(self):
        """Shore power drops with the House on Shore.  Field signature
        (2026-12-03/04): House-bus frequency 0 Hz at once; the panels re-send
        their applied source at once, after ~6 s and ~16 s, and node 0x0B88
        re-sends its last generator state with the later two."""
        self.note("shore power LOST")
        self.shore_present = False
        if self.generator is not None:
            self.generator._send_freq()
        for dt, with_state in ((0.0, False), (6.0, True), (16.0, True)):
            self.after(dt, lambda w=with_state: self._power_event_frames(w))

    def _power_event_frames(self, with_state):
        for panel in (self.house, self.ac):
            if panel is not None:
                panel._emit()
        if with_state and self.generator is not None:
            self.generator.resend_state()

    def shore_back(self):
        self.note("shore power BACK")
        self.shore_present = True
        if self.generator is not None:
            self.generator._send_freq()

    def run(self, seconds):
        end = self.clock.elapsed + seconds
        while self.clock.elapsed < end - 1e-9:
            self.clock.now = round(self.clock.now + TICK, 6)
            while self.events and self.events[0][0] <= self.t + 1e-9:
                _t, _s, fn = self.events.pop(0)
                fn()
            if self.bridge is not None:
                if self.bus.socket.rx and self.bridge.can is not None:
                    self.bridge.on_can_event(None, B.GLib.IO_IN)
                self.bridge.timer_tick()
                self._record()

    # -- Victron-side view ---------------------------------------------

    def view(self):
        b = self.bridge
        acs = b.acsystem_service
        ai = acs["/Ac/ActiveIn/ActiveInput"]
        # Scheiber systemcalc patch: Source = Type of the active input.
        source = {0: acs["/Ac/In/1/Type"], 1: acs["/Ac/In/2/Type"]}.get(ai, 240)
        v = {
            "active_input": ai,
            "source": source,
            "source_text": {3: "Shore", 2: "Generator", 1: "Grid", 240: "Inverting/none"}.get(source, str(source)),
            "house_selector": {v: k for k, v in SOURCE.items()}.get(b.house_panel_applied_source),
            "generator": b.actual_state,
            "shore_connected": b.shore_service["/Connected"],
            "victron_start": b.service["/Start"],
            "shore_present": b.service["/Scheiber/ShorePower/Present"],
            "shore_alarm": b.service["/Scheiber/ShorePower/Alarm"],
            "shore_voltage": b.shore_service["/Ac/L1/Voltage"],
            # Overview Inverter/Charger tile (system state from the acsystem).
            "tile": {0: "Off", 8: "Pass-thru", 9: "Inverting"}.get(acs["/State"], str(acs["/State"])),
        }
        if self.charger is not None:
            v["charger_relay2"] = self.charger.relay2
        return v

    def _record(self):
        v = self.view()
        if self.charger is not None and v["source"] != self._last_source_sent:
            self._last_source_sent = v["source"]
            self.charger.set("source", v["source"])
            v["charger_relay2"] = self.charger.relay2
        key = tuple(sorted(v.items()))
        if not self.timeline or self._last_view != key:
            self._last_view = key
            self.timeline.append((self.t, "state", v))

    # -- Victron-side actions --------------------------------------------

    def set_override(self, on):
        """GX Relay 1 (charging override)."""
        self.note("Relay 1 override {}".format("ON" if on else "OFF"))
        if self.charger is not None:
            self.charger.set("override", 1 if on else 0)

    def flick_relay2(self, on):
        """User toggles GX Relay 2 by hand."""
        self.note("Relay 2 switched {} by hand".format("ON" if on else "OFF"))
        if self.charger is not None:
            self.charger.user_relay2(on)

    def poll_soc(self, soc):
        if self.charger is not None:
            self.charger.set("soc", soc)

    def restart_node_red(self, order=("soc", "override", "source", "relay2")):
        """Node-RED restarts: flow state is lost, Relay 2 keeps its physical state.

        The input nodes then report their current values in `order`.
        """
        self.note("Node-RED restart (inputs arrive: {})".format(", ".join(order)))
        old = self.charger
        old.close()
        values = dict(old.values, relay2=old.relay2, source=self.view()["source"])
        self.charger = ChargerFlow(lambda: self.t, relay2=old.relay2)
        for name in order:
            self.charger.set(name, values[name])
        self._last_source_sent = values["source"]

    # -- checks ----------------------------------------------------------

    def check(self, label, ok, detail=""):
        self.checks.append((self.t, label, bool(ok), detail))
        self.timeline.append((self.t, "check", (label, bool(ok), detail)))
        return ok

    def expect(self, label, **fields):
        v = self.view()
        bad = {k: (v.get(k), want) for k, want in fields.items() if v.get(k) != want}
        detail = ", ".join("{}={!r} (want {!r})".format(k, got, want) for k, (got, want) in bad.items())
        return self.check(label, not bad, detail)

    def shore_events(self):
        """LOST/RESTORED events the bridge(s) logged, in order."""
        return [msg.split(":")[0].replace("SHORE POWER ", "")
                for _t, msg in self.bridge_log if msg.startswith("SHORE POWER ")]

    def seen(self, field):
        """Every value the Victron-side view showed for `field`, in order."""
        return [v[field] for _t, kind, v in self.timeline if kind == "state"]

    @property
    def passed(self):
        return all(ok for _t, _l, ok, _d in self.checks)

    def outcome(self, name):
        """PASS / FAIL, or for a known-issue scenario XFAIL / XPASS."""
        if name in KNOWN_ISSUES:
            return "XPASS" if self.passed else "XFAIL"
        return "PASS" if self.passed else "FAIL"

    def close(self):
        if self.charger is not None:
            self.charger.close()


# ----------------------------------------------------------------------
# Capture replay
# ----------------------------------------------------------------------

_CANDUMP = re.compile(r"^\((\d+\.\d+)\)\s+\S+\s+([0-9A-Fa-f]+)#(R\d*|[0-9A-Fa-f]*)")


def load_capture(path=CAPTURE_PATH):
    opener = lzma.open if str(path).endswith(".xz") else open
    frames = []
    t0 = None
    with opener(path, "rt") as fh:
        for line in fh:
            m = _CANDUMP.match(line.strip())
            if not m:
                continue
            ts, can_id, payload = float(m.group(1)), int(m.group(2), 16), m.group(3)
            if t0 is None:
                t0 = ts
            rtr = payload.startswith("R")
            data = b"" if rtr else bytes.fromhex(payload)
            frames.append((ts - t0, can_id, rtr, data))
    return frames


def schedule_capture(sim, frames, offset=0.0):
    for t, can_id, rtr, data in frames:
        sim.at(offset + t, lambda c=can_id, d=data, r=rtr: sim.put(c, d, rtr=r))


# ----------------------------------------------------------------------
# Scenarios
# ----------------------------------------------------------------------

SCENARIOS = {}
KNOWN_ISSUES = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


def known_issue(reason):
    """Mark a scenario that documents an open bug: expected to FAIL."""
    def wrap(fn):
        KNOWN_ISSUES[fn.__name__] = reason
        return fn
    return wrap


@scenario
def shore_at_startup(sim):
    """Bridge starts while the House panel is already on Shore."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.run(1.0)
    sim.expect("Shore detected from the connect-time RTR reply", source=3, active_input=0)
    sim.run(120.0)
    sim.expect("Shore still reported after 2 min", source=3)
    queries = len(sim.bus.rtr_queries(B.HOUSE_PANEL_APPLIED_ID))
    sim.check("House re-queried about once a minute once known", 2 <= queries <= 4, "{} queries".format(queries))


@scenario
def shore_first_query_lost(sim):
    """The panel misses the connect-time RTR (still booting) -- the reported field bug."""
    sim.house.select("SHORE")
    sim.house.ignore_rtr_until = 3.0
    sim.start_bridge()
    sim.run(1.0)
    sim.expect("Source unknown while the panel has not answered", source=240)
    sim.run(6.0)
    sim.expect("Shore detected after the 5 s re-query", source=3, active_input=0)


@scenario
def panel_never_answers(sim):
    """House panel silent: keep querying every 5 s, warn without flooding the log."""
    sim.house.select("SHORE")
    sim.house.answer_rtr = False
    sim.start_bridge()
    sim.run(300.0)
    sim.expect("Source stays unknown", source=240)
    queries = len(sim.bus.rtr_queries(B.HOUSE_PANEL_APPLIED_ID))
    sim.check("Re-queried every 5 s", 55 <= queries <= 62, "{} queries".format(queries))
    warnings = [m for _t, m in sim.bridge_log if "still unknown" in m]
    sim.check("Warning logged about once a minute", 4 <= len(warnings) <= 6, "{} warnings".format(len(warnings)))
    sim.house.answer_rtr = True
    sim.run(6.0)
    sim.expect("Shore detected as soon as the panel answers", source=3)


@scenario
def foreign_rtr_keeps_shore(sim):
    """Another node queries the House panel; its empty RTR must not read as a source."""
    sim.house.select("SHORE")
    sim.house.answer_rtr = False  # isolate: no panel reply to mask the RTR
    sim.start_bridge()
    sim.house.select("OFF", via_off=False)
    sim.house.select("SHORE")
    sim.run(1.0)
    sim.expect("Shore before the foreign RTR", source=3)
    sim.foreign.send_rtr(B.HOUSE_PANEL_APPLIED_ID, dlc=1)
    sim.foreign.send_rtr(B.HOUSE_PANEL_APPLIED_ID, dlc=8)
    sim.run(1.0)
    sim.expect("Shore after the foreign RTRs", source=3, house_selector="SHORE")


@scenario
def generator_run_and_stop(sim):
    """Selector on Generator; start, run, commanded stop."""
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)  # past the 30 s startup resync window
    sim.expect("Generator idle: not the active input", source=240)
    sim.check("Generator idle state is an off state", sim.view()["generator"] in ("STOPPED", "OFF_IDLE"), sim.view()["generator"])
    sim.generator.start()
    sim.run(2.0)
    sim.expect("Cranking: not yet the active input", source=240, generator="STARTING")
    sim.run(15.0)
    sim.expect("Running: Generator active input", source=2, generator="RUNNING")
    sim.generator.stop()
    sim.run(5.0)
    sim.expect("Stopped: falls back off Generator", source=240, generator="STOPPED")


@scenario
def generator_dropout(sim):
    """Scheiber-side dropout while the selector stays on Generator (2026-09-02)."""
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.generator.start()
    sim.run(40.0)
    sim.expect("Running and settled", source=2, generator="RUNNING_SETTLED")
    sim.generator.dropout()
    sim.run(2.0)
    sim.expect("45 Hz: still generator", source=2)
    sim.run(7.0)
    sim.expect("Dropout confirmed: off Generator", source=240)
    sim.generator.start()
    sim.run(15.0)
    sim.expect("Restarted: Generator again", source=2)


@scenario
def bridge_restart_while_generator_runs(sim):
    """Bridge restarts mid-run: the running generator must not be hidden."""
    sim.house.select("GENERATOR")
    sim.generator.start()
    sim.run(40.0)  # generator settled before the bridge exists
    sim.start_bridge()
    sim.run(1.0)
    sim.expect("Generator reported right after restart", source=2)
    sim.run(60.0)
    sim.expect("Generator still reported after resync window", source=2)


@scenario
def shore_generator_switching(sim):
    """Operator switches Shore -> Generator -> Shore (each passes through OFF)."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.expect("Shore", source=3)
    sim.generator.start()
    sim.run(15.0)
    sim.house.select("GENERATOR")
    sim.run(0.3)
    sim.expect("Brief OFF during the switch", source=240)
    # The engine was started with the House on Shore, so its frequency only
    # becomes visible after the switch; RUNNING is confirmed 3 s later.
    sim.run(4.5)
    sim.expect("Generator ~3 s after the switch", source=2)
    sim.house.select("SHORE")
    sim.run(1.0)
    sim.expect("Back on Shore", source=3)


@scenario
def charger_override_on_shore(sim):
    """On Shore: Relay 1 override ON, then Relay 2 by hand -> charger stays on."""
    if sim.charger is None:
        sim.check("node not installed: charger scenario skipped", True)
        return
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.run(2.0)
    sim.flick_relay2(True)
    sim.poll_soc(70.0)
    sim.check("Without override the flow switches Relay 2 back off", sim.charger.relay2 == 0)
    sim.set_override(True)
    sim.flick_relay2(True)
    for _ in range(10):
        sim.run(5.0)
        sim.poll_soc(95.0)
    sim.expect("Override ON: Relay 2 left on by the flow", source=3, charger_relay2=1)
    sim.set_override(False)
    sim.expect("Override OFF: Relay 2 switched off", charger_relay2=0)


@scenario
def charger_auto_on_generator(sim):
    """Auto cycle runs only while the generator really feeds the House bus."""
    if sim.charger is None:
        sim.check("node not installed: charger scenario skipped", True)
        return
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.expect("Selector on Generator, engine off: no charging", source=240, charger_relay2=0)
    sim.generator.start()
    sim.run(15.0)
    sim.expect("Generator running, SoC 70%: auto charging", source=2, charger_relay2=1)
    sim.generator.dropout()
    sim.run(10.0)
    sim.expect("Dropout: auto charging stops", source=240, charger_relay2=0)


def _no_charger(sim):
    if sim.charger is None:
        sim.check("node not installed: charger scenario skipped", True)
        return True
    return False


def _auto_cycle_running(sim, soc=70.0):
    """Generator running on the House bus, automatic charger cycle ON."""
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.poll_soc(soc)
    sim.generator.start()
    sim.run(40.0)
    sim.expect("Automatic cycle running", source=2, charger_relay2=1)


@scenario
def charger_node_red_restart_keeps_manual_charging(sim):
    """Node-RED restarts while charging by hand on Shore: Relay 2 is not switched off."""
    if _no_charger(sim):
        return
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.run(2.0)
    sim.set_override(True)
    sim.flick_relay2(True)
    sim.run(10.0)
    for order in (("soc", "source", "override", "relay2"), ("relay2", "soc", "source", "override")):
        writes = len(sim.charger.writes)
        sim.restart_node_red(order)
        sim.run(20.0)
        sim.check("Restart ({}) wrote nothing to Relay 2".format(order[-1] + " last"),
                  len(sim.charger.writes) == writes == 0, str(sim.charger.writes))
        sim.expect("Still charging", source=3, charger_relay2=1)


@scenario
def charger_node_red_restart_during_auto_cycle(sim):
    """Node-RED restarts mid automatic cycle (SoC 85%): the cycle continues to 92%."""
    if _no_charger(sim):
        return
    _auto_cycle_running(sim)
    sim.poll_soc(85.0)
    sim.restart_node_red(("soc", "source", "override", "relay2"))
    sim.run(20.0)
    sim.expect("Cycle continues after the restart", source=2, charger_relay2=1)
    sim.poll_soc(92.5)
    sim.expect("Cycle ends at 92%", charger_relay2=0)


@scenario
def charger_node_red_restart_without_generator(sim):
    """Node-RED restarts with Relay 2 ON, override OFF and no generator: switched off."""
    if _no_charger(sim):
        return
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.run(2.0)
    sim.set_override(True)
    sim.flick_relay2(True)
    sim.run(5.0)
    sim.set_override(False)
    sim.run(1.0)
    sim.flick_relay2(True)  # someone forces it on with the override OFF
    sim.restart_node_red(("relay2", "override", "soc", "source"))
    sim.run(5.0)
    sim.expect("Automatic state applied once inputs are known", source=3, charger_relay2=0)


@scenario
def charger_override_during_auto_cycle_generator_stops(sim):
    """Override switched ON mid automatic cycle; the generator then stops: charger off."""
    if _no_charger(sim):
        return
    _auto_cycle_running(sim)
    sim.set_override(True)
    sim.run(10.0)
    sim.expect("Override ON: cycle keeps running", charger_relay2=1)
    sim.generator.dropout()
    sim.run(9.0)
    sim.expect("Generator gone, still within the 10 s hold", source=240, charger_relay2=1)
    sim.run(15.0)  # 10 s hold, checked on the 5 s tick
    sim.expect("Charger not left running from the inverter", source=240, charger_relay2=0)


@scenario
def charger_override_during_auto_cycle_then_shore(sim):
    """Override ON mid automatic cycle, House moved to Shore: charging continues for the user."""
    if _no_charger(sim):
        return
    _auto_cycle_running(sim)
    sim.set_override(True)
    sim.run(5.0)
    sim.house.select("SHORE")  # passes through OFF for 0.6 s
    sim.run(60.0)
    sim.expect("On Shore: Relay 2 handed to the user, still ON", source=3, charger_relay2=1)
    sim.house.select("OFF")
    sim.run(60.0)
    sim.expect("User owns it now: flow leaves it alone", charger_relay2=1)


@scenario
def charger_override_user_takes_over(sim):
    """Override ON mid cycle; user flicks Relay 2 off and on: generator stop leaves it on."""
    if _no_charger(sim):
        return
    _auto_cycle_running(sim)
    sim.set_override(True)
    sim.flick_relay2(False)
    sim.flick_relay2(True)
    sim.generator.dropout()
    sim.run(60.0)
    sim.expect("User-owned relay stays on", source=240, charger_relay2=1)


@scenario
def charger_lost_off_write_is_retried(sim):
    """Override ON mid cycle, generator stops, the first Relay 2 OFF write is lost."""
    if _no_charger(sim):
        return
    _auto_cycle_running(sim)
    sim.set_override(True)
    sim.run(5.0)
    sim.charger.drop_writes = 1
    sim.generator.dropout()
    sim.run(20.0)
    sim.check("First OFF write lost: Relay 2 still ON", sim.charger.relay2 == 1, str(sim.charger.writes))
    sim.run(15.0)
    sim.expect("OFF repeated until Relay 2 reports it", source=240, charger_relay2=0)
    writes = len(sim.charger.writes)
    sim.flick_relay2(True)
    sim.run(60.0)
    sim.check("Then the relay is the user's: no further writes",
              len(sim.charger.writes) == writes and sim.charger.relay2 == 1, str(sim.charger.writes))


@scenario
def charger_invalid_inputs_are_not_zero(sim):
    """Charging by hand on Shore; Relay 1, SoC and source briefly read empty (systemcalc restart)."""
    if _no_charger(sim):
        return
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.run(2.0)
    sim.set_override(True)
    sim.flick_relay2(True)
    sim.run(10.0)
    writes = len(sim.charger.writes)
    for name in ("override", "soc", "source", "relay2"):
        value = sim.charger.values.get(name)
        sim.charger.set(name, None)
        sim.run(5.0)
        sim.charger.set(name, value if name != "relay2" else 1)
        sim.run(5.0)
    sim.check("Empty values wrote nothing to Relay 2",
              len(sim.charger.writes) == writes, str(sim.charger.writes))
    sim.expect("Still charging", source=3, charger_relay2=1)


@scenario
def failed_start(sim):
    """Selector on Generator; the generator cranks but never runs."""
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.generator.start_without_running()
    sim.run(60.0)  # past START_CONFIRM_TIMEOUT
    sim.expect("Never reported as the active input", source=240)


@scenario
def reboot_with_generator_off(sim):
    """Cerbo reboots with the selector left on Generator and the generator off.

    Generator frames are sparse: nothing tells the bridge the engine is off.
    """
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.run(5.0)
    sim.expect("Selector trusted during the 30 s resync window", source=2, generator="UNKNOWN")
    sim.run(30.0)
    sim.expect("No running evidence after resync: not Generator", source=240)


@scenario
def house_leaves_running_generator(sim):
    """Generator running; House switched to Shore and back (capture 144-170 s).

    The House-bus frequency reads 0 Hz while the House is on Shore; that must
    not be taken as the engine stopping.
    """
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.generator.start()
    sim.run(40.0)
    sim.expect("Running on Generator", source=2, generator="RUNNING_SETTLED")
    sim.house.select("SHORE")
    sim.run(5.0)
    sim.expect("On Shore", source=3)
    sim.expect("Engine still running while House is on Shore", generator="RUNNING_SETTLED")
    sim.house.select("GENERATOR")
    sim.run(1.0)
    sim.expect("Back on Generator at once (no re-confirmation)", source=2, generator="RUNNING_SETTLED")


@scenario
def stop_while_house_on_shore(sim):
    """Generator stopped while the House is on Shore: state frames decide."""
    sim.house.select("GENERATOR")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.generator.start()
    sim.run(40.0)
    sim.house.select("SHORE")
    sim.run(5.0)
    sim.generator.stop()
    sim.run(5.0)
    sim.expect("Stopping (0 Hz is not visible from the House bus)", source=3, generator="STOPPING")
    sim.run(60.0)
    sim.expect("Settled off after the controller's #00", source=3, generator="OFF_IDLE")


@scenario
def capture_replay(sim):
    """Replay the real 229 s capture (generator start, A/C and House switching, stop).

    Passive replay: no simulated panel answers the bridge's RTR queries.
    """
    if not CAPTURE_PATH.exists():
        sim.check("capture missing: replay skipped", True)
        return
    schedule_capture(sim, load_capture())
    sim.start_bridge()
    sim.run(140.0)
    sim.expect("House selector unknown until its first frame", house_selector=None, source=240)
    sim.run(16.0)  # 156 s: House OFF at 144.5, House-bus frequency 0 Hz at 145.5
    sim.expect("House OFF", house_selector="OFF", source=240)
    sim.expect("Engine still running (no stop frames)", generator="RUNNING_SETTLED")
    sim.run(4.0)  # 160 s: House SHORE at 156.9
    sim.expect("House on Shore", source=3)
    sim.run(7.0)  # 167 s: House GENERATOR at 166.1
    sim.expect("House on Generator at once", source=2, house_selector="GENERATOR")
    sim.run(18.0)  # 185 s: STOP at 177.4, 0 Hz at 179.7
    sim.expect("Generator stopped", source=240, generator="STOPPED")


# ----------------------------------------------------------------------
# Generator control through the Victron generator manager
# ----------------------------------------------------------------------

def _running_with_manager(sim, how="manual"):
    """House on Generator, manager present, generator started via Victron."""
    sim.house.select("GENERATOR")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    if how == "manual":
        sim.manager.gui_manual(1)
    else:
        sim.manager.set_auto(True)
    sim.run(45.0)


@scenario
def manager_slow_restart_keeps_manual_run(sim):
    """Manual run; dbus-generator is gone 35 s (longer than the 30 s guard)."""
    _running_with_manager(sim, "manual")
    sim.expect("Running, manual", generator="RUNNING_SETTLED", victron_start=1)
    sim.manager.disappear()
    sim.run(35.0)
    sim.manager.appear()
    sim.run(40.0)
    sim.check("No STOP sent", sim.generator_commands() == [(36.0, "START")],
              str(sim.generator_commands()))
    sim.check("Manual ownership restored", sim.manager.manual == 1)
    sim.expect("Still running", generator="RUNNING_SETTLED", victron_start=1)


@scenario
def gui_stop_clears_adopted_manual_run(sim):
    """Panel START, Victron GUI stop, later an automatic run survives a manager restart."""
    sim.house.select("GENERATOR")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.put(B.GEN_CONTROL_ID, B.GEN_START)  # START pressed on the Scheiber panel
    sim.generator.start()
    sim.run(40.0)
    sim.check("Panel START adopted as Victron manual run", sim.manager.manual == 1)
    sim.manager.gui_manual(0)
    sim.run(70.0)
    sim.expect("Stopped from the GUI", generator="OFF_IDLE")
    sim.manager.set_auto(True)
    sim.run(45.0)
    sim.manager.disappear()
    sim.run(3.0)
    sim.manager.appear()
    sim.manager.auto = True
    sim.manager.evaluate()
    sim.run(10.0)
    sim.check("Automatic run not turned into a manual one", sim.manager.manual == 0)
    sim.manager.set_auto(False)
    sim.run(10.0)
    sim.expect("Condition over: generator stopped", generator="STOPPED", victron_start=0)


@scenario
def panel_stop_during_manager_restart(sim):
    """Panel STOP while dbus-generator restarts: nothing restarts the generator."""
    _running_with_manager(sim, "manual")
    sim.manager.write_delay = 12.0  # slow replacement manager
    sim.manager.disappear()
    sim.run(2.0)
    sim.put(B.GEN_CONTROL_ID, B.GEN_STOP)  # STOP pressed on the Scheiber panel
    sim.generator.stop()
    sim.run(6.0)
    sim.manager.appear()
    sim.run(70.0)
    sim.check("No START sent after the panel STOP",
              [c for t, c in sim.generator_commands() if t > 80.0] == [],
              str(sim.generator_commands()))
    sim.check("Manual run not restored", sim.manager.manual == 0)
    sim.expect("Generator off", generator="OFF_IDLE", victron_start=0)


@scenario
def auto_run_ends_during_manager_restart(sim):
    """Automatic run; its condition ends while dbus-generator restarts.

    The replacement manager's /Start=0 cannot be told apart from its
    initialisation value, so no STOP is invented: the unclaimed run is
    adopted as a manual run that the GUI can stop.
    """
    _running_with_manager(sim, "auto")
    sim.manager.disappear()
    sim.run(3.0)
    sim.manager.auto = False
    sim.manager.appear()
    sim.run(1.0)
    sim.manager.evaluate()
    sim.run(5.0)
    sim.expect("Init /Start=0 suppressed: still running", generator="RUNNING_SETTLED")
    sim.run(32.0)
    sim.check("No STOP invented", [c for t, c in sim.generator_commands()] == ["START"],
              str(sim.generator_commands()))
    sim.check("Unclaimed run adopted as manual", sim.manager.manual == 1)
    sim.expect("Running, /Start=1", generator="RUNNING_SETTLED", victron_start=1)
    sim.manager.gui_manual(0)
    sim.run(5.0)
    sim.expect("One GUI tap stops it", generator="STOPPED", victron_start=0)


@scenario
def slow_auto_reclaim_after_manager_restart(sim):
    """Replacement manager re-claims an automatic run only after 40 s: no STOP/START cycle."""
    _running_with_manager(sim, "auto")
    sim.manager.disappear()
    sim.run(3.0)
    sim.manager.appear()
    sim.run(1.0)
    sim.manager.write_delay = 40.0
    sim.manager.evaluate()
    sim.run(60.0)
    sim.check("Only the original START was sent", [c for t, c in sim.generator_commands()] == ["START"],
              str(sim.generator_commands()))
    sim.expect("Still running, /Start=1", generator="RUNNING_SETTLED", victron_start=1)


@scenario
def manager_flaps_during_startup_guard(sim):
    """Cerbo reboot mid-run; the manager appears, vanishes 2 s, returns: run still adopted."""
    sim.house.select("GENERATOR")
    sim.generator.engine_hz = 50.0
    sim.generator.running = True
    sim.start_bridge()
    sim.generator.sent_hz = None
    sim.generator._send_freq()
    sim.run(10.0)
    sim.manager.appear()
    sim.run(5.0)
    sim.manager.disappear()
    sim.run(2.0)
    sim.manager.appear()
    sim.run(40.0)
    sim.check("Adopted as a Victron manual run", sim.manager.manual == 1)
    sim.expect("Running, /Start=1", generator="RUNNING", victron_start=1)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def reboot_during_automatic_run(sim):
    """Cerbo reboot during an automatic run: the bridge resyncs before the manager exists."""
    sim.house.select("GENERATOR")
    sim.generator.engine_hz = 50.0
    sim.generator.running = True
    sim.start_bridge()
    sim.generator.sent_hz = None
    sim.generator._send_freq()
    sim.run(10.0)
    sim.manager.auto = True
    sim.manager.appear()
    sim.manager.evaluate()
    sim.run(40.0)
    sim.check("Run left to the automatic condition", sim.manager.manual == 0 and sim.manager.code == 2)
    sim.manager.set_auto(False)
    sim.run(10.0)
    sim.expect("Condition over: generator stopped", generator="STOPPED", victron_start=0)


@scenario
def reboot_with_unclaimed_run_adopts_manual(sim):
    """Cerbo reboot while a panel-started run continues: adopted as manual after the guard."""
    sim.house.select("GENERATOR")
    sim.generator.engine_hz = 50.0
    sim.generator.running = True
    sim.start_bridge()
    sim.generator.sent_hz = None
    sim.generator._send_freq()
    sim.run(10.0)
    sim.manager.appear()
    sim.run(10.0)
    sim.expect("Init /Start=0 suppressed", generator="RUNNING")
    sim.run(30.0)
    sim.check("Adopted as a Victron manual run", sim.manager.manual == 1)
    sim.expect("Still running, /Start=1", generator="RUNNING", victron_start=1)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def reboot_on_shore_with_generator_off(sim):
    """Cerbo restart on Shore, generator off: shore AC on the House-bus charger is not a running generator (field 2026-12-04)."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(10.0)
    sim.manager.appear()
    sim.run(60.0)
    sim.check("Not adopted as a Victron manual run", sim.manager.manual == 0)
    sim.expect("Generator off, source Shore", source=3, generator="OFF_IDLE", victron_start=0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def reboot_on_shore_before_generator_state(sim):
    """Cerbo restart on Shore; only House-bus frequency and charger AC arrive before any generator state frame."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.sent_hz = None
    sim.generator._send_freq()
    sim.run(10.0)
    sim.manager.appear()
    sim.run(60.0)
    sim.check("Not adopted as a Victron manual run", sim.manager.manual == 0)
    sim.check("Generator not RUNNING", sim.view()["generator"] not in ("RUNNING", "RUNNING_SETTLED"),
              sim.view()["generator"])
    sim.expect("Source Shore, /Start=0", source=3, victron_start=0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def shore_selected_with_generator_off(sim):
    """House OFF -> SHORE with the generator off: 50 Hz shore frequency does not confirm a generator run."""
    sim.house.select("OFF")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(40.0)
    sim.house.select("SHORE")
    sim.run(30.0)
    sim.expect("Generator stays off on Shore", source=3, generator="OFF_IDLE", victron_start=0)
    sim.house.select("OFF")
    sim.run(5.0)
    sim.house.select("SHORE")
    sim.run(30.0)
    sim.expect("Still off after a second SHORE selection", generator="OFF_IDLE", victron_start=0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def victron_start_with_house_on_shore(sim):
    """GUI start while the House is on Shore: confirmed from state 01, not from the shore 50 Hz."""
    sim.house.select("SHORE")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.manager.gui_manual(1)
    sim.run(12.0)
    sim.expect("Starting (no frequency evidence on Shore)", generator="STARTING", victron_start=1, source=3)
    sim.run(30.0)
    sim.expect("Settled running from state 01", generator="RUNNING_SETTLED", victron_start=1, source=3)
    sim.house.select("GENERATOR")
    sim.run(10.0)
    sim.expect("House moved to Generator", generator="RUNNING_SETTLED", source=2)
    sim.manager.gui_manual(0)
    sim.run(70.0)
    sim.expect("Stopped from the GUI", generator="OFF_IDLE", victron_start=0)
    sim.check("One START and one STOP sent",
              [c for t, c in sim.generator_commands()] == ["START", "STOP"],
              str(sim.generator_commands()))


@scenario
def panel_start_with_house_on_shore(sim):
    """Panel START with the House on Shore (run feeds only the A/C panel): adopted from the state frames."""
    sim.house.select("SHORE")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(35.0)
    sim.put(B.GEN_CONTROL_ID, B.GEN_START)  # START pressed on the Scheiber panel
    sim.generator.start()
    sim.run(40.0)
    sim.check("Panel START adopted as Victron manual run", sim.manager.manual == 1)
    sim.expect("Settled running, source still Shore", generator="RUNNING_SETTLED", victron_start=1, source=3)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


def _bridge_restart_with_manager_wanting_run(sim, house, running, auto=False, state_frame=True):
    """Bridge-only restart (deploy, crash): dbus-generator keeps running and
    still wants a run, so it writes /Start=1 to the new bridge ~1 s later."""
    sim.house.select(house)
    sim.manager.alive = True
    if auto:
        sim.manager.auto = True
    else:
        sim.manager.manual = 1
    sim.manager.code = 2 if auto else 1
    if running:
        sim.generator.engine_hz = 50.0
        sim.generator.running = True
    sim.start_bridge()
    if running:
        sim.generator.sent_hz = None
        sim.generator._send_freq()
    elif state_frame:
        sim.generator.report_off()
    sim.manager.evaluate()


@scenario
def bridge_restart_running_on_generator_sends_nothing(sim):
    """Bridge restart, manual run continues, House on Generator: recognised from the charger AC, no START."""
    _bridge_restart_with_manager_wanting_run(sim, "GENERATOR", running=True)
    sim.run(60.0)
    sim.expect("Running, /Start=1", generator="RUNNING", victron_start=1, source=2)
    sim.check("Manual run kept", sim.manager.manual == 1)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))


@scenario
def bridge_restart_stale_manual_run_is_cleared(sim):
    """Bridge restart with a stale manual run (generator off, state 00 seen): no START, ManualStart cleared."""
    _bridge_restart_with_manager_wanting_run(sim, "SHORE", running=False)
    sim.run(60.0)
    sim.check("Stale manual run cleared", sim.manager.manual == 0)
    sim.expect("Generator off, /Start=0", generator="OFF_IDLE", victron_start=0, source=3)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))
    sim.check("Generator still off", not sim.generator.running)


@scenario
def bridge_restart_stale_manual_run_without_state_frame(sim):
    """As above but nothing at all arrives from the generator (state frames are change-only)."""
    _bridge_restart_with_manager_wanting_run(sim, "SHORE", running=False, state_frame=False)
    sim.run(20.0)
    sim.check("START held during the resync window", sim.generator_commands() == [], str(sim.generator_commands()))
    sim.run(40.0)
    sim.check("Stale manual run cleared after the window", sim.manager.manual == 0)
    sim.expect("/Start=0", victron_start=0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))
    sim.check("Generator still off", not sim.generator.running)


@scenario
def bridge_restart_running_on_shore_is_left_alone(sim):
    """Bridge restart during a real run with the House on Shore: invisible, so no START and no STOP."""
    _bridge_restart_with_manager_wanting_run(sim, "SHORE", running=True)
    sim.run(60.0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))
    sim.check("Generator keeps running", sim.generator.running)
    sim.check("Victron manual run cleared (run not visible)", sim.manager.manual == 0)


@scenario
def bridge_restart_automatic_condition_starts_after_hold(sim):
    """Bridge restart while an automatic condition wants a run and the generator is off: START once the state is known."""
    _bridge_restart_with_manager_wanting_run(sim, "GENERATOR", running=False, auto=True)
    sim.run(60.0)
    sim.check("One START sent", [c for t, c in sim.generator_commands()] == ["START"], str(sim.generator_commands()))
    sim.expect("Running for the condition", generator="RUNNING_SETTLED", victron_start=1)


@scenario
def bridge_restart_stale_manual_plus_automatic_condition(sim):
    """Stale manual run and a live automatic condition, generator off: manual cleared, condition started; its STOP later still goes out."""
    _bridge_restart_with_manager_wanting_run(sim, "GENERATOR", running=False, state_frame=False)
    sim.manager.auto = True
    sim.run(32.0)
    sim.check("Manual run cleared, no START yet", sim.manager.manual == 0 and sim.generator_commands() == [],
              str(sim.generator_commands()))
    sim.run(40.0)
    sim.check("Condition served: one START", [c for t, c in sim.generator_commands()] == ["START"],
              str(sim.generator_commands()))
    sim.manager.set_auto(False)
    sim.run(10.0)
    sim.check("Condition over: STOP sent", [c for t, c in sim.generator_commands()] == ["START", "STOP"],
              str(sim.generator_commands()))


@scenario
def bridge_restart_user_stop_then_start_in_hold(sim):
    """Stale manual run held; the user presses Stop, then Start, within 30 s: the new Start is sent at once."""
    _bridge_restart_with_manager_wanting_run(sim, "GENERATOR", running=False, state_frame=False)
    sim.run(5.0)
    sim.manager.gui_manual(0)
    sim.run(5.0)
    sim.check("Withdrawn hold sends nothing", sim.generator_commands() == [], str(sim.generator_commands()))
    sim.manager.gui_manual(1)
    sim.run(2.0)
    sim.check("Fresh START sent at once", [c for t, c in sim.generator_commands()] == ["START"],
              str(sim.generator_commands()))
    sim.run(40.0)
    sim.expect("Running", generator="RUNNING_SETTLED", victron_start=1)
    sim.check("Manual run kept", sim.manager.manual == 1)


@scenario
def user_start_shortly_after_bridge_restart(sim):
    """GUI start 5 s after a bridge restart (no run wanted before): sent at once, not held."""
    sim.house.select("GENERATOR")
    sim.manager.alive = True
    sim.start_bridge()
    sim.run(5.0)
    sim.manager.gui_manual(1)
    sim.run(2.0)
    sim.check("START sent at once", [c for t, c in sim.generator_commands()] == ["START"], str(sim.generator_commands()))
    sim.run(40.0)
    sim.expect("Running", generator="RUNNING_SETTLED", victron_start=1)


@scenario
def stop_while_can_down(sim):
    """Victron STOP while the CAN interface is down is sent once CAN is back."""
    _running_with_manager(sim, "manual")
    sim.can_down()
    sim.run(1.0)
    sim.manager.gui_manual(0)
    sim.run(5.0)
    sim.check("STOP accepted (/Start=0) though CAN is down", sim.view()["victron_start"] == 0)
    sim.run(20.0)
    sim.can_up()
    sim.run(5.0)
    sim.check("Deferred STOP sent after reconnect",
              [c for t, c in sim.generator_commands()] == ["START", "STOP"],
              str(sim.generator_commands()))
    sim.run(70.0)
    sim.expect("Generator off", generator="OFF_IDLE", victron_start=0)


@scenario
def stale_deferred_stop_is_dropped(sim):
    """STOP while CAN is down for 10 min; the run restarted at the panel is not killed."""
    _running_with_manager(sim, "manual")
    sim.can_down()
    sim.run(1.0)
    sim.manager.gui_manual(0)
    sim.run(600.0)  # meanwhile: stopped and restarted at the Scheiber panel (unseen)
    sim.can_up()
    sim.run(10.0)
    sim.check("Old STOP not sent after the long outage",
              [c for t, c in sim.generator_commands()] == ["START"],
              str(sim.generator_commands()))
    sim.check("Warning logged", any("deferred Victron STOP dropped" in m for t, m in sim.bridge_log))


# ----------------------------------------------------------------------
# Runner / CLI
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# Field replays: bridge/manager logs 2026-12-03/04 (cerbo-logs/, UTC).
# Bridge 5.10.4 was installed; its House-bus frequency lines are shore power.
# Quiet gaps are shortened; outage and run durations are as logged.
# ----------------------------------------------------------------------

RUNNING_STATES = {"STARTING", "RUNNING", "RUNNING_SETTLED"}


@scenario
def field_20261203_shore_outages_generator_off(sim):
    """2026-12-03 15:56-21:57: five shore outages and two clean Cerbo reboots (16:53 on
    shore, 17:41 inside the 35-min outage), generator off.  5.10.4 confirmed RUNNING at
    every shore return and adopted a Victron manual run at 16:53."""
    sim.house.select("SHORE")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(40.0)
    for down, gap in ((5 * 60 + 9, 6 * 60 + 27), (4 * 60 + 23, 5 * 60)):  # 15:56, 16:07
        sim.shore_lost()
        sim.run(down)
        sim.shore_back()
        sim.run(gap)
    sim.cerbo_reboot()  # 16:53:20, shore present
    sim.run(5 * 60)
    sim.check("16:53 reboot on shore: no Victron manual run", sim.manager.manual == 0)
    sim.shore_lost()  # 17:23:05
    sim.run(18 * 60 + 11)
    sim.cerbo_reboot()  # 17:41:16, inside the outage
    sim.run(17 * 60 + 9)
    sim.shore_back()  # 17:58:25
    sim.run(5 * 60)
    sim.shore_lost()  # 21:42:49
    sim.run(2 * 60 + 27)
    sim.shore_back()  # 21:45:16
    sim.run(60.0)
    sim.ac.select("SHORE")  # 21:56:56
    sim.run(60.0)
    states = set(sim.seen("generator"))
    sim.check("Generator never shown starting or running", not states & RUNNING_STATES, str(sorted(states)))
    sim.check("Victron never asked for a run", 1 not in sim.seen("victron_start"))
    sim.check("No Victron manual run", sim.manager.manual == 0)
    sim.expect("Ends on Shore, generator off", source=3, generator="OFF_IDLE", victron_start=0)
    sim.check("No CAN command sent", sim.generator_commands() == [], str(sim.generator_commands()))
    # Four outages over 60 s; the 17:41 reboot inside the long one reports it
    # again from the new bridge.
    sim.check("Shore loss reported for every outage",
              sim.shore_events() == ["LOST", "RESTORED", "LOST", "RESTORED", "LOST", "LOST",
                                     "RESTORED", "LOST", "RESTORED"], str(sim.shore_events()))
    sim.expect("Shore present again", shore_present=1, shore_alarm=0)


def _field_panel_run(sim, label, start_states, run_for, stop_states):
    """A run started and stopped at the Scheiber panel, with the logged state timing."""
    gen = sim.generator
    t0 = sim.t
    sim.note("{}: START pressed on the Scheiber panel".format(label))
    sim.put(B.GEN_CONTROL_ID, B.GEN_START)
    gen.epoch += 1
    gen.running = True
    for dt, code in start_states:
        sim.at(t0 + dt, lambda c=code: gen._state(c))
    sim.at(t0 + 9.0, lambda: gen._engine(50.0))
    sim.run(40.0)
    sim.expect("{}: settled running, Victron run, source Shore".format(label),
               generator="RUNNING_SETTLED", victron_start=1, source=3)
    sim.check("{}: adopted as a Victron manual run".format(label), sim.manager.manual == 1)
    sim.run(run_for - 40.0)
    t1 = sim.t
    sim.note("{}: STOP pressed on the Scheiber panel".format(label))
    sim.put(B.GEN_CONTROL_ID, B.GEN_STOP)
    gen.epoch += 1
    gen.running = False
    for dt, code in stop_states:
        sim.at(t1 + dt, lambda c=code: gen._state(c))
    sim.at(t1 + 2.3, lambda: gen._engine(0.0))
    sim.run(5.0)
    sim.check("{}: Victron manual run ended".format(label), sim.manager.manual == 0)
    sim.run(60.0)
    sim.expect("{}: settled off".format(label), generator="OFF_IDLE", victron_start=0)


@scenario
def field_20261204_panel_runs_house_on_shore(sim):
    """2026-12-04 09:44-14:55: a 1-s shore blip, two short runs started and stopped at the
    Scheiber panel with the House on Shore (09:44:40-10:00:33, 13:00:54-13:09:07), a
    2.5-min shore outage, then the A/C line back on shore."""
    sim.house.select("SHORE")
    sim.manager.alive = True
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(40.0)
    sim.shore_lost()  # 09:44:23
    sim.run(1.0)
    sim.shore_back()  # 09:44:24
    sim.run(16.0)
    _field_panel_run(sim, "run 1",
                     start_states=((0, 0x02), (1, 0x03), (3, 0x02), (21, 0x03), (30, 0x01)),
                     run_for=14 * 60 + 53, stop_states=((0, 0x05), (1, 0x04), (60, 0x00)))
    sim.run(5 * 60)
    _field_panel_run(sim, "run 2",
                     start_states=((0, 0x02), (1, 0x03), (2, 0x02), (13, 0x03), (30, 0x01)),
                     run_for=7 * 60 + 13, stop_states=((0, 0x05), (0, 0x04), (60, 0x00)))
    sim.run(5 * 60)
    sim.shore_lost()  # 13:42:56
    sim.run(2 * 60 + 29)
    sim.shore_back()  # 13:45:25
    sim.run(60.0)
    sim.ac.select("SHORE")  # 14:54:51
    sim.run(60.0)
    sim.expect("Ends on Shore, generator off", source=3, generator="OFF_IDLE", victron_start=0)
    sim.check("No Victron manual run left", sim.manager.manual == 0)
    sim.check("Bridge sent no CAN command (both runs were the panel's)",
              sim.generator_commands() == [], str(sim.generator_commands()))
    sim.check("1-s blip ignored, 2.5-min outage reported",
              sim.shore_events() == ["LOST", "RESTORED"], str(sim.shore_events()))


@scenario
def shore_power_lost_and_restored(sim):
    """House on Shore, the marina cuts the power: LOST after 60 s, 0 V on the shore meter, RESTORED 10 s after it is back."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(30.0)
    sim.expect("Shore present", shore_present=1, shore_alarm=0, shore_voltage=235.0, tile="Pass-thru")
    sim.shore_lost()
    sim.run(55.0)
    sim.expect("Tile stays Pass-thru until confirmed", tile="Pass-thru")
    sim.check("Not reported within 55 s", sim.shore_events() == [], str(sim.shore_events()))
    sim.expect("Meter shows 0 V at once, selection stays Shore", shore_voltage=0.0, source=3)
    sim.run(10.0)
    sim.expect("Lost after 60 s; tile Off", shore_present=0, shore_alarm=2, source=3, tile="Off")
    sim.check("One LOST event", sim.shore_events() == ["LOST"], str(sim.shore_events()))
    sim.run(20 * 60.0)
    sim.check("Not repeated during the outage", sim.shore_events() == ["LOST"], str(sim.shore_events()))
    sim.shore_back()
    sim.run(5.0)
    sim.expect("Still lost 5 s after it returns", shore_present=0, shore_alarm=2, tile="Off")
    sim.run(10.0)
    sim.expect("Restored after 10 s; tile Pass-thru", shore_present=1, shore_alarm=0, shore_voltage=235.0, tile="Pass-thru")
    sim.check("LOST then RESTORED", sim.shore_events() == ["LOST", "RESTORED"], str(sim.shore_events()))
    sim.expect("Generator never involved", generator="OFF_IDLE", victron_start=0)


@scenario
def shore_blip_is_not_an_outage(sim):
    """A 1-s shore drop (field 2026-12-04 09:44:23) and a 50-s one: no warning."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(30.0)
    for down in (1.0, 50.0):
        sim.shore_lost()
        sim.run(down)
        sim.shore_back()
        sim.run(30.0)
    sim.check("No shore event", sim.shore_events() == [], str(sim.shore_events()))
    sim.expect("Shore present", shore_present=1, shore_alarm=0, tile="Pass-thru")


@scenario
def shore_lost_then_house_moved_to_generator(sim):
    """Shore lost, the crew switches the House to Generator: the alarm clears, no RESTORED."""
    sim.house.select("SHORE")
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(30.0)
    sim.shore_lost()
    sim.run(70.0)
    sim.expect("Lost", shore_present=0, shore_alarm=2)
    sim.house.select("GENERATOR")
    sim.run(5.0)
    sim.expect("Not measurable off Shore: alarm cleared", shore_present=None, shore_alarm=0)
    sim.house.select("SHORE")
    sim.run(70.0)
    sim.expect("Back on Shore, still no voltage: lost again", shore_present=0, shore_alarm=2)
    sim.check("LOST, LOST (no RESTORED)", sim.shore_events() == ["LOST", "LOST"], str(sim.shore_events()))


@scenario
def bridge_restart_during_shore_outage(sim):
    """The bridge (re)starts while the marina power is off: LOST 60 s after start."""
    sim.house.select("SHORE")
    sim.shore_present = False
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(50.0)
    sim.check("Not yet reported", sim.shore_events() == [], str(sim.shore_events()))
    sim.run(20.0)
    sim.expect("Lost", shore_present=0, shore_alarm=2, shore_voltage=0.0, source=3, tile="Off")
    sim.check("One LOST event", sim.shore_events() == ["LOST"], str(sim.shore_events()))



@scenario
def house_on_mastervolt_inverter(sim):
    """House on the MasterVolt inverter (generator off, no shore): the Overview tile reads Inverting, no AC input is active."""
    sim.house.select("INVERTER")
    sim.shore_present = False
    sim.start_bridge()
    sim.generator.report_off()
    sim.run(30.0)
    sim.expect("Tile Inverting, no AC input", tile="Inverting", source=240, shore_present=None)
    sim.run(120.0)
    sim.check("No shore warning off Shore", sim.shore_events() == [], str(sim.shore_events()))
    sim.shore_present = True
    sim.house.select("SHORE")
    sim.run(30.0)
    sim.expect("Shore connected: tile Pass-thru", tile="Pass-thru", source=3, shore_present=1)
    sim.shore_lost()
    sim.run(70.0)
    sim.expect("Marina cut: tile Off, alarm", tile="Off", shore_alarm=2, source=3)
    sim.house.select("INVERTER")
    sim.run(5.0)
    sim.expect("Back on the MasterVolt: Inverting, alarm cleared", tile="Inverting", shore_alarm=0, source=240)

_MANAGER = {"with_manager": True}
SIM_OPTIONS = {
    "capture_replay": {"with_panels": False, "with_generator": False},
    "manager_slow_restart_keeps_manual_run": _MANAGER,
    "gui_stop_clears_adopted_manual_run": _MANAGER,
    "panel_stop_during_manager_restart": _MANAGER,
    "auto_run_ends_during_manager_restart": _MANAGER,
    "reboot_during_automatic_run": _MANAGER,
    "reboot_with_unclaimed_run_adopts_manual": _MANAGER,
    "reboot_on_shore_with_generator_off": _MANAGER,
    "reboot_on_shore_before_generator_state": _MANAGER,
    "victron_start_with_house_on_shore": _MANAGER,
    "panel_start_with_house_on_shore": _MANAGER,
    "bridge_restart_running_on_generator_sends_nothing": _MANAGER,
    "bridge_restart_stale_manual_run_is_cleared": _MANAGER,
    "bridge_restart_stale_manual_run_without_state_frame": _MANAGER,
    "bridge_restart_running_on_shore_is_left_alone": _MANAGER,
    "bridge_restart_automatic_condition_starts_after_hold": _MANAGER,
    "user_start_shortly_after_bridge_restart": _MANAGER,
    "bridge_restart_stale_manual_plus_automatic_condition": _MANAGER,
    "bridge_restart_user_stop_then_start_in_hold": _MANAGER,
    "stop_while_can_down": _MANAGER,
    "slow_auto_reclaim_after_manager_restart": _MANAGER,
    "manager_flaps_during_startup_guard": _MANAGER,
    "stale_deferred_stop_is_dropped": _MANAGER,
    "field_20261203_shore_outages_generator_off": _MANAGER,
    "field_20261204_panel_runs_house_on_shore": _MANAGER,
}


def run_scenario(name, charger=True):
    sim = Simulation(charger=charger, **SIM_OPTIONS.get(name, {}))
    try:
        SCENARIOS[name](sim)
    finally:
        sim.close()
    return sim


def _format_state(v):
    parts = [
        "Source={:<3} ({})".format(v["source"], v["source_text"]),
        "selector={}".format(v["house_selector"]),
        "gen={}".format(v["generator"]),
        "shore_meter={}".format(v["shore_connected"]),
        "/Start={}".format(v["victron_start"]),
    ]
    if "charger_relay2" in v:
        parts.append("relay2={}".format(v["charger_relay2"]))
    return "  ".join(parts)


def print_report(name, sim, show_log=False):
    doc = (SCENARIOS[name].__doc__ or "").strip().splitlines()[0]
    print("=" * 78)
    print("{}  --  {}".format(name, doc))
    print("-" * 78)
    rows = sorted(
        sim.timeline + ([(t, "log", m) for t, m in sim.bridge_log] if show_log else []),
        key=lambda r: r[0],
    )
    for t, kind, payload in rows:
        if kind == "state":
            print("{:8.1f}s  victron  {}".format(t, _format_state(payload)))
        elif kind == "event":
            print("{:8.1f}s  >>       {}".format(t, payload))
        elif kind == "check":
            label, ok, detail = payload
            print("{:8.1f}s  {}  {}{}".format(t, "PASS  " if ok else "FAIL  ", label, "" if ok else "  [" + detail + "]"))
        elif kind == "log":
            print("{:8.1f}s    log    {}".format(t, payload))
    outcome = sim.outcome(name)
    if outcome == "XFAIL":
        print("RESULT: KNOWN ISSUE (expected to fail): {}".format(KNOWN_ISSUES[name]))
    elif outcome == "XPASS":
        print("RESULT: UNEXPECTED PASS -- known issue appears fixed; drop @known_issue")
    else:
        print("RESULT: {}".format(outcome))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenarios", nargs="*", help="scenario names (default: all)")
    parser.add_argument("--list", action="store_true", help="list scenarios")
    parser.add_argument("--log", action="store_true", help="interleave bridge log lines")
    parser.add_argument("--no-charger", action="store_true", help="skip the Node-RED charger flow")
    args = parser.parse_args(argv)

    if args.list:
        for name, fn in SCENARIOS.items():
            print("{:38} {}".format(name, (fn.__doc__ or "").strip().splitlines()[0]))
        return 0

    names = args.scenarios or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        parser.error("unknown scenario(s): {}".format(", ".join(unknown)))

    failed, known = [], []
    for name in names:
        sim = run_scenario(name, charger=not args.no_charger)
        print_report(name, sim, show_log=args.log)
        outcome = sim.outcome(name)
        if outcome in ("FAIL", "XPASS"):
            failed.append(name)
        elif outcome == "XFAIL":
            known.append(name)
    print("=" * 78)
    print("{} scenario(s), {} failed{}, {} known issue(s){}".format(
        len(names), len(failed), (": " + ", ".join(failed)) if failed else "",
        len(known), (": " + ", ".join(known)) if known else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
