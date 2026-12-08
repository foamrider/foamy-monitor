const assert = require("node:assert/strict")
const { test } = require("node:test")
const Model = require("../Model.js")

test("display replies validate state, monitor rows, GTK scale and the watched path", () => {
  const runtime = "/tmp/private-runtime"
  const filename = "foamy-monitor-0123456789abcdef/state.json"
  const connected = {
    id: "eDP-1", name: "eDP-1", selector: "eDP-1", description: "", make: "", model: "", serial: "",
    connected: true, disabled: false, focused: true, x: -100, y: 0, width: 1920, height: 1080,
    transform: 0, scale: 1.25, refreshRate: 59.94, mirrorOf: "", availableModes: ["1920x1080@59.94Hz"]
  }
  const disconnected = { ...connected, id: "DP-1", name: "DP-1", selector: "DP-1", connected: false }
  const status = {
    ok: true,
    state: { phase: "idle", revision: 2, base: [connected, disconnected], draft: [connected, disconnected] },
    live: [connected],
    gtkScale: { base: null, value: null, error: "Could not read GTK scale" },
    statePath: runtime + "/" + filename
  }
  const parse = reply => Model.parseDisplayReply(JSON.stringify(reply), runtime)
  assert.deepEqual(parse(status), status, "a disconnected draft and unavailable GTK scale are valid")
  const testing = {
    ...status,
    state: { ...status.state, phase: "testing", deadline: 1712345678.25, token: "trial", decision: "" },
    gtkScale: { base: 5, value: 5, error: "" },
    statePath: "/tmp/foamy-1000/" + filename
  }
  assert.deepEqual(parse(testing), testing, "a running trial can use the helper's fallback path")
  for (const [name, change] of [
    ["non-boolean success", { ok: "true" }],
    ["missing draft", { state: { ...status.state, draft: undefined } }],
    ["unknown phase", { state: { ...status.state, phase: "unknown" } }],
    ["missing trial token", { state: { ...testing.state, token: undefined } }],
    ["no live rows", { live: [] }],
    ["invalid live row", { live: [connected, null] }],
    ["unrenderable logical geometry", { live: [{ ...connected, scale: 1e-307 }] }],
    ["non-numeric geometry", { live: [{ ...connected, width: "1920" }] }],
    ["duplicate draft ID", { state: { ...status.state, draft: [connected, connected] } }],
    ["missing GTK scale", { gtkScale: undefined }],
    ["invalid GTK scale", { gtkScale: { ...status.gtkScale, value: "2" } }],
    ["unrelated state path", { statePath: "/tmp/unrelated/" + filename }],
    ["malformed failure", { ok: false, error: { message: "refused" } }]
  ]) {
    assert.throws(() => parse({ ...status, ...change }), /Invalid display reply/, name)
  }
})

test("a scan reply becomes clean receivers", () => {
  assert.deepEqual(Model.parseFluxCastScan(JSON.stringify({
    ok: true,
    peers: [
      {
        address: "7a:2d:91:40:0b:ce",
        name: " Living Room TV ",
        source: "NetworkManager",
        wfdCapable: true
      },
      { address: "not-a-mac", name: "Ignore me" }
    ]
  })), {
    peers: [{
      address: "7A:2D:91:40:0B:CE",
      name: "Living Room TV",
      source: "NetworkManager",
      wfdCapable: true
    }],
    error: "",
    missingPackages: []
  })
})

test("unreadable scan output is an error", () => {
  for (const raw of ['{', '{"ok":true}', '{"ok":true,"peers":{}}']) {
    assert.deepEqual(Model.parseFluxCastScan(raw), {
      peers: [],
      error: "Could not read the FluxCast scan"
    }, raw)
  }
})

test("a failed scan keeps its error and missing packages", () => {
  assert.deepEqual(Model.parseFluxCastScan(JSON.stringify({
    ok: false,
    error: "No P2P interface",
    peers: []
  })), {
    peers: [],
    error: "No P2P interface",
    missingPackages: []
  })
  assert.deepEqual(Model.parseFluxCastScan('{"ok":false,"error":"Please install fluxcast-git","missingPackages":["fluxcast-git"]}').missingPackages, ["fluxcast-git"])
})

test("an empty scan", () => {
  assert.deepEqual(Model.parseFluxCastScan('{"ok":true,"peers":[]}'), {peers: [], error: "", missingPackages: []})
})

