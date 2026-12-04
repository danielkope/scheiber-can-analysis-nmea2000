import importlib.util
import subprocess
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL_PATH = ROOT / "cerbo" / "scheiber_switch_protocol.py"
spec = importlib.util.spec_from_file_location("scheiber_switch_protocol", PROTOCOL_PATH)
protocol = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = protocol
spec.loader.exec_module(protocol)


class SwitchProtocolTests(unittest.TestCase):
    def test_complete_logical_mapping(self):
        self.assertEqual(len(protocol.CHANNELS), 10)
        self.assertEqual(len(protocol.PHYSICAL_OUTPUTS), 12)
        self.assertEqual(set(protocol.OUTPUT_BY_NUMBER), set(range(1, 13)))
        expected = {
            1: (0x02, 0x02161808, 1),
            2: (0x05, 0x02161808, 2),
            3: (0x03, 0x02181808, 1),
            4: (0x06, 0x02181808, 2),
            5: (0x04, 0x021A1808, 1),
            6: (0x08, 0x021A1808, 2),
            7: (0x0C, 0x021C1808, 1),
            8: (0x09, 0x021C1808, 2),
            9: (0x0D, 0x021E1808, 1),
            10: (0x0A, 0x021E1808, 2),
            11: (0x0B, 0x02201808, 1),
            12: (0x07, 0x02201808, 2),
        }
        for number, values in expected.items():
            output = protocol.OUTPUT_BY_NUMBER[number]
            self.assertEqual((output.key_code, output.state_can_id, output.state_slot), values)

    def test_water_pump_is_enable_toggle_not_auto_mode(self):
        water = protocol.CHANNEL_BY_ID["fresh_water_pump"]
        self.assertEqual(water.ui_type, protocol.UI_TYPE_TOGGLE)
        self.assertFalse(water.persisted_auto)
        self.assertEqual(water.output, 10)
        self.assertEqual(water.running_signal, "fresh_water_pump_running")

    def test_state_frame_layout(self):
        decoded = protocol.decode_output_state(0x02201808, bytes.fromhex("0000010100000000"))
        self.assertEqual(decoded, {11: True, 12: False})
        decoded = protocol.decode_output_state(0x02201808, bytes.fromhex("0000000000000101"))
        self.assertEqual(decoded, {11: False, 12: True})
        with self.assertRaises(ValueError):
            protocol.decode_output_state(0x02161808, b"\x00")

    def test_running_bits(self):
        self.assertEqual(
            protocol.decode_running(b"\x07"),
            {
                "fresh_water_pump_running": True,
                "bilge_port_running": True,
                "bilge_starboard_running": True,
            },
        )
        self.assertEqual(protocol.decode_running(b"\x00")["bilge_port_running"], False)
        with self.assertRaises(ValueError):
            protocol.decode_running(b"")

    def test_exact_key_payloads(self):
        press, release = protocol.build_key_payloads(0x05)
        self.assertEqual(press.hex().upper(), "0000000185")
        self.assertEqual(release.hex().upper(), "0000000105")

    def test_binary_commands_require_known_state(self):
        deck = protocol.CHANNEL_BY_ID["deck_floodlight"]
        with self.assertRaises(protocol.UnknownStateError):
            protocol.plan_binary(deck, None, True)
        self.assertEqual(protocol.plan_binary(deck, False, False), [])
        step = protocol.plan_binary(deck, False, True)[0]
        self.assertEqual(step.key_code, 0x05)
        self.assertEqual(step.expected_outputs, ((2, True),))

    def test_bilge_mode_decode(self):
        self.assertEqual(protocol.bilge_mode(False, False), protocol.MODE_OFF)
        self.assertEqual(protocol.bilge_mode(True, False), protocol.MODE_AUTO)
        self.assertEqual(protocol.bilge_mode(True, True), protocol.MODE_MANUAL)
        self.assertEqual(protocol.bilge_mode(False, True), protocol.MODE_INVALID)
        self.assertEqual(protocol.bilge_mode(None, False), protocol.MODE_UNKNOWN)

    def test_bilge_native_state_is_mode_plus_activity_lamp(self):
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_OFF, False), (0, 0))
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_AUTO, False), (0, 1))
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_AUTO, True), (1, 1))
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_MANUAL, False), (1, 0))
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_MANUAL, True), (1, 0))
        # Unexpected activity while OFF is deliberately visible on the ON lamp.
        self.assertEqual(protocol.bilge_mode_to_dbus(protocol.MODE_OFF, True), (1, 0))

    def test_every_bilge_transition_has_safe_intermediates(self):
        channel = protocol.CHANNEL_BY_ID["bilge_port"]
        modes = (protocol.MODE_OFF, protocol.MODE_AUTO, protocol.MODE_MANUAL)
        for source in modes:
            source_bits = protocol.bilge_target_bits(source)
            for target in modes:
                with self.subTest(source=source, target=target):
                    steps = protocol.plan_bilge(channel, source_bits[0], source_bits[1], target)
                    outputs = {6: source_bits[0], 7: source_bits[1]}
                    for step in steps:
                        outputs.update(dict(step.expected_outputs))
                        self.assertNotEqual(
                            protocol.bilge_mode(outputs[6], outputs[7]),
                            protocol.MODE_INVALID,
                        )
                    self.assertEqual((outputs[6], outputs[7]), protocol.bilge_target_bits(target))

    def test_exact_bilge_sequences(self):
        port = protocol.CHANNEL_BY_ID["bilge_port"]
        self.assertEqual(
            [step.key_code for step in protocol.plan_bilge(port, False, False, protocol.MODE_MANUAL)],
            [0x08, 0x0C],
        )
        self.assertEqual(
            [step.key_code for step in protocol.plan_bilge(port, True, True, protocol.MODE_OFF)],
            [0x0C, 0x08],
        )
        starboard = protocol.CHANNEL_BY_ID["bilge_starboard"]
        self.assertEqual(
            [step.key_code for step in protocol.plan_bilge(starboard, True, False, protocol.MODE_MANUAL)],
            [0x0D],
        )

    def test_invalid_bilge_state_is_never_commanded(self):
        channel = protocol.CHANNEL_BY_ID["bilge_port"]
        with self.assertRaises(protocol.InvalidStateError):
            protocol.plan_bilge(channel, False, True, protocol.MODE_OFF)
        with self.assertRaises(protocol.UnknownStateError):
            protocol.plan_bilge(channel, None, None, protocol.MODE_AUTO)

    def test_state_model_sync_and_running_are_independent(self):
        model = protocol.StateModel()
        self.assertEqual(model.missing_state_ids(), protocol.STATE_IDS)
        for can_id in protocol.STATE_IDS:
            model.apply(can_id, bytes.fromhex("0000000000000000"))
        self.assertEqual(model.missing_state_ids(), ())
        water = protocol.CHANNEL_BY_ID["fresh_water_pump"]
        self.assertFalse(model.binary_state(water))
        self.assertIsNone(model.running_state(water))
        model.apply(protocol.DIGITAL_INPUT_ID, b"\x01")
        self.assertTrue(model.running_state(water))
        self.assertFalse(model.binary_state(water))

    def test_steaming_and_navigation_remain_separate_feedback_channels(self):
        steaming = protocol.CHANNEL_BY_ID["steaming_light"]
        navigation = protocol.CHANNEL_BY_ID["navigation_lights"]
        self.assertEqual(steaming.output, 5)
        self.assertEqual(navigation.output, 3)
        self.assertEqual(protocol.plan_binary(steaming, False, True)[0].key_code, 0x04)
        self.assertEqual(protocol.plan_binary(navigation, False, True)[0].key_code, 0x03)


