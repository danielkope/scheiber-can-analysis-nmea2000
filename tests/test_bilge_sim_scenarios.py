"""End-to-end bilge scenarios (scripts/bilge_sim.py): panel frames -> real
switch_service.py -> real Node-RED bilge flow, in both D-Bus delivery orders.
Needs Node.js."""

import shutil
import sys
import unittest
from pathlib import Path

if shutil.which("node") is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import bilge_sim
else:  # pragma: no cover
    bilge_sim = None


@unittest.skipIf(bilge_sim is None, "node not installed")
class TestBilgeSimScenarios(unittest.TestCase):
    pass


def _make_test(name, reverse):
    def test(self):
        sim = bilge_sim.run_scenario(name, reverse_dbus_order=reverse)
        failures = ["{:.1f}s {}: {}".format(t, l, d) for t, l, ok, d in sim.checks if not ok]
        self.assertTrue(sim.checks, "scenario made no checks")
        self.assertFalse(failures, "\n".join(failures))
    return test


if bilge_sim is not None:
    for _name in bilge_sim.SCENARIOS:
        setattr(TestBilgeSimScenarios, "test_" + _name, _make_test(_name, False))
        setattr(TestBilgeSimScenarios, "test_" + _name + "_reversed_dbus_order", _make_test(_name, True))


if __name__ == "__main__":
    unittest.main()