test("cast lines other than phase and exit events are ignored", () => {
  assert.deepEqual(Model.parseFluxCastEvent('{"type":"phase","phase":"casting"}'), {
    type: "phase",
    phase: "casting"
  })
  assert.equal(Model.parseFluxCastEvent("not json"), null)
  assert.equal(Model.parseFluxCastEvent('{"type":"log"}'), null)
})

// The helper's cast events in the order the bridge writes them (native/src/
// fluxcast.rs), "stop" for Stop sent, and the process exit last: the phases
// shown on the way and the settled state.
function castRun(steps, code, started) {
  var state = Model.castState("starting")
  var shown = [state.phase]
  for (var step of steps) {
    state = step === "stop" ? Model.castStop(state) : Model.castEvent(state, Model.parseFluxCastEvent(JSON.stringify(step)))
    if (state.phase !== shown[shown.length - 1]) shown.push(state.phase)
  }
  var settled = Model.castFinish(state, code, started !== false)
  return { shown: shown, phase: settled.phase, detail: settled.detail }
}
var phase = (name, detail) => ({ type: "phase", phase: name, detail: detail || "" })
var exit = (expected, code) => ({ type: "exit", expected: expected, code: code })

test("cast lifecycle: event orders and how each cast settles", () => {
  var cases = [
    ["Stop, then the late shutdown lines and the expected exit", [phase("casting"), "stop", phase("stopping"), phase("casting"), phase("error", "RTSP teardown not acknowledged"), exit(true, 0)], 0,
      ["starting", "casting", "stopping"], "idle", ""],
    ["Stop, and the bridge is killed before its exit event", [phase("casting"), "stop", phase("stopping"), phase("error", "late")], -9,
      ["starting", "casting", "stopping"], "idle", ""],
    ["a stop the bridge got from elsewhere and confirmed", [phase("casting"), phase("stopping"), phase("casting"), phase("error", "late"), exit(true, 0)], 0,
      ["starting", "casting", "stopping"], "idle", ""],
    ["a stop from elsewhere with no exit event (the bridge was killed)", [phase("casting"), phase("stopping")], 137,
      ["starting", "casting", "stopping"], "error", "Cast ended (137)"],
    ["a cast that fails on its own", [phase("connecting"), phase("error", "Wi-Fi Direct is off"), phase("error", "Wi-Fi Direct is off"), exit(false, 1)], 1,
      ["starting", "connecting", "error"], "error", "Wi-Fi Direct is off"],
    ["a failure the helper reported before Stop reached it", [phase("casting"), phase("error", "Receiver left"), exit(false, 1), "stop"], 0,
      ["starting", "casting", "error", "stopping"], "error", "Receiver left"],
    ["an error made obsolete by later progress, then a clean end", [phase("error", "retrying"), phase("casting"), phase("idle", "Cast ended"), exit(false, 0)], 0,
      ["starting", "error", "casting", "idle"], "idle", ""],
    ["a missing dependency reported before Stop, without an exit event", [phase("error", "FluxCast unavailable"), "stop"], 69,
      ["starting", "error", "stopping"], "error", "FluxCast unavailable"],
    ["Stop before a late dependency message", ["stop", phase("error", "FluxCast unavailable")], 69,
      ["starting", "stopping"], "idle", ""],
    ["a cast that ends early without an exit event", [phase("connecting")], 1,
      ["starting", "connecting"], "error", "Cast ended (1)"],
    ["lines after the exit event", [phase("casting"), exit(true, 0), phase("error", "late")], 0,
      ["starting", "casting"], "idle", ""],
    ["an unknown phase", [phase("casting"), phase("rebooting")], 0,
      ["starting", "casting"], "error", "Cast ended (0)"]
  ]
  for (var [name, steps, code, shown, settled, detail] of cases)
    assert.deepEqual(castRun(steps, code), { shown: shown, phase: settled, detail: detail }, name)
  assert.deepEqual(castRun([], 127, false), { shown: ["starting"], phase: "error", detail: "FluxCast failed" }, "a cast that never started")
})

test("a second Stop changes nothing", () => {
  var stopping = Model.castStop(Model.castState("casting"))
  assert.equal(stopping.requested, true)
  assert.equal(Model.castStop(stopping), stopping)
})

