#!/usr/bin/env python3
"""End-to-end bilge alarm simulator: panel frames -> switch service -> Node-RED.

Runs the real cerbo/switch_service.py (D-Bus/GLib stubbed, virtual clock)
against a simulated Scheiber Multibloc V8 bilge panel, and feeds every D-Bus
value change the real Node-RED bilge flow subscribes to into that flow
(cerbo/node-red-bilge-alarms-flow.json, run by scripts/nodered_flow_runner.js
following its wires, with the 5 s inject tick).  Reports the Venus GUI
notifications the flow raises.

Panel model (docs/SWITCH_SERVICE_HANDOVER.md): each bilge has an AUTO output
and a MANUAL output in separate 0x021A..0x021E1808 state frames
(port: 6 AUTO / 7 MANUAL, starboard: 8 AUTO / 9 MANUAL); OFF = neither,
AUTO = AUTO, MANUAL = both.  A mode change sends the two frames one after the
other, in either order, so the switch service briefly sees INVALID or AUTO.
Pump activity is the separate digital-input frame 0x02141808 (bit 1 port,
bit 2 starboard), which follows the motor about a second later.  A key event
from the switch service (0x04001808, press = key | 0x80) toggles the output
with that key code 0.2 s later, like a button press on the panel; GLib timers
(key release, the service tick) run on the virtual clock.

Usage:
    python3 scripts/bilge_sim.py --list
    python3 scripts/bilge_sim.py                  # run every scenario
    python3 scripts/bilge_sim.py manual_to_off --log
"""

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import scheiber_sim as S  # noqa: E402  (stub modules, VirtualClock)

SWITCH_PATH = REPO / "cerbo" / "switch_service.py"
FLOW_PATH = REPO / "cerbo" / "node-red-bilge-alarms-flow.json"
RUNNER_PATH = REPO / "scripts" / "nodered_flow_runner.js"
FLOW_SERVICE = "com.victronenergy.switch/55"
TICK = 0.1
INJECT_ID = "node_inject_bilge_tick"
NOTIFY_ID = "node_victron_notification_inject"