class BilgeAutoRestoreTests(unittest.TestCase):
    PORT = "bilge_port"

    def make(self):
        return protocol.BilgeAutoRestore(off_seconds=1800, manual_seconds=900, sync_grace_seconds=120)

    def test_watches_both_bilges_only(self):
        self.assertEqual(set(self.make().watch), {"bilge_port", "bilge_starboard"})

    def test_off_found_at_sync_gets_the_short_grace(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        self.assertIsNone(w.due(self.PORT, 119.0))
        self.assertEqual(w.remaining(self.PORT, 100.0), 20.0)
        self.assertIn("(re)start", w.due(self.PORT, 120.0))

    def test_off_selected_while_watched_gets_thirty_minutes(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_AUTO, 0.0)
        w.observe(self.PORT, protocol.MODE_OFF, 10.0)
        self.assertIsNone(w.due(self.PORT, 10.0 + 1799))
        self.assertEqual(w.due(self.PORT, 10.0 + 1800), "OFF for 30 min")

    def test_manual_and_transient_invalid(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_AUTO, 0.0)
        w.observe(self.PORT, protocol.MODE_INVALID, 5.0)  # mid key sequence
        self.assertIsNone(w.due(self.PORT, 10_000.0))
        w.observe(self.PORT, protocol.MODE_MANUAL, 5.3)
        self.assertIsNone(w.due(self.PORT, 5.3 + 899))
        self.assertEqual(w.due(self.PORT, 5.3 + 900), "MANUAL for 15 min")

    def test_auto_and_unknown_are_never_acted_on(self):
        w = self.make()
        for mode in (protocol.MODE_AUTO, protocol.MODE_UNKNOWN):
            w.observe(self.PORT, mode, 0.0)
            self.assertIsNone(w.due(self.PORT, 1e6))
            self.assertIsNone(w.remaining(self.PORT, 1e6))

    def test_reconnect_restarts_the_clock_as_a_sync(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_AUTO, 0.0)
        w.observe(self.PORT, protocol.MODE_UNKNOWN, 50.0)
        w.observe(self.PORT, protocol.MODE_OFF, 60.0)
        self.assertIsNotNone(w.due(self.PORT, 180.0))

    def test_success_is_reported_and_resets(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        reason = w.due(self.PORT, 120.0)
        self.assertIsNone(w.record_attempt(self.PORT, 120.0, reason, accepted=True))
        event = w.observe(self.PORT, protocol.MODE_AUTO, 120.3)
        self.assertTrue(event.startswith("RESTORED: found OFF"))
        # Switched OFF again by hand: a new 30-minute episode, no stale retries.
        self.assertIsNone(w.observe(self.PORT, protocol.MODE_OFF, 200.0))
        self.assertIsNone(w.due(self.PORT, 200.0 + 1799))

    def test_failures_are_reported_once_and_retried_with_backoff(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        failure = w.record_attempt(self.PORT, 120.0, "r", accepted=False, error="refused")
        self.assertIn("FAILED", failure)
        self.assertIn("refused", failure)
        self.assertIsNone(w.due(self.PORT, 179.0))
        self.assertIsNotNone(w.due(self.PORT, 180.0))
        self.assertIsNone(w.record_attempt(self.PORT, 180.0, "r", accepted=True))
        self.assertIsNone(w.command_failed(self.PORT, "timeout"))  # already reported
        w.record_attempt(self.PORT, 240.0, "r", accepted=True)
        self.assertIsNone(w.due(self.PORT, 240.0 + 599))  # third failure: slow retries
        self.assertIsNotNone(w.due(self.PORT, 240.0 + 600))

    def test_command_fault_of_our_attempt_is_reported(self):
        w = self.make()
        self.assertIsNone(w.command_failed(self.PORT, "timeout"))  # not ours
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        w.record_attempt(self.PORT, 120.0, "r", accepted=True)
        self.assertIn("timeout", w.command_failed(self.PORT, "timeout"))

    def test_confirmation_requests_defer_and_count(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        self.assertEqual(w.defer_for_confirmation(self.PORT, 122.0), 1)
        self.assertIsNone(w.due(self.PORT, 121.0))
        self.assertIsNotNone(w.due(self.PORT, 122.0))
        w.record_attempt(self.PORT, 122.0, "r", accepted=True)
        self.assertEqual(w.confirmations_requested(self.PORT), 0)


    def test_unconfirmed_state_is_reported_and_asked_again(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        for _ in range(3):
            w.defer_for_confirmation(self.PORT, 120.0)
        failure = w.confirmation_failed(self.PORT, 130.0, "r", "no answer")
        self.assertIn("AUTO not selected (no answer)", failure)
        self.assertEqual(w.confirmations_requested(self.PORT), 0)
        self.assertIsNone(w.due(self.PORT, 189.0))
        self.assertIsNotNone(w.due(self.PORT, 190.0))
        self.assertIsNone(w.confirmation_failed(self.PORT, 190.0, "r", "no answer"))  # once


    def test_short_outage_with_same_mode_continues_the_episode(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_AUTO, 0.0)
        w.observe(self.PORT, protocol.MODE_OFF, 10.0)        # chosen while watched
        w.observe(self.PORT, protocol.MODE_UNKNOWN, 300.0)   # bus glitch
        w.observe(self.PORT, protocol.MODE_OFF, 307.0)
        self.assertIsNone(w.due(self.PORT, 307.0 + 200))     # not the 2 min grace
        self.assertEqual(w.due(self.PORT, 10.0 + 1800), "OFF for 30 min")

    def test_long_outage_or_changed_mode_is_a_sync(self):
        for gap, mode in ((120.0, protocol.MODE_OFF), (7.0, protocol.MODE_MANUAL)):
            w = self.make()
            w.observe(self.PORT, protocol.MODE_AUTO, 0.0)
            w.observe(self.PORT, protocol.MODE_OFF, 10.0)
            w.observe(self.PORT, protocol.MODE_UNKNOWN, 300.0)
            w.observe(self.PORT, mode, 300.0 + gap)
            if mode == protocol.MODE_OFF:
                self.assertIsNotNone(w.due(self.PORT, 300.0 + gap + 120))
            else:
                self.assertIsNone(w.due(self.PORT, 300.0 + gap + 899))

    def test_invalid_is_reported_once_after_the_grace(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_INVALID, 0.0)
        self.assertIsNone(w.invalid_report(self.PORT, 119.0))
        self.assertIn("invalid", w.invalid_report(self.PORT, 120.0))
        self.assertIsNone(w.invalid_report(self.PORT, 500.0))
        self.assertIsNone(w.due(self.PORT, 1e6))

    def test_unanswered_confirmations_back_off(self):
        w = self.make()
        w.observe(self.PORT, protocol.MODE_OFF, 0.0)
        t = 120.0
        for _ in range(2):
            w.confirmation_failed(self.PORT, t, "r", "no answer")
            t += 60.0
            self.assertIsNotNone(w.due(self.PORT, t))
        w.confirmation_failed(self.PORT, t, "r", "no answer")
        self.assertIsNone(w.due(self.PORT, t + 599))
        self.assertIsNotNone(w.due(self.PORT, t + 600))


class RuntimeSourceTests(unittest.TestCase):
    def test_service_source_safety_guards(self):
        source = (ROOT / "cerbo" / "switch_service.py").read_text(encoding="utf-8")
        self.assertIn("com.victronenergy.switch.scheiber", source)
        self.assertIn('SWITCH_TX_ENABLED", "1"', source)
        self.assertIn("physical state is UNKNOWN", source)
        self.assertIn("no direct output forcing", source.lower())
        self.assertNotIn("0x02361808", source)
        self.assertNotIn("CMD_S_TOR", source)
        self.assertIn("no matching output-state feedback", source)
        # The bilge watchdog presses a toggling key only on a confirmed state.
        self.assertIn("def bilge_state_confirmed", source)
        self.assertIn("self.bilge_state_confirmed(channel, reason, now)", source)
        self.assertNotIn("using last known state", source)
        # Freshness only from a decoded frame; hold off after others' keys.
        self.assertLess(source.index("self.model.apply(can_id, data)"),
                        source.index("self.state_frame_seen[can_id] = now"))
        self.assertIn("BILGE_KEY_HOLDOFF_SECONDS", source)
        self.assertIn('if origin == "watchdog":', source)
        self.assertIn('"/Scheiber/BilgeAutoRestore/PauseMinutes"', source)

    def test_native_paths_and_running_inputs_are_present(self):
        source = (ROOT / "cerbo" / "switch_service.py").read_text(encoding="utf-8")
        self.assertIn("/SwitchableOutput/", source)
        self.assertIn("/GenericInput/", source)
        self.assertIn("bilge_port_running", source)
        self.assertIn("bilge_starboard_running", source)
        self.assertIn("fresh_water_pump_running", source)
        self.assertIn("Fresh Water Pump Activity", source)
        self.assertIn("Port Bilge Pump Activity", source)
        self.assertIn('Settings/PrimaryLabel", "Motor"', source)
        self.assertIn("bilge_mode_to_dbus(mode, running=bool(running))", source)

    def test_python_sources_compile(self):
        subprocess.run(
            [sys.executable, "-m", "py_compile",
             str(ROOT / "cerbo" / "scheiber_switch_protocol.py"),
             str(ROOT / "cerbo" / "switch_service.py")],
            check=True,
        )

    def test_shell_sources_parse(self):
        for path in (
            ROOT / "cerbo" / "install.sh",
            ROOT / "cerbo" / "uninstall.sh",
            ROOT / "cerbo" / "service-switch" / "run",
        ):
            subprocess.run(["sh", "-n", str(path)], check=True)

    def test_installer_deploys_both_services(self):
        source = (ROOT / "cerbo" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("scheiber-switch", source)
        self.assertIn("scheiber_switch_protocol.py", source)
        self.assertIn("switch_service.py", source)
        self.assertIn("SWITCH_TX_ENABLED", source)
        self.assertIn("python3 -m py_compile", source)
        self.assertIn("EXPECTED_BRIDGE_SHA256", source)

    def test_handover_contains_required_field_gates(self):
        source = (ROOT / "docs" / "SWITCH_SERVICE_HANDOVER.md").read_text(encoding="utf-8")
        self.assertIn("Deck Floodlight", source)
        self.assertIn("AUTO-triggered", source)
        self.assertIn("Never assume OFF", source)
        self.assertIn("Node-RED", source)
        self.assertIn("Do not automatically stop", source)
        self.assertIn("Auto + On", source)
        self.assertIn("pressure system is enabled", source)


if __name__ == "__main__":
    unittest.main()