test("refresh rates of the chosen resolution, highest first, with their labels", () => {
  // Advertised modes can repeat rates across resolutions; keep only this mode.
  assert.deepEqual(Model.refreshRatesFor([
    "5120x2160@120.00Hz", "5120x2160@59.94Hz", "5120x2160@120.00Hz",
    "1920x1080@144.00Hz", "invalid"
  ], 5120, 2160), [120, 59.94])
  assert.equal(Model.nearestRate([120, 59.94], 119.999), 120)
  // What the refresh rate dropdown shows.
  assert.equal(Model.formatHz(60), "60 Hz")
  assert.equal(Model.formatHz(59.94), "59.94 Hz")
  assert.equal(Model.formatHz(143.998), "144 Hz")
  assert.equal(Model.formatHz("x"), "")
})

test("friendly display names", () => {
  for (const [display, label] of [
    [{name: "eDP-1", make: "BOE", model: "0x1234"}, "Built-in display"],
    [{name: "DP-1", make: "Dell Inc.", model: "DELL U4025QW"}, "DELL U4025QW"],
    [{name: "DP-2", make: "Samsung Electric Company", model: "Odyssey G9"}, "Samsung Odyssey G9"],
    // A raw model code is skipped for the description.
    [{name: "DP-3", make: "BNQ", model: "0x7F12", description: "BenQ EW3270U"}, "BenQ EW3270U"],
    [{name: "HDMI-A-1"}, "HDMI-A-1"],
    [null, ""],
  ])
    assert.equal(Model.friendlyMonitorLabel(display), label, JSON.stringify(display))
})

test("a dragged display that touches another stays; an overlap moves by the smaller push", () => {
  const other = [{x: 0, y: 0, w: 100, h: 100}]
  assert.deepEqual(Model.resolveMonitorOverlap({x: 100, y: 0, w: 100, h: 100}, other), {x: 100, y: 0})
  assert.deepEqual(Model.resolveMonitorOverlap({x: 90, y: 0, w: 100, h: 100}, other), {x: 100, y: 0})
  assert.deepEqual(Model.resolveMonitorOverlap({x: 10, y: 90, w: 100, h: 100}, other), {x: 10, y: 100})
})

test("scale choices give whole logical pixels", () => {
  const dell = {width:5120,height:2160,scale:1.3333334,refreshRate:120,transform:0,x:0,y:0,disabled:false,mirrorOf:"",availableModes:["5120x2160@60.00Hz","5120x2160@120.00Hz","3840x2160@60.00Hz"]}
  assert.equal(Model.validScale(1.4, 5120, 2160), false)
  assert.deepEqual(Model.scaleOptions(dell).map(o => o.label),
    ["100%", "125%", "133.3%", "160%", "200%", "250%", "400%"])
  // A current scale outside the list is offered too.
  assert.deepEqual(Model.scaleOptions({width: 1920, height: 1080, scale: 1.2}).map(o => o.label),
    ["100%", "120%", "125%", "133.3%", "150%", "160%", "200%", "250%", "300%", "400%"])
})

test("resolutions are distinct, largest first", () => {
  const dell = {width:5120,height:2160,availableModes:["5120x2160@60.00Hz","5120x2160@120.00Hz","3840x2160@60.00Hz"]}
  assert.deepEqual(Model.resolutionOptions(dell).map(v=>v.value),["5120x2160","3840x2160"])
})

test("changed groups and the rotated footprint", () => {
  const dell = {width:5120,height:2160,scale:1.3333334,refreshRate:120,transform:0,x:0,y:0,disabled:false,mirrorOf:""}
  assert.deepEqual(Model.changedFields(dell,{...dell,scale:1.25,x:100,y:100}),["scale","position"])
  assert.deepEqual(Model.footprint({...dell,transform:1}),{w:1620,h:3840})
})

test("only output-layout events wake the status helper", () => {
  for (const name of ["monitoradded", "monitoraddedv2", "monitorremoved", "monitorremovedv2", "configreloaded"])
    assert.equal(Model.isLayoutEvent(name), true, name)
  for (const name of ["focusedmon", "workspace", "activewindow", "", undefined])
    assert.equal(Model.isLayoutEvent(name), false, String(name))
})

