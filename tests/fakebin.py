#!/usr/bin/env python3
"""Shared fakes for the offscreen runtime tests: hyprctl, brightness, gsettings,
the text-size script, FluxCast, ffmpeg and a logging bash.

Each fake is a small script written into a temporary bin directory. They log
every call to $FOAMY_CALLS and never touch the
live session, displays or DDC buses.
"""

import json
import os
import stat
import sys
from pathlib import Path


def monitors(count):
    rows = []
    for index in range(count):
        name = "eDP-1" if index == 0 else f"DP-{index}"
        rows.append(
            {
                "id": index,
                "name": name,
                "description": f"Foamy Test {name}",
                "make": "Foamy",
                "model": f"Test {index}",
                "serial": f"S{index}",
                "width": 1920,
                "height": 1080,
                "refreshRate": 60.0,
                "x": index * 1920,
                "y": 0,
                "scale": 1.0,
                "transform": 0,
                "disabled": False,
                "focused": index == 0,
                "mirrorOf": "none",
                "availableModes": ["1920x1080@60.00Hz", "1280x720@60.00Hz"],
            }
        )
    return rows


LOGGER = """import os, sys, time
with open(os.environ["FOAMY_CALLS"], "a") as log:
    log.write("\\t".join([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
"""


def write(directory, count=3, brightness=50):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "monitors.json").write_text(json.dumps(monitors(count)))
    scripts = {
        "hyprctl": LOGGER
        + """
args = sys.argv[1:]
if args[:1] == ["monitors"]:
    # Read the outputs first, then take the configured time to answer: a change
    # made while this runs is not in its answer (like a real in-flight query).
    snapshot = open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "monitors.json")).read()
    delay = os.environ["FOAMY_CALLS"] + ".hyprdelay"
    if os.path.exists(delay):
        # The line tells a waiting test that the snapshot is taken.
        with open(os.environ["FOAMY_CALLS"], "a") as log:
            log.write("hyprctl-read\\n")
        time.sleep(float(open(delay).read() or 0))
    print(snapshot)
elif args[:1] == ["configerrors"]:
    pass
elif args[:1] == ["setcursor"] and os.path.exists(os.environ["FOAMY_CALLS"] + ".hyprcursorfail"):
    sys.stderr.write("setcursor refused\\n")
    sys.exit(1)
elif args[:1] in (["eval"], ["reload"], ["setcursor"]):
    print("ok")
""",
        "omarchy-brightness-display": LOGGER
        + """
hang = os.environ["FOAMY_CALLS"] + ".ddchang"
if os.path.exists(hang):
    # A wedged DDC bus: never answers and ignores SIGTERM. Its pid goes to
    # $FOAMY_CALLS.ddchang.pid so the test can check nothing outlives it.
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(hang + ".pid", "w") as pid:
        pid.write(str(os.getpid()))
    time.sleep(3600)
with open(os.environ["FOAMY_CALLS"] + ".ddc", "a") as ddc:
    ddc.write("start %f\\n" % time.monotonic())
time.sleep(0.05)
with open(os.environ["FOAMY_CALLS"] + ".ddc", "a") as ddc:
    ddc.write("end %f\\n" % time.monotonic())
# Each display has its own level, $FOAMY_CALLS.brightness.<name>.
name = sys.argv[sys.argv.index("--monitor") + 1] if "--monitor" in sys.argv else "focused"
level = os.environ["FOAMY_CALLS"] + ".brightness." + name
if any(a.endswith("%") for a in sys.argv[1:]):
    if os.path.exists(os.environ["FOAMY_CALLS"] + ".ddcfail"):
        # A write the display refuses: the message on stderr, exit 1.
        hold = os.environ["FOAMY_CALLS"] + ".ddchold"
        if os.path.exists(hold):
            with open(os.environ["FOAMY_CALLS"], "a") as log:
                log.write("ddc-failure-held\\n")
            while os.path.exists(hold):
                time.sleep(0.01)
        sys.stderr.write("DDC write failed on " + name + "\\n")
        sys.exit(1)
    # Like hardware, a written level reads back.
    with open(level, "w") as out:
        out.write(sys.argv[-1].rstrip("%"))
    sys.exit(0)
print(open(level).read().strip() if os.path.exists(level) else "%d" % BRIGHTNESS)
""",
        "gsettings": LOGGER
        + """
# A cursor size the desktop refuses while $FOAMY_CALLS.cursorfail exists.
if sys.argv[1:2] == ["set"] and os.path.exists(os.environ["FOAMY_CALLS"] + ".cursorfail"):
    sys.stderr.write("cursor size refused\\n")
    sys.exit(1)
size = os.environ["FOAMY_CALLS"] + ".cursor-size"
if sys.argv[1:2] == ["set"]:
    with open(size, "w") as out:
        out.write(sys.argv[-1])
elif "cursor-size" in sys.argv:
    print(open(size).read() if os.path.exists(size) else "24")
else:
    print("'Adwaita'")
""",
        "omarchy-display-text-size": LOGGER
        + """
# A job that runs until the test removes $FOAMY_CALLS.texthold.
while os.path.exists(os.environ["FOAMY_CALLS"] + ".texthold"):
    time.sleep(0.05)
if os.path.exists(os.environ["FOAMY_CALLS"] + ".textfail"):
    sys.stderr.write("text size refused\\n")
    sys.exit(1)
""",
        # FluxCast double: a scan that runs until stopped, logging the signal.
        # With $FOAMY_CALLS.peers present a scan instead finishes after
        # $FOAMY_CALLS.scandelay seconds (default 0.8) and prints those peers
        # (FluxCast's "[n] MAC name via source" lines). With
        # $FOAMY_CALLS.stubborn present it ignores SIGINT. With
        # $FOAMY_CALLS.scanfail present a scan fails at once: an "ERROR:" line
        # with that file's reason, exit 1. A "fluxcast-ready"
        # line in $FOAMY_CALLS says its signal handlers are in place. With
        # $FOAMY_CALLS.casting present a cast reaches its receiver. With
        # $FOAMY_CALLS.castfail present a cast fails on its own: an "ERROR:"
        # line with that file's reason, exit 1. With $FOAMY_CALLS.stopnoise
        # present a stopped FluxCast logs a late progress line and an
        # "ERROR:" line while it shuts down, then exits 0 after 0.3 s.
        "fluxcast": LOGGER
        + """
import signal
def stop(number, _frame):
    with open(os.environ["FOAMY_CALLS"], "a") as log:
        log.write("fluxcast-signal\\t%d\\n" % number)
    if os.path.exists(os.environ["FOAMY_CALLS"] + ".stopnoise"):
        print("[FluxCast WFD RTSP] PLAY accepted; media stream started.", flush=True)
        print("ERROR: RTSP teardown not acknowledged", flush=True)
        time.sleep(0.3)
    sys.exit(0)
signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
if os.path.exists(os.environ["FOAMY_CALLS"] + ".unkillable"):
    # A FluxCast that ignores both SIGINT and SIGTERM: only SIGKILL ends it.
    def ignore(number, _frame):
        with open(os.environ["FOAMY_CALLS"], "a") as log:
            log.write("fluxcast-ignored\\t%d\\n" % number)
    signal.signal(signal.SIGINT, ignore)
    signal.signal(signal.SIGTERM, ignore)
    with open(os.environ["FOAMY_CALLS"] + ".unkillable.pid", "w") as pid:
        pid.write(str(os.getpid()))
elif os.path.exists(os.environ["FOAMY_CALLS"] + ".stubborn"):
    # A FluxCast that ignores its cleanup signal (SIGINT): only SIGTERM ends it.
    def ignore(number, _frame):
        with open(os.environ["FOAMY_CALLS"], "a") as log:
            log.write("fluxcast-ignored\\t%d\\n" % number)
    signal.signal(signal.SIGINT, ignore)
with open(os.environ["FOAMY_CALLS"], "a") as log:
    log.write("fluxcast-ready\\n")
fail = os.environ["FOAMY_CALLS"] + ".scanfail"
if "--wfd-scan" in sys.argv and os.path.exists(fail):
    print("ERROR: " + open(fail).read(), flush=True)
    sys.exit(1)
peers = os.environ["FOAMY_CALLS"] + ".peers"
if "--wfd-scan" in sys.argv and os.path.exists(peers):
    delay = os.environ["FOAMY_CALLS"] + ".scandelay"
    time.sleep(float(open(delay).read()) if os.path.exists(delay) else 0.8)
    print(open(peers).read(), flush=True)
    sys.exit(0)
castfail = os.environ["FOAMY_CALLS"] + ".castfail"
if "--wfd-peer" in sys.argv and os.path.exists(castfail):
    print("ERROR: " + open(castfail).read(), flush=True)
    deadline = time.monotonic() + 5
    while os.path.exists(castfail) and time.monotonic() < deadline:
        time.sleep(0.02)
    sys.exit(1)
if "--wfd-peer" in sys.argv and os.path.exists(os.environ["FOAMY_CALLS"] + ".casting"):
    # The receiver accepted the stream: the bridge reports "casting".
    print("[FluxCast WFD RTSP] PLAY accepted; media stream started.", flush=True)
time.sleep(30)
""",
        # Every helper run starts as `bash -c 'exec … foamy-monitor-helper'`
        # (kit/FoamyNative.js), so this logs the runs that call no other fake
        # (the helper's dependency check), tab-separated like the others.
        "bash": """#!/bin/sh
(IFS='\t'; printf 'bash\\t%s\\n' "$*") >> "${FOAMY_CALLS:-/dev/null}"
exec /usr/bin/bash "$@"
""",
        # The helper checks for ffmpeg before a cast; this keeps the machine's
        # own ffmpeg (or its absence) out of the runtime tests.
        "ffmpeg": "#!/bin/sh\nexit 0\n",
        # Bare `python3` on PATH hits mise shims in developer shells; runtime
        # scenes must use $FOAMY_PYTHON instead, and the plugin itself is Rust.
        "python3": "#!/bin/sh\necho 'bare python3 on PATH (use FOAMY_PYTHON)' >&2\nexit 99\n",
    }
    shebang = f"#!{os.path.realpath(sys.executable)} -I\n"
    for name, body in scripts.items():
        path = directory / name
        text = body if body.startswith("#!") else shebang + body.replace("BRIGHTNESS", str(brightness))
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return directory
