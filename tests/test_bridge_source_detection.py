"""Behaviour tests for House AC source detection in cerbo/bridge.py.

The real Bridge class is exercised with D-Bus, GLib and vedbus replaced by
the in-memory stubs from scripts/scheiber_sim.py, so these run on any machine
without Venus OS.
"""

import importlib.util
import struct
import time
import unittest
from pathlib import Path

BRIDGE_PATH = Path(__file__).resolve().parent.parent / "cerbo" / "bridge.py"


_SIM_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scheiber_sim.py"
_sim_spec = importlib.util.spec_from_file_location("scheiber_sim_loader", _SIM_PATH)
_sim = importlib.util.module_from_spec(_sim_spec)
_sim_spec.loader.exec_module(_sim)

# A separate bridge module instance with the real `time` module (the
# simulator's own instance runs on a virtual clock).
B = _sim.load_bridge_module("scheiber_bridge_under_test")


class FakeCan:
    def __init__(self):
        self.sent = []

    def send(self, frame):
        self.sent.append(frame)

    def rtr_ids(self):
        out = []
        for frame in self.sent:
            raw, _dlc, _payload = struct.unpack("=IB3x8s", frame)
            if raw & B.CAN_RTR_FLAG:
                out.append(raw & B.CAN_EFF_MASK)
        return out


class BridgeHarness(B.Bridge):
    def __init__(self):
        self.logs = []
        super().__init__()

    def log(self, msg):
        self.logs.append(msg)

    # External integrations that need a real Venus device.
    def connect_can(self):
        return False

    def setup_name_owner_watch(self, *a, **k):
        pass

    def log_victron_ac_configuration(self, *a, **k):
        pass

    def schedule_manager_discovery(self, *a, **k):
        pass

    def refresh_manager_cache(self, *a, **k):
        pass


def make_bridge(with_can=True):
    b = BridgeHarness()
    b.set_all_connected(1)
    if with_can:
        b.can = FakeCan()
    return b


def send_frame(b, can_id, data, rtr=False):
    raw = can_id | B.CAN_EFF_FLAG | (B.CAN_RTR_FLAG if rtr else 0)
    data = bytes(data)
    b.process_can(struct.pack("=IB3x8s", raw, len(data), data.ljust(8, b"\0")))


def active_input(b):
    return b.acsystem_service["/Ac/ActiveIn/ActiveInput"]


class TestHouseSourceDetection(unittest.TestCase):
    def test_shore_and_generator_map_to_victron_inputs(self):
        b = make_bridge()
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        self.assertEqual(active_input(b), 0)  # /Ac/In/1/Type = 3 (Shore)
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_GENERATOR])
        self.assertEqual(active_input(b), 1)  # /Ac/In/2/Type = 2 (Generator)

    def test_foreign_rtr_does_not_overwrite_shore(self):
        b = make_bridge()
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        # Another node asks for the applied state.  Give the RTR frame a valid
        # source byte so only the RTR guard (not value validation) can stop it.
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_GENERATOR], rtr=True)
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_OFF] * 8, rtr=True)
        self.assertEqual(b.house_panel_applied_source, B.SOURCE_SHORE)
        self.assertEqual(active_input(b), 0)

    def test_invalid_applied_value_is_ignored(self):
        b = make_bridge()
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [0x00])
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [0x03])
        self.assertEqual(b.house_panel_applied_source, B.SOURCE_SHORE)
        self.assertEqual(active_input(b), 0)

    def test_kernel_filter_masks_rtr_flag(self):
        source = BRIDGE_PATH.read_text(encoding="utf-8")
        self.assertIn("CAN_EFF_MASK | CAN_EFF_FLAG | CAN_RTR_FLAG", source)

    def test_generator_selected_counts_only_while_running(self):
        b = make_bridge()
        b.startup_resync_active = False
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_GENERATOR])
        for state, expected in (
            ("RUNNING", 1),
            ("RUNNING_SETTLED", 1),
            ("STOPPING", 0xF0),
            ("STOPPED", 0xF0),
            ("OFF_IDLE", 0xF0),
            ("STARTING", 0xF0),  # cranking, incl. a start that never runs
            ("UNKNOWN", 0xF0),  # resync over without running evidence
        ):
            b.actual_state = state
            b.timer_tick()
            self.assertEqual(active_input(b), expected, state)
        # The raw selector stays visible even when it is not the active input.
        self.assertEqual(
            b.service["/Scheiber/HousePanelSelectorSource"], B.SOURCE_GENERATOR
        )
        self.assertNotEqual(
            b.service["/Scheiber/HousePanelAppliedSource"], B.SOURCE_GENERATOR
        )

    def test_generator_selected_with_unknown_state_trusted_during_resync(self):
        b = make_bridge()
        self.assertEqual(b.actual_state, "UNKNOWN")
        self.assertTrue(b.startup_resync_active)
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_GENERATOR])
        self.assertEqual(active_input(b), 1)
        b.startup_resync_active = False
        b.timer_tick()
        self.assertEqual(active_input(b), 0xF0)

    def test_shore_is_unaffected_by_generator_state(self):
        b = make_bridge()
        b.actual_state = "STOPPED"
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        b.timer_tick()
        self.assertEqual(active_input(b), 0)