test("one brightness job at a time, writes first", () => {
  // DDC access is serialised: writes wait for the slider to settle, then go
  // before reads, and a read for a display with a pending write is dropped.
  assert.equal(Model.nextBrightnessJob({}, [], false), null)
  assert.deepEqual(Model.nextBrightnessJob({ "DP-1": 40 }, ["DP-1"], true), null)
  assert.deepEqual(Model.nextBrightnessJob({ "DP-1": 40 }, ["DP-1", "DP-2"], true), { kind: "read", name: "DP-2" })
  assert.deepEqual(Model.nextBrightnessJob({ "DP-1": 140 }, ["DP-2"], false), { kind: "write", name: "DP-1", value: 100 })
  assert.deepEqual(Model.nextBrightnessJob({}, ["DP-2"], false), { kind: "read", name: "DP-2" })
  assert.deepEqual(Model.parseBrightness(0, " 42\n"), { available: true, percent: 42 })
  assert.deepEqual(Model.parseBrightness(0, ""), { available: false, percent: 0 })
  assert.deepEqual(Model.parseBrightness(1, "42"), { available: false, percent: 0 })
})

test("cursor stops in reading order, the tab row one stop, no Settings stop; a trial has only Revert and Keep", () => {
  assert.deepEqual(Model.viewStops("Advanced", false, { changes: 0 }),
    ["tabs", "textSize", "cursorSize", "gtkScale"])
  assert.deepEqual(Model.viewStops("Display", false, { boxes: 2, offline: 1, changes: 1 }),
    ["tabs", "box:0", "box:1", "identify", "offline:0", "mode", "power",
      "resolution", "rate", "scale", "orientation", "brightness", "discard", "save"])
  assert.deepEqual(Model.viewStops("Wireless", false, { peers: 2 }),
    ["tabs", "scan", "peer:0", "peer:1"])
  assert.deepEqual(Model.viewStops("Display", true, { boxes: 2, changes: 3 }), ["revert", "keep"])
})

test("a cached brightness is reused only within a wheel burst", () => {
  assert.equal(Model.brightnessFresh({ available: true, percent: 50, at: 1000 }, 2500), true)
  assert.equal(Model.brightnessFresh({ available: true, percent: 50, at: 1000 }, 3001), false)
  assert.equal(Model.brightnessFresh({ available: true, percent: 50 }, 1000), false)
  assert.equal(Model.brightnessFresh(null, 1000), false)
})

test("brightness changes queued behind a read merge", () => {
  // An explicit level keeps later steps relative to it.
  assert.deepEqual(Model.mergeBrightnessChange(null, { delta: 5 }), { delta: 5 })
  assert.deepEqual(Model.mergeBrightnessChange({ delta: 5 }, { delta: -10 }), { delta: -5 })
  assert.deepEqual(Model.mergeBrightnessChange({ value: 40 }, { delta: 5 }), { value: 45 })
  assert.deepEqual(Model.mergeBrightnessChange({ delta: 5 }, { value: 40 }), { value: 40 })
  assert.deepEqual(Model.mergeBrightnessChange({ value: 40 }, { value: 70 }), { value: 70 })
})

test("the receiver list on reopen: kept, refreshed silently, or discarded", () => {
  // A 2-minute cache; no refresh right after a scan; a stale or
  // future-dated scan is discarded.
  for (const [scannedAt, now, action] of [
    [0, 5000, "discard"],
    [1000, 6000, "keep"],
    [1000, 11000, "refresh"],
    [1000, 120000, "refresh"],
    [1000, 121000, "refresh"],
    [1000, 121001, "discard"],
    [5000, 4000, "discard"],
  ])
    assert.equal(Model.wirelessOpenAction(scannedAt, now), action, `scanned ${scannedAt}, now ${now}`)
})

test("a finished scan merges into the list on screen", () => {
  // Stable order, fresh details, new receivers last, missing ones dropped,
  // duplicates collapsed.
  const tv = { address: "7A:2D:91:40:0B:CE", name: "Living Room TV" }
  const box = { address: "02:11:22:33:44:55", name: "" }
  const den = { address: "0A:0B:0C:0D:0E:0F", name: "Den" }
  assert.deepEqual(Model.mergeWirelessPeers([], [box, tv]), [box, tv])
  assert.deepEqual(Model.mergeWirelessPeers([tv, box], [box, tv]), [tv, box], "order stays as shown")
  assert.deepEqual(Model.mergeWirelessPeers([tv, box], [den, box]), [box, den], "gone dropped, new appended")
  const renamed = { address: box.address, name: "Projector" }
  assert.deepEqual(Model.mergeWirelessPeers([tv, box], [renamed, tv]), [tv, renamed], "fresh details win")
  assert.deepEqual(Model.mergeWirelessPeers([tv], [den, den, tv]), [tv, den], "duplicates collapse")
  assert.deepEqual(Model.mergeWirelessPeers([tv, box], []), [], "an empty scan empties the list")
})
