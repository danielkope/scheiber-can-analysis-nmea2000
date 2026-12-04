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
        if self.sim.bridge is not None and can_id in B.CAN_FILTER_IDS:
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
    on the House bus, so they read 0 whenever the House selector is not on
    GENERATOR -- even while the engine runs (capture 144.5-168.9 s).
    """

    def __init__(self, sim, starter_v=13.0):
        super().__init__(sim)
        self.engine_hz = 0.0
        self.sent_hz = None
        self.starter_v = starter_v
        self.sim.every(1.5, self._charger_frame, start=0.05)

    @property
    def house_on_generator(self):
        return self.sim.house is not None and self.sim.house.source == B.SOURCE_GENERATOR

    @property
    def observed_hz(self):
        return self.engine_hz if self.house_on_generator else 0.0

    def _state(self, code):
        self.sim.put(B.GEN_STATE_ID, [code])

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
        self._state(0x00)
        self.sent_hz = None
        self._engine(0.0)

    def start(self, freq_delay=8.8, settled_delay=29.9):
        """Timing from the captured start: 02, 03, 50 Hz after ~9 s, 01 after ~30 s."""
        self.sim.note("generator START")
        self._state(0x02)
        self.sim.after(0.7, lambda: self._state(0x03))
        self.sim.after(freq_delay, lambda: self._engine(50.0))
        self.sim.after(settled_delay, lambda: self._state(0x01))

    def start_without_running(self):
        """A start that cranks but never reaches running speed."""
        self.sim.note("generator START (fails to run)")
        self._state(0x02)
        self.sim.after(0.7, lambda: self._state(0x03))

    def stop(self):
        """Captured commanded stop: 05, 04, 40 Hz, 0 Hz; settled OFF (#00) ~60 s later."""
        self.sim.note("generator STOP")
        self._state(0x05)
        self.sim.after(0.2, lambda: self._state(0x04))
        self.sim.after(0.8, lambda: self._engine(40.0))
        self.sim.after(2.3, lambda: self._engine(0.0))
        self.sim.after(60.0, lambda: self._state(0x00))

    def dropout(self):
        """Scheiber-side shutdown seen 2026-09-02: 45 Hz, state 00, 0 Hz."""
        self.sim.note("generator DROPOUT")
        self._engine(45.0)
        self.sim.after(7.0, lambda: self._state(0x00))
        self.sim.after(8.0, lambda: self._engine(0.0))


class ForeignNode(Node):
    """Some other Scheiber node that queries a panel with an RTR."""

    def send_rtr(self, can_id, dlc=1):
        frame = struct.pack(
            "=IB3x8s", can_id | B.CAN_EFF_FLAG | B.CAN_RTR_FLAG, dlc, b"\0" * 8
        )
        self.sim.bus.put(frame)
        self.sim.note("foreign RTR on {:08X} (DLC {})".format(can_id, dlc))


# ----------------------------------------------------------------------
# Victron side: Node-RED house-charger function (optional, needs node)
# ----------------------------------------------------------------------

_CHARGER_RUNNER_JS = r"""
const fs = require("fs");
const readline = require("readline");
const flow = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));
const fnNode = flow.find(n => n.id === "95e4c21e3bf0f8a4");
const store = {};
const global = { get: k => store[k], set: (k, v) => { store[k] = v; } };
let status = "";
const node = { status: s => { status = s.text || ""; } };
new Function("global", fnNode.initialize)(global);
const fn = new Function("msg", "global", "node", fnNode.func);
const rl = readline.createInterface({ input: process.stdin });
rl.on("line", line => {
  const out = fn(JSON.parse(line), global, node);
  process.stdout.write(JSON.stringify({ out: out === null ? null : out.payload, status }) + "\n");
});
"""


class ChargerFlow:
    """Runs the real Node-RED house-charger function and tracks GX Relay 2.

    Messages are fed like the flow's three input nodes: SoC, Relay 1
    (manual override) and /Ac/ActiveIn/Source.  The victron input nodes' 2 s
    debounce is not modelled: every Source change is delivered at once.
    """

    def __init__(self, soc=70.0):
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("node not installed")
        self.proc = subprocess.Popen(
            [node, "-e", _CHARGER_RUNNER_JS, str(CHARGER_FLOW_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.relay2 = 0
        self.status = ""
        self.send({"soc": soc})

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline())
        if reply["out"] is not None:
            self.relay2 = int(reply["out"])
        self.status = reply["status"]

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)


# ----------------------------------------------------------------------
# Simulation harness
# ----------------------------------------------------------------------

class Simulation:
    def __init__(self, charger=True, soc=70.0, house="OFF", ac="OFF",
                 house_answers_rtr=True, with_panels=True, with_generator=True):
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

        self.charger = None
        if charger:
            try:
                self.charger = ChargerFlow(soc=soc)
            except RuntimeError:
                self.charger = None
        self._last_source_sent = None

        self.bridge = None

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
        self._record()
        return self.bridge

    def restart_bridge(self):
        self.bus.socket.rx.clear()
        return self.start_bridge()

    def run(self, seconds):
        end = self.clock.elapsed + seconds
        while self.clock.elapsed < end - 1e-9:
            self.clock.now = round(self.clock.now + TICK, 6)
            while self.events and self.events[0][0] <= self.t + 1e-9:
                _t, _s, fn = self.events.pop(0)
                fn()
            if self.bridge is not None:
                if self.bus.socket.rx:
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
        }
        if self.charger is not None:
            v["charger_relay2"] = self.charger.relay2
        return v

    def _record(self):
        v = self.view()
        if self.charger is not None and v["source"] != self._last_source_sent:
            self._last_source_sent = v["source"]
            self.charger.send({"genSource": v["source"]})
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
            self.charger.send({"manualOverride": 1 if on else 0})

    def flick_relay2(self, on):
        """User toggles GX Relay 2 by hand."""
        self.note("Relay 2 switched {} by hand".format("ON" if on else "OFF"))
        if self.charger is not None:
            self.charger.relay2 = 1 if on else 0

    def poll_soc(self, soc):
        if self.charger is not None:
            self.charger.send({"soc": soc})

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
# Runner / CLI
# ----------------------------------------------------------------------

SIM_OPTIONS = {
    "capture_replay": {"with_panels": False, "with_generator": False},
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
