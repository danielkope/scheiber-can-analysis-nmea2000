// Minimal Node-RED runtime for simulating this repository's flows off-device.
//
// Runs the real flow JSON: victron input nodes are sources, change nodes
// apply their "set" rules, function nodes run their code (with per-node
// context, node.status, initialize), inject nodes fire when told, and
// messages follow the flow's wires.  Messages reaching a victron output /
// inject node or a debug node are reported.
//
// Protocol (one JSON object per line):
//   in : {"t": seconds, "service": "...", "path": "...", "value": v}
//        {"t": seconds, "inject": "<inject node id>"}
//   out: {"t": seconds, "node": "<sink id>", "msg": {...}}   per sink message
//        {"done": true}                                         after each input
//
// Usage: node scripts/nodered_flow_runner.js <flow.json>

"use strict";
const fs = require("fs");
const readline = require("readline");

const flow = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const byId = Object.fromEntries(flow.map(n => [n.id, n]));
let simNow = 0;
Date.now = () => simNow;

const SINK_TYPES = new Set(["debug", "victron-inject"]);
const isSink = n => SINK_TYPES.has(n.type) || n.type.startsWith("victron-output");

const runtime = {};
const globalStore = {};  // Node-RED's global context is shared by all nodes
const global = { get: k => globalStore[k], set: (k, v) => { globalStore[k] = v; } };
for (const n of flow) {
  if (n.type !== "function") continue;
  const store = {};
  const context = { get: k => store[k], set: (k, v) => { store[k] = v; } };
  const node = {
    status: s => { runtime[n.id].status = s && s.text; },
    warn: () => {}, error: () => {}, log: () => {},
  };
  runtime[n.id] = {
    fn: new Function("msg", "context", "node", "global", "flow", n.func),
    context, node, global, status: "",
  };
  if (n.initialize) new Function("context", "node", "global", n.initialize)(context, node, global);
}

function emit(out) { process.stdout.write(JSON.stringify(out) + "\n"); }

function deliver(id, msg) {
  const n = byId[id];
  if (!n) throw new Error("wire to missing node " + id);
  if (isSink(n)) { emit({ t: simNow / 1000, node: id, msg }); return; }
  let outputs;
  if (n.type === "change") {
    const m = { ...msg };
    for (const r of n.rules) {
      if (r.pt !== "msg") throw new Error("unsupported change rule in " + id);
      if (r.t === "set") {
        m[r.p] = r.tot === "num" ? Number(r.to) : (r.tot === "msg" ? m[r.to] : r.to);
      } else if (r.t === "move" && r.tot === "msg") {
        m[r.to] = m[r.p];
        delete m[r.p];
      } else {
        throw new Error("unsupported change rule " + r.t + " in " + id);
      }
    }
    outputs = [m];
  } else if (n.type === "function") {
    const rt = runtime[id];
    let r = rt.fn({ ...msg }, rt.context, rt.node, rt.global, {});
    if (r === null || r === undefined) return;
    outputs = Array.isArray(r) ? r : [r];
  } else {
    throw new Error("unsupported node type " + n.type + " (" + id + ")");
  }
  (n.wires || []).forEach((targets, i) => {
    const out = outputs[i];
    if (out === null || out === undefined) return;
    for (const m of Array.isArray(out) ? out : [out]) for (const t of targets) deliver(t, m);
  });
}

function sources(service, path) {
  return flow.filter(n => n.type.startsWith("victron-input") && n.service === service && n.path === path);
}

const rl = readline.createInterface({ input: process.stdin });
rl.on("line", line => {
  const ev = JSON.parse(line);
  simNow = Math.round(ev.t * 1000);
  if (ev.inject) {
    const n = byId[ev.inject];
    const msg = { topic: n.topic, payload: simNow };
    for (const p of n.props || []) if (p.p === "topic") msg.topic = p.v;
    // An inject node has exactly one output.
    for (const t of (n.wires[0] || [])) deliver(t, msg);
  } else {
    for (const n of sources(ev.service, ev.path)) {
      const msg = { topic: n.name, payload: ev.value };
      for (const targets of n.wires) for (const t of targets) deliver(t, msg);
    }
  }
  emit({ done: true });
});