class TestGeneratorStopEvidence(unittest.TestCase):
    """0x005A1020 is measured on the House bus (capture 144.5-168.9 s)."""

    def freq(self, b, hz):
        raw = int(round(hz * 10))
        send_frame(b, B.GEN_FREQ_ID, [raw & 0xFF, raw >> 8])

    def test_zero_hz_ignored_while_house_not_on_generator(self):
        b = make_bridge()
        b.startup_resync_active = False
        b.actual_state = "RUNNING_SETTLED"
        for selector in (B.SOURCE_SHORE, B.SOURCE_OFF, None):
            b.house_panel_applied_source = selector
            self.freq(b, 0.0)
            self.assertEqual(b.actual_state, "RUNNING_SETTLED", selector)

    def test_zero_hz_confirms_stop_while_house_on_generator(self):
        b = make_bridge()
        b.startup_resync_active = False
        b.actual_state = "STOPPING"
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_GENERATOR])
        self.freq(b, 0.0)
        self.assertEqual(b.actual_state, "STOPPED")

    def test_state_00_still_settles_off_on_shore(self):
        b = make_bridge()
        b.startup_resync_active = False
        b.actual_state = "STOPPING"
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        send_frame(b, B.GEN_STATE_ID, [0x00])
        self.assertEqual(b.actual_state, "OFF_IDLE")


class TestAppliedSourceRequery(unittest.TestCase):
    def test_requeries_quickly_while_house_source_unknown(self):
        b = make_bridge()
        t0 = 1000.0
        b.last_applied_source_query = t0
        b.maybe_requery_applied_source(t0 + 1.0)
        self.assertEqual(b.can.rtr_ids(), [])
        b.maybe_requery_applied_source(t0 + B.APPLIED_SOURCE_QUERY_UNKNOWN_INTERVAL)
        self.assertEqual(
            b.can.rtr_ids(), [B.HOUSE_PANEL_APPLIED_ID, B.AC_PANEL_APPLIED_ID]
        )
        self.assertTrue(any("still unknown" in line for line in b.logs))

    def test_requeries_slowly_once_known(self):
        b = make_bridge()
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        t0 = 1000.0
        b.last_applied_source_query = t0
        b.maybe_requery_applied_source(t0 + B.APPLIED_SOURCE_QUERY_UNKNOWN_INTERVAL)
        self.assertEqual(b.can.rtr_ids(), [])
        b.maybe_requery_applied_source(t0 + B.APPLIED_SOURCE_QUERY_INTERVAL)
        self.assertEqual(len(b.can.rtr_ids()), 2)

    def test_timer_tick_sends_requery_and_reply_restores_shore(self):
        b = make_bridge()
        b.last_applied_source_query = time.monotonic() - 3600
        b.timer_tick()
        self.assertIn(B.HOUSE_PANEL_APPLIED_ID, b.can.rtr_ids())
        self.assertEqual(active_input(b), 0xF0)
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        self.assertEqual(active_input(b), 0)

    def test_no_query_without_can_socket(self):
        b = make_bridge(with_can=False)
        b.maybe_requery_applied_source(time.monotonic() + 3600)  # must not raise

    def test_unchanged_periodic_reply_is_not_logged_again(self):
        b = make_bridge()
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        rx = [line for line in b.logs if line.startswith("RX House panel applied")]
        self.assertEqual(len(rx), 1)


class TestCallbackResilience(unittest.TestCase):
    def test_timer_tick_survives_exceptions(self):
        b = make_bridge()

        def boom(*a):
            raise ValueError("boom")

        b.refresh_manager_cache = boom
        self.assertTrue(b.timer_tick())
        self.assertTrue(b.timer_tick())
        errors = [line for line in b.logs if "unexpected exception in timer tick" in line]
        self.assertEqual(len(errors), 1)  # rate-limited
        self.assertIn("ValueError", errors[0])

    def test_failing_requery_does_not_skip_publication(self):
        b = make_bridge()

        def boom(now):
            raise ValueError("boom")

        b.maybe_requery_applied_source = boom
        send_frame(b, B.HOUSE_PANEL_APPLIED_ID, [B.SOURCE_SHORE])
        b.acsystem_service["/Ac/ActiveIn/ActiveInput"] = 0xF0
        self.assertTrue(b.timer_tick())
        self.assertEqual(active_input(b), 0)  # later steps still ran
        self.assertTrue(any("applied-source re-query" in line for line in b.logs))

    def test_query_send_failures_are_rate_limited(self):
        b = make_bridge()

        def fail(frame):
            raise OSError(105, "No buffer space available")

        b.can.send = fail
        for _ in range(20):
            b.request_applied_source_state(verbose=False)
        failures = [line for line in b.logs if "query failed" in line]
        self.assertEqual(len(failures), 2)  # once per panel per minute

    def test_can_event_survives_frame_processing_exception(self):
        b = make_bridge()
        good = struct.pack(
            "=IB3x8s", B.HOUSE_PANEL_APPLIED_ID | B.CAN_EFF_FLAG, 1, b"\x02".ljust(8, b"\0")
        )

        class OneShotSocket(FakeCan):
            def __init__(self, frames):
                super().__init__()
                self.frames = list(frames)

            def recv(self, size):
                if not self.frames:
                    raise BlockingIOError()
                return self.frames.pop(0)

        b.can = OneShotSocket([good, good])
        calls = []
        real = b.process_can

        def flaky(frame):
            calls.append(frame)
            if len(calls) == 1:
                raise KeyError("decode bug")
            return real(frame)

        b.process_can = flaky
        self.assertTrue(b.on_can_event(None, B.GLib.IO_IN))
        self.assertEqual(len(calls), 2)
        self.assertEqual(b.house_panel_applied_source, B.SOURCE_SHORE)
        self.assertTrue(any("CAN frame processing" in line for line in b.logs))


if __name__ == "__main__":
    unittest.main()
