"""Run the real Node-RED bilge alarm functions (needs Node.js).

The switch service publishes a pump running with its switch OFF as
State=1/Auto=0 -- the same as MANUAL -- so the flow must use the real mode
from /SwitchableOutput/<bilge>/Scheiber/Mode to raise the OFF anomaly, and
only after OFF/INVALID plus running has lasted 10 s (a normal switch-off
reports OFF before the running input drops).
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

FLOW_PATH = Path(__file__).resolve().parent.parent / "cerbo" / "node-red-bilge-alarms-flow.json"

RUNNER = r"""
const fs = require("fs");
const flow = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));
const steps = JSON.parse(process.argv[2]);
let now = 1e12; Date.now = () => now;
const n = flow.find(x => x.id === steps.node);
const ctx = {};
const context = { get: k => ctx[k], set: (k, v) => { ctx[k] = v; } };
const node = { status: () => {} };
const fn = new Function("msg", "context", "node", n.func);
const events = [];
for (const [dt, topic, payload] of steps.msgs) {
  now += dt * 1000;
  const r = fn({ topic, payload }, context, node);
  if (r) for (const o of r[0]) events.push(o.event);
}
process.stdout.write(JSON.stringify(events));
"""


def flow_nodes():
    return {n["id"]: n for n in json.loads(FLOW_PATH.read_text(encoding="utf-8"))}


@unittest.skipIf(shutil.which("node") is None, "node not installed")
class TestBilgeAlarmFunctions(unittest.TestCase):
    def run_monitor(self, side, msgs):
        steps = json.dumps({"node": "node_{}_bilge_monitor".format(side), "msgs": msgs})
        out = subprocess.run(
            ["node", "-e", RUNNER, str(FLOW_PATH), steps],
            check=True, capture_output=True, text=True,
        ).stdout
        return json.loads(out)

    def test_running_while_switched_off_raises_anomaly(self):
        for side in ("port", "starboard"):
            # Lamp State=1 arrives before the running input, as on the boat.
            msgs = [[0, "mode", "OFF"], [0, "auto", 0], [0, "state", 1], [0, "running", 1]]
            self.assertEqual(self.run_monitor(side, msgs + [[5, "tick", 0]]), [], side)
            events = self.run_monitor(side, msgs + [[5, "tick", 0]] * 3)
            self.assertEqual(events, ["OFF_ANOMALY"], side)

    def test_normal_switch_off_is_not_an_anomaly(self):
        for side in ("port", "starboard"):
            # MANUAL -> OFF: the mode frame (via INVALID) arrives before the
            # running input drops about a second later.
            events = self.run_monitor(side, [
                [0, "mode", "MANUAL"], [0, "state", 1], [0, "running", 1],
                [30, "mode", "INVALID"], [0.3, "mode", "OFF"], [0, "state", 1],
                [1, "running", 0], [0, "state", 0], [5, "tick", 0], [5, "tick", 0],
            ])
            self.assertEqual(events, [], side)

    def test_unknown_mode_never_raises_anomaly(self):
        for side in ("port", "starboard"):
            # Panel offline: Mode UNKNOWN, State 0, Auto 0, stale running input.
            msgs = [[0, "mode", "UNKNOWN"], [0, "state", 0], [0, "auto", 0], [0, "running", 1]]
            events = self.run_monitor(side, msgs + [[5, "tick", 0]] * 6)
            self.assertEqual(events, [], side)

    def test_manual_run_is_not_an_anomaly(self):
        for side in ("port", "starboard"):
            events = self.run_monitor(side, [
                [0, "mode", "MANUAL"], [0, "state", 1], [0, "running", 1],
            ])
            self.assertEqual(events, [], side)

    def test_run_alarms_fire_from_ticks_alone(self):
        for side in ("port", "starboard"):
            msgs = [[0, "mode", "AUTO"], [0, "running", 1]] + [[5, "tick", 0]] * 62
            events = self.run_monitor(side, msgs)
            self.assertEqual(events, ["RUN_2MIN_WARNING", "RUN_5MIN_ALARM"], side)


    def test_restore_events_notify_after_startup_only(self):
        # Within 15 s of the first message: history from the input node.
        self.assertEqual(self.run_monitor("port", [
            [0, "restore", ""],
            [1, "restore", "2026-01-01 00:02:00 RESTORED: x"],
        ]), [])
        self.assertEqual(self.run_monitor("port", [
            [0, "restore", ""],
            [60, "restore", "2026-01-01 00:02:00 RESTORED: x"],
            [5, "restore", "2026-01-01 00:02:00 RESTORED: x"],  # re-sent value
            [60, "restore", "2026-01-01 00:03:00 FAILED: y"],
        ]), ["AUTO_RESTORED", "AUTO_RESTORE_FAILED"])


class TestBilgeAlarmWiring(unittest.TestCase):
    def test_tick_reaches_both_monitors(self):
        tick = flow_nodes()["node_inject_bilge_tick"]
        self.assertEqual(len(tick["wires"]), 1, "an inject node has one output")
        self.assertEqual(
            sorted(tick["wires"][0]),
            ["node_port_bilge_monitor", "node_starboard_bilge_monitor"],
        )

    def test_mode_inputs_feed_monitors(self):
        nodes = flow_nodes()
        for short, side in (("port", "port"), ("stbd", "starboard")):
            source = nodes["node_in_{}_mode".format(short)]
            self.assertEqual(
                source["path"], "/SwitchableOutput/bilge_{}/Scheiber/Mode".format(side)
            )
            topic = nodes[source["wires"][0][0]]
            self.assertEqual(topic["rules"][0]["to"], "mode")
            self.assertEqual(topic["wires"], [["node_{}_bilge_monitor".format(side)]])

    def test_restore_inputs_feed_monitors(self):
        nodes = flow_nodes()
        for short, side in (("port", "port"), ("stbd", "starboard")):
            source = nodes["node_in_{}_restore".format(short)]
            self.assertEqual(
                source["path"], "/SwitchableOutput/bilge_{}/Scheiber/AutoRestoreEvent".format(side)
            )
            topic = nodes[source["wires"][0][0]]
            self.assertEqual(topic["rules"][0]["to"], "restore")
            self.assertEqual(topic["wires"], [["node_{}_bilge_monitor".format(side)]])

    def test_input_node_path_objects_match_paths(self):
        # The Node-RED editor re-saves a node from pathObj: a stale copy
        # would silently subscribe to another path.
        for flow_path in sorted(FLOW_PATH.parent.glob("node-red-*.json")):
            for node in json.loads(flow_path.read_text(encoding="utf-8")):
                path_obj = node.get("pathObj")
                if node.get("type", "").startswith("victron-") and isinstance(path_obj, dict):
                    self.assertEqual(path_obj.get("path"), node.get("path"),
                                     "{} {}".format(flow_path.name, node["id"]))

    def test_all_wires_point_at_existing_nodes(self):
        nodes = flow_nodes()
        for node in nodes.values():
            for output in node.get("wires", []):
                for target in output:
                    self.assertIn(target, nodes, node["id"])


if __name__ == "__main__":
    unittest.main()
