#!/usr/bin/env python3
"""Black-box tests of the FluxCast bridge: check, scan and cast.

The bridge runs as a process with a fake `fluxcast` (and `ffmpeg`) on a PATH
that holds nothing else, so the installed FluxCast never runs and nothing is
cast. FOAMY_HELPER is the helper's argv prefix as a JSON list starting with
an absolute path (default: this machine's
bin/<arch>/foamy-monitor-helper), e.g.
  FOAMY_HELPER='["/abs/bin/aarch64/foamy-monitor-helper"]' python3 -I tests/test_fluxcast_bridge.py
"""

import json
import os
import platform
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

PLUGIN = Path(__file__).resolve().parents[1]

# MonitorView's tr() shows a helper message in the user's language when the
# message is a key of the English catalog, or when it fills one of these
# templates (the list in MonitorView.qml `function tr`). A message renamed on
# one side only would show in English under every other language. The same
# lines are in tests/test_display_transaction.py: each suite runs on its own.
CATALOG = json.loads((PLUGIN / "i18n/en.json").read_text(encoding="utf-8"))
TEMPLATES = (
    "Please install %1",
    "Could not read display settings: %1",
    "Unsupported scale for %1",
    "Unsupported resolution or refresh rate for %1",
    "Cast ended (%1)",
    "Duplicate rules for %1; remove the duplicate before saving",
    "FluxCast exited with code %1",
    "Could not start FluxCast: %1",
    "Could not restore displays: %1",
    "Could not restore GTK scale: %1",
    "Could not set GTK scale in Hyprland: %1",
    "Configuration changed externally; its backup is in %1",
)


def translated(message):
    """The message itself, when tr() finds a catalog entry for it."""
    if message in CATALOG:
        return message
    for template in TEMPLATES:
        head, tail = template.split("%1")
        filled = len(message) > len(head) + len(tail) and message.startswith(head) and message.endswith(tail)
        if template in CATALOG and filled:
            return message
    raise AssertionError(f"{message!r} is no key of i18n/en.json and fills no template of tr()")


def protocol(events):
    """What MonitorService reads from cast events: the type, the phase, the
    detail of an error (the only detail MonitorView shows) and the exit."""
    return [
        (
            e["type"],
            e.get("phase"),
            e["detail"] if e.get("phase") == "error" else None,
            e.get("expected"),
            e.get("code"),
        )
        for e in events
    ]


def helper():
    if os.environ.get("FOAMY_HELPER"):
        prefix = json.loads(os.environ["FOAMY_HELPER"])
        if not prefix or not Path(prefix[0]).is_absolute():
            raise SystemExit("FOAMY_HELPER must be a JSON list starting with an absolute path")
        return prefix
    return [str(PLUGIN / "bin" / platform.machine() / "foamy-monitor-helper")]


