"""Run the real Node-RED shore power watch (AC power flow) in the flow runner (needs Node.js).

The bridge (5.12.3) publishes "<time> LOST: ..." / "<time> RESTORED: ..." on
/Scheiber/ShorePower/Event; the flow turns each new event into one Venus
notification and ignores the value the input node reports right after a
Node-RED (re)start.
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLOW_PATH = ROOT / "cerbo" / "node-red-ac-power-flow.json"
RUNNER_PATH = ROOT / "scripts" / "nodered_flow_runner.js"
SERVICE = "com.victronenergy.genset.scheiber"
EVENT_PATH = "/Scheiber/ShorePower/Event"
NOTIFY_ID = "shore_power_notification"

LOST = "2026-12-04 13:43:56 LOST: House selector on SHORE but no shore voltage on the House bus for 60 s (charger AC 0 V)"
RESTORED = "2026-12-04 13:45:35 RESTORED: shore voltage back on the House bus (charger AC 217 V) after 3 min"


def run_flow(events):
    """events: (seconds, value) on the event path; returns the notifications."""
    lines = "".join(
        json.dumps({"t": t, "service": SERVICE, "path": EVENT_PATH, "value": v}) + "\n"
        for t, v in events
    )
    out = subprocess.run(
        ["node", str(RUNNER_PATH), str(FLOW_PATH)],
        input=lines, check=True, capture_output=True, text=True,
    ).stdout
    notes = []
    for line in out.splitlines():
        rec = json.loads(line)
        if rec.get("node") == NOTIFY_ID:
            notes.append((rec["t"], rec["msg"]["event"], rec["msg"]["type"], rec["msg"]["title"]))
    return notes


class TestShorePowerFlowWiring(unittest.TestCase):
    def test_event_input_reaches_the_notification_injector(self):
        nodes = {n["id"]: n for n in json.loads(FLOW_PATH.read_text(encoding="utf-8"))}
        self.assertEqual(nodes["shore_power_event_in"]["path"], EVENT_PATH)
        self.assertEqual(nodes["shore_power_event_in"]["service"], SERVICE)
        self.assertEqual(nodes["shore_power_event_in"]["wires"], [["shore_power_watch"]])
        self.assertEqual(nodes["shore_power_watch"]["wires"], [[NOTIFY_ID]])
        self.assertEqual(nodes[NOTIFY_ID]["type"], "victron-inject")
        for node_id in ("shore_power_event_in", "shore_power_watch", NOTIFY_ID):
            self.assertEqual(nodes[node_id]["z"], "scheiber_ac_power_tab")


@unittest.skipIf(shutil.which("node") is None, "node not installed")
class TestShorePowerWatch(unittest.TestCase):
    def test_lost_then_restored(self):
        notes = run_flow([(0, ""), (100, LOST), (300, RESTORED)])
        self.assertEqual(
            notes,
            [(100, "SHORE_LOST", 1, "Shore Power Lost"), (300, "SHORE_RESTORED", 2, "Shore Power Restored")],
        )

    def test_value_after_a_restart_is_history(self):
        # Node-RED restarted during an outage: the input reports the last event.
        self.assertEqual(run_flow([(0, LOST), (200, LOST)]), [])

    def test_repeated_value_notifies_once(self):
        notes = run_flow([(0, ""), (100, LOST), (105, LOST)])
        self.assertEqual([n[1] for n in notes], ["SHORE_LOST"])

    def test_a_new_outage_notifies_again(self):
        second = LOST.replace("13:43:56", "15:00:00")
        notes = run_flow([(0, ""), (100, LOST), (300, RESTORED), (900, second)])
        self.assertEqual([n[1] for n in notes], ["SHORE_LOST", "SHORE_RESTORED", "SHORE_LOST"])

    def test_empty_or_unknown_text_is_ignored(self):
        self.assertEqual(run_flow([(0, ""), (100, ""), (200, "2026-12-04 12:00:00 something else")]), [])


if __name__ == "__main__":
    unittest.main()
