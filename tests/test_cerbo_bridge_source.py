import hashlib
import json
from pathlib import Path
import unittest


EXPECTED_SHA256 = (
    "bc0efaca3f946e7abf436edf01802720698623fd14d3da955a5bb473fab5ca81"
)


class TestCerboBridgeSource(unittest.TestCase):
    def test_canonical_source_hash(self):
        source_path = Path(__file__).resolve().parent.parent / "cerbo" / "bridge.py"
        actual_sha256 = hashlib.sha256(source_path.read_bytes()).hexdigest()
        self.assertEqual(
            actual_sha256,
            EXPECTED_SHA256,
            "cerbo/bridge.py does not match pinned production SHA-256",
        )

        installer_path = source_path.parent / "install.sh"
        installer = installer_path.read_text(encoding="utf-8")
        self.assertIn(
            'EXPECTED_BRIDGE_SHA256="{}"'.format(EXPECTED_SHA256),
            installer,
            "cerbo/install.sh does not pin the canonical bridge SHA-256",
        )

    def test_canonical_source_version(self):
        source_path = Path(__file__).resolve().parent.parent / "cerbo" / "bridge.py"
        content = source_path.read_text(encoding="utf-8")
        self.assertIn('BRIDGE_VERSION = "5.12.2"', content)

    def test_vessel_tank_capacities(self):
        source_path = Path(__file__).resolve().parent.parent / "cerbo" / "bridge.py"
        content = source_path.read_text(encoding="utf-8")
        self.assertIn("FRESH_WATER_CAPACITY_L = 600.0", content)
        self.assertIn("DIESEL1_CAPACITY_L = 520.0", content)
        self.assertIn("DIESEL2_CAPACITY_L = 520.0", content)
        self.assertIn('None if capacity_l is None else float(capacity_l) / 1000.0', content)
        self.assertIn('"capacity_m3": svc["/Capacity"]', content)
        self.assertIn('"remaining_m3": svc["/Remaining"]', content)
        self.assertNotIn('"capacity_l": svc["/Capacity"]', content)
        self.assertNotIn('"remaining_l": svc["/Remaining"]', content)
        self.assertIn('STARTER_LOW_VOLTAGE_WARN = 12.2', content)
        self.assertIn('STARTER_LOW_VOLTAGE_ALARM = 11.8', content)
        self.assertIn('STARTER_VOLTAGE_HYSTERESIS = 0.3', content)
        self.assertIn('STARTER_ALARM_HOLD_SECONDS = 15.0', content)
        self.assertIn('/StarterVoltageAlarm', content)
        self.assertIn('HOUSE_TEMPERATURE_OFFSET_C = -40.0', content)
        self.assertIn('svc.add_path(\n                "/Dc/0/Temperature"', content)
        self.assertIn('temperature = raw_temperature + HOUSE_TEMPERATURE_OFFSET_C', content)
        self.assertIn('temperature=temperature_out', content)
        self.assertIn('soc=None', content)
        self.assertNotIn('soc = float(raw_soc)', content)
        self.assertIn('update_smart_starter_battery_alarm', content)
        self.assertIn('def request_applied_source_state(self, verbose=True):', content)
        self.assertIn('def maybe_requery_applied_source(self, now):', content)
        self.assertIn('can_id | CAN_EFF_FLAG | CAN_RTR_FLAG', content)
        self.assertIn('def setup_acsystem_service(self):', content)
        self.assertIn('AC_SYSTEM_SERVICE_NAME = "com.victronenergy.acsystem.scheiber_house"', content)
        self.assertIn('svc.add_path("/Ac/In/1/Type", 3)  # Shore', content)
        self.assertIn('svc.add_path("/Ac/In/2/Type", 2)  # Generator', content)
        self.assertIn('svc.add_path("/NrOfPhases", 1)', content)
        self.assertIn('def effective_house_source(self):', content)
        self.assertIn('MASTERVOLT_DEFAULT_ENABLED = True', content)
        self.assertIn('/Scheiber/MastervoltSupplyingHouse', content)
        self.assertIn('svc.add_path("/State", 0)', content)

        acsystem_setup = content.split(
            "def setup_acsystem_service(self):",
            1,
        )[1].split("def setup_mastervolt_inverter_service(self):", 1)[0]
        self.assertNotIn("writeable=True", acsystem_setup)

        effective_source = content.split(
            "def effective_house_source(self):",
            1,
        )[1].split("def update_ac_sources(self):", 1)[0]
        self.assertLess(
            effective_source.index("SOURCE_GENERATOR"),
            effective_source.index("self.mastervolt_inverter_state == 1"),
            "explicit House generator selection must override inverter fallback",
        )

        ramp_block = content.split(
            "# Shared AC ramp transition marker (0x02140898)",
            2,
        )[-1].split(
            "# Scheiber AC/House panel voltage telemetry",
            1,
        )[0]
        self.assertIn("external_source_selected", ramp_block)
        self.assertIn("self.mastervolt_inverter_state = 1", ramp_block)
        self.assertIn("self.mastervolt_inverter_state = 0", ramp_block)

        heartbeat_block = content.split(
            "# Scheiber AC/House panel 1Hz continuous status heartbeat frames",
            1,
        )[1].split("# Generator/AC module voltage + coarse frequency", 1)[0]
        self.assertNotIn("self.house_panel_applied_source =", heartbeat_block)
        self.assertNotIn("self.ac_panel_applied_source =", heartbeat_block)
        compile(content, "bridge.py", "exec")

    def test_acsystem_ui_patch_is_packaged_and_guarded(self):
        cerbo_dir = Path(__file__).resolve().parent.parent / "cerbo"
        patch_content = (
            cerbo_dir / "systemcalc-acinput-active-source.patch"
        ).read_text(encoding="utf-8")
        installer = (cerbo_dir / "install.sh").read_text(encoding="utf-8")
        run_script = (cerbo_dir / "service" / "run").read_text(encoding="utf-8")

        marker = "Scheiber: publish the active type for non-VE.Bus AC systems."
        self.assertIn("newvalues['/Ac/ActiveIn/Source'] = t", patch_content)
        self.assertIn(marker, patch_content)
        self.assertIn('fetch_file "systemcalc-acinput-active-source.patch"', installer)
        self.assertIn(marker, run_script)
        self.assertIn("acinput.py.pre-scheiber", run_script)
        self.assertIn("patch -N -p0", run_script)

        gui_patch = (cerbo_dir / "gui-rssystem-selector.patch").read_text(
            encoding="utf-8"
        )
        self.assertIn("Global.acInputs.sourceToText", gui_patch)
        self.assertIn("root.activeInputNumber", gui_patch)
        self.assertIn("SelectorStateText", gui_patch)
        self.assertIn("gensetStatusCodeToText", gui_patch)
        self.assertIn('generatorVoltage.value).toFixed(0)', gui_patch)
        self.assertIn('fetch_file "gui-rssystem-selector.patch"', installer)
        self.assertIn("AcInputWidget.qml.pre-scheiber", run_script)

    def test_house_charger_flow_is_source_interlocked(self):
        cerbo_dir = Path(__file__).resolve().parent.parent / "cerbo"
        flow = json.loads(
            (cerbo_dir / "node-red-house-charger-flow.json").read_text(
                encoding="utf-8"
            )
        )
        source = next(node for node in flow if node["id"] == "96b11f22fd06be6c")
        controller = next(node for node in flow if node["id"] == "95e4c21e3bf0f8a4")
        self.assertEqual(source["service"], "com.victronenergy.system/0")
        self.assertEqual(source["path"], "/Ac/ActiveIn/Source")
        self.assertIn("generatorApplied = activeSource === 2", controller["func"])
        self.assertIn(
            "const cycleActive = generatorApplied === 1 && autoCycleActive === 1",
            controller["func"],
        )
        # Manual override hands GX Relay 2 to the user: no message is emitted.
        self.assertIn("if (manualOverride === 1) {", controller["func"])
        self.assertIn("return null;", controller["func"])
        self.assertIn("autoCycleActive", controller["func"])
        self.assertIn("soc >= 92", controller["func"])
        self.assertNotIn("HousePanelAppliedSource", controller["func"])

        by_id = {node["id"]: node for node in flow}
        relay2_out = by_id["9a7a7c1afa8c3653"]
        # Never write Relay 2 on deploy/restart: that switched a manual charge off.
        self.assertIn(relay2_out.get("initial"), ("", None))
        relay2_in = by_id["c4a1e7d2b9f03a61"]
        self.assertEqual(relay2_in["path"], "/Relay/1/State")
        self.assertEqual(by_id[relay2_in["wires"][0][0]]["rules"][0]["to"], "relay2")
        tick = by_id["e3f70b6c2d9a4158"]
        self.assertEqual(tick["wires"], [["95e4c21e3bf0f8a4"]])
        self.assertIn("if (!ready)", controller["func"])
        # Empty D-Bus values must not read as 0 (override OFF -> charger off).
        self.assertIn("function valid(v)", controller["func"])
        self.assertNotIn("Number(msg.manualOverride)", controller["func"])
        for key in ("soc", "manualOverride", "activeSource", "relay2"):
            self.assertIn('"{}"'.format(key), controller["initialize"])

        installer = (cerbo_dir / "install.sh").read_text(encoding="utf-8")
        self.assertIn('fetch_file "node-red-house-charger-flow.json"', installer)


if __name__ == "__main__":
    unittest.main()