def load_switch_module():
    os.environ["SCHEIBER_DATA_DIR"] = tempfile.mkdtemp(prefix="bilge-sim-")
    modules = S._stub_modules()
    with mock.patch.dict(sys.modules, modules), mock.patch.object(sys, "path", [str(REPO / "cerbo")] + sys.path):
        spec = importlib.util.spec_from_file_location("switch_service_sim", SWITCH_PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses look the module up
        spec.loader.exec_module(module)
        protocol = sys.modules["scheiber_switch_protocol"]
    return module, protocol


SW, P = load_switch_module()
SW.time = S.VirtualClock()


class SimDatetime:
    """Wall-clock timestamps (log lines, watchdog events) on the virtual clock."""

    @staticmethod
    def now():
        return datetime(2026, 1, 1) + timedelta(seconds=SW.time.elapsed)


SW.datetime = SimDatetime

# (auto output, manual output) per bilge
OUTPUTS = {"port": (6, 7), "starboard": (8, 9)}
RUNNING_BIT = {"port": 0x02, "starboard": 0x04}
MODE_BITS = {"OFF": (False, False), "AUTO": (True, False), "MANUAL": (True, True)}


class Panel:
    """Simulated Multibloc V8: output state frames, digital inputs, alive."""

    def __init__(self, sim):
        self.sim = sim
        self.outputs = {n: False for n in range(1, 13)}
        self.running = {"port": False, "starboard": False}
        self.alive = True
        self.keys_work = True  # False: key events are ignored
        self.key_presses = []  # (t, output number)
        self.state_queries = []  # (t, state frame id)
        self.answers_rtr = True
        self.sim.every(1.0, self._alive)

    def on_key_event(self, data):
        """A 0x04001808 key event from the switch service."""
        if len(data) < 5 or not data[4] & 0x80:
            return  # release
        key = data[4] & 0x7F
        output = next((o for o in P.PHYSICAL_OUTPUTS if o.key_code == key), None)
        if output is None:
            return
        self.key_presses.append((self.sim.t, output.number))
        self.sim.note("switch service presses key 0x{:02X} ({}){}".format(
            key, output.name, "" if self.keys_work and self.alive else " -- ignored"))
        if self.keys_work and self.alive:
            self.sim.after(0.2, lambda n=output.number: self.set_output(n, not self.outputs[n]))

    def on_state_query(self, can_id):
        """RTR for a state frame: the panel answers with the current state."""
        self.state_queries.append((self.sim.t, can_id))
        if self.alive and self.answers_rtr:
            self.sim.after(0.05, lambda: self.state_frame(can_id))

    def mode(self, side):
        auto_out, manual_out = OUTPUTS[side]
        return P.bilge_mode(self.outputs[auto_out], self.outputs[manual_out])

    def _alive(self):
        if self.alive:
            self.sim.frame(SW.PANEL_ALIVE_ID, b"\x01")

    def state_frame(self, can_id):
        data = bytearray(8)
        for number, output in P.OUTPUT_BY_NUMBER.items():
            if output.state_can_id == can_id and self.outputs[number]:
                base = 2 if output.state_slot == 1 else 6
                data[base] = data[base + 1] = 1
        self.sim.frame(can_id, bytes(data))

    def send_all_states(self):
        for can_id in P.STATE_IDS:
            self.state_frame(can_id)
        self.send_running()

    def send_running(self):
        bits = sum(RUNNING_BIT[side] for side, on in self.running.items() if on)
        self.sim.frame(SW.DIGITAL_INPUT_ID, bytes([bits]))

    def set_output(self, number, on):
        self.outputs[number] = on
        self.state_frame(P.OUTPUT_BY_NUMBER[number].state_can_id)

    def select(self, side, mode, manual_first=False, gap=0.3):
        """Turn a bilge to OFF/AUTO/MANUAL; the two output frames follow each other."""
        auto_out, manual_out = OUTPUTS[side]
        want_auto, want_manual = MODE_BITS[mode]
        steps = [(auto_out, want_auto), (manual_out, want_manual)]
        if manual_first:
            steps.reverse()
        steps = [(n, v) for n, v in steps if self.outputs[n] != v]
        self.sim.note("{} bilge -> {}{}".format(side, mode, " (manual frame first)" if manual_first else ""))
        for i, (number, value) in enumerate(steps):
            self.sim.after(i * gap, lambda n=number, v=value: self._pressed(n, v))

    def _pressed(self, number, value):
        """A key pressed at the panel: its key event, then the output change."""
        self.key_event(P.OUTPUT_BY_NUMBER[number].key_code)
        self.set_output(number, value)

    def key_event(self, key_code):
        """The 0x04001808 press/release pair the panel sends for a physical key."""
        press, release = P.build_key_payloads(key_code)
        self.sim.frame(SW.SWITCH_EVENT_ID, press)
        self.sim.after(0.15, lambda: self.sim.frame(SW.SWITCH_EVENT_ID, release))

    def motor(self, side, on, delay=1.0):
        """Pump motor starts/stops; the digital input follows after `delay`."""
        def apply():
            self.running[side] = on
            self.send_running()
        self.sim.note("{} pump motor {}".format(side, "RUNS" if on else "STOPS"))
        self.sim.after(delay, apply)


class FlowRunner:
    def __init__(self):
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("node not installed")
        self.proc = subprocess.Popen(
            [node, str(RUNNER_PATH), str(FLOW_PATH)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

    def send(self, event):
        self.proc.stdin.write(json.dumps(event) + "\n")
        self.proc.stdin.flush()
        out = []
        while True:
            line = json.loads(self.proc.stdout.readline())
            if line.get("done"):
                return out
            out.append(line)

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=5)


class SimGLib:
    """GLib timers on the simulation's virtual clock."""

    IO_IN, IO_ERR, IO_HUP = 1, 8, 16

    def __init__(self, sim):
        self.sim = sim

    def timeout_add(self, ms, fn, *args):
        generation = self.sim.generation  # timers die with the service instance

        def fire():
            if self.sim.generation != generation:
                return
            if fn(*args):
                self.sim.after(ms / 1000.0, fire)
        self.sim.after(ms / 1000.0, fire)
        return 1

    def idle_add(self, fn, *args):
        self.sim.note("switch service requested exit ({})".format(getattr(fn, "__name__", fn)))
        self.sim.exit_requested = True
        return 1

    def io_add_watch(self, *a, **k):
        return 1

    def source_remove(self, *a):
        pass


class _SimSocket:
    def close(self):
        pass


class BilgeSimulation:
    def __init__(self, reverse_dbus_order=False):
        self.clock = SW.time
        self.clock.now = self.clock.start
        self.events = []
        self._seq = 0
        self.timeline = []
        self.checks = []
        self.notifications = []  # (t, event, title)
        self.log = []
        self.reverse_dbus_order = reverse_dbus_order
        self.exit_requested = False
        self.generation = 0
        SW.GLib = SimGLib(self)

        sim = self

        class SimSwitch(SW.ScheiberSwitchService):
            def log(self, message):
                sim.log.append((sim.t, message))

            def connect_can(self):
                # A stand-in socket, so the startup RTR state sync runs; frames
                # go through send_can below and the panel answers them.
                self.can_socket = _SimSocket()

            def send_can(self, can_id, data=b"", remote=False, dlc=None):
                if can_id == SW.SWITCH_EVENT_ID:
                    sim.panel.on_key_event(bytes(data))
                elif remote and can_id in P.STATE_IDS:
                    sim.panel.on_state_query(can_id)

            def write_status(self):
                pass

            def save_settings(self):
                pass

        self._service_class = SimSwitch
        self.service = SimSwitch()
        self.flow = FlowRunner()
        self.watched = sorted({
            n["path"] for n in json.loads(FLOW_PATH.read_text())
            if n["type"].startswith("victron-input") and n.get("service") == FLOW_SERVICE
        })
        self.published = {}
        self.panel = Panel(self)
        self.every(5.0, self._tick, start=1.0)

    # -- time ------------------------------------------------------------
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

    def note(self, text):
        self.timeline.append((self.t, "event", text))

    def restart_service(self):
        """Switch service restart (deploy, Cerbo reboot): a fresh instance that
        knows nothing about how long a bilge has been out of AUTO."""
        self.note("switch service restart")
        self.generation += 1
        self.service = self._service_class()
        self.published = {}

    def run(self, seconds):
        end = self.clock.elapsed + seconds
        while self.clock.elapsed < end - 1e-9:
            self.clock.now = round(self.clock.now + TICK, 6)
            while self.events and self.events[0][0] <= self.t + 1e-9:
                _t, _s, fn = self.events.pop(0)
                fn()
            self._publish()

    # -- plumbing --------------------------------------------------------
    def frame(self, can_id, data):
        self.service.handle_can(can_id, data)
        self._publish()

    def _publish(self):
        """Send D-Bus values the flow subscribes to when they change."""
        changed = [p for p in self.watched if self.published.get(p, object()) != self.service.service[p]]
        if self.reverse_dbus_order:
            changed.reverse()
        for path in changed:
            value = self.service.service[path]
            self.published[path] = value
            self._to_flow({"t": self.t, "service": FLOW_SERVICE, "path": path, "value": value})

    def _tick(self):
        self._to_flow({"t": self.t, "inject": INJECT_ID})

    def _to_flow(self, event):
        for out in self.flow.send(event):
            if out["node"] == NOTIFY_ID:
                msg = out["msg"]
                self.notifications.append((out["t"], msg.get("event"), msg.get("title")))
                self.timeline.append((out["t"], "notify", "{} -- {}".format(msg.get("event"), msg.get("payload"))))

    # -- checks ----------------------------------------------------------
    def events_for(self, side, since=0.0):
        prefix = side.capitalize() + " "
        return [e for t, e, title in self.notifications if t >= since and title.startswith(prefix)]

    def check(self, label, ok, detail=""):
        self.checks.append((self.t, label, bool(ok), detail))
        self.timeline.append((self.t, "check", (label, bool(ok), detail)))

    def expect_events(self, label, side, want, since=0.0):
        got = self.events_for(side, since)
        self.check(label, got == want, "got {}".format(got))

    def expect_modes(self, label, **modes):
        got = {side: self.panel.mode(side) for side in modes}
        self.check(label, got == modes, "got {}".format(got))

    @property
    def passed(self):
        return not self.exit_requested and all(ok for _t, _l, ok, _d in self.checks)

    def close(self):
        self.flow.close()


# ----------------------------------------------------------------------
# Scenarios
# ----------------------------------------------------------------------

SCENARIOS = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


def _start(sim, port="OFF", starboard="OFF"):
    for side, mode in (("port", port), ("starboard", starboard)):
        auto_out, manual_out = OUTPUTS[side]
        sim.panel.outputs[auto_out], sim.panel.outputs[manual_out] = MODE_BITS[mode]
    sim.panel.send_all_states()
    sim.run(3.0)


@scenario
def stuck_float_while_off(sim):
    """Both bilges OFF; a pump runs anyway (stuck float, wiring fault) -> OFF anomaly."""
    _start(sim)
    for side in ("port", "starboard"):
        sim.panel.motor(side, True)
    sim.run(20.0)
    for side in ("port", "starboard"):
        sim.expect_events("{}: OFF anomaly within 20 s".format(side), side, ["OFF_ANOMALY"])


@scenario
def manual_to_off(sim):
    """Normal MANUAL -> OFF, both frame orders: no false OFF anomaly."""
    _start(sim, port="MANUAL", starboard="MANUAL")
    for side in ("port", "starboard"):
        sim.panel.motor(side, True, delay=0.5)
    sim.run(30.0)
    t0 = sim.t
    sim.panel.select("port", "OFF")                       # AUTO frame first -> INVALID
    sim.panel.select("starboard", "OFF", manual_first=True)  # MANUAL first -> AUTO
    for side in ("port", "starboard"):
        sim.after(0.6, lambda s=side: sim.panel.motor(s, False, delay=1.0))
    sim.run(30.0)
    for side in ("port", "starboard"):
        sim.expect_events("{}: no alarm on switch-off".format(side), side, [], since=t0)


@scenario
def auto_pumping_switched_off(sim):
    """AUTO while pumping, user turns it OFF: pump stops, no OFF anomaly."""
    _start(sim, port="AUTO", starboard="AUTO")
    for side in ("port", "starboard"):
        sim.panel.motor(side, True)
    sim.run(20.0)
    t0 = sim.t
    for side in ("port", "starboard"):
        sim.panel.select(side, "OFF")
        sim.after(0.3, lambda s=side: sim.panel.motor(s, False, delay=1.5))
    sim.run(30.0)
    for side in ("port", "starboard"):
        sim.expect_events("{}: no alarm".format(side), side, [], since=t0)


@scenario
def off_to_manual(sim):
    """OFF -> MANUAL (via INVALID with the MANUAL frame first): no OFF anomaly."""
    _start(sim)
    for side in ("port", "starboard"):
        sim.panel.select(side, "MANUAL", manual_first=True)
        sim.after(0.4, lambda s=side: sim.panel.motor(s, True, delay=0.5))
    sim.run(30.0)
    for side in ("port", "starboard"):
        sim.expect_events("{}: no alarm".format(side), side, [])


@scenario
def long_auto_run(sim):
    """AUTO pumping for 6 minutes: 2-minute warning and 5-minute alarm on both sides."""
    _start(sim, port="AUTO", starboard="AUTO")
    for side in ("port", "starboard"):
        sim.panel.motor(side, True)
    sim.run(360.0)
    for side in ("port", "starboard"):
        sim.expect_events("{}: warning then critical".format(side), side,
                          ["RUN_2MIN_WARNING", "RUN_5MIN_ALARM"])
    for side in ("port", "starboard"):
        sim.panel.motor(side, False)
    sim.run(5.0)
    for side in ("port", "starboard"):
        sim.check("{}: stop reported".format(side), sim.events_for(side)[-1:] == ["PUMP_STOPPED"],
                  str(sim.events_for(side)))


@scenario
def panel_offline_while_pumping(sim):
    """Panel goes silent while a pump runs in AUTO: no OFF anomaly from the unknown mode."""
    _start(sim, port="AUTO", starboard="AUTO")
    sim.panel.motor("port", True)
    sim.run(10.0)
    sim.panel.alive = False
    sim.note("panel goes silent")
    sim.run(60.0)
    sim.check("Switch service marked disconnected", not sim.service.connected)
    sim.expect_events("port: no OFF anomaly", "port", [])


@scenario
def frequent_cycling(sim):
    """Port pump cycles 4 times within an hour in AUTO: frequency warning."""
    _start(sim, port="AUTO")
    for _ in range(4):
        sim.panel.motor("port", True)
        sim.run(30.0)
        sim.panel.motor("port", False)
        sim.run(600.0)
    sim.expect_events("port: one frequency warning", "port", ["FREQUENT_CYCLES"])


MIN = 60.0


@scenario
def found_off_after_reboot(sim):
    """Cerbo (re)start finds both bilges OFF: AUTO after the 2 min grace, with a notification."""
    _start(sim)
    sim.run(1.5 * MIN)
    sim.expect_modes("Still OFF within the grace", port="OFF", starboard="OFF")
    sim.check("AutoRestoreIn published",
              0 < sim.service.service["/SwitchableOutput/bilge_port/Scheiber/AutoRestoreIn"] <= 60,
              str(sim.service.service["/SwitchableOutput/bilge_port/Scheiber/AutoRestoreIn"]))
    sim.run(1.0 * MIN)
    sim.expect_modes("Both returned to AUTO", port="AUTO", starboard="AUTO")
    for side in ("port", "starboard"):
        sim.expect_events("{}: returned-to-AUTO notification".format(side), side, ["AUTO_RESTORED"])
    sim.check("One key press per bilge", len(sim.panel.key_presses) == 2, str(sim.panel.key_presses))


@scenario
def switched_off_by_hand(sim):
    """Bilge switched OFF on the panel while watched: AUTO again after 30 min, not before."""
    _start(sim, port="AUTO", starboard="AUTO")
    sim.run(10.0)
    sim.panel.select("port", "OFF")
    sim.run(29 * MIN)
    sim.expect_modes("Port still OFF at 29 min", port="OFF", starboard="AUTO")
    sim.run(2 * MIN)
    sim.expect_modes("Port AUTO after 30 min", port="AUTO", starboard="AUTO")
    sim.expect_events("port: returned-to-AUTO notification", "port", ["AUTO_RESTORED"])
    sim.expect_events("starboard: untouched", "starboard", [])


@scenario
def manual_pumping_left_on(sim):
    """MANUAL left on for 15 min while pumping: back to AUTO (float keeps pumping), no false alarm."""
    _start(sim, port="AUTO")
    sim.run(10.0)
    sim.panel.select("port", "MANUAL")
    sim.panel.motor("port", True, delay=0.5)
    sim.run(14 * MIN)
    sim.expect_modes("Still MANUAL at 14 min", port="MANUAL")
    sim.run(2 * MIN)
    sim.expect_modes("AUTO after 15 min", port="AUTO")
    events = sim.events_for("port")
    sim.check("Returned-to-AUTO notified, no OFF anomaly",
              "AUTO_RESTORED" in events and "OFF_ANOMALY" not in events, str(events))


@scenario
def panel_ignores_watchdog(sim):
    """Panel ignores the key press: critical notification, retries, AUTO once keys work again."""
    _start(sim, starboard="AUTO")
    sim.panel.keys_work = False
    sim.run(5 * MIN)
    sim.expect_modes("Port still OFF", port="OFF")
    sim.expect_events("port: one failure notification", "port", ["AUTO_RESTORE_FAILED"])
    presses = len(sim.panel.key_presses)
    sim.check("Retried, but not more than once a minute", 2 <= presses <= 4, str(sim.panel.key_presses))
    sim.panel.keys_work = True
    sim.run(11 * MIN)
    sim.expect_modes("AUTO once the panel reacts", port="AUTO")
    sim.expect_events("port: then restored", "port", ["AUTO_RESTORE_FAILED", "AUTO_RESTORED"])


@scenario
def paused_for_maintenance(sim):
    """Watchdog paused for 60 min: a bilge OFF for maintenance stays OFF, then AUTO when the pause ends."""
    _start(sim, port="AUTO", starboard="AUTO")
    sim.run(10.0)
    sim.service.on_bilge_pause_write("/Scheiber/BilgeAutoRestore/PauseMinutes", 60)
    sim.note("watchdog paused for 60 min")
    sim.panel.select("port", "OFF")
    sim.run(45 * MIN)
    sim.expect_modes("Still OFF during the pause", port="OFF")
    sim.check("Pause minutes count down",
              sim.service.service["/Scheiber/BilgeAutoRestore/PauseMinutes"] == 15,
              str(sim.service.service["/Scheiber/BilgeAutoRestore/PauseMinutes"]))
    sim.run(16 * MIN)
    sim.expect_modes("AUTO once the pause ends (already OFF > 30 min)", port="AUTO")


@scenario
def panel_reconnects_with_bilges_off(sim):
    """Panel silent for 20 s, comes back with both bilges OFF (panel reset): AUTO after 2 min."""
    _start(sim, port="AUTO", starboard="AUTO")
    sim.run(30.0)
    sim.panel.alive = False
    sim.note("panel goes silent")
    sim.run(20.0)
    for side in ("port", "starboard"):
        auto_out, manual_out = OUTPUTS[side]
        sim.panel.outputs[auto_out] = sim.panel.outputs[manual_out] = False
    sim.panel.alive = True
    sim.note("panel back, bilges OFF")
    sim.panel.send_all_states()
    sim.run(1.5 * MIN)
    sim.expect_modes("OFF within the grace", port="OFF", starboard="OFF")
    sim.run(1.0 * MIN)
    sim.expect_modes("Both AUTO", port="AUTO", starboard="AUTO")


@scenario
def user_overrides_back_to_off(sim):
    """After the watchdog restores AUTO, switching OFF again gives another 30 min."""
    _start(sim)
    sim.run(3 * MIN)
    sim.expect_modes("Restored after start", port="AUTO")
    sim.panel.select("port", "OFF")
    sim.run(25 * MIN)
    sim.expect_modes("OFF honoured for 25 min", port="OFF")
    sim.run(6 * MIN)
    sim.expect_modes("AUTO again after 30 min", port="AUTO")
    sim.expect_events("port: two notifications", "port", ["AUTO_RESTORED", "AUTO_RESTORED"])


@scenario
def stale_off_state_is_requeried(sim):
    """Service believes port is OFF but a lost frame hid a change to AUTO: no key is pressed."""
    _start(sim)
    auto_out, _manual_out = OUTPUTS["port"]
    sim.panel.outputs[auto_out] = True  # changed on the panel; the frame was lost
    sim.note("port bilge -> AUTO on the panel; state frame lost")
    sim.run(3 * MIN)
    sim.expect_modes("Port stays AUTO (a toggle would have switched it OFF)", port="AUTO", starboard="AUTO")
    port_keys = [k for k in sim.panel.key_presses if k[1] in OUTPUTS["port"]]
    sim.check("No key pressed for port", port_keys == [], str(sim.panel.key_presses))
    sim.check("Port state re-queried first", any(q[1] == 0x021A1808 for q in sim.panel.state_queries),
              str(sim.panel.state_queries))
    sim.expect_events("port: nothing to report", "port", [])


@scenario
def panel_does_not_answer_state_queries(sim):
    """Bilge found OFF, but the panel ignores state queries: no key is pressed on an unconfirmed state."""
    _start(sim, starboard="AUTO")
    sim.panel.answers_rtr = False
    sim.run(4 * MIN)
    sim.check("No key pressed", sim.panel.key_presses == [], str(sim.panel.key_presses))
    sim.expect_events("port: one failure notification", "port", ["AUTO_RESTORE_FAILED"])
    sim.panel.answers_rtr = True
    sim.run(2 * MIN)
    sim.expect_modes("AUTO once the state is confirmed", port="AUTO")
    sim.expect_events("port: then restored", "port", ["AUTO_RESTORE_FAILED", "AUTO_RESTORED"])


@scenario
def short_glitch_keeps_users_off(sim):
    """User selects OFF; the panel is silent for 7 s later on: still 30 min, not the 2 min reboot grace."""
    _start(sim, port="AUTO", starboard="AUTO")
    sim.run(10.0)
    sim.panel.select("port", "OFF")
    sim.run(5 * MIN)
    sim.panel.alive = False
    sim.note("panel silent")
    sim.run(7.0)
    sim.panel.alive = True
    sim.note("panel back, unchanged")
    sim.panel.send_all_states()
    sim.run(10 * MIN)
    sim.expect_modes("Port still OFF 15 min after the user chose it", port="OFF")
    sim.run(17 * MIN)
    sim.expect_modes("AUTO after the user's 30 min", port="AUTO")


@scenario
def invalid_state_is_reported(sim):
    """Port stuck in the invalid AUTO=0/MANUAL=1 state: alarm after 2 min, no key pressed."""
    _start(sim, starboard="AUTO")
    sim.panel.outputs[OUTPUTS["port"][1]] = True
    sim.panel.state_frame(P.OUTPUT_BY_NUMBER[OUTPUTS["port"][1]].state_can_id)
    sim.run(5 * MIN)
    sim.check("No key pressed", sim.panel.key_presses == [], str(sim.panel.key_presses))
    sim.expect_events("port: one failure notification", "port", ["AUTO_RESTORE_FAILED"])


@scenario
def waits_for_someone_at_the_panel(sim):
    """Someone presses keys at the panel just as a restore is due: the watchdog waits 5 s."""
    _start(sim, starboard="AUTO")
    sim.run(118.0)
    sim.note("someone switches the deck floodlight")
    sim.panel._pressed(P.CHANNEL_BY_ID["deck_floodlight"].output, True)
    t_user = sim.t
    sim.run(MIN)
    first = sim.panel.key_presses[0][0] if sim.panel.key_presses else None
    sim.check("First watchdog press >= 5 s after the user's", first is not None and first >= t_user + 5.0,
              "user {} watchdog {}".format(t_user, first))
    sim.expect_modes("Port AUTO", port="AUTO")


@scenario
def malformed_frames_do_not_confirm_state(sim):
    """Stale OFF state, panel ignores queries, short state frames arrive: no key pressed."""
    _start(sim)
    sim.panel.outputs[OUTPUTS["port"][0]] = True  # really AUTO; frame lost
    sim.panel.answers_rtr = False
    sim.every(1.0, lambda: [sim.frame(i, b"\x00\x00") for i in (0x021A1808, 0x021C1808)], start=100.0)
    sim.run(4 * MIN)
    port_keys = [k for k in sim.panel.key_presses if k[1] in OUTPUTS["port"]]
    sim.check("No key pressed for port", port_keys == [], str(sim.panel.key_presses))
    sim.expect_modes("Port still AUTO", port="AUTO")


# ----------------------------------------------------------------------
# Field replays: switch.log 2026-12-03 (cerbo-logs/, UTC), switch service
# 0.1.1 installed (no watchdog).  Panel output and pump-feedback frames are
# replayed as logged; quiet gaps are shortened.
# ----------------------------------------------------------------------

def _replay(sim, steps):
    """steps: (seconds from now, action, args...); actions: out {n: on}, run side on, restart."""
    t0 = sim.t

    def outputs(changes):
        for number, on in changes.items():
            sim.panel.outputs[number] = on
        for can_id in sorted({P.OUTPUT_BY_NUMBER[n].state_can_id for n in changes}):
            sim.panel.state_frame(can_id)

    def pump(side, on):
        sim.panel.running[side] = on
        sim.panel.send_running()

    for dt, action, *args in steps:
        if action == "out":
            sim.at(t0 + dt, lambda a=args[0]: outputs(a))
        elif action == "run":
            sim.at(t0 + dt, lambda a=args: pump(*a))
        elif action == "restart":
            sim.at(t0 + dt, sim.restart_service)
        else:
            raise ValueError(action)


@scenario
def field_20261203_panel_power_on_with_pump_test(sim):
    """15:40:18-27: after 9 days with every output OFF, the panel comes on: starboard AUTO,
    port AUTO, a 1-s starboard MANUAL test (pump runs), OFF, AUTO again.  Here the service
    starts just before (both OFF, 2-min grace): nothing to restore, no alarm."""
    _start(sim)
    _replay(sim, [
        (15, "out", {8: True}),
        (16, "out", {6: True}),
        (22, "out", {9: True}), (22, "run", "starboard", True),
        (23, "out", {8: False}), (23.4, "out", {9: False}), (23.4, "run", "starboard", False),
        (24, "out", {8: True}),
    ])
    sim.run(5 * MIN)
    sim.expect_modes("Both AUTO as the user left them", port="AUTO", starboard="AUTO")
    sim.check("Watchdog pressed no key", sim.panel.key_presses == [], str(sim.panel.key_presses))
    for side in ("port", "starboard"):
        sim.expect_events("{}: no notification".format(side), side, [])


@scenario
def field_20261203_port_off_then_cerbo_restart(sim):
    """16:33-16:55: port AUTO pumping every few minutes, then AUTO -> MANUAL -> OFF at
    16:52:01-03 (pump stops) and a Cerbo restart 81 s later.  0.1.1 left port OFF until
    17:20:56 (29 min); 0.2.x finds it OFF at the restart and restores AUTO after 2 min."""
    _start(sim, port="AUTO", starboard="AUTO")
    _replay(sim, [
        (0, "run", "port", True), (22, "run", "port", False),          # 16:33:31
        (649, "run", "port", True), (685, "run", "port", False),       # 16:44:20
        (1101, "run", "port", True),                                   # 16:51:52
        (1110, "out", {7: True}),                                      # 16:52:01 MANUAL
        (1112, "out", {6: False, 7: False}), (1112, "run", "port", False),  # 16:52:03 OFF
        (1193, "restart"),                                             # 16:53:24
    ])
    sim.run(1193 + 90)
    sim.expect_modes("Port still OFF 90 s after the restart", port="OFF", starboard="AUTO")
    sim.run(60)
    sim.expect_modes("Port AUTO 2.5 min after the restart", port="AUTO", starboard="AUTO")
    sim.expect_events("port: returned-to-AUTO notification, no anomaly", "port", ["AUTO_RESTORED"])
    sim.expect_events("starboard: untouched", "starboard", [])
    port_keys = [k for k in sim.panel.key_presses if k[1] in OUTPUTS["port"]]
    sim.check("One key press for port", len(port_keys) == 1, str(sim.panel.key_presses))


@scenario
def field_20261203_port_off_late_evening(sim):
    """22:24-23:30: port AUTO pumps, then at 22:49:16-17 MANUAL (pump runs 1 s) and OFF, with
    the AUTO bit dropping one frame before the MANUAL bit.  0.1.1 left it OFF for 41 min
    (someone selected AUTO at 23:30:23); 0.2.x restores AUTO after 30 min, at 23:19:17."""
    _start(sim, port="AUTO", starboard="AUTO")
    _replay(sim, [
        (0, "run", "port", True), (24, "run", "port", False),          # 22:24:53
        (1463, "out", {7: True}), (1463, "run", "port", True),         # 22:49:16
        (1464, "out", {6: False}), (1464.2, "run", "port", False),     # 22:49:17
        (1464.4, "out", {7: False}),
    ])
    sim.run(1464.4 + 29 * MIN)
    sim.expect_modes("Port still OFF after 29 min", port="OFF", starboard="AUTO")
    sim.run(2 * MIN)
    sim.expect_modes("Port AUTO after 30 min (field: 41 min, by hand)", port="AUTO", starboard="AUTO")
    sim.expect_events("port: returned-to-AUTO notification, no anomaly", "port", ["AUTO_RESTORED"])


def run_scenario(name, reverse_dbus_order=False):
    sim = BilgeSimulation(reverse_dbus_order=reverse_dbus_order)
    try:
        SCENARIOS[name](sim)
    finally:
        sim.close()
    return sim


def print_report(name, sim, show_log=False):
    print("=" * 78)
    print("{}  --  {}".format(name, (SCENARIOS[name].__doc__ or "").strip().splitlines()[0]))
    print("-" * 78)
    rows = sim.timeline + ([(t, "log", m) for t, m in sim.log] if show_log else [])
    for t, kind, payload in sorted(rows, key=lambda r: r[0]):
        if kind == "check":
            label, ok, detail = payload
            print("{:8.1f}s  {}  {}{}".format(t, "PASS  " if ok else "FAIL  ", label, "" if ok else "  [" + detail + "]"))
        else:
            tag = {"event": ">>     ", "notify": "NOTIFY ", "log": "  log  "}[kind]
            print("{:8.1f}s  {} {}".format(t, tag, payload))
    print("RESULT: {}".format("PASS" if sim.passed else "FAIL"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--log", action="store_true", help="interleave switch-service log lines")
    args = parser.parse_args(argv)
    if args.list:
        for name, fn in SCENARIOS.items():
            print("{:30} {}".format(name, (fn.__doc__ or "").strip().splitlines()[0]))
        return 0
    names = args.scenarios or list(SCENARIOS)
    failed = []
    for name in names:
        for reverse in (False, True):
            sim = run_scenario(name, reverse_dbus_order=reverse)
            if reverse:
                print("(D-Bus changes delivered in reverse path order)")
            print_report(name, sim, show_log=args.log)
            if not sim.passed:
                failed.append(name + (" [reversed]" if reverse else ""))
    print("=" * 78)
    print("{} scenario(s) x 2 D-Bus orders, {} failed{}".format(
        len(names), len(failed), (": " + ", ".join(failed)) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