# FAKE_MODE: "print" (write FAKE_OUTPUT, exit FAKE_EXIT), "hold" (write it,
# then run until SIGINT or SIGTERM), "stubborn" (like hold, but only a
# SIGTERM ends it; it also starts a child in its process group that logs
# "grandchild-ready" once its handler is in place, then the SIGTERM it gets),
# or "unkillable" (ignores both SIGINT and SIGTERM, as does its grandchild, so
# only SIGKILL of the process group ends them).
FAKE_FLUXCAST = r"""
import os, signal, subprocess, sys, time
log = os.environ["FAKE_LOG"]
def write(*parts):
    with open(log, "a") as stream:
        stream.write("\t".join(str(p) for p in parts) + "\n")
write("argv", *sys.argv[1:])
write("env", os.environ.get("PYTHONUNBUFFERED", "-"))
write("ids", os.getpid(), os.getpgid(0), os.getsid(0), os.getppid())
mode = os.environ.get("FAKE_MODE", "print")
def on_signal(number, _frame):
    write("signal", number)
    if mode == "unkillable":
        return
    if mode == "stubborn" and number == signal.SIGINT:
        return
    sys.exit(0)
signal.signal(signal.SIGINT, on_signal)
signal.signal(signal.SIGTERM, on_signal)
if mode == "stubborn":
    subprocess.Popen([sys.executable, "-I", "-c", "import signal, sys, time\n"
        "def stop(*_):\n with open(sys.argv[1], 'a') as s: s.write('grandchild\\tterm\\n')\n sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "with open(sys.argv[1], 'a') as s: s.write('grandchild-ready\\n')\n"
        "while True: time.sleep(0.05)\n", log])
elif mode == "unkillable":
    subprocess.Popen([sys.executable, "-I", "-c", "import os, signal, sys, time\n"
        "def keep(n, *_):\n with open(sys.argv[1], 'a') as s: s.write(f'grandchild\\tsignal\\t{n}\\n')\n"
        "signal.signal(signal.SIGINT, keep)\n"
        "signal.signal(signal.SIGTERM, keep)\n"
        "with open(sys.argv[1], 'a') as s: s.write(f'grandchild-id\\t{os.getpid()}\\ngrandchild-ready\\n')\n"
        "while True: time.sleep(0.05)\n", log])
output = os.environ.get("FAKE_OUTPUT")
if output:
    sys.stdout.write(open(output, encoding="utf-8").read())
    sys.stdout.flush()
write("ready")
if mode in ("hold", "stubborn", "unkillable"):
    while True:
        time.sleep(0.05)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

PEERS = """
[FluxCast WFD] Wi-Fi Direct peer(s):
  [0] 7a:2d:91:40:0b:ce  Living Room TV via NetworkManager
      WFD capability data detected
  [1] 02:11:22:33:44:55 via wpa_cli
  [12] AA:BB:CC:DD:EE:FF Bedroom via Box via wpa_cli
  [x] 11:22:33:44:55:66 not a peer
  [3] 11:22:33:44:55 too short
