"""Run every scripted Scheiber panel scenario (scripts/scheiber_sim.py).

Each scenario drives the real cerbo/bridge.py through a simulated CAN bus and
virtual clock and checks what Venus OS would see.  Scenarios marked
@known_issue document an open bug and are expected to fail; if one starts
passing, the test reports an unexpected success so the marker gets removed.
"""

import importlib.util
import unittest
from pathlib import Path

SIM_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scheiber_sim.py"
_spec = importlib.util.spec_from_file_location("scheiber_sim", SIM_PATH)
sim_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sim_module)


class TestScheiberSimScenarios(unittest.TestCase):
    pass


def _make_test(name):
    def test(self):
        sim = sim_module.run_scenario(name)
        failures = [
            "{:.1f}s {}: {}".format(t, label, detail)
            for t, label, ok, detail in sim.checks
            if not ok
        ]
        self.assertTrue(sim.checks, "scenario made no checks")
        self.assertFalse(failures, "\n".join(failures))

    test.__doc__ = (sim_module.SCENARIOS[name].__doc__ or "").strip().splitlines()[0]
    if name in sim_module.KNOWN_ISSUES:
        test = unittest.expectedFailure(test)
    return test


for _name in sim_module.SCENARIOS:
    setattr(TestScheiberSimScenarios, "test_" + _name, _make_test(_name))


class TestSimulatorItself(unittest.TestCase):
    def test_frames_before_bridge_start_are_lost(self):
        sim = sim_module.Simulation(charger=False)
        sim.house.select("SHORE")
        sim.house.answer_rtr = False
        sim.start_bridge()
        sim.run(1.0)
        self.assertIsNone(sim.bridge.house_panel_applied_source)

    def test_panel_answers_bridge_rtr(self):
        sim = sim_module.Simulation(charger=False)
        sim.house.select("SHORE")
        sim.start_bridge()
        sim.run(0.5)
        self.assertGreaterEqual(sim.house.rtr_received, 1)
        self.assertEqual(sim.view()["source"], 3)

    def test_capture_parser(self):
        if not sim_module.CAPTURE_PATH.exists():
            self.skipTest("capture not present")
        frames = sim_module.load_capture()
        self.assertEqual(len(frames), 4401)
        self.assertEqual(frames[0][0], 0.0)
        house = [f for f in frames if f[1] == sim_module.B.HOUSE_PANEL_APPLIED_ID]
        self.assertEqual([f[3] for f in house], [b"\x01", b"\x02", b"\x01", b"\x04"])


if __name__ == "__main__":
    unittest.main()
