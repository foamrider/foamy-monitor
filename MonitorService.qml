pragma Singleton
pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import "kit"
import "Model.js" as Model
import "kit/FoamyNative.js" as FoamyNative

// Display state shared by every Foamy Monitor bar instance (4.5 draws one
// bar per monitor). Nothing here polls while every popup is closed:
//   - the helper's status (bin/<arch>/foamy-monitor-helper) runs once when the first panel joins,
//     when its state file changes (FileView watch: another popup, the trial
//     worker), on Hyprland output events, every 5 s while a popup is open and
//     every second during a trial (a safety net for the file watch);
//   - brightness is read only for an open popup, the wheel or IPC, one
//     DDC/backlight job at a time for the whole shell;
//   - the FluxCast scan runs here, one at a time for every bar, starts only
//     from an open popup (Wireless tab shown, Scan, IPC) and stops when the
//     last popup closes; the receivers it found stay cached for two minutes;
//   - a cast runs here once and stops when the last panel goes away (plugin
//     disabled or removed) or the shell reloads.
// Panels join FoamyMember scope "monitor"; an open popup raises demand.
Singleton {
  id: root

  readonly property int members: FoamyShared.memberCount("monitor")
  readonly property bool demanded: FoamyShared.demandCount("monitor") > 0
  // Held for a moment after the last panel leaves, so a 4.5 bar rebuild
  // (an output added or removed) does not stop a cast.
  property bool active: false
  onMembersChanged: {
    if (members > 0) {
      releaseTimer.stop()
      if (!active) {
        active = true
        refresh()
      }
    } else if (active) {
      releaseTimer.restart()
    }
  }

  // The native helper (display transaction and FluxCast bridge), bin/<arch>/.
  readonly property string pluginDir: FoamyNative.localPath(Qt.resolvedUrl("."))
  readonly property string helperName: "foamy-monitor-helper"
  function helper(args) {
    return FoamyNative.command(pluginDir, helperName, args)
  }
  // No helper for this CPU (exit 126/127): say so once, never retry.
  property bool helperUnavailable: false
  function markUnavailable() {
    helperUnavailable = true
    commands = []
    statusPending = false
    error = FoamyNative.UNAVAILABLE_TEXT
    wirelessError = FoamyNative.UNAVAILABLE_TEXT
  }

  // ---- Display transaction ------------------------------------------------
  property var transaction: ({
      phase: "idle",
      base: [],
      draft: []
    })
  property var liveMonitors: []
  property var gtkScale: ({
      base: null,
      value: null,
      error: ""
    })
  property string statePath: ""
  property string error: ""
  property bool displayChangesSaved: false
  // Per-view requests are FoamyShared demand (FoamyMember in MonitorView), not
  // flags a view sets: a view destroyed mid-drag or with Wireless open (its
  // monitor unplugged, a bar rebuild, shell reload) drops its demand on
  // destruction, so nothing stays held for a view that no longer exists.
  readonly property bool arrangementDragActive: FoamyShared.demandCount("monitor-drag") > 0
  // A status refresh asked for while a helper command was running: that run
  // may have read the displays before the change, so run once more after it.
  property bool statusPending: false
  property int fileRevision: 0
  // Helper answers that came during a drag, in order, each with the request
  // it answers; they are applied after the drop.
  property var deferredResults: []
  property var commands: []
  property int statusRuns: 0
  readonly property bool testing: transaction.phase === "testing"
  readonly property bool busy: ["applying", "testing", "saving", "reverting"].indexOf(transaction.phase) >= 0
  readonly property string focusedMonitor: {
    var monitor = Hyprland.focusedMonitor
    if (monitor && monitor.name)
      return String(monitor.name)
    var live = liveMonitors.find(function (m) {
      return m.focused
    })
    return live ? live.name : ""
  }
  readonly property int changeCount: transaction.draft.reduce(function (sum, m) {
    return sum + root.changesFor(m).length
  }, 0) + (gtkScale.base !== gtkScale.value ? 1 : 0)
  onChangeCountChanged: if (changeCount > 0)
    displayChangesSaved = false
  readonly property bool disconnectedDraft: transaction.draft.some(function (m) {
    return !m.connected
  })

  function changesFor(monitor) {
    return Model.changedFields(transaction.base.find(function (m) {
      return m.id === monitor.id
    }), monitor)
  }

  // Nothing runs without a panel (preview mocks set the state directly).
  // `serial` is the dropdown pick a request comes from (FoamyDropdown's
  // changed(value, serial)), 0 for none, and `requester` the view that made
  // it: every bar's view counts its own picks. A refusal hands both back.
  function enqueue(action, payload, serial, requester) {
    if (!active || helperUnavailable)
      return
    if (action === "status") {
      // A queued command reads the displays when it starts, so it covers this request.
      if (commands.length)
        return
      if (commandProc.running || arrangementDragActive) {
        statusPending = true
        return
      }
    }
    commands = commands.concat([
      {
        action: action,
        payload: payload || {},
        serial: serial || 0,
        requester: requester || null
      }
    ])
    runNext()
  }
  function runNext() {
    if (commandProc.running || !commands.length)
      return
    var next = commands[0]
    commands = commands.slice(1)
    // Every command answers with fresh state, read after any earlier request.
    statusPending = false
    commandProc.action = next.action
    commandProc.payload = next.payload
    commandProc.serial = next.serial
    commandProc.requester = next.requester
    commandProc.pending = true
    commandProc.answered = false
    commandProc.command = helper([next.action])
    if (next.action === "status")
      statusRuns++
    commandProc.running = true
  }
  function statusSoon() {
    if (active)
      statusDebounce.restart()
  }
  function refresh() {
    enqueue("status")
    if (active && demanded && !cursorInfoProc.running)
      cursorInfoProc.running = true
  }
  // The error a failed status run showed. A command's error (a rejected
  // patch, apply or decision) stays until the next command, so a poll does
  // not hide it; a status error (every output gone for a moment, a hyprctl
  // timeout) is stale once a later status run succeeds.
  property string statusError: ""
  // A helper command or an Advanced job failed, or an Advanced job was not
  // started, and left its setting as it was. The view that asked
  // (`requester`) shows the setting in use again in the field the pick
  // `serial` came from.
  signal commandRefused(string action, var payload, int serial, var requester)
  function commandFailed(message, action, payload, serial, requester) {
    error = message
    statusError = action === "status" ? message : ""
    if (action !== "status")
      commandRefused(action, payload, serial, requester)
  }
  // `action`, `payload`, `serial` and `requester` are the request this
  // answer is for. An answer held during a drag is applied after the drop,
  // when commandProc may already run another request (the dropped box's
  // patch, a queued command).
  function acceptResult(text, action, payload, serial, requester) {
    if (helperUnavailable)
      return
    if (arrangementDragActive) {
      deferredResults = deferredResults.concat([
        {
          text: text,
          action: action,
          payload: payload,
          serial: serial,
          requester: requester
        }
      ])
      return
    }
    try {
      const result = Model.parseDisplayReply(text, Quickshell.env("XDG_RUNTIME_DIR"))
      if (!result.ok) {
        // A failed command that ran a recovery also sends the state it left.
        if (Model.validDisplayState(result.state) && JSON.stringify(transaction) !== JSON.stringify(result.state))
          transaction = result.state
        commandFailed(result.error, action, payload, serial, requester)
        return
      }
      // A clean draft alone is not proof of a save: wait for Keep to finish successfully.
      if (busy && result.state.phase === "idle")
        displayChangesSaved = result.state.decision === "keep" && !result.state.error && result.state.token === transaction.token
      if (JSON.stringify(transaction) !== JSON.stringify(result.state))
        transaction = result.state
      if (JSON.stringify(liveMonitors) !== JSON.stringify(result.live))
        liveMonitors = result.live
      if (JSON.stringify(gtkScale) !== JSON.stringify(result.gtkScale))
        gtkScale = result.gtkScale
      if (result.statePath !== statePath)
        statePath = result.statePath
      if (action !== "status" || error === statusError)
        error = ""
      statusError = ""
      // The file moved past this answer while the command ran: another writer.
      if (fileRevision > (transaction.revision || 0))
        statusSoon()
    } catch (e) {
      commandFailed("Could not read display settings: " + e, action, payload, serial, requester)
    }
  }
  function flushCommands() {
    if (commands.length)
      runNext()
    else if (statusPending && !arrangementDragActive)
      enqueue("status")
  }
  onArrangementDragActiveChanged: if (!arrangementDragActive) {
    var held = deferredResults
    deferredResults = []
    if (held.length)
      Qt.callLater(function () {
        held.forEach(function (answer) {
          root.acceptResult(answer.text, answer.action, answer.payload, answer.serial, answer.requester)
        })
      })
    Qt.callLater(root.flushCommands)
  }

  // A process that keeps the request it runs, so a failure can name it.
  component CommandProcess: Process {
    property string action: ""
    property var payload: ({})
    property int serial: 0
    property var requester: null
    property bool pending: false
    property bool answered: false
  }
  function finishCommand(code, started) {
    if (!commandProc.pending)
      return
    commandProc.pending = false
    if (started && FoamyNative.unavailable(code)) {
      root.markUnavailable()
      if (!commandProc.answered && commandProc.action !== "status")
        root.commandRefused(commandProc.action, commandProc.payload, commandProc.serial, commandProc.requester)
      return
    }
    if (!started) {
      const detail = "helper did not start"
      root.commandFailed("Could not read display settings: " + detail, commandProc.action, commandProc.payload, commandProc.serial, commandProc.requester)
    } else if (code && commandError.text) {
      root.error = String(commandError.text).trim()
    }
    Qt.callLater(root.flushCommands)
  }
  property CommandProcess commandProc: CommandProcess {
    stdinEnabled: true
    onStarted: write(JSON.stringify(payload) + "\n")
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.commandProc.answered = true
        root.acceptResult(text, root.commandProc.action, root.commandProc.payload, root.commandProc.serial, root.commandProc.requester)
      }
    }
    stderr: StdioCollector {
      id: commandError
      waitForEnd: true
    }
    onExited: function (code) {
      root.finishCommand(code, true)
    }
    onRunningChanged: if (!running)
      root.finishCommand(127, false)
  }

  // Draft and trial changes from any instance (or the detached worker) land
  // in the helper's state file; re-read status only when its revision moves.
  property FileView stateFile: FileView {
    path: root.active ? root.statePath : ""
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      try {
        root.fileRevision = Number(JSON.parse(text()).revision) || 0
        // While a command runs, its own answer may carry this revision; the
        // check after it lands (acceptResult) decides whether to read again.
        if (!root.commandProc.running && root.fileRevision !== root.transaction.revision)
          root.statusSoon()
      } catch (e) {}
    }
  }

  property Connections hyprlandEvents: Connections {
    target: Hyprland
    enabled: root.active
    function onRawEvent(event) {
      if (event && Model.isLayoutEvent(event.name))
        root.statusSoon()
    }
  }

  property Timer statusDebounce: Timer {
    interval: 150
    onTriggered: root.enqueue("status")
  }
  property Timer pollTimer: Timer {
    interval: root.busy ? 1000 : 5000
    repeat: true
    running: root.active && (root.busy || root.demanded)
    onTriggered: root.refresh()
  }
  property Timer releaseTimer: Timer {
    interval: 3000
    onTriggered: if (root.members === 0)
      root.teardown()
  }

  // ---- Brightness (DDC or backlight via omarchy-brightness-display) -------
  property var confirmedBrightness: ({}) // name -> { available, percent, at }
  // Show the latest intent while it is pending, then fall back to confirmed
  // readings. A refusal only removes the failed job from this projection.
  readonly property var brightness: {
    var levels = Object.assign({}, confirmedBrightness)
    var job = brightnessProc.job
    if (job && job.kind === "write")
      levels[job.name] = {
        available: true,
        percent: job.value,
        pending: true
      }
    for (const name of Object.keys(brightnessWrites))
      levels[name] = {
        available: true,
        percent: brightnessWrites[name],
        pending: true
      }
    return levels
  }
  property var brightnessWrites: ({})  // name -> percent, latest wins
  property var brightnessReads: []     // names
  property var brightnessAfterRead: ({}) // name -> { delta } or { value }, applied once known
  signal brightnessStepped(var requester, string monitor, int percent)
  property var _stepRequester: ({})

  function brightnessFor(name) {
    return brightness[name] || null
  }
  function readBrightness(name) {
    if (!active || !name || brightnessReads.indexOf(name) !== -1 || brightnessWrites[name] !== undefined)
      return
    brightnessReads = brightnessReads.concat([name])
    pumpBrightness()
  }
  // Every reading carries its time: a cached level older than a wheel burst is
  // re-read before a relative step (laptop keys, other apps and the monitor's
  // own buttons change it while every popup is closed).
  function confirmBrightness(name, value) {
    var next = Object.assign({}, confirmedBrightness)
    next[name] = {
      available: value.available,
      percent: value.percent,
      at: Date.now()
    }
    confirmedBrightness = next
  }
  function setBrightness(name, percent) {
    var known = brightness[name]
    if (!name || !known || !known.available)
      return -1
    var value = Model.clampBrightness(percent)
    // A level being written supersedes changes still waiting for a read
    // (slider, IPC level or a step on a fresh reading); otherwise a later
    // read would apply a stale step over it.
    if (brightnessAfterRead[name] !== undefined) {
      var after = Object.assign({}, brightnessAfterRead)
      delete after[name]
      brightnessAfterRead = after
    }
    if (_stepRequester[name] !== undefined) {
      var stepRequesters = Object.assign({}, _stepRequester)
      delete stepRequesters[name]
      _stepRequester = stepRequesters
    }
    var writes = Object.assign({}, brightnessWrites)
    writes[name] = value
    brightnessWrites = writes
    brightnessDebounce.restart()
    return value
  }
  // Wheel and IPC: step (delta) or set (value) a display that may not have
  // been read yet. Returns the new percent, -1 when unavailable, or 0 when
  // queued behind a read; brightnessStepped(requester, …) follows a queued step.
  function changeBrightness(name, change, requester) {
    var known = brightness[name]
    if (!name)
      return -1
    var absolute = change.value !== undefined
    if (known && (known.pending || Model.brightnessFresh(known, Date.now()) || (absolute && known.available))) {
      if (!known.available)
        return -1
      return setBrightness(name, absolute ? change.value : known.percent + change.delta)
    }
    var after = Object.assign({}, brightnessAfterRead)
    // Changes that arrive before the read lands combine (Model.mergeBrightnessChange).
    after[name] = Model.mergeBrightnessChange(after[name], change)
    brightnessAfterRead = after
    if (requester) {
      var requesters = Object.assign({}, _stepRequester)
      requesters[name] = requester
      _stepRequester = requesters
    }
    readBrightness(name)
    return 0
  }
  function pumpBrightness() {
    if (!active || brightnessProc.running)
      return
    var job = Model.nextBrightnessJob(brightnessWrites, brightnessReads, brightnessDebounce.running)
    if (!job)
      return
    brightnessProc.job = job
    if (job.kind === "write") {
      var writes = Object.assign({}, brightnessWrites)
      delete writes[job.name]
      brightnessWrites = writes
      // A read queued before this write would only bring back an older level.
      brightnessReads = brightnessReads.filter(function (n) {
        return n !== job.name
      })
      brightnessProc.command = brightnessDeadline().concat(["omarchy-brightness-display", "--no-osd", "--monitor", job.name, job.value + "%"])
    } else {
      brightnessReads = brightnessReads.filter(function (n) {
        return n !== job.name
      })
      brightnessProc.command = brightnessDeadline().concat(["omarchy-brightness-display", "--monitor", job.name])
    }
    brightnessProc.running = true
  }
  // One DDC job runs at a time, so a hung one (a wedged I2C bus, a monitor
  // that stops answering) would block every later read and write. The
  // slowest legitimate run is a cold write on an external display
  // (omarchy-brightness-display-ddc): `ddcutil detect` over every I2C bus,
  // then getvcp and setvcp, each retrying on a slow bus; seconds, not tens of
  // them, and a run cut short caches no bus, so it would repeat. 20 s leaves
  // that a wide margin. Past it `timeout` ends its whole process group
  // (ddcutil included), SIGKILL 2 s after SIGTERM: a failed job (non-zero
  // exit) like any other.
  property int brightnessTimeoutSeconds: 20
  function brightnessDeadline() {
    return ["timeout", "--kill-after=2s", brightnessTimeoutSeconds + "s"]
  }
  // The one end of a brightness job: exited, or never started (Quickshell
  // then emits no exited(), only running -> false). The running -> false
  // that follows an exit finds no job left to finish.
  function finishBrightness(code, started) {
    var job = brightnessProc.job
    if (!job)
      return
    // Confirm before dropping the pending level so a successful write never
    // shows the previous reading between the two updates.
    if (job.kind === "write" && !code)
      confirmBrightness(job.name, {
        available: true,
        percent: job.value
      })
    brightnessProc.job = null
    if (job.kind === "write" && code) {
      root.error = (started ? String(brightnessError.text).trim() : "") || "Could not set brightness"
      root.brightnessFailure = root.error
    } else if (job.kind === "write") {
      root.clearFailure("brightnessFailure")
    } else {
      const reading = Model.parseBrightness(code, brightnessOutput.text)
      const hasWrite = root.brightnessWrites[job.name] !== undefined
      // A good read still establishes the level to restore if the queued
      // write fails. A failed read leaves the last confirmed reading in use.
      if (reading.available || !hasWrite)
        root.confirmBrightness(job.name, reading)
      var change = root.brightnessAfterRead[job.name]
      if (change && !hasWrite) {
        var after = Object.assign({}, root.brightnessAfterRead)
        delete after[job.name]
        root.brightnessAfterRead = after
        // Take the requester first: the write below clears it with the queue.
        var requester = root._stepRequester[job.name] || null
        var requesters = Object.assign({}, root._stepRequester)
        delete requesters[job.name]
        root._stepRequester = requesters
        var percent = root.changeBrightness(job.name, change, null)
        root.brightnessStepped(requester, job.name, percent)
      }
    }
    Qt.callLater(root.pumpBrightness)
  }
  // The error the last failed brightness write (or Advanced job) showed.
  // The next good job of the same kind clears it, unless something else
  // (a display command's error) has replaced it since; like statusError.
  property string brightnessFailure: ""
  property string advancedFailure: ""
  function clearFailure(name) {
    if (root[name] && root.error === root[name])
      root.error = ""
    root[name] = ""
  }
  property Timer brightnessDebounce: Timer {
    interval: 150
    onTriggered: root.pumpBrightness()
  }
  component BrightnessProcess: Process {
    property var job: null
  }
  property BrightnessProcess brightnessProc: BrightnessProcess {
    stdout: StdioCollector {
      id: brightnessOutput
      waitForEnd: true
    }
    stderr: StdioCollector {
      id: brightnessError
      waitForEnd: true
    }
    onExited: function (code) {
      root.finishBrightness(code, true)
    }
    onRunningChanged: if (!running)
      root.finishBrightness(127, false)
  }

  // ---- Advanced: text size, cursor size ------------------------------------
  property int cursorSize: 24
  readonly property bool advancedBusy: advancedProc.running
  // `serial` and `requester` are the dropdown pick, as for enqueue().
  function setCursorSize(value, serial, requester) {
    if (!active)
      return
    // One job at a time. A pick from a list opened before the running job
    // began is refused, so its field shows the size in use again.
    if (advancedProc.running) {
      commandRefused("cursor-size", {
        value: String(Number(value))
      }, serial || 0, requester || null)
      return
    }
    advancedProc.command = ["bash", root.pluginDir + "/cursor-size.sh", String(Number(value))]
    advancedProc.action = "cursor-size"
    advancedProc.payload = {
      value: String(Number(value))
    }
    advancedProc.serial = serial || 0
    advancedProc.requester = requester || null
    advancedProc.pending = true
    advancedProc.running = true
  }
  function setTextSize(value, serial, requester) {
    if (!active)
      return
    if (advancedProc.running) {
      commandRefused("text-size", {
        value: String(Number(value))
      }, serial || 0, requester || null)
      return
    }
    advancedProc.command = advancedDeadline.concat(["omarchy-display-text-size", String(Number(value))])
    advancedProc.action = "text-size"
    advancedProc.payload = {
      value: String(Number(value))
    }
    advancedProc.serial = serial || 0
    advancedProc.requester = requester || null
    advancedProc.pending = true
    advancedProc.running = true
  }
  // gsettings, hyprctl and the text-size script finish in well under a
  // second; a stuck one (an unresponsive dconf or Hyprland socket) must not
  // keep Advanced busy for good. `timeout` ends its whole process group.
  readonly property var advancedDeadline: ["timeout", "--kill-after=1s", "10s"]
  property Process cursorInfoProc: Process {
    command: root.advancedDeadline.concat(["gsettings", "get", "org.gnome.desktop.interface", "cursor-size"])
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var n = Number(String(text).trim())
        if (isFinite(n) && n > 0)
          root.cursorSize = n
      }
    }
  }
  function finishAdvanced(code, started) {
    if (!advancedProc.pending)
      return
    advancedProc.pending = false
    if (code) {
      if (advancedProc.action === "cursor-size" && code === 3)
        root.error = "Cursor size saved, but Hyprland could not apply it."
      else
        root.error = (started ? String(advancedError.text).trim() : "") || "Could not update advanced settings"
      root.advancedFailure = root.error
      root.commandRefused(advancedProc.action, advancedProc.payload, advancedProc.serial, advancedProc.requester)
    } else {
      root.clearFailure("advancedFailure")
    }
    root.refresh()
  }
  property CommandProcess advancedProc: CommandProcess {
    stderr: StdioCollector {
      id: advancedError
      waitForEnd: true
    }
    onExited: function (code) {
      root.finishAdvanced(code, true)
    }
    onRunningChanged: if (!running)
      root.finishAdvanced(127, false)
  }

  // ---- Identify -----------------------------------------------------------
  property bool identifyVisible: false
  function showIdentify() {
    identifyVisible = true
    identifyTimer.restart()
  }
  property Timer identifyTimer: Timer {
    interval: 2500
    onTriggered: root.identifyVisible = false
  }

  // ---- Wireless displays (FluxCast) ---------------------------------------
  // The receivers from the last finished scan live here, not in a popup, so a
  // reopened popup (on any bar) shows them at once. Model.wirelessOpenAction
  // decides on each show of the Wireless tab: older than the 2-minute TTL is
  // discarded (a normal scan), otherwise a silent refresh merges into the list.
  // Nothing scans while every popup is closed, and there is one scan process
  // for the whole shell, however many bars (4.5 draws one per monitor).
  property var wirelessPeers: []
  property var missingPackages: []
  property string wirelessScanState: "idle"
  // Date.now() of the last scan that finished without an error; 0 = none kept.
  property real wirelessScannedAt: 0
  property int wirelessScanRuns: 0
  property string wirelessError: ""
  // The cast's lifecycle (Model.castState): only connectWirelessPeer,
  // stopCast, applyCastEvent and finishCast change it.
  property var castState: Model.castState("idle")
  readonly property string castPhase: castState.phase
  readonly property string castDetail: castState.detail
  readonly property bool castStopRequested: castState.requested
  property string castTargetName: ""
  property string castMonitor: ""
  property bool wirelessScanExpectedStop: false
  property bool wirelessScanTimedOut: false
  // A receiver picked during a refresh: the scan stops first, then it casts.
  property var pendingCast: null
  // preview/Preview.qml only: the scanning look without a FluxCast process.
  property bool previewScanning: false
  // The tab that wants scanning (an open popup on the Wireless tab).
  readonly property bool wirelessWanted: FoamyShared.demandCount("monitor-wireless") > 0
  onWirelessWantedChanged: if (wirelessWanted)
    showWireless()
  // The last open popup closed (or its bar went away): stop a scan nobody
  // watches. The list stays cached; a cast keeps running.
  onDemandedChanged: if (!demanded)
    releaseWireless()
  readonly property bool scanRunning: scanProc.running
  readonly property bool scanning: scanProc.running || dependenciesProc.running || previewScanning
  // A scan with receivers on screen updates them in place: no searching row.
  readonly property bool wirelessRefreshing: scanning && wirelessPeers.length > 0
  readonly property bool castRunning: castProc.running
  readonly property bool activelyCasting: castRunning && castPhase === "casting"

  function wirelessOpenAction() {
    return Model.wirelessOpenAction(wirelessScannedAt, Date.now())
  }
  function forgetWireless() {
    wirelessPeers = []
    wirelessScannedAt = 0
    if (wirelessScanState === "results" || wirelessScanState === "empty")
      wirelessScanState = "idle"
  }
  // The Wireless tab came into view in an open popup.
  function showWireless() {
    var action = wirelessOpenAction()
    if (action === "discard")
      forgetWireless()
    if (action !== "keep" || missingPackages.length)
      checkWireless()
  }
  // A dependency check, then a scan (Scan button, IPC, the tab shown).
  function checkWireless() {
    if (!active || helperUnavailable || dependenciesProc.running || scanProc.running || castProc.running)
      return
    dependenciesProc.pending = true
    dependenciesProc.running = true
  }
  function startWirelessScan() {
    if (!active || helperUnavailable || scanProc.running || castProc.running || missingPackages.length)
      return
    wirelessScanExpectedStop = false
    wirelessScanTimedOut = false
    wirelessError = ""
    wirelessScanState = "scanning"
    wirelessScanRuns++
    scanProc.pending = true
    scanProc.command = helper(["scan", "--timeout", "8"])
    scanWatchdog.restart()
    scanProc.running = true
  }
  function cancelWirelessScan() {
    if (!scanProc.running || wirelessScanExpectedStop)
      return
    wirelessScanExpectedStop = true
    scanWatchdog.stop()
    if (!wirelessScanTimedOut) {
      scanStopWatchdog.stage = 0
      scanProc.signal(15)
      scanStopWatchdog.restart()
    }
  }
  function connectWirelessPeer(peer, label, monitor) {
    if (!active || helperUnavailable || !peer || castProc.running || missingPackages.length)
      return
    if (!monitor) {
      wirelessError = "No enabled display"
      return
    }
    // Discovery and casting share the Wi-Fi Direct device: stop the refresh first.
    if (scanProc.running || dependenciesProc.running) {
      pendingCast = {
        peer: peer,
        label: label,
        monitor: monitor
      }
      cancelWirelessScan()
      return
    }
    pendingCast = null
    castTargetName = label
    castMonitor = monitor
    castState = Model.castState("starting")
    wirelessError = ""
    castProc.pending = true
    castProc.command = helper(["cast", "--peer", peer.address, "--monitor", monitor, "--output-res", "1920x1080", "--fps", "30", "--bitrate", "4M", "--timeout", "8"])
    castProc.running = true
  }
  // Returns true when a picked receiver was waiting and its cast started.
  function startPendingCast() {
    var pending = pendingCast
    if (!pending)
      return false
    pendingCast = null
    connectWirelessPeer(pending.peer, pending.label, pending.monitor)
    return true
  }
  function stopCast() {
    pendingCast = null
    if (!castProc.running || castStopRequested)
      return
    castState = Model.castStop(castState)
    castStopWatchdog.stage = 0
    castProc.signal(15)
    castStopWatchdog.restart()
  }
  function applyCastEvent(line) {
    // A line after the cast settled belongs to no cast.
    if (castProc.pending)
      castState = Model.castEvent(castState, Model.parseFluxCastEvent(line))
  }
  // A popup closed: stop a scan nobody watches (the found list stays cached).
  function releaseWireless() {
    cancelWirelessScan()
  }
  function acceptWirelessScan(text) {
    var result = Model.parseFluxCastScan(text)
    missingPackages = result.missingPackages || []
    if (result.error) {
      // A failed refresh keeps the list it had; missing FluxCast empties it.
      if (missingPackages.length)
        forgetWireless()
      wirelessError = result.error
      wirelessScanState = missingPackages.length ? "missing" : "error"
      return
    }
    var merged = Model.mergeWirelessPeers(wirelessPeers, result.peers)
    if (JSON.stringify(merged) !== JSON.stringify(wirelessPeers))
      wirelessPeers = merged
    wirelessScannedAt = Date.now()
    wirelessError = ""
    wirelessScanState = merged.length ? "results" : "empty"
  }

  component TrackedProcess: Process {
    property bool pending: false
  }
  component StopWatchdog: Timer {
    property int stage: 0
    repeat: true
  }
  property TrackedProcess dependenciesProc: TrackedProcess {
    command: root.helper(["check"])
    onExited: function (code) {
      pending = false
      if (FoamyNative.unavailable(code))
        root.markUnavailable()
    }
    onRunningChanged: if (!running && pending) {
      pending = false
      root.wirelessError = "Wireless display scan failed"
      root.wirelessScanState = "error"
      root.startPendingCast()
    }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        if (root.helperUnavailable)
          return
        var result = Model.parseFluxCastScan(text)
        root.missingPackages = result.missingPackages || []
        root.wirelessError = result.error
        if (root.missingPackages.length) {
          root.forgetWireless()
          root.wirelessScanState = "missing"
        }
        if (root.startPendingCast())
          return
        if (!result.error && root.wirelessWanted)
          root.startWirelessScan()
      }
    }
  }
  // FluxCast or FFmpeg missing while the Wireless tab shows: check again every
  // 10 s, so installing them is noticed without reopening the panel. It runs
  // only while that tab is in view.
  property Timer dependencyRetry: Timer {
    interval: 10000
    repeat: true
    running: root.wirelessWanted && root.missingPackages.length > 0
    onTriggered: root.checkWireless()
  }
  function finishScan(code, started) {
    if (!scanProc.pending)
      return
    scanProc.pending = false
    scanWatchdog.stop()
    scanStopWatchdog.stop()
    scanStopWatchdog.stage = 0
    const expected = wirelessScanExpectedStop
    const timedOut = wirelessScanTimedOut
    wirelessScanExpectedStop = false
    wirelessScanTimedOut = false
    if (started && FoamyNative.unavailable(code)) {
      markUnavailable()
      wirelessScanState = "error"
      return
    }
    if (expected) {
      wirelessScanState = !wirelessScannedAt ? "idle" : wirelessPeers.length ? "results" : "empty"
      if (startPendingCast())
        return
      // A quick reopen may have happened before the old process stopped.
      if (wirelessWanted && wirelessOpenAction() !== "keep")
        Qt.callLater(checkWireless)
      return
    }
    if (!started || timedOut || wirelessScanState === "scanning") {
      wirelessScanState = "error"
      wirelessError = "Wireless display scan failed"
    }
  }
  property TrackedProcess scanProc: TrackedProcess {
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: if (!root.wirelessScanExpectedStop && !root.wirelessScanTimedOut && !root.helperUnavailable)
        root.acceptWirelessScan(text)
    }
    onExited: function (code) {
      root.finishScan(code, true)
    }
    onRunningChanged: if (!running)
      root.finishScan(127, false)
  }
  function finishCast(code, started) {
    if (!castProc.pending)
      return
    castProc.pending = false
    castStopWatchdog.stop()
    castStopWatchdog.stage = 0
    if (started && FoamyNative.unavailable(code)) {
      markUnavailable()
      castState = Model.castState("error", wirelessError)
      return
    }
    castState = Model.castFinish(castState, code, started)
    if (castPhase === "error")
      wirelessError = castDetail
  }
  property TrackedProcess castProc: TrackedProcess {
    stdout: SplitParser {
      onRead: function (line) {
        root.applyCastEvent(line)
      }
    }
    onExited: function (code) {
      root.finishCast(code, true)
    }
    onRunningChanged: if (!running)
      root.finishCast(127, false)
  }
  // Backstop behind the helper's own 15 s scan deadline while the popup stays open.
  property Timer scanWatchdog: Timer {
    interval: 20000
    onTriggered: {
      if (!root.scanProc.running || root.wirelessScanExpectedStop || root.wirelessScanTimedOut)
        return
      root.wirelessScanTimedOut = true
      root.scanStopWatchdog.stage = 0
      root.scanProc.signal(15)
      root.scanStopWatchdog.restart()
    }
  }
  // Stop escalation: the first stop sent SIGINT to FluxCast; stage 1 asks the
  // bridge for SIGTERM of FluxCast's group, stage 2 for SIGKILL of FluxCast's
  // group, and stage 3 SIGKILLs the bridge itself if it still has not exited.
  function escalateStop(proc, watchdog) {
    if (!proc.running) {
      watchdog.stop()
      watchdog.stage = 0
      return
    }
    watchdog.stage++
    proc.signal(watchdog.stage >= 3 ? 9 : 15)
  }
  property StopWatchdog castStopWatchdog: StopWatchdog {
    interval: 12000
    onTriggered: root.escalateStop(root.castProc, root.castStopWatchdog)
  }
  property StopWatchdog scanStopWatchdog: StopWatchdog {
    interval: 12000
    onTriggered: root.escalateStop(root.scanProc, root.scanStopWatchdog)
  }

  // ---- Lifecycle ----------------------------------------------------------
  // The last panel is gone (plugin disabled or removed). Quickshell SIGKILLs
  // a destroyed Process, so ask the bridges to stop first. A shell quit or
  // reload never gets here: Quickshell 0.3.2 runs no onDestruction handler
  // of a singleton, and the release timer ends with the old shell. Then
  // FluxCast stops on its own when its bridge dies (PR_SET_PDEATHSIG in the
  // helper's FluxCast bridge).
  property int teardowns: 0
  function teardown() {
    teardowns++
    active = false
    statusDebounce.stop()
    commands = []
    statusPending = false
    _stepRequester = ({})
    brightnessReads = []
    brightnessWrites = ({})
    brightnessAfterRead = ({})
    identifyVisible = false
    if (castProc.running) {
      stopCast()
      if (!castStopWatchdog.running)
        castStopWatchdog.restart()
    }
    pendingCast = null
    if (scanProc.running) {
      cancelWirelessScan()
      if (!scanStopWatchdog.running)
        scanStopWatchdog.restart()
    }
  }
  Component.onDestruction: teardown()
}