"""


class Bridge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fluxcast-bridge-test-")
        self.directory = Path(self.temp.name)
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        self.log = self.directory / "fluxcast.log"
        self.output = self.directory / "output.txt"
        self.fake = self.bin / "fluxcast"
        self.fake.write_text(f"#!{sys.executable} -I\n" + FAKE_FLUXCAST)
        self.fake.chmod(0o755)
        (self.bin / "ffmpeg").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "ffmpeg").chmod(0o755)
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.directory),
            "FAKE_LOG": str(self.log),
            "FAKE_OUTPUT": str(self.output),
            "LANG": "C.UTF-8",
        }
        self.output.write_text("")
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in (process.stdout, process.stderr):
                if stream:
                    stream.close()
        # Stop any fake left behind (its own session) before the directory goes.
        for line in self.lines("ids"):
            try:
                os.killpg(int(line[2]), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        self.temp.cleanup()

    def lines(self, kind=None):
        text = self.log.read_text() if self.log.exists() else ""
        rows = [line.split("\t") for line in text.splitlines()]
        return [row for row in rows if kind is None or row[0] == kind]

    def wait_for(self, kind, count=1, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.lines(kind)) >= count:
                return self.lines(kind)
            time.sleep(0.02)
        self.fail(f"fluxcast did not log {kind!r} x{count}: {self.lines()}")

    def run_bridge(self, *args, **extra):
        env = dict(self.env, **extra)
        result = subprocess.run(helper() + list(args), capture_output=True, text=True, env=env, timeout=20)
        return result

    def start(self, *args, **extra):
        env = dict(self.env, **extra)
        process = subprocess.Popen(
            helper() + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        self.processes.append(process)
        return process

    def events(self, text):
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    # ---- check ------------------------------------------------------------
    def test_check_reports_missing_packages(self):
        result = self.run_bridge("check")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "missingPackages": [], "peers": [], "error": ""})
        self.fake.unlink()
        result = self.run_bridge("check")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "ok": False,
                "missingPackages": ["fluxcast-git"],
                "peers": [],
                "error": translated("Please install fluxcast-git"),
            },
        )
        self.assertEqual(result.stdout.count("\n"), 1)
        # Not executable counts as missing; a directory is not an executable.
        self.fake.mkdir()
        self.assertFalse(json.loads(self.run_bridge("check").stdout)["ok"])
        self.fake.rmdir()
        self.fake.write_text("#!/bin/sh\n")
        self.fake.chmod(0o644)
        self.assertFalse(json.loads(self.run_bridge("check").stdout)["ok"])
        self.assertEqual(self.lines(), [])

    def test_fluxcast_bin_overrides_the_command(self):
        elsewhere = self.directory / "elsewhere"
        elsewhere.mkdir()
        self.fake.rename(elsewhere / "fluxcast-custom")
        self.assertEqual(json.loads(self.run_bridge("check").stdout)["missingPackages"], ["fluxcast-git"])
        custom = str(elsewhere / "fluxcast-custom")
        self.assertTrue(json.loads(self.run_bridge("check", FLUXCAST_BIN=custom).stdout)["ok"])
        self.output.write_text("[FluxCast WFD] No Wi-Fi Direct peers found.\n")
        result = self.run_bridge("scan", FLUXCAST_BIN=custom)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "error": "", "peers": []})
        self.assertEqual(self.lines("argv"), [["argv", "--wfd-scan", "--wfd-timeout", "8"]])
        # A bare name is looked up on PATH.
        (self.bin / "fluxcast-other").symlink_to(custom)
        self.assertTrue(json.loads(self.run_bridge("check", FLUXCAST_BIN="fluxcast-other").stdout)["ok"])

    # ---- scan -------------------------------------------------------------
    def test_scan_output_becomes_stable_peer_records(self):
        self.output.write_text(PEERS)
        result = self.run_bridge("scan", "--timeout", "8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "ok": True,
                "error": "",
                "peers": [
                    {
                        "index": 0,
                        "address": "7A:2D:91:40:0B:CE",
                        "name": "Living Room TV",
                        "source": "NetworkManager",
                        "wfdCapable": True,
                    },
                    {"index": 1, "address": "02:11:22:33:44:55", "name": "", "source": "wpa_cli", "wfdCapable": False},
                    {
                        "index": 12,
                        "address": "AA:BB:CC:DD:EE:FF",
                        "name": "Bedroom via Box",
                        "source": "wpa_cli",
                        "wfdCapable": False,
                    },
                ],
            },
        )
        self.assertEqual(result.stdout.count("\n"), 1)
        self.assertEqual(self.lines("argv"), [["argv", "--wfd-scan", "--wfd-timeout", "8"]])

    def test_scan_details(self):
        self.output.write_text(
            "  [7] 7a:2d:91:40:0b:ce\r\n  [8] 7a:2d:91:40:0b:cf  Kitchen  \n"
            "WFD capability data detected\n  [9] 7a:2d:91:40:0b:d0 via æøå\n"
        )
        result = self.run_bridge("scan", "--timeout", "3")
        self.assertEqual(self.lines("argv"), [["argv", "--wfd-scan", "--wfd-timeout", "3"]])
        self.assertEqual(
            json.loads(result.stdout)["peers"],
            [
                {"index": 7, "address": "7A:2D:91:40:0B:CE", "name": "", "source": "", "wfdCapable": False},
                {"index": 8, "address": "7A:2D:91:40:0B:CF", "name": "Kitchen", "source": "", "wfdCapable": True},
                {"index": 9, "address": "7A:2D:91:40:0B:D0", "name": "", "source": "æøå", "wfdCapable": False},
            ],
        )
        self.assertIn("æøå", result.stdout)  # not \u-escaped

    def test_only_a_line_break_ends_a_scan_line(self):
        # A nearby device names itself: a separator that Python's
        # str.splitlines() would split on must not add a receiver row. A line
        # or paragraph separator in the name becomes a space, or the row's
        # label would show the name on two lines (U+2028), like two rows.
        for separator in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c"):
            with self.subTest(separator=hex(ord(separator))):
                self.output.write_text(f"  [0] 7a:2d:91:40:0b:ce TV{separator}[9] 02:11:22:33:44:55 Fake via wpa_cli\n")
                peers = json.loads(self.run_bridge("scan").stdout)["peers"]
                self.assertEqual([(p["index"], p["address"]) for p in peers], [(0, "7A:2D:91:40:0B:CE")])
                shown = " " if separator in "\u2028\u2029\u0085" else separator
                self.assertEqual(peers[0]["name"], f"TV{shown}[9] 02:11:22:33:44:55 Fake")

    def test_scan_output_beyond_4_mib_fails_the_scan(self):
        # 5 MiB of noise between the peers and a late one. A bridge that
        # stopped reading at the cap would leave FluxCast blocked on a full
        # pipe (and the scan would not end); one that answered with the peers
        # it kept would show a cut list as the whole one.
        self.output.write_text(PEERS + ("x" * 1023 + "\n") * (5 * 1024) + "  [20] 7a:2d:91:40:0b:d1 Late via wpa_cli\n")
        result = self.run_bridge("scan")
        self.assertEqual(result.returncode, 1, result.stderr[-500:])
        self.assertEqual(
            json.loads(result.stdout), {"ok": False, "error": translated("Wireless display scan failed"), "peers": []}
        )
        # Exactly 4 MiB is still a whole scan; one byte more is not.
        limit = 4 << 20
        for extra, ok in ((0, True), (1, False)):
            with self.subTest(size=limit + extra):
                self.output.write_text(PEERS + "x" * (limit + extra - len(PEERS.encode())))
                reply = json.loads(self.run_bridge("scan").stdout)
                self.assertIs(reply["ok"], ok)
                self.assertEqual([p["index"] for p in reply["peers"]], [0, 1, 12] if ok else [])

    def test_scan_failure_reports_the_last_error_and_exit_code(self):
        self.output.write_text(
            "[FluxCast WFD] ERROR: first\nnoise\n  [FluxCast WFD] ERROR: no p2p device: ERROR: x  \n"
        )
        result = self.run_bridge("scan", FAKE_EXIT="4")
        self.assertEqual(result.returncode, 4)
        self.assertEqual(json.loads(result.stdout), {"ok": False, "error": "no p2p device: ERROR: x", "peers": []})
        # A bare "ERROR:" after it gives no reason and keeps the earlier one;
        # "ERROR:" inside a word marks no error line (as in a cast).
        for later in ("ERROR:\n  ERROR:  \n", "xERROR: not an error\n"):
            with self.subTest(later=later):
                self.output.write_text("[FluxCast WFD] ERROR: no p2p device\n" + later)
                result = self.run_bridge("scan", FAKE_EXIT="4")
                self.assertEqual(json.loads(result.stdout)["error"], "no p2p device")
        self.output.write_text("[FluxCast WFD] ERROR:\n")
        result = self.run_bridge("scan", FAKE_EXIT="4")
        self.assertEqual(json.loads(result.stdout)["error"], translated("Wireless display scan failed"))
        self.output.write_text("[0] 7a:2d:91:40:0b:ce TV\n")
        result = self.run_bridge("scan", FAKE_EXIT="3")
        self.assertEqual(result.returncode, 3)
        # FluxCast's own 127 is passed on as 1.
        result = self.run_bridge("scan", FAKE_EXIT="127")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertEqual(
            json.loads(result.stdout), {"ok": False, "error": translated("Wireless display scan failed"), "peers": []}
        )

    def test_missing_packages_are_reported_before_starting_a_scan(self):
        self.fake.unlink()
        result = self.run_bridge("scan", "--timeout", "8")
        # Not 126/127: the shell reads those as "no helper for this CPU".
        self.assertEqual(result.returncode, 69)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "ok": False,
                "missingPackages": ["fluxcast-git"],
                "peers": [],
                "error": translated("Please install fluxcast-git"),
            },
        )

    def test_discovery_runs_without_capture_dependencies(self):
        (self.bin / "ffmpeg").unlink()
        self.output.write_text("[FluxCast WFD] No Wi-Fi Direct peers found.")
        result = self.run_bridge("scan", "--timeout", "8")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "error": "", "peers": []})

    def test_scan_cancel_stops_fluxcast_with_sigint(self):
        bridge = self.start("scan", "--timeout", "8", FAKE_MODE="hold")
        self.wait_for("ready")
        bridge.send_signal(signal.SIGTERM)
        stdout, _ = bridge.communicate(timeout=10)
        self.assertEqual(bridge.returncode, 130)
        self.assertEqual(json.loads(stdout), {"ok": False, "error": "Scan cancelled", "peers": []})
        self.assertEqual(self.lines("signal"), [["signal", str(int(signal.SIGINT))]])

    def test_fluxcast_runs_in_its_own_session_with_unbuffered_python(self):
        bridge = self.start("scan", FAKE_MODE="hold")
        ids = self.wait_for("ids")[0]
        pid, pgid, sid, ppid = (int(v) for v in ids[1:])
        self.assertEqual(pid, pgid, "FluxCast leads its own process group")
        self.assertEqual(pid, sid, "FluxCast leads its own session")
        self.assertEqual(ppid, bridge.pid)
        self.assertEqual(self.lines("env"), [["env", "1"]])
        bridge.send_signal(signal.SIGINT)
        bridge.communicate(timeout=10)
        self.assertEqual(bridge.returncode, 130)

    # ---- cast -------------------------------------------------------------
    def cast(self, *args, **extra):
        return self.run_bridge("cast", "--peer", "aa:bb:cc:dd:ee:ff", "--monitor", "DP-1", *args, **extra)

    def test_cast_argv_and_honest_phases(self):
        self.output.write_text(
            "[FluxCast WFD] Starting NetworkManager Wi-Fi Direct scan\n"
            "\n"
            "[FluxCast WFD] Connecting to AA:BB:CC:DD:EE:FF\r"
            "unrelated diagnostic\n"
            "[FluxCast WFD] P2P link is activated; waiting for RTSP session...\r\n"
            "[FluxCast WFD RTSP] PLAY accepted; media stream started.\n"
        )
        result = self.cast("--output-res", "1280x720", "--fps", "60", "--bitrate", "8M", "--timeout", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.lines("argv"),
            [
                [
                    "argv",
                    "--protocol",
                    "wfd",
                    "--wfd-peer",
                    "AA:BB:CC:DD:EE:FF",
                    "--monitor",
                    "DP-1",
                    "--output-res",
                    "1280x720",
                    "--fps",
                    "60",
                    "--bitrate",
                    "8M",
                    "--wfd-timeout",
                    "12",
                ]
            ],
        )
        self.assertEqual(
            protocol(self.events(result.stdout)),
            [
                ("phase", "starting", None, None, None),
                ("phase", "scanning", None, None, None),
                ("phase", "connecting", None, None, None),
                ("phase", "waiting", None, None, None),
                ("phase", "casting", None, None, None),
                ("phase", "idle", None, None, None),
                ("exit", None, None, False, 0),
            ],
        )

    def test_cast_defaults(self):
        result = self.cast()
        self.assertEqual(
            self.lines("argv"),
            [
                [
                    "argv",
                    "--protocol",
                    "wfd",
                    "--wfd-peer",
                    "AA:BB:CC:DD:EE:FF",
                    "--monitor",
                    "DP-1",
                    "--output-res",
                    "1920x1080",
                    "--fps",
                    "30",
                    "--bitrate",
                    "4M",
                    "--wfd-timeout",
                    "8",
                ]
            ],
        )
        self.assertEqual(
            self.events(result.stdout)[-2:],
            [
                {"type": "phase", "phase": "error", "detail": translated("FluxCast ended before casting started")},
                {"type": "exit", "expected": False, "code": 0},
            ],
        )
        self.assertEqual(result.returncode, 0)

    def test_cast_failure_keeps_the_last_error(self):
        self.output.write_text(
            "Waiting for TV RTSP/WFD session\n[FluxCast WFD] ERROR: receiver rejected the session\nERROR:\n"
        )
        result = self.cast(FAKE_EXIT="3")
        self.assertEqual(result.returncode, 3)
        # The bare "ERROR:" gives no reason, so the earlier one stays: in its
        # own event and in the final one, which MonitorService shows.
        self.assertEqual(
            protocol(self.events(result.stdout)),
            [
                ("phase", "starting", None, None, None),
                ("phase", "waiting", None, None, None),
                ("phase", "error", "receiver rejected the session", None, None),
                ("phase", "error", "receiver rejected the session", None, None),
                ("phase", "error", "receiver rejected the session", None, None),
                ("exit", None, None, False, 3),
            ],
        )
        # Only bare ones: there is no reason to keep.
        self.output.write_text("ERROR:\n")
        result = self.cast(FAKE_EXIT="3")
        self.assertEqual(
            [e["detail"] for e in self.events(result.stdout) if e.get("phase") == "error"],
            [translated("FluxCast failed")] * 2,
        )
        # The reason is the text after the first marker, as in a scan.
        self.output.write_text("  [FluxCast WFD] ERROR: no p2p device: ERROR: x  \n")
        result = self.cast(FAKE_EXIT="3")
        self.assertEqual(
            [e["detail"] for e in self.events(result.stdout) if e.get("phase") == "error"],
            ["no p2p device: ERROR: x"] * 2,
        )
        self.output.write_text("")
        result = self.cast(FAKE_EXIT="5")
        self.assertEqual(
            self.events(result.stdout)[-2:],
            [
                {"type": "phase", "phase": "error", "detail": translated("FluxCast exited with code 5")},
                {"type": "exit", "expected": False, "code": 5},
            ],
        )

    def test_a_scan_and_a_cast_read_an_error_line_alike(self):
        # The marker counts at the start of the line or after a space; other
        # leading whitespace makes no error line, in a scan as in a cast.
        for line, reason in (
            ("[FluxCast WFD] ERROR: spaced", "spaced"),
            ("ERROR: first", "first"),
            ("\tERROR: tabbed", None),
            (" ERROR: no-break space", None),
        ):
            with self.subTest(line=line):
                self.output.write_text(line + "\n", encoding="utf-8")
                scan = json.loads(self.run_bridge("scan", FAKE_EXIT="3").stdout)
                self.assertEqual(scan["error"], reason or translated("Wireless display scan failed"))
                cast = self.cast(FAKE_EXIT="3")
                self.assertEqual(
                    [e["detail"] for e in self.events(cast.stdout) if e.get("phase") == "error"],
                    [reason] * 2 if reason else [translated("FluxCast exited with code 3")],
                )

    def test_an_overlong_cast_line_is_cut_and_the_next_line_counts(self):
        # FluxCast's log can carry text from the receiver: a line is cut at
        # 64 KiB, so the "ERROR:" after the cut is no error, and the next line
        # is still read.
        self.output.write_text("x" * (70 * 1024) + " ERROR: hidden\n[FluxCast WFD] ERROR: shown\n")
        result = self.cast(FAKE_EXIT="3")
        events = self.events(result.stdout)
        self.assertEqual([e["detail"] for e in events if e.get("phase") == "error"], ["shown", "shown"])
        self.assertEqual(events[-1], {"type": "exit", "expected": False, "code": 3})

    def test_cast_allows_fluxcast_capture_fallback_but_needs_ffmpeg(self):
        result = self.cast()
        self.assertEqual(
            self.events(result.stdout)[0], {"type": "phase", "phase": "starting", "detail": "Preparing FluxCast"}
        )
        (self.bin / "ffmpeg").unlink()
        self.log.unlink()
        result = self.cast()
        self.assertEqual(result.returncode, 69)
        self.assertEqual(
            self.events(result.stdout), [{"type": "phase", "phase": "error", "detail": "Please install ffmpeg"}]
        )
        self.fake.unlink()
        result = self.cast()
        self.assertEqual(
            self.events(result.stdout),
            [{"type": "phase", "phase": "error", "detail": "Please install fluxcast-git, ffmpeg"}],
        )
        self.assertEqual(self.lines(), [])

    def test_cast_validates_its_arguments(self):
        result = self.run_bridge("cast", "--peer", "not-a-mac", "--monitor", "DP-1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(
            self.events(result.stdout),
            [{"type": "phase", "phase": "error", "detail": translated("Invalid wireless display address")}],
        )
        for args in (
            ["cast", "--monitor", "DP-1"],
            ["cast", "--peer", "AA:BB:CC:DD:EE:FF"],
            ["cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", "--fps", "0"],
            ["cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", "--fps", "121"],
            ["cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", "--timeout", "31"],
            ["scan", "--timeout", "0"],
            ["scan", "--timeout", "x"],
            ["scan", "extra"],
            ["nothing"],
            [],
        ):
            with self.subTest(args=args):
                result = self.run_bridge(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
        self.assertEqual(self.lines(), [])

    def test_stop_uses_fluxcast_cleanup_signal_before_escalating(self):
        bridge = self.start("cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", FAKE_MODE="stubborn")
        self.wait_for("ready")
        # A SIGTERM before the child's handler would end it without its line.
        self.wait_for("grandchild-ready")
        bridge.send_signal(signal.SIGTERM)
        self.wait_for("signal")
        self.assertEqual(self.lines("signal"), [["signal", str(int(signal.SIGINT))]])
        self.assertEqual(self.lines("grandchild"), [])
        bridge.send_signal(signal.SIGTERM)
        stdout, _ = bridge.communicate(timeout=10)
        # The escalation reaches FluxCast's whole process group.
        self.assertEqual(
            self.lines("signal"), [["signal", str(int(signal.SIGINT))], ["signal", str(int(signal.SIGTERM))]]
        )
        self.wait_for("grandchild")
        self.assertEqual(bridge.returncode, 0)
        self.assertEqual(
            protocol(self.events(stdout)),
            [
                ("phase", "starting", None, None, None),
                ("phase", "stopping", None, None, None),
                ("phase", "stopping", None, None, None),
                ("exit", None, None, True, 0),
            ],
        )

    def test_fluxcast_stops_when_the_bridge_is_killed(self):
        # Quickshell destroys a running Process with SIGKILL, which the bridge
        # cannot handle; FluxCast must still get its cleanup signal (SIGINT).
        self.output.write_text("Connecting to peer\n")
        bridge = self.start("cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", FAKE_MODE="hold")
        self.wait_for("ready")
        bridge.kill()
        bridge.wait(timeout=5)
        self.wait_for("signal")
        self.assertEqual(self.lines("signal"), [["signal", str(int(signal.SIGINT))]])

    def test_bridge_stops_fluxcast_when_its_parent_dies(self):
        # The shell itself dies: the bridge gets SIGTERM (its own parent-death
        # signal) and stops FluxCast through the normal path.
        events = self.directory / "events.jsonl"
        parent = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                "import subprocess, sys, time\n"
                "with open(sys.argv[1], 'w') as out:\n"
                "    subprocess.Popen(sys.argv[2:], stdout=out)\n"
                "time.sleep(60)\n",
                str(events),
                *helper(),
                "cast",
                "--peer",
                "AA:BB:CC:DD:EE:FF",
                "--monitor",
                "DP-1",
            ],
            env=dict(self.env, FAKE_MODE="hold"),
        )
        self.processes.append(parent)
        self.wait_for("ready")
        parent.kill()
        parent.wait(timeout=5)
        self.wait_for("signal")
        self.assertEqual(self.lines("signal"), [["signal", str(int(signal.SIGINT))]])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and '"exit"' not in events.read_text():
            time.sleep(0.05)
        self.assertEqual(self.events(events.read_text())[-1], {"type": "exit", "expected": True, "code": 0})

    def assert_dead(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                status = Path(f"/proc/{pid}/status").read_text()
                if "zombie" in status:
                    return
            except FileNotFoundError:
                return
            time.sleep(0.02)
        self.fail(f"process {pid} survived SIGKILL escalation")

    def test_stalled_scan_times_out_and_kills_process_group(self):
        result = self.run_bridge("scan", "--timeout", "1", FAKE_MODE="unkillable")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            json.loads(result.stdout),
            {"ok": False, "error": translated("Wireless display scan failed"), "peers": []},
        )
        child_pid = int(self.lines("ids")[0][1])
        grandchild_pid = int(self.lines("grandchild-id")[0][1])
        self.assert_dead(child_pid)
        self.assert_dead(grandchild_pid)

    def test_stop_escalates_to_sigkill_when_sigterm_is_ignored(self):
        bridge = self.start("cast", "--peer", "AA:BB:CC:DD:EE:FF", "--monitor", "DP-1", FAKE_MODE="unkillable")
        self.wait_for("ready")
        self.wait_for("grandchild-ready")
        child_pid = int(self.lines("ids")[0][1])
        grandchild_pid = int(self.lines("grandchild-id")[0][1])
        bridge.send_signal(signal.SIGTERM)
        self.wait_for("signal", count=1)
        self.assertEqual(self.lines("signal"), [["signal", str(int(signal.SIGINT))]])
        bridge.send_signal(signal.SIGTERM)
        self.wait_for("signal", count=2)
        self.wait_for("grandchild", count=1)
        self.assertEqual(
            self.lines("signal"), [["signal", str(int(signal.SIGINT))], ["signal", str(int(signal.SIGTERM))]]
        )
        bridge.send_signal(signal.SIGTERM)
        stdout, _ = bridge.communicate(timeout=5)
        self.assertEqual(bridge.returncode, 0)
        self.assertEqual(self.events(stdout)[-1], {"type": "exit", "expected": True, "code": -9})
        self.assert_dead(child_pid)
        self.assert_dead(grandchild_pid)


if __name__ == "__main__":
    unittest.main()
