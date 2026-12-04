"""Size-capped service logs (bridge 5.12.2, switch service 0.2.1)."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_proto_spec = importlib.util.spec_from_file_location(
    "scheiber_switch_protocol_logs", ROOT / "cerbo" / "scheiber_switch_protocol.py"
)
protocol = importlib.util.module_from_spec(_proto_spec)
sys.modules[_proto_spec.name] = protocol
_proto_spec.loader.exec_module(protocol)

_sim_spec = importlib.util.spec_from_file_location(
    "scheiber_sim_logs", ROOT / "scripts" / "scheiber_sim.py"
)
_sim = importlib.util.module_from_spec(_sim_spec)
sys.modules[_sim_spec.name] = _sim
_sim_spec.loader.exec_module(_sim)
B = _sim.load_bridge_module("scheiber_bridge_logs")


class RotationCases:
    """Shared cases; subclasses set append(path, line, max_bytes, backups)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="logrot-"))
        self.path = self.dir / "svc.log"

    def write(self, text, max_bytes=20, backups=3):
        self.append(str(self.path), text, max_bytes, backups)

    def test_appends_below_the_cap(self):
        self.write("a\n")
        self.write("b\n")
        self.assertEqual(self.path.read_text(), "a\nb\n")
        self.assertFalse((self.dir / "svc.log.1").exists())

    def test_rotates_once_the_cap_is_reached(self):
        self.write("x" * 19 + "\n")  # 20 bytes: at the cap
        self.write("next\n")
        self.assertEqual(self.path.read_text(), "next\n")
        self.assertEqual((self.dir / "svc.log.1").read_text(), "x" * 19 + "\n")

    def test_keeps_only_the_configured_backups(self):
        for i in range(6):
            self.write(f"{i}" * 19 + "\n")
        self.assertEqual(self.path.read_text(), "5" * 19 + "\n")
        self.assertEqual((self.dir / "svc.log.1").read_text(), "4" * 19 + "\n")
        self.assertEqual((self.dir / "svc.log.2").read_text(), "3" * 19 + "\n")
        self.assertEqual((self.dir / "svc.log.3").read_text(), "2" * 19 + "\n")
        self.assertFalse((self.dir / "svc.log.4").exists())

    def test_oversized_existing_log_is_rotated_away_not_deleted(self):
        # The 663 MB bridge.log on the Cerbo: the first line after the update
        # moves it to .1; it is dropped only after `backups` more rotations.
        self.path.write_text("old\n" * 100)
        self.write("new\n")
        self.assertEqual(self.path.read_text(), "new\n")
        self.assertEqual((self.dir / "svc.log.1").read_text(), "old\n" * 100)

    def test_creates_a_missing_log(self):
        self.write("first\n")
        self.assertEqual(self.path.read_text(), "first\n")


class SwitchServiceLogRotation(RotationCases, unittest.TestCase):
    @staticmethod
    def append(path, line, max_bytes, backups):
        protocol.append_log_line(path, line, max_bytes, backups)

    def test_defaults(self):
        self.assertEqual(protocol.LOG_MAX_BYTES, 25 * 1024 * 1024)
        self.assertEqual(protocol.LOG_BACKUPS, 3)


class BridgeLogRotation(RotationCases, unittest.TestCase):
    @staticmethod
    def append(path, line, max_bytes, backups):
        B.append_log_line(path, line, max_bytes, backups)

    def test_defaults(self):
        self.assertEqual(B.LOG_MAX_BYTES, 25 * 1024 * 1024)
        self.assertEqual(B.LOG_BACKUPS, 3)

    def test_bridge_log_uses_the_capped_writer(self):
        bridge = B.Bridge.__new__(B.Bridge)
        old = B.LOGFILE
        try:
            B.LOGFILE = str(self.path)
            self.path.write_text("y" * 20)
            saved = B.LOG_MAX_BYTES
            B.LOG_MAX_BYTES = 10
            try:
                bridge.log("hello")
            finally:
                B.LOG_MAX_BYTES = saved
        finally:
            B.LOGFILE = old
        self.assertTrue((self.dir / "svc.log.1").exists())
        self.assertTrue(self.path.read_text().endswith(" hello\n"))


if __name__ == "__main__":
    unittest.main()
