#!/usr/bin/env python3
"""Black-box tests of the display helper: draft, trial worker and monitors.lua.

Every case runs the helper as a process against a compositor double: fake
hyprctl, systemctl, busctl and dbus-update-activation-environment on a PATH
that holds nothing else, temp XDG_RUNTIME_DIR and XDG_CONFIG_HOME, no D-Bus
address. Nothing reaches the live Hyprland, the session environment or the
real ~/.config/hypr/monitors.lua.

FOAMY_HELPER is the helper's argv prefix as a JSON list starting with an
absolute path (default: this machine's
bin/<arch>/foamy-monitor-helper), e.g.
  FOAMY_HELPER='["/abs/bin/aarch64/foamy-monitor-helper"]' python3 -I tests/test_display_transaction.py
"""

import ctypes
import fcntl
import json
import os
import platform
from pathlib import Path
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
ACTIVE = ("applying", "testing", "saving", "reverting")

# MonitorView's tr() shows a helper message in the user's language when the
# message is a key of the English catalog, or when it fills one of these
# templates (the list in MonitorView.qml `function tr`). A message renamed on
# one side only would show in English under every other language.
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


GTK_UNPROVEN = "GTK scale was not restored because another program may have set it"
ERROR_KEYS = ("error", "errorReason", "errorProblems")


def helper():
    if os.environ.get("FOAMY_HELPER"):
        prefix = json.loads(os.environ["FOAMY_HELPER"])
        if not prefix or not Path(prefix[0]).is_absolute():
            raise SystemExit("FOAMY_HELPER must be a JSON list starting with an absolute path")
        return prefix
    return [str(PLUGIN / "bin" / platform.machine() / "foamy-monitor-helper")]


OMARCHY_CONFIG = """-- Omarchy's default monitor configuration.
local omarchy_gdk_scale = 2
local omarchy_monitor_scale = "auto"

hl.env("GDK_SCALE", tostring(omarchy_gdk_scale))
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = omarchy_monitor_scale })
"""


def monitor(name="DP-1", disabled=False, **changes):
    """A hyprctl `monitors all -j` row."""
    row = dict(
        name=name,
        id="desc:Test " + name,
        description="Test " + name,
        make="Test",
        model=name,
        serial=name,
        width=1920,
        height=1080,
        refreshRate=60.0,
        scale=1.0,
        transform=0,
        x=0,
        y=0,
        disabled=disabled,
        mirrorOf="",
        focused=not disabled,
        availableModes=["1920x1080@60.00Hz", "1920x1080@120.00Hz"],
    )
    row.update(changes)
    return row


FAKE_HYPRCTL = r"""
import json, math, os, re, struct, sys
from pathlib import Path
with open(os.environ['TEST_CALLS'], 'a') as log:
    log.write('\t'.join(['hyprctl'] + sys.argv[1:]) + '\n')
# The caller dies here (SIGKILL, the OOM killer): before this call does
# anything (TEST_KILL_CALLER), or right after (TEST_KILL_AFTER). The value is
# a prefix of the call, or the whole call when it ends with "$".
def matches(name):
    want, call = os.environ.get(name), ' '.join(['hyprctl'] + sys.argv[1:])
    return bool(want) and (call == want[:-1] if want.endswith('$') else call.startswith(want))
if os.environ.get('TEST_KILL_IN_PREFLIGHT') and sys.argv[1:]==['monitors','all','-j']:
    if b'worker' in Path(f'/proc/{os.getppid()}/cmdline').read_bytes().split(b'\0'):
        os.kill(os.getppid(), 9); sys.exit(1)
# Kill a worker polling a rejected mode, after it consumed the first readback.
if os.environ.get('TEST_KILL_ON_VERIFY_RETRY') and sys.argv[1:]==['monitors','all','-j']:
    calls=Path(os.environ['TEST_CALLS']).read_text().split('hyprctl\teval\t')
    if len(calls)>1 and calls[-1].count('hyprctl\tmonitors\tall\t-j')==2:
        os.kill(os.getppid(), 9); sys.exit(1)
if matches('TEST_KILL_CALLER'):
    os.kill(os.getppid(), 9); sys.exit(1)
if os.environ.get('TEST_HYPRCTL_EXIT'):
    sys.stderr.write(os.environ.get('TEST_HYPRCTL_STDERR', ''))
    sys.exit(int(os.environ['TEST_HYPRCTL_EXIT']))
path=Path(os.environ['TEST_DISPLAYS'])
rows=json.loads(path.read_text())
args=sys.argv[1:]
errors=Path(os.environ['TEST_CALLS'] + '.errors')
# TEST_EVAL_ERROR: "1" refuses every eval, any other value the evals that start with it.
refuse=os.environ.get('TEST_EVAL_ERROR')
if args[0]=='monitors': print(rows if isinstance(rows, str) else json.dumps(rows))
elif args[0]=='configerrors':
    if 'TEST_SAVE_ON_CONFIGERRORS' in os.environ:
        (Path(os.environ['XDG_STATE_HOME'])/'omarchy/monitors/settings').write_text(os.environ['TEST_SAVE_ON_CONFIGERRORS'])
    # The helper's own file goes away (TEST_UNLINK), so it cannot start its worker.
    if os.environ.get('TEST_UNLINK'): os.unlink(os.environ['TEST_UNLINK'])
    print(errors.read_text() if errors.exists() else os.environ.get('TEST_CONFIG_ERRORS', ''))
elif args[0]=='eval' and refuse and (refuse=='1' or args[1].startswith(refuse)):
    print('error: rejected by the test compositor')
elif args[0]=='reload' and os.environ.get('TEST_RELOAD_ERROR'):
    sys.exit('reload refused')
elif args[0] in ('eval','reload'):
    if args[0]=='eval': source=args[1]
    else: source=(Path(os.environ['XDG_CONFIG_HOME'])/'hypr/monitors.lua').read_text()
    source='\n'.join(line for line in source.splitlines() if not line.lstrip().startswith('--'))
    env_path=Path(os.environ['TEST_GTK_ENV'])
    environment=json.loads(env_path.read_text())
    gdk_pattern=r'hl\.env\("GDK_SCALE",\s*"((?:\\.|[^"\\])*)"\)'
    gtk=re.search(gdk_pattern,source)
    if not gtk and 'hl.env("GDK_SCALE", tostring(omarchy_gdk_scale))' in source:
        gtk=re.search(r'local omarchy_gdk_scale = (\d+)',source)
    # A reload loads Omarchy's defaults before monitors.lua (Omarchy 4.6).
    defaults=Path(os.environ['OMARCHY_PATH'])/'default/hypr/monitors.lua'
    if not gtk and args[0]=='reload' and defaults.exists():
        gtk=re.search(gdk_pattern,defaults.read_text())
    if gtk:
        environment['compositor']=re.sub(r'\\(.)',r'\1',gtk[1])
        env_path.write_text(json.dumps(environment))
    monitor_source='' if args==['reload','config-only'] else source
    positioned=set()
    for body in re.findall(r'hl\.monitor\(\{(.*?)\}\)',monitor_source,re.S):
        values={}
        for key, raw in re.findall(r'(\w+)\s*=\s*("(?:\\.|[^"\\])*"|true|false|[\d.eE+-]+)',body):
            values[key]=json.loads(raw)
        if re.search(r'\bscale\s*=\s*omarchy_monitor_scale\b',body) and 'TEST_AUTO_SCALE' in os.environ:
            values['scale']=float(os.environ['TEST_AUTO_SCALE'])
        target=values.get('output','')
        for row in rows:
            if target not in (row['name'],'desc:'+row['description']): continue
            if os.environ.get('TEST_DORMANT_MODE') and 'mode' not in values:
                if (row['disabled'] and values.get('disabled') is False) or (row['mirrorOf'] and values.get('mirror')==''):
                    row['refreshRate']=120.0
            if 'mode' in values:
                mode=re.fullmatch(r'(\d+)x(\d+)@([\d.]+)',values['mode'])
                row.update(width=int(mode[1]),height=int(mode[2]),refreshRate=float(mode[3]))
                if args[0]=='eval' and target==os.environ.get('TEST_SUBSTITUTE_MODE_ON'):
                    row['refreshRate']=120.0
            if 'position' in values:
                positioned.add(row['name'])
                x,y=values['position'].split('x');row.update(x=int(x),y=int(y))
            for key in ('scale','transform','disabled'):
                if key in values: row[key]=values[key]
            # Hyprland keeps the scale as a float and prints its shortest form.
            if 'scale' in values and os.environ.get('TEST_FLOAT_SCALE'):
                row['scale']=float('%.8g' % struct.unpack('f', struct.pack('f', values['scale']))[0])
            if 'mirror' in values: row['mirrorOf']=values['mirror']
    if args[0]=='eval' and os.environ.get('TEST_AUTO_ARRANGE'):
        right=0
        for row in rows:
            if row['disabled'] or row['mirrorOf']: continue
            if row['name'] not in positioned: row['x']=right
            right=max(right,row['x']+round(row['width']/row['scale']))
    # Then Omarchy 4.6's monitor-settings.lua: each display's saved choices
    # (by description, as no workspaces file names another identity) win
    # over monitors.lua, and GDK_SCALE follows the lowest scale while one is
    # saved, unless monitors.lua turns them off.
    settings=Path(os.environ['XDG_STATE_HOME'])/'omarchy/monitors/settings'
    panel_off=re.search(r'^omarchy_monitor_panel_settings\s*=\s*false',source,re.M)
    if args[0]=='reload' and defaults.with_name('monitor-settings.lua').exists() and settings.exists() and not panel_off:
        saved={}
        for line in settings.read_text().split('\n'):
            fields=line.split('\t')
            if len(fields) in (4,5) and fields[-1]: saved[fields[-1]]=fields
        chosen,lowest=False,None
        for row in rows:
            if row['disabled'] or row.get('mirrorOf'): continue
            fields=saved.get(row['description'])
            if fields and args==['reload']:
                if fields[0]:
                    mode=re.fullmatch(r'(\d+)x(\d+)@?([\d.]*)',fields[0])
                    row.update(width=int(mode[1]),height=int(mode[2]))
                    if mode[3]: row['refreshRate']=float(mode[3])
                if fields[1]:
                    x,y=fields[1].split('x');row.update(x=int(x),y=int(y))
                if fields[2]: row['scale']=float(fields[2])
                if len(fields)==5 and fields[3]: row['transform']=int(fields[3])
            own=float(fields[2]) if fields and fields[2] else None
            chosen=chosen or own is not None
            value=own if own is not None else row['scale']
            lowest=value if lowest is None else min(lowest,value)
        if chosen:
            environment=json.loads(env_path.read_text())
            environment['compositor']=str(max(1,math.floor(lowest+0.5)))
            env_path.write_text(json.dumps(environment))
    # One eval that the compositor accepts and then shows at another advertised
    # refresh rate; the marker goes with it, so the next eval (the rollback) works.
    wrong=Path(os.environ['TEST_CALLS'] + '.wrong')
    if args[0]=='eval' and wrong.exists():
        wrong.unlink()
        for row in rows: row['refreshRate']=120.0
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(rows));tmp.replace(path)
    # Another program sets the session's GDK_SCALE while the displays are
    # set, once (the marker stops it in the rollback).
    once=Path(os.environ['TEST_CALLS'] + '.session')
    if args[0]=='eval' and 'hl.monitor' in source and os.environ.get('TEST_SET_SESSION') and not once.exists():
        once.write_text('')
        environment=json.loads(env_path.read_text())
        environment.update(systemd=os.environ['TEST_SET_SESSION'],dbus=os.environ['TEST_SET_SESSION'])
        env_path.write_text(json.dumps(environment))
    if args[0]=='reload' and os.environ.get('TEST_EDIT_DISPLACED'):
        Path(os.environ['TEST_EDIT_DISPLACED']).write_text('later edit on the old inode')
    if args[0]=='reload' and os.environ.get('TEST_AFTER_RELOAD'):
        (Path(os.environ['XDG_CONFIG_HOME'])/'hypr/monitors.lua').write_text(os.environ['TEST_AFTER_RELOAD'])
    # Another trial takes the state over while this one sets its displays.
    if args[0]=='eval' and os.environ.get('TEST_STEAL_STATE'):
        state_path=Path(os.environ['TEST_STEAL_STATE'])
        state=json.loads(state_path.read_text()); state['token']='0'*32
        tmp=state_path.with_suffix('.steal');tmp.write_text(json.dumps(state));tmp.replace(state_path)
    if matches('TEST_KILL_AFTER'):
        os.kill(os.getppid(), 9); sys.exit(1)
    print('ok')
else: sys.exit(1)
"""


FAKE_ENVIRONMENT = r"""
import json, os, sys
from pathlib import Path
with open(os.environ['TEST_CALLS'], 'a') as log:
    log.write('\t'.join([Path(sys.argv[0]).name] + sys.argv[1:]) + '\n')
def matches(name):
    want, call = os.environ.get(name), ' '.join([Path(sys.argv[0]).name] + sys.argv[1:])
    return bool(want) and (call == want[:-1] if want.endswith('$') else call.startswith(want))
if matches('TEST_KILL_CALLER'):
    os.kill(os.getppid(), 9); sys.exit(1)
path=Path(os.environ['TEST_GTK_ENV'])
environment=json.loads(path.read_text())
args=sys.argv[1:]
reads=(['--user','show-environment'],
       ['--user','--json=short','get-property','org.freedesktop.systemd1','/org/freedesktop/systemd1',
        'org.freedesktop.systemd1.Manager','Environment'])
if args in reads and os.environ.get('TEST_FAIL_SHOW'):
    print('Failed to connect to bus',file=sys.stderr);sys.exit(1)
entries=['HOME=/home/test','PATH=/usr/bin']
if environment['systemd'] is not None: entries.insert(1,'GDK_SCALE='+environment['systemd'])
if Path(sys.argv[0]).name=='busctl':
    if args!=reads[1]: sys.exit(1)
    print(json.dumps({'type':'as','data':entries}));sys.exit(0)
if Path(sys.argv[0]).name=='systemctl':
    if args==reads[0]:
        # systemd quotes a value with a space, a quote or a backslash in it.
        for entry in entries:
            key,value=entry.split('=',1)
            if any(c in value for c in ' \t\n\'"\\$`*?[]()<>|&;!'):
                value="$'"+value.replace('\\','\\\\').replace("'","\\'")+"'"
            print(key+'='+value)
    elif args==['--user','unset-environment','GDK_SCALE']:
        environment['systemd']=None
else:
    value=args[-1].split('=',1)[1]
    if os.environ.get('TEST_FAIL_GTK')==value:
        print('Session bus unavailable',file=sys.stderr);sys.exit(1)
    environment['systemd']=value
    environment['dbus']=value
path.write_text(json.dumps(environment))
if matches('TEST_KILL_AFTER'):
    os.kill(os.getppid(), 9); sys.exit(1)
"""


class Compositor:
    """A temp session: fakes on PATH, monitors.lua, display rows, GTK environment."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="display-transaction-test-")
        self.directory = Path(self.temp.name)
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        shebang = f"#!{sys.executable} -I\n"
        for name, body in (
            ("hyprctl", FAKE_HYPRCTL),
            ("systemctl", FAKE_ENVIRONMENT),
            ("dbus-update-activation-environment", FAKE_ENVIRONMENT),
            ("busctl", FAKE_ENVIRONMENT),
        ):
            executable = self.bin / name
            executable.write_text(shebang + body)
            executable.chmod(0o700)
        self.config = self.directory / "config/hypr/monitors.lua"
        self.config.parent.mkdir(parents=True)
        # Omarchy 4.6's defaults and saved monitor choices; none unless a test writes them.
        self.omarchy = self.directory / "omarchy"
        self.state_home = self.directory / "state"
        self.defaults = self.omarchy / "default/hypr/monitors.lua"
        self.host_settings = self.state_home / "omarchy/monitors/settings"
        self.displays = self.directory / "displays.json"
        self.gtk_environment = self.directory / "gtk-environment.json"
        self.calls = self.directory / "calls.log"
        self.errors = self.directory / "calls.log.errors"
        self.wrong = self.directory / "calls.log.wrong"
        self.session_set = self.directory / "calls.log.session"
        self.runs = 0
        self.env = {}
        self.reset()

    def reset(self, config="", displays=None, gtk="1"):
        """A fresh state directory, config, displays and environment."""
        self.finish()
        self.runs += 1
        runtime = self.directory / f"runtime-{self.runs}"
        runtime.mkdir(mode=0o700)
        if self.config.is_symlink():
            self.config.unlink()
        self.config.write_text(config)
        self.displays.write_text(json.dumps(displays if displays is not None else [monitor()]))
        self.gtk_environment.write_text(json.dumps(dict(compositor=gtk, systemd=gtk, dbus=gtk)))
        self.calls.write_text("")
        for directory in (self.omarchy, self.state_home):
            shutil.rmtree(directory, ignore_errors=True)
        for marker in (self.errors, self.wrong, self.session_set):
            if marker.exists():
                marker.unlink()
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.directory / "home"),
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CONFIG_HOME": str(self.directory / "config"),
            # Never the host's /usr/share/omarchy or ~/.local/state.
            "OMARCHY_PATH": str(self.omarchy),
            "XDG_STATE_HOME": str(self.state_home),
            "HYPRLAND_INSTANCE_SIGNATURE": "isolated-test",
            "TEST_DISPLAYS": str(self.displays),
            "TEST_GTK_ENV": str(self.gtk_environment),
            "TEST_CALLS": str(self.calls),
            "LANG": "C.UTF-8",
        }

    def run(self, action, request=None, extra=None, args=(), stdin=None, **popen):
        env = dict(self.env, **(extra or {}))
        text = stdin if stdin is not None else json.dumps(request if request is not None else {}) + "\n"
        return subprocess.run(
            helper() + [action, *args], input=text, text=True, capture_output=True, env=env, timeout=15, **popen
        )

    def run_bytes(self, action, data):
        return subprocess.run(helper() + [action], input=data, capture_output=True, env=self.env, timeout=15)

    def call(self, action, request=None, extra=None):
        result = self.run(action, request, extra)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            raise AssertionError(
                f"{action}: no JSON reply (exit {result.returncode}): {result.stdout!r} {result.stderr!r}"
            ) from None
        if reply["ok"] != (result.returncode == 0):
            raise AssertionError(f"{action}: exit {result.returncode} with {reply}")
        return reply

    def wait_phase(self, phase, timeout=10):
        deadline = time.monotonic() + timeout
        result = None
        while time.monotonic() < deadline:
            result = self.call("status")
            assert result["ok"], result
            if result["state"]["phase"] == phase:
                return result
            time.sleep(0.1)
        raise AssertionError(f"Did not reach {phase}: {result}")

    @staticmethod
    def state_file(result):
        return json.loads(Path(result["statePath"]).read_text())

    def finish(self):
        """Let a detached worker finish before its state goes away."""
        if not self.env:
            return
        try:
            state = self.call("status")["state"]
            if state["phase"] == "testing":
                self.call("revert", {"token": state["token"]})
            if state["phase"] in ACTIVE:
                self.wait_phase("idle", 10)
        except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass

    def plan(self, config, displays=None, patches=(), gtk=None):
        """Stage the changes, apply, and return (apply reply, configAfter).

        The compositor rejects the trial (hyprctl eval answers with an error),
        so the worker reverts at once and nothing is written; configAfter is
        what Keep would have saved, read from the helper's state file. The
        session's GDK_SCALE is one no trial sets, so a GTK trial writes it
        (a session that holds the trial's value already gets no write).
        """
        self.reset(config, displays, gtk="0")
        state = self.call("status")["state"]
        for name, changes in patches:
            ident = next(m["id"] for m in state["draft"] if m["name"] == name)
            reply = self.call("patch", {"id": ident, "changes": changes})
            if not reply["ok"]:
                return reply, None
        if gtk is not None:
            reply = self.call("gtk-scale", {"value": gtk})
            if not reply["ok"]:
                return reply, None
        reply = self.call("apply", extra={"TEST_EVAL_ERROR": "1"})
        if not reply["ok"]:
            return reply, None
        after = self.state_file(reply)["configAfter"]
        self.wait_phase("idle")
        if self.config.read_text() != config:
            raise AssertionError("a rejected trial wrote monitors.lua")
        return reply, after

    def cleanup(self):
        self.finish()
        self.temp.cleanup()


def after(compositor, *args, **kwargs):
    reply, config = compositor.plan(*args, **kwargs)
    if config is None:
        raise AssertionError(f"apply failed: {reply}")
    return config


class DisplayModelTests(unittest.TestCase):
    def setUp(self):
        self.c = Compositor()

    def tearDown(self):
        self.c.cleanup()

    def gtk_status(self, source):
        self.c.reset(source)
        return self.c.call("status")["gtkScale"]

    def test_gtk_scale_updates_omarchy_local_without_rewriting_calls(self):
        for source in [
            OMARCHY_CONFIG,
            OMARCHY_CONFIG.replace("= 2", "= 12; -- keep this"),
            OMARCHY_CONFIG.replace('"GDK_SCALE"', "'GDK_SCALE'"),
            "-- local omarchy_gdk_scale = 9\n" + OMARCHY_CONFIG,
        ]:
            with self.subTest(source=source):
                expected = 12 if "= 12;" in source else 2
                self.assertEqual(self.gtk_status(source), {"base": expected, "value": expected, "error": ""})
                changed = after(self.c, source, gtk=1)
                self.assertEqual(
                    changed, source.replace(f"local omarchy_gdk_scale = {expected}", "local omarchy_gdk_scale = 1")
                )
                self.assertEqual(self.gtk_status(changed)["value"], 1)
                # The same value again is no change at all.
                self.assertTrue(self.c.call("gtk-scale", {"value": 1})["ok"])
                self.assertEqual(self.c.call("apply")["error"], translated("No unsaved changes"))

    def test_gtk_scale_rejects_dynamic_or_shared_locals(self):
        for source in [
            OMARCHY_CONFIG.replace("= 2", "= 1 + 1"),
            OMARCHY_CONFIG.replace("= 2", "= 2\n + 1"),
            OMARCHY_CONFIG.replace("= 2", "= 2.5"),
            OMARCHY_CONFIG.replace("= 2", "= compute_scale()"),
            OMARCHY_CONFIG.replace("local omarchy_gdk_scale = 2\n", ""),
            OMARCHY_CONFIG.replace("local omarchy_gdk_scale", "omarchy_gdk_scale"),
            OMARCHY_CONFIG + "omarchy_gdk_scale = 3\n",
            OMARCHY_CONFIG.replace('hl.env("GDK_SCALE"', 'omarchy_gdk_scale = 3\nhl.env("GDK_SCALE"'),
            OMARCHY_CONFIG + "local omarchy_gdk_scale = 3\n",
            OMARCHY_CONFIG + "print(omarchy_gdk_scale)\n",
            "do\n" + OMARCHY_CONFIG + "end\n",
            "local tostring = custom\n" + OMARCHY_CONFIG,
            OMARCHY_CONFIG + 'hl.env("GDK_SCALE", "1")\n',
        ]:
            with self.subTest(source=source):
                gtk = self.gtk_status(source)
                self.assertIsNone(gtk["base"])
                self.assertIn("monitors.lua", gtk["error"])
                reply = self.c.call("gtk-scale", {"value": 1})
                self.assertEqual(reply["error"], gtk["error"])

    def test_gtk_scale_messages(self):
        local = "GTK scale must use a standalone local whole number without reassignments or other uses in monitors.lua"
        for source, message in [
            (OMARCHY_CONFIG.replace("= 2", "= 1 + 1"), local),
            (
                'if docked then hl.env("GDK_SCALE", "2") end',
                "GTK scale must be a standalone hl.env call in monitors.lua",
            ),
            ('x = 1 hl.env("GDK_SCALE", "2")', "GTK scale must be a standalone hl.env call in monitors.lua"),
            ('hl.env("GDK_SCALE", tostring(scale))', local),
            (
                'hl.env("GDK_SCALE", 2)',
                "GTK scale must be a whole-number string or tostring of a local whole number in monitors.lua",
            ),
            (
                'hl.env("GDK_SCALE", "02")',
                "GTK scale must be a whole-number string or tostring of a local whole number in monitors.lua",
            ),
            (
                'hl.env("GDK_SCALE", "99999999999999999999999")',
                "GTK scale must be a whole-number string or tostring of a local whole number in monitors.lua",
            ),
            (
                "local tostring = custom\n" + OMARCHY_CONFIG,
                "GTK scale requires the unmodified tostring function in monitors.lua",
            ),
            (
                'hl.env("GDK_SCALE", "2")\nhl.env("GDK_SCALE", "1")\n',
                "Remove duplicate GDK_SCALE settings from monitors.lua",
            ),
        ]:
            with self.subTest(source=source):
                self.assertEqual(self.gtk_status(source)["error"], translated(message))
        for source, value in [
            ('hl.env("GDK_SCALE", "3")', 3),
            ("hl.env('GDK_SCALE', '4') -- x", 4),
            ('hl.env("GDK_SCALE", "2") hl.env("OTHER", "1")', 2),
            ('hl.env("OTHER", "2")', 1),
            ('local s = 3\nhl.env("GDK_SCALE", tostring(s))', 3),
            # Digits belong to the name: scale2 is one Lua identifier.
            ('local scale2 = 3\nhl.env("GDK_SCALE", tostring(scale2))', 3),
        ]:
            with self.subTest(source=source):
                self.assertEqual(self.gtk_status(source), {"base": value, "value": value, "error": ""})

    def test_gtk_scale_cannot_interrupt_a_display_trial(self):
        self.c.reset('hl.env("GDK_SCALE", "1")\n')
        ident = self.c.call("status")["state"]["draft"][0]["id"]
        self.assertTrue(self.c.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.assertTrue(self.c.call("apply")["ok"])
        state = self.c.wait_phase("testing")["state"]
        running = translated("A display test is already running")
        self.assertEqual(self.c.call("gtk-scale", {"value": 2})["error"], running)
        for action in ("patch", "discard", "apply"):
            self.assertEqual(self.c.call(action, {"id": ident, "changes": {"x": 5}})["error"], running)
        self.assertEqual(json.loads(self.c.gtk_environment.read_text())["systemd"], "1")
        self.assertTrue(self.c.call("revert", {"token": state["token"]})["ok"])
        self.c.wait_phase("idle")

    def test_gtk_scale_preserves_monitor_rules_and_rejects_ambiguous_settings(self):
        source = '-- hl.env("GDK_SCALE", "9")\nhl.env("GDK_SCALE", "2") -- keep this\nhl.monitor({ output = "DP-1", scale = 1.25 })\n'
        self.assertEqual(self.gtk_status(source)["value"], 2)
        changed = after(self.c, source, gtk=3)
        self.assertEqual(changed, source.replace('"2"', '"3"'))
        self.assertEqual(self.gtk_status(changed)["value"], 3)
        self.assertEqual(after(self.c, "-- no override\n", gtk=2), '-- no override\nhl.env("GDK_SCALE", "2")\n')
        self.assertEqual(after(self.c, "", gtk=2), '\nhl.env("GDK_SCALE", "2")\n')
        self.c.reset(source)
        for invalid in [0, 1.5, True, "2", 5, None, 2.0]:
            reply = self.c.call("gtk-scale", {"value": invalid})
            self.assertEqual(reply.get("error"), translated("GTK scale must be 1, 2, 3, or 4"), invalid)
        self.assertEqual(self.c.call("gtk-scale", {})["error"], translated("GTK scale must be 1, 2, 3, or 4"))

    def test_gtk_scale_stages_without_touching_config_or_environment(self):
        original = 'hl.env("GDK_SCALE", "2")\n'
        self.c.reset(original, gtk="2")
        result = self.c.call("gtk-scale", {"value": 1})
        self.assertEqual(result["gtkScale"], {"base": 2, "value": 1, "error": ""})
        self.assertEqual(self.c.call("status")["gtkScale"], result["gtkScale"])
        self.assertEqual(self.c.config.read_text(), original)
        calls = self.c.calls.read_text().splitlines()
        self.assertEqual(sorted(set(calls)), ["hyprctl\tmonitors\tall\t-j"])
        # External changes must not silently replace a pending value.
        self.c.config.write_text('hl.env("GDK_SCALE", "3")\n')
        self.assertEqual(
            self.c.call("apply")["error"], translated("GTK scale changed elsewhere. Discard the draft and try again")
        )
        self.assertEqual(self.c.call("discard")["gtkScale"]["value"], 3)
        self.assertNotIn("systemctl", self.c.calls.read_text())
        self.assertNotIn("dbus-update", self.c.calls.read_text())

    def test_missing_config_is_a_gtk_error_only(self):
        self.c.reset()
        self.c.config.unlink()
        result = self.c.call("status")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["gtkScale"]["base"])
        self.assertEqual(result["gtkScale"]["error"], f"[Errno 2] No such file or directory: '{self.c.config}'")

    def test_non_utf8_config_is_refused_and_left_alone(self):
        # A lossy decode would let a later Keep write U+FFFD over the user's byte.
        self.c.reset("")
        original = b'hl.monitor({ output = "DP-1", scale = 1 })\n-- caf\xe9\n'
        self.c.config.write_bytes(original)
        status = self.c.call("status")
        self.assertTrue(status["ok"])
        self.assertIsNone(status["gtkScale"]["base"])
        self.assertIn("monitors.lua", status["gtkScale"]["error"])
        ident = status["state"]["draft"][0]["id"]
        self.assertTrue(self.c.call("patch", {"id": ident, "changes": {"x": 5}})["ok"])
        reply = self.c.call("apply")
        self.assertFalse(reply["ok"])
        self.assertIn("monitors.lua", reply["error"])
        self.assertEqual(self.c.call("status")["state"]["phase"], "idle")
        self.assertEqual(self.c.config.read_bytes(), original)
        self.assertNotIn("hyprctl\teval", self.c.calls.read_text())

    def test_status_reply_and_live_rows(self):
        rows = [
            monitor(
                id=1,
                refreshRate=59.951,
                availableModes=["1920x1080@60.00Hz", "1920x1080@60.00Hz", "1280x720@60.00Hz", "bogus"],
            ),
            monitor(
                "eDP-1",
                True,
                id=0,
                x=-50,
                y=-10,
                width=0,
                height=0,
                availableModes=["2880x1800@120.00Hz", "2880x1800@60.00Hz"],
            ),
        ]
        self.c.reset("", rows)
        result = self.c.call("status")
        self.assertEqual(set(result), {"ok", "state", "live", "gtkScale", "statePath"})
        self.assertEqual(result["gtkScale"], {"base": 1, "value": 1, "error": ""})
        path = Path(result["statePath"])
        self.assertEqual(path.name, "state.json")
        self.assertTrue(path.parent.name.startswith("foamy-monitor-"))
        self.assertEqual(path.parent.parent, Path(self.c.env["XDG_RUNTIME_DIR"]))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        external, panel = result["live"]
        self.assertEqual(external["id"], "desc:Test DP-1")
        self.assertEqual(external["refreshRate"], 60.0)  # snapped to the closest advertised mode
        self.assertIs(external["connected"], True)
        self.assertEqual(external["mirrorOf"], "")
        self.assertEqual((panel["width"], panel["height"], panel["refreshRate"]), (2880, 1800, 120.0))
        self.assertEqual((panel["x"], panel["y"]), (0, 0))  # disabled outputs are clamped to 0
        # The fields MonitorService, MonitorView, Panel, IdentifyOverlay and
        # Model.js read from a display; the helper may add others.
        required = {
            "name",
            "make",
            "model",
            "description",
            "id",
            "width",
            "height",
            "refreshRate",
            "scale",
            "transform",
            "x",
            "y",
            "disabled",
            "mirrorOf",
            "availableModes",
            "connected",
            "focused",
        }
        for display in result["live"]:
            self.assertLessEqual(required, set(display))
        state = result["state"]
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(state["draft"], result["live"])
        self.assertEqual(state["base"], result["live"])
        self.assertEqual(self.c.state_file(result)["revision"], state["revision"])
        # Unchanged status does not rewrite the file.
        again = self.c.call("status")
        self.assertEqual(again["state"]["revision"], state["revision"])
        # Two outputs with one description fall back to connector names.
        twins = [monitor(), monitor("DP-2", x=1920, description="Test DP-1")]
        self.c.reset("", twins)
        self.assertEqual([m["id"] for m in self.c.call("status")["live"]], ["DP-1", "DP-2"])
        # The session's state directory follows HYPRLAND_INSTANCE_SIGNATURE.
        other = self.c.call("status", extra={"HYPRLAND_INSTANCE_SIGNATURE": "another"})["statePath"]
        self.assertNotEqual(Path(other).parent, path.parent)

    def test_corrupt_state_file_is_an_error_not_a_reset(self):
        # A silent reset during a trial would forget the running worker and
        # the snapshot a revert needs.
        self.c.reset("")
        status = self.c.call("status")
        path = Path(status["statePath"])
        # A real draft id: after a silent reset this patch would succeed.
        patch = {"id": status["state"]["draft"][0]["id"], "changes": {"x": 5}}
        for content in (b'{"phase": "testing"', b"[]", b"\xff"):
            with self.subTest(content=content):
                path.write_bytes(content)
                for action, request in (("status", None), ("patch", patch)):
                    reply = self.c.call(action, request)
                    self.assertFalse(reply["ok"], action)
                    self.assertTrue(reply["error"], action)
                    if content == b"[]":
                        self.assertEqual(reply["error"], f"{path} does not hold a state object")
                self.assertEqual(path.read_bytes(), content)

    def test_runtime_directory_must_be_private_and_falls_back_when_shared(self):
        import shutil

        signature = f"shared-runtime-{os.getpid()}"
        shared = self.c.directory / "shared-runtime"
        shared.mkdir()
        created = None
        try:
            for mode in (0o755, 0o1777):
                shared.chmod(mode)
                reply = self.c.call(
                    "status",
                    extra={"XDG_RUNTIME_DIR": str(shared), "HYPRLAND_INSTANCE_SIGNATURE": signature},
                )
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(list(shared.iterdir()), [], f"mode {mode:o} used a shared XDG_RUNTIME_DIR")
                state_dir = Path(reply["statePath"]).parent
                created = state_dir
                self.assertEqual(state_dir.parent, Path(f"/tmp/foamy-{os.geteuid()}"))
                self.assertEqual(state_dir.stat().st_mode & 0o777, 0o700)
                self.assertEqual(state_dir.parent.stat().st_mode & 0o777, 0o700)
        finally:
            if created and created.exists():
                shutil.rmtree(created, ignore_errors=True)

        bad_rel = self.c.call("status", extra={"XDG_RUNTIME_DIR": "relative-runtime"})
        self.assertFalse(bad_rel["ok"])

        status = self.c.call("status")
        state_dir = Path(status["statePath"]).parent
        state_dir.chmod(0o755)
        try:
            widened = self.c.call("status")
            self.assertFalse(widened["ok"])
        finally:
            state_dir.chmod(0o700)

    def test_locked_state_file_times_out_instead_of_hanging(self):
        import fcntl

        status = self.c.call("status")
        lock_path = Path(status["statePath"]).parent / "state.lock"
        with lock_path.open("a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            started = time.monotonic()
            reply = self.c.call("status")
            elapsed = time.monotonic() - started
        self.assertFalse(reply["ok"])
        self.assertIn("state.lock", reply["error"])
        self.assertLess(elapsed, 12)

    def test_mirror_readback_resolves_hyprland_ids_to_connectors(self):
        rows = [monitor(id=1), monitor("eDP-1", id=0, mirrorOf="1"), monitor("HDMI-A-1", id=2, mirrorOf="none", x=1920)]
        self.c.reset("", rows)
        actual = self.c.call("status")["live"]
        self.assertEqual([m["mirrorOf"] for m in actual], ["", "DP-1", ""])

    def test_no_displays_and_hyprctl_failures_are_errors(self):
        self.c.reset("")
        before = self.c.call("status")
        no_x = {key: value for key, value in monitor().items() if key != "x"}
        for name, displays, extra, message in [
            ("no rows", [], None, translated("No connected displays")),
            ("an object", {"a": 1}, None, translated("No connected displays")),
            ("not JSON", "not json", None, None),  # the parser's wording is no contract
            ("a row that is no object", "[1]", None, "hyprctl returned an invalid display"),
            ("a row without x", [no_x], None, "A display entry lacks 'x'"),
            (
                "exit 3 with stderr",
                [monitor()],
                {"TEST_HYPRCTL_EXIT": "3", "TEST_HYPRCTL_STDERR": "compositor gone"},
                "compositor gone",
            ),
            ("exit 3 without output", [monitor()], {"TEST_HYPRCTL_EXIT": "3"}, "hyprctl failed (3)"),
            # Without the cap this parses as [] and reads "No connected displays".
            ("9 MiB of output", "[" + " " * (9 << 20) + "]", None, "hyprctl printed more than 8 MiB"),
        ]:
            with self.subTest(name):
                self.c.displays.write_text(json.dumps(displays))
                reply = self.c.call("status", extra=extra)
                self.assertFalse(reply["ok"])
                if message is None:
                    self.assertTrue(reply["error"])
                else:
                    self.assertEqual(reply["error"], message)
        # A failed status writes nothing.
        self.assertEqual(self.c.state_file(before)["revision"], before["state"]["revision"])

    def test_config_preserves_fallback_custom_fields_comments_and_environment(self):
        source = """-- hl.monitor({ output = "DP-1", scale = 9 })
hl.env("GDK_SCALE", "2")
hl.monitor({ output = "DP-1", mode = "1920x1080@60", scale = 1, vrr = 1, reserved_area = { top = 20 }, -- keep this
  transform = 0 })
hl.monitor({ output = "", mode = "preferred", scale = 1.25 })
"""
        result = after(self.c, source, patches=[("DP-1", {"scale": 1.25})])
        self.assertIn('output = "desc:Test DP-1"', result)
        self.assertIn("vrr = 1, reserved_area = { top = 20 }, -- keep this", result)
        self.assertIn('hl.env("GDK_SCALE", "2")', result)
        self.assertIn('hl.monitor({ output = "", mode = "preferred", scale = 1.25 })', result)
        self.assertIn('-- hl.monitor({ output = "DP-1", scale = 9 })', result)
        self.assertEqual(
            result.splitlines()[2],
            'hl.monitor({ output = "desc:Test DP-1", mode = "1920x1080@60.00000", '
            "scale = 1.25, vrr = 1, reserved_area = { top = 20 }, -- keep this",
        )
        self.assertEqual(result.splitlines()[3], '  transform = 0 , position = "0x0", disabled = false, mirror = "" })')
        self.assertEqual(after(self.c, result, patches=[("DP-1", {"scale": 1.25})]), result)

    def test_internal_panel_rules_use_the_connector_clamshell_reads(self):
        # omarchy-hyprland-monitor-clamshell (4.5.0) finds the internal
        # panel's scale/position with this sed match on output = "<connector>".
        def clamshell_value(source, output, key):
            code = re.sub(r"--.*$", "", source, flags=re.M)
            for line in code.splitlines():
                if re.match(r'^\s*hl\.monitor\(\{.*output\s*=\s*"' + re.escape(output) + '"', line):
                    match = re.match(r".*[{,;\s]" + key + r'\s*=\s*("[^"]*"|[^,;}\s]+)\s*([,;}].*)?$', line)
                    if match:
                        return match[1].strip('"')
            return ""

        displays = [
            monitor("eDP-1", scale=2.0, width=2880, height=1800, availableModes=["2880x1800@60.00Hz"]),
            monitor("DP-1", x=1440),
        ]
        added = after(self.c, OMARCHY_CONFIG, displays, [("eDP-1", {"scale": 1.6}), ("DP-1", {"x": 1800})])
        self.assertIn('output = "eDP-1"', added)
        self.assertIn('output = "desc:Test DP-1"', added)
        self.assertEqual(clamshell_value(added, "eDP-1", "scale"), "1.6")
        self.assertEqual(clamshell_value(added, "eDP-1", "position"), "0x0")
        self.assertEqual(
            added.splitlines()[-2],
            'hl.monitor({ output = "eDP-1", mode = "2880x1800@60.00000", '
            'position = "0x0", scale = 1.6, transform = 0, disabled = false, mirror = "" })',
        )
        self.assertEqual(
            added.splitlines()[-1],
            'hl.monitor({ output = "desc:Test DP-1", mode = "1920x1080@60.00000", '
            'position = "1800x0", scale = omarchy_monitor_scale, transform = 0, disabled = false, mirror = "" })',
        )
        # An older save keyed the panel by description; the next save moves it to the connector.
        legacy = OMARCHY_CONFIG + 'hl.monitor({ output = "desc:Test eDP-1", mode = "2880x1800@60", scale = 2 })\n'
        moved = after(self.c, legacy, displays, [("eDP-1", {"scale": 1.6}), ("DP-1", {"x": 1800})])
        self.assertNotIn("desc:Test eDP-1", moved)
        self.assertEqual(clamshell_value(moved, "eDP-1", "scale"), "1.6")
        # A mirror of the panel names the connector too.
        mirrored = after(self.c, OMARCHY_CONFIG, displays, [("DP-1", {"mirrorOf": "eDP-1"})])
        self.assertIn('mirror = "eDP-1"', mirrored)

    def test_saved_rules_keep_following_omarchy_scale_knob(self):
        # omarchy-hyprland-monitor-scaling persists by rewriting this local.
        def scaling_script(source, value):
            return re.sub(r"(?m)^local omarchy_monitor_scale = .*", f"local omarchy_monitor_scale = {value}", source)

        original = [monitor()]
        moved = [monitor(x=100)]
        move = [("DP-1", {"x": 100})]
        result = after(self.c, OMARCHY_CONFIG, original, move)
        self.assertIn("scale = omarchy_monitor_scale", result.splitlines()[-1])
        self.assertIn("local omarchy_monitor_scale = 1.6", scaling_script(result, 1.6))
        self.assertEqual(after(self.c, result, original, move), result)
        # The same rule keeps the reference on a later save that leaves the scale alone.
        self.assertIn(
            "scale = omarchy_monitor_scale", after(self.c, result, moved, [("DP-1", {"x": 200})]).splitlines()[-1]
        )
        # Choosing a scale in the panel pins it, unless it is the knob's own number.
        self.assertIn("scale = 1.25", after(self.c, result, moved, [("DP-1", {"scale": 1.25})]))
        numeric = scaling_script(OMARCHY_CONFIG, 1.25)
        self.assertIn(
            "scale = omarchy_monitor_scale", after(self.c, numeric, moved, [("DP-1", {"scale": 1.25})]).splitlines()[-1]
        )
        # Without Omarchy's knob (or with a custom catch-all) the scale stays literal.
        custom = 'hl.monitor({ output = "", mode = "preferred", scale = 1 })\n'
        self.assertIn("scale = 1,", after(self.c, custom, original, move))
        # A knob that only exists inside a comment is no knob (line or block comment).
        block = "--[[\n" + OMARCHY_CONFIG + ']]\nhl.monitor({ output = "", mode = "preferred", scale = 1 })\n'
        self.assertIn("scale = 1,", after(self.c, block, original, move).splitlines()[-1])
        level = "--[==[ old\n" + OMARCHY_CONFIG + ']==]\nhl.monitor({ output = "", scale = 1 })\n'
        self.assertIn("scale = 1,", after(self.c, level, original, move).splitlines()[-1])
        commented = "".join("-- " + line + "\n" for line in OMARCHY_CONFIG.splitlines())
        self.assertIn("scale = 1,", after(self.c, commented, original, move).splitlines()[-1])
        # Comment markers inside a string are not comments.
        quoted = OMARCHY_CONFIG.replace("-- Omarchy", 'hl.env("NOTE", "--[[ not a comment") -- Omarchy')
        self.assertIn("scale = omarchy_monitor_scale", after(self.c, quoted, original, move).splitlines()[-1])
        reassigned = OMARCHY_CONFIG + "omarchy_monitor_scale = 2\n"
        self.assertNotIn("scale = omarchy_monitor_scale,", after(self.c, reassigned, original, move).splitlines()[-1])
        # A comparison is not a reassignment; a second declaration is no single knob.
        compared = OMARCHY_CONFIG + "print(omarchy_monitor_scale == 2)\n"
        self.assertIn("scale = omarchy_monitor_scale", after(self.c, compared, original, move).splitlines()[-1])
        twice = OMARCHY_CONFIG + "local omarchy_monitor_scale = 2\n"
        self.assertIn("scale = 1,", after(self.c, twice, original, move).splitlines()[-1])
        unparsable = OMARCHY_CONFIG.replace('"auto"', "1.2.3")
        self.assertIn("scale = 1,", after(self.c, unparsable, original, move).splitlines()[-1])

    def test_numeric_knob_is_named_only_for_its_own_scale(self):
        # A runtime-only scale (no rule of its own) that differs from a numeric
        # knob must be saved as a literal: naming the knob would reload it at
        # the knob's value and fail the post-save verification (rollback).
        knob = re.sub(r"(?m)^local omarchy_monitor_scale = .*", "local omarchy_monitor_scale = 2", OMARCHY_CONFIG)
        added = after(self.c, knob, [monitor()], [("DP-1", {"x": 100})]).splitlines()[-1]
        self.assertIn("scale = 1,", added)
        self.assertNotIn("omarchy_monitor_scale", added)
        # An existing rule naming the knob, with the display at another scale now.
        existing = (
            knob
            + 'hl.monitor({ output = "desc:Test DP-1", mode = "1920x1080@60", position = "0x0", scale = omarchy_monitor_scale })\n'
        )
        rewritten = after(self.c, existing, [monitor()], [("DP-1", {"x": 100})]).splitlines()[-1]
        self.assertRegex(rewritten, r"scale = 1\s*,")
        # Equal to the knob's number: keep following it.
        two = [monitor(scale=2.0, width=3840, height=2160, availableModes=["3840x2160@60.00Hz"])]
        self.assertIn(
            "scale = omarchy_monitor_scale", after(self.c, knob, two, [("DP-1", {"x": 100})]).splitlines()[-1]
        )

    def test_saved_rules_name_no_other_global_or_automatic_values(self):
        # Audit: the scale knob is the only global a saved rule may name. Mode,
        # position, transform and mirror are always this display's literal
        # values (never "preferred"/"auto"/"highres"), and fields the panel does
        # not manage (vrr, bitdepth, cm, reserved areas) are kept, never added.
        original = [monitor(transform=1, refreshRate=120.0)]
        move = [("DP-1", {"x": 1920, "y": 40})]
        rule = after(self.c, OMARCHY_CONFIG, original, move).splitlines()[-1]
        for value in ('"preferred"', '"auto"', '"highres"', '"highrr"', "omarchy_gdk_scale"):
            self.assertNotIn(value, rule)
        self.assertIn('mode = "1920x1080@120.00000"', rule)
        self.assertIn('position = "1920x40"', rule)
        self.assertIn("transform = 1", rule)
        for field in ("vrr", "bitdepth", "cm"):
            self.assertNotIn(field, rule)
        source = (
            OMARCHY_CONFIG
            + 'hl.monitor({ output = "desc:Test DP-1", mode = "preferred", position = "auto", scale = 1, vrr = 2, bitdepth = 10, cm = "wide" })\n'
        )
        kept = after(self.c, source, original, move).splitlines()[-1]
        self.assertIn('vrr = 2, bitdepth = 10, cm = "wide"', kept)
        self.assertIn('mode = "1920x1080@120.00000"', kept)
        self.assertIn('position = "1920x40"', kept)

    def test_rule_values_are_formatted_like_the_python_helper(self):
        displays = [
            monitor("eDP-1", x=0),
            monitor("DP-1", x=1920, availableModes=["1920x1080@60.00Hz", "1920x1080@59.94Hz", "1920x1080@120.00Hz"]),
        ]
        for changes, expected in [
            ({"refreshRate": 120}, 'mode = "1920x1080@120.00000"'),
            ({"refreshRate": 59.94}, 'mode = "1920x1080@59.94000"'),
            ({"scale": 1.5}, "scale = 1.5,"),
            ({"scale": 2}, "scale = 2,"),
            ({"scale": 0.75}, "scale = 0.75,"),
            ({"x": 2000, "y": -1080}, 'position = "2000x-1080", scale = 1, transform = 0'),
            ({"transform": 3, "x": 1920}, "transform = 3"),
            # JSON may spell a whole number as a float; the rule never does.
            ({"x": 2000.0, "y": -1080.0}, 'position = "2000x-1080", scale = 1, transform = 0,'),
            ({"transform": 3.0, "x": 1920.0}, 'position = "1920x0", scale = 1, transform = 3,'),
            ({"width": 1920.0, "height": 1080.0, "refreshRate": 120}, 'mode = "1920x1080@120.00000"'),
            ({"disabled": True}, "disabled = true"),
        ]:
            with self.subTest(changes=changes):
                rule = after(self.c, "", displays, [("DP-1", changes)]).splitlines()[-1]
                self.assertIn(expected, rule)
        # Quotes, backslashes and control characters in a description are escaped for Lua.
        odd = [monitor(description='Test "odd"\\\tpanel')]
        rule = after(self.c, "", odd, [("DP-1", {"x": 10})]).splitlines()[-1]
        self.assertIn('output = "desc:Test \\"odd\\"\\\\\\009panel"', rule)

    def test_config_rejects_ambiguous_and_dynamic_rules(self):
        for source, message in [
            ("hl.monitor({ output = output, scale = 1 })", "Monitor output must be a literal string in monitors.lua"),
            ("hl.monitor({ scale = 1 })", "Monitor output must be a literal string in monitors.lua"),
            (
                'hl.monitor({ output = "DP-1" })\nhl.monitor({ output = "desc:Test DP-1" })',
                "Duplicate rules for DP-1; remove the duplicate before saving",
            ),
            *(
                (source, "Conditional monitor configuration must be edited in monitors.lua")
                for source in (
                    'if docked then hl.monitor({ output = "DP-1" }) end',
                    'while docked do hl.monitor({ output = "DP-1" }) end',
                    'for i = 1, 2 do hl.monitor({ output = "DP-1" }) end',
                    'repeat hl.monitor({ output = "DP-1" }) until true',
                    'local function f() hl.monitor({ output = "DP-1" }) end',
                )
            ),
            ("hl.monitor(rule)", "Use literal hl.monitor({...}) rules in monitors.lua before saving"),
            ('x = 1; hl.monitor({ output = "DP-1" })', "Monitor rules must be standalone calls in monitors.lua"),
            (
                'hl.monitor({ output = "DP-1", scale = 1, scale = 2 })',
                "Duplicate monitor field; simplify monitors.lua before saving",
            ),
            ('hl.monitor({ output = "DP-1" }', "Cannot update this monitor rule in monitors.lua"),
            (
                'hl.monitor({ output = "desc:Test" })',
                "A monitor description matches multiple displays; use a unique description",
            ),
        ]:
            with self.subTest(source=source):
                reply, config = self.c.plan(source, [monitor(), monitor("DP-2", x=3840)], [("DP-1", {"x": 100})])
                self.assertIsNone(config)
                self.assertEqual(reply["error"], translated(message))
                self.assertEqual(self.c.call("status")["state"]["phase"], "idle")
        # Rules for other displays, and unmatched ones, are left as they are.
        source = 'hl.monitor({ output = "DP-2", scale = 2 })\nhl.monitor({ output = "HDMI-A-1", scale = 3 })\n'
        result = after(self.c, source, [monitor(), monitor("DP-2", x=3840)], [("DP-1", {"x": 100})])
        self.assertTrue(result.startswith(source))

    def test_poll_preserves_dirty_fields_and_tracks_unchanged_fields(self):
        self.c.reset("")
        ident = self.c.call("status")["state"]["draft"][0]["id"]
        self.assertTrue(self.c.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.c.displays.write_text(json.dumps([monitor("DP-7", x=100, description="Test DP-1")]))
        state = self.c.call("status")["state"]
        self.assertEqual(state["draft"][0]["scale"], 1.25)
        self.assertEqual(state["base"][0]["scale"], 1)
        self.assertEqual(state["draft"][0]["x"], 100)
        self.assertEqual(state["draft"][0]["name"], "DP-7")
        # Unplugged with unsaved changes: kept, marked disconnected.
        self.c.displays.write_text(json.dumps([monitor("HDMI-A-1")]))
        state = self.c.call("status")["state"]
        self.assertEqual([m["name"] for m in state["draft"]], ["HDMI-A-1", "DP-7"])
        self.assertFalse(state["draft"][1]["connected"])
        self.assertFalse(state["base"][1]["connected"])
        self.assertEqual(state["draft"][1]["scale"], 1.25)
        self.assertEqual(
            self.c.call("patch", {"id": ident, "changes": {"x": 1}})["error"], translated("Display is disconnected")
        )
        self.assertEqual(self.c.call("apply")["error"], translated("Displays changed. Discard the draft and try again"))
        # Discard drops the draft and the disconnected display with it.
        discarded = self.c.call("discard")
        self.assertEqual([m["name"] for m in discarded["state"]["draft"]], ["HDMI-A-1"])

    def test_patch_validation(self):
        self.c.reset("", [monitor(), monitor("eDP-1", x=1920)])
        before = self.c.call("status")
        ident = before["state"]["draft"][0]["id"]
        for changes, message in [
            ({"vrr": 1}, translated("Unknown display setting")),
            ({"x": 1.5}, "Invalid display setting: x"),
            ({"x": 100000}, "Invalid display setting: x"),
            ({"x": True}, "Invalid display setting: x"),
            ({"x": "5"}, "Invalid display setting: x"),
            ({"width": 0}, "Invalid display setting: width"),
            ({"scale": -1}, "Invalid display setting: scale"),
            ({"transform": 8}, "Invalid display setting: transform"),
            ({"disabled": 1}, "Invalid display setting: disabled"),
            ({"mirrorOf": "x" * 256}, "Invalid display setting: mirrorOf"),
            ({"mirrorOf": 1}, "Invalid display setting: mirrorOf"),
            # One bad field refuses the whole patch, whichever comes first: the
            # valid x or transform next to it is not applied (checked below).
            ({"x": 5, "transform": 8}, "Invalid display setting: transform"),
            ({"transform": 3, "x": 1.5}, "Invalid display setting: x"),
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(self.c.call("patch", {"id": ident, "changes": changes})["error"], message)
        for request in [[], {"id": ident}, {"id": ident, "changes": []}]:
            self.assertEqual(self.c.call("patch", request)["error"], translated("Invalid display change"))
        self.assertEqual(
            self.c.call("patch", {"id": "nope", "changes": {}})["error"], translated("Display is disconnected")
        )
        # No refused patch changed the draft or wrote the state file.
        self.assertEqual(self.c.state_file(before)["revision"], before["state"]["revision"])
        draft = self.c.call("status")["state"]["draft"][0]
        self.assertEqual((draft["x"], draft["transform"]), (0, 0))
        reply = self.c.call("patch", {"id": ident, "changes": {"x": -99999, "refreshRate": 59.94, "transform": 7}})
        self.assertTrue(reply["ok"])
        draft = reply["state"]["draft"][0]
        self.assertEqual((draft["x"], draft["refreshRate"], draft["transform"]), (-99999, 59.94, 7))
        self.assertEqual(reply["state"]["error"], "")
        self.assertEqual(self.c.call("patch", {"id": ident, "changes": {"disabled": True}})["ok"], True)
        other = self.c.call("status")["state"]["draft"][1]["id"]
        self.assertEqual(
            self.c.call("patch", {"id": other, "changes": {"disabled": True}})["error"],
            translated("Keep at least one display enabled"),
        )
        self.assertEqual(self.c.call("discard")["state"]["draft"][0]["x"], 0)
        # Invalid JSON or text that is not UTF-8 on standard input is an error reply.
        for data in (b"{nope\n", b"", b"\xff\n"):
            with self.subTest(stdin=data):
                result = self.c.run_bytes("patch", data)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(json.loads(result.stdout)["ok"])

    def test_requests_over_1_mib_are_refused(self):
        self.c.reset("", [monitor(), monitor("eDP-1", x=1920)])
        before = self.c.call("status")
        ident = before["state"]["draft"][0]["id"]
        # A valid patch padded with a key the helper ignores: only the bound refuses it.
        request = json.dumps({"id": ident, "changes": {"x": 5}, "pad": "x" * ((1 << 20) + 1024)}) + "\n"
        result = self.c.run("patch", stdin=request)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "The request is longer than 1 MiB")
        state = self.c.state_file(before)
        self.assertEqual(state["draft"][0]["x"], before["state"]["draft"][0]["x"])
        self.assertEqual(state["revision"], before["state"]["revision"])

    def test_invalid_modes_scales_overlap_and_last_display_are_rejected(self):
        live = [monitor(), monitor("eDP-1", True)]
        for changes, message in [
            ({"scale": 1.4}, "Unsupported scale for DP-1"),
            ({"scale": 9}, "Unsupported scale for DP-1"),
            ({"refreshRate": 144}, "Unsupported resolution or refresh rate for DP-1"),
            ({"width": 1280, "height": 720}, "Unsupported resolution or refresh rate for DP-1"),
            ({"disabled": True}, "Keep at least one display enabled"),
        ]:
            with self.subTest(changes=changes):
                reply, config = self.c.plan("", live, [("DP-1", changes)])
                self.assertIsNone(config)
                self.assertEqual(reply["error"], translated(message))
        overlap = translated("Displays overlap. Adjust their arrangement")
        source = translated("Choose an enabled, non-mirrored source display")
        reply, _ = self.c.plan("", live, [("eDP-1", {"disabled": False})])
        self.assertEqual(reply["error"], overlap)
        reply, config = self.c.plan("", live, [("eDP-1", {"disabled": False, "x": 1920})])
        self.assertTrue(reply["ok"], reply)
        rotated = [monitor(), monitor("eDP-1", x=1080, transform=1)]
        reply, _ = self.c.plan("", rotated, [("DP-1", {"transform": 1})])
        self.assertTrue(reply["ok"], reply)
        reply, _ = self.c.plan("", rotated, [("DP-1", {"x": 1000})])
        self.assertEqual(reply["error"], overlap)
        reply, _ = self.c.plan("", [monitor(), monitor("eDP-1", x=1920)], [("eDP-1", {"mirrorOf": "HDMI-A-9"})])
        self.assertEqual(reply["error"], source)
        reply, _ = self.c.plan("", [monitor(), monitor("eDP-1", x=1920)], [("eDP-1", {"mirrorOf": "eDP-1"})])
        self.assertEqual(reply["error"], source)
        reply, _ = self.c.plan("", [monitor(), monitor("eDP-1", x=1920)], [("eDP-1", {"mirrorOf": "DP-1"})])
        self.assertTrue(reply["ok"], reply)
        self.c.reset("")
        self.assertEqual(self.c.call("apply")["error"], translated("No unsaved changes"))

    def test_a_four_thirds_scale_as_hyprland_reports_it_can_be_applied(self):
        # Hyprland prints a display's scale in its shortest float form
        # (1.3333334 for 4/3), not rounded to 1.33: a display that runs at 4/3
        # does not make its own or another display's change look fractional.
        live = [
            monitor(width=2560, height=1440, scale=1.3333334, availableModes=["2560x1440@60.00Hz"]),
            monitor("eDP-1", x=1920),
        ]
        for patches in ([("eDP-1", {"y": 10})], [("DP-1", {"y": 1080})]):
            with self.subTest(patches=patches):
                reply, config = self.c.plan("", live, patches)
                self.assertTrue(reply["ok"], reply)
                self.assertIsNotNone(config)

    def test_apply_preconditions(self):
        self.c.reset("")
        ident = self.c.call("status")["state"]["draft"][0]["id"]
        self.c.call("patch", {"id": ident, "changes": {"x": 5}})
        reply = self.c.call("apply", extra={"TEST_CONFIG_ERRORS": "config error at line 3"})
        self.assertEqual(reply["error"], translated("Fix Hyprland configuration errors before saving"))
        target = self.c.directory / "dotfiles-monitors.lua"
        target.write_text("")
        self.c.config.unlink()
        self.c.config.symlink_to(target)
        self.assertEqual(
            self.c.call("apply")["error"], translated("monitors.lua must be a machine-local file outside Stow")
        )
        # A symlinked monitors.lua is still read for its GTK scale.
        self.assertEqual(self.c.call("status")["gtkScale"], {"base": 1, "value": 1, "error": ""})
        self.c.config.unlink()
        self.assertEqual(self.c.call("apply")["error"], f"[Errno 2] No such file or directory: '{self.c.config}'")
        # A display changed behind the draft's back.
        self.c.reset("")
        ident = self.c.call("status")["state"]["draft"][0]["id"]
        self.c.call("patch", {"id": ident, "changes": {"x": 5}})
        self.c.displays.write_text(json.dumps([monitor(x=7, scale=2.0)]))
        state = self.c.call("status")["state"]
        self.assertEqual((state["draft"][0]["x"], state["base"][0]["x"]), (5, 0))
        self.assertEqual(state["draft"][0]["scale"], 2.0)
        self.assertEqual(
            self.c.call("apply")["error"],
            translated("Display settings changed elsewhere. Discard the draft and try again"),
        )

    def test_keep_and_revert_need_the_running_trial(self):
        self.c.reset("")
        for action in ("keep", "revert"):
            self.assertEqual(self.c.call(action, {"token": ""})["error"], translated("This display test has ended"))

    def test_usage_errors(self):
        self.c.reset("")
        for action, args in (("explode", ()), ("status", ("--bogus",)), ("worker", ("--token",))):
            result = self.c.run(action, args=args)
            self.assertEqual(result.returncode, 2, (action, args))
            self.assertTrue(result.stderr)
            # The service parses standard output as the reply.
            self.assertEqual(result.stdout, "", (action, args))

    def test_worker_with_a_stale_token_leaves_the_state_alone(self):
        self.c.reset("")
        before = self.c.call("status")
        result = self.c.run("worker", args=["--token", "stale"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.c.state_file(before)["revision"], before["state"]["revision"])

    def test_rollback_enables_surviving_panel_if_external_disappears(self):
        self.c.reset("", [monitor(), monitor("eDP-1", True)])
        ident = self.c.call("status")["state"]["draft"][0]["id"]
        self.c.call("patch", {"id": ident, "changes": {"scale": 1.25}})
        self.assertTrue(self.c.call("apply")["ok"])
        self.c.wait_phase("testing")
        rows = json.loads(self.c.displays.read_text())
        self.c.displays.write_text(json.dumps([r for r in rows if r["name"] == "eDP-1"]))
        state = self.c.wait_phase("idle")["state"]
        self.assertEqual(state["error"], translated("A display was disconnected during the test"))
        restored = json.loads(self.c.displays.read_text())
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["name"], "eDP-1")
        self.assertFalse(restored[0]["disabled"])
        self.assertEqual(restored[0]["scale"], 1)
        self.assertIn(
            'hyprctl\teval\thl.monitor({ output = "eDP-1", mode = "1920x1080@60.00000", position = "0x0", '
            'scale = 1, transform = 0, disabled = false, mirror = "" })\n',
            self.c.calls.read_text(),
        )

    def test_trial_applies_sources_before_mirrors_and_disables_last(self):
        displays = [monitor("eDP-1"), monitor("DP-1", disabled=True, x=1920), monitor("HDMI-A-1", x=3840)]
        reply, _ = self.c.plan(
            "",
            displays,
            [
                ("DP-1", {"disabled": False}),
                ("eDP-1", {"disabled": True}),
                ("HDMI-A-1", {"mirrorOf": "DP-1"}),
            ],
        )
        self.assertTrue(reply["ok"], reply)
        first = next(line for line in self.c.calls.read_text().splitlines() if line.startswith("hyprctl\teval\t"))
        outputs = re.findall(r'output = "([^"]+)"', first)
        self.assertEqual(outputs, ["DP-1", "HDMI-A-1", "eDP-1"])
        self.assertEqual(first.count("hl.monitor("), 3)
        self.assertIn(" }); hl.monitor({ ", first)


class WorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.c = Compositor()
        self.original = 'hl.env("GDK_SCALE", "1")\nhl.monitor({ output = "DP-1", mode = "1920x1080@60", scale = 1 })\n'
        self.c.reset(self.original)
        self.config, self.displays, self.gtk_environment = self.c.config, self.c.displays, self.c.gtk_environment
        self.token = ""

    def tearDown(self):
        self.c.cleanup()

    def call(self, action, request=None, extra=None):
        return self.c.call(action, request, extra)

    def wait_phase(self, phase, timeout=10):
        return self.c.wait_phase(phase, timeout)

    def start(self):
        state = self.call("status")["state"]
        ident = state["draft"][0]["id"]
        self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.assertTrue(self.call("gtk-scale", {"value": 2})["ok"])
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.gtk_environment.read_text())["systemd"], "1")
        self.applied_at = time.time()
        result = self.call("apply")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"]["phase"], "applying")
        for hidden in ("configBefore", "configAfter", "snapshot", "gtkEnvironmentBefore", "gtkCompositor"):
            self.assertNotIn(hidden, result["state"])
        self.token = result["state"]["token"]
        self.assertRegex(self.token, r"^[0-9a-f]{32}$")
        self.assertIsInstance(result["state"]["workerPid"], int)
        saved = self.c.state_file(result)
        self.assertEqual(saved["configBefore"], self.original)
        self.assertEqual(saved["gtkEnvironmentBefore"], "1")
        self.assertIs(saved["monitorChanges"], True)
        testing = self.wait_phase("testing")
        # The worker's record of its GTK write stays out of replies.
        self.assertNotIn("gtkEnvironmentStep", testing["state"])
        return testing

    def test_refused_or_unconfirmed_settings_end_the_trial(self):
        # The compositor refuses the rules, or accepts them and then shows
        # other values: the trial ends with the reason (after the verify wait
        # when the values differ), the displays are rolled back, and nothing
        # is saved. The compositor's own answer leads the error of a refusal;
        # the rollback may add to it.
        for name, extra, expected, exact in [
            ("refused", {"TEST_EVAL_ERROR": "1"}, "error: rejected by the test compositor", False),
            ("shown wrong", None, translated("The display did not accept these settings"), True),
        ]:
            with self.subTest(name):
                self.c.reset(self.original)
                if extra is None:
                    self.c.wrong.touch()
                ident = self.call("status")["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                self.assertTrue(self.call("apply", extra=extra)["ok"])
                error = self.wait_phase("idle")["state"]["error"]
                if exact:
                    self.assertEqual(error, expected)
                else:
                    self.assertTrue(error.startswith(expected), error)
                # The trial's scale 1.25 and the wrong 120 Hz are gone again.
                live = json.loads(self.displays.read_text())[0]
                self.assertEqual((live["scale"], live["refreshRate"]), (1, 60.0))
                self.assertEqual(self.config.read_text(), self.original)
                self.assertNotIn("hyprctl\treload", self.c.calls.read_text())

    def test_a_refused_trial_sends_its_reason_and_the_revert_problem_apart(self):
        # The compositor refuses the trial's rules and then the rollback's.
        # The error keeps its one text. The reason (the compositor's answer,
        # shown as it is) and the problem of the revert also come apart, so
        # the panel shows the problem in the user's language.
        ident = self.call("status")["state"]["draft"][0]["id"]
        self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.assertTrue(self.call("apply", extra={"TEST_EVAL_ERROR": "1"})["ok"])
        state = self.wait_phase("idle")["state"]
        refused = "error: rejected by the test compositor"
        problem = translated(f"Could not restore displays: {refused}")
        self.assertEqual((state["errorReason"], state["errorProblems"]), (refused, [problem]))
        self.assertEqual(state["error"], f"{refused} {problem}")

    def test_a_four_thirds_scale_is_confirmed_by_hyprland_readback(self):
        # The trial sets 4/3 and Hyprland shows it as 1.3333334: that counts
        # as the value set, so the test starts instead of being rolled back.
        self.c.reset(self.original, [monitor(width=2560, height=1440, availableModes=["2560x1440@60.00Hz"])])
        ident = self.call("status")["state"]["draft"][0]["id"]
        self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 4 / 3}})["ok"])
        self.assertTrue(self.call("apply", extra={"TEST_FLOAT_SCALE": "1"})["ok"])
        state = self.wait_phase("testing")["state"]
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.3333334)
        self.call("revert", {"token": state["token"]})
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)

    def test_detached_timeout_restores_live_state_without_writing_config(self):
        state = self.start()["state"]
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.25)
        # The worker set it to its own clock + 15 s, between apply and now;
        # bounds from both ends, so a slow (loaded) start can't fail it.
        self.assertGreaterEqual(state["deadline"], self.applied_at + 15 - 0.01)
        self.assertLessEqual(state["deadline"], time.time() + 15 + 0.01)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="2", systemd="2", dbus="2"))
        # All calling processes have exited; the independently running worker owns recovery.
        result = self.wait_phase("idle", 22)
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))

    def assert_worker_restores_displays_without_status(self, pid, timeout=7):
        # A status call can run recovery itself. Observe only the fake hardware.
        deadline = time.monotonic() + timeout
        while True:
            try:
                if json.loads(self.displays.read_text())[0]["scale"] == 1:
                    break
            except json.JSONDecodeError:
                pass  # The compositor double is writing its reply.
            if time.monotonic() >= deadline:
                self.fail("the detached worker left the trial display applied")
            time.sleep(0.05)
        # It cannot record a GTK restore in this state, so it writes none: the
        # session keeps the trial's 2 and the compositor follows it.
        self.wait_dead(pid, 20)
        self.assertEqual(self.gtk(), self.everywhere("2"))

    def test_worker_restores_while_state_lock_is_held(self):
        # The displays come back at once; the GTK scale waits for recovery.
        result = self.start()
        with Path(result["statePath"]).with_name("state.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pid = result["state"]["workerPid"]
            self.assert_worker_restores_displays_without_status(
                pid, max(0, result["state"]["deadline"] - time.time()) + 7
            )
        state = self.call("status")["state"]
        self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
        self.assertEqual(self.gtk(), self.everywhere("1"))

    def test_worker_restores_when_trial_state_becomes_unreadable(self):
        result = self.start()
        Path(result["statePath"]).write_text("{broken")
        self.assert_worker_restores_displays_without_status(result["state"]["workerPid"])

    def test_worker_restores_when_reverting_phase_cannot_be_written(self):
        result = self.start()
        self.edit_state(result, revision="broken", decision="revert")
        self.assert_worker_restores_displays_without_status(result["state"]["workerPid"])

    def test_worker_is_detached_in_its_own_session(self):
        ident = self.call("status")["state"]["draft"][0]["id"]
        self.call("patch", {"id": ident, "changes": {"scale": 1.25}})
        # The caller's streams and an inherited descriptor must not reach the worker.
        files = {name: self.c.directory / name for name in ("stdin", "stdout", "stderr", "inherited")}
        files["stdin"].write_text("{}\n")
        with (
            files["stdin"].open() as stdin,
            files["stdout"].open("w") as stdout,
            files["stderr"].open("w") as stderr,
            files["inherited"].open("w") as inherited,
        ):
            subprocess.run(
                helper() + ["apply"],
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                env=self.c.env,
                pass_fds=[inherited.fileno()],
                start_new_session=True,
                timeout=15,
                check=True,
            )
        reply = json.loads(files["stdout"].read_text())
        self.assertTrue(reply["ok"], reply)
        pid = reply["state"]["workerPid"]
        self.wait_phase("testing")
        self.assertEqual(os.getsid(pid), pid)
        self.assertEqual(os.getpgid(pid), pid)
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        for fd in (0, 1, 2):
            self.assertEqual(os.readlink(f"/proc/{pid}/fd/{fd}"), "/dev/null")
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            self.assertNotIn(target, [str(path) for path in files.values()], f"fd {fd}")
        status = Path(f"/proc/{pid}/status").read_text()
        self.assertNotEqual(int(re.search(r"PPid:\s+(\d+)", status)[1]), os.getpid())
        self.call("revert", {"token": reply["state"]["token"]})
        self.wait_phase("idle")
        for _ in range(50):
            if not Path(f"/proc/{pid}").exists() or "zombie" in Path(f"/proc/{pid}/status").read_text():
                break
            time.sleep(0.1)
        else:
            self.fail("the worker did not exit after the revert")

    def test_terminated_worker_reverts(self):
        state = self.start()["state"]
        os.kill(state["workerPid"], 15)
        result = self.wait_phase("idle")
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))

    # A worker that dies without its own revert (SIGKILL, the OOM killer, a
    # crash) left the trial active for good: the displays stayed on the trial
    # settings and every edit answered "A display test is already running".
    # The next command now finds the worker gone and runs the revert itself.
    RECOVERED = translated("The display test stopped unexpectedly. The previous settings were restored.")

    def kill_worker(self, pid):
        os.kill(pid, signal.SIGKILL)
        self.wait_dead(pid)

    def wait_dead(self, pid, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if "zombie" in Path(f"/proc/{pid}/status").read_text():
                    return
            except (FileNotFoundError, ProcessLookupError):
                return
            time.sleep(0.05)
        self.fail(f"worker {pid} did not die")

    def edit_state(self, result, **changes):
        path = Path(result["statePath"])
        state = json.loads(path.read_text())
        state.update(changes)
        path.write_text(json.dumps(state))

    def test_killed_worker_is_reverted_by_the_next_command(self):
        state = self.start()["state"]
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.25)
        self.kill_worker(state["workerPid"])
        result = self.call("status")
        self.assertEqual(result["state"]["phase"], "idle")
        self.assertEqual(result["state"]["error"], self.RECOVERED)
        # The same text as the reason, with no problems after it.
        self.assertEqual((result["state"]["errorReason"], result["state"]["errorProblems"]), (self.RECOVERED, []))
        self.assertEqual(result["state"]["deadline"], 0)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(result["live"][0]["scale"], 1)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))
        self.assertEqual(result["gtkScale"]["value"], 1)
        self.assertFalse(self.call("keep", {"token": self.token})["ok"])
        # Editing works again, and the recovery ran once.
        ident = result["state"]["draft"][0]["id"]
        patched = self.call("patch", {"id": ident, "changes": {"scale": 1.5}})
        self.assertTrue(patched["ok"], patched)
        self.assertEqual(patched["state"]["error"], "")
        # The parts go with the text they make up.
        self.assertNotIn("errorReason", patched["state"])
        self.assertNotIn("errorProblems", patched["state"])
        self.assertEqual(self.c.calls.read_text().count("hyprctl\treload"), 0)

    def test_activating_an_output_sets_its_draft_mode(self):
        for dormant, changes in (({"disabled": True}, {"disabled": False}), ({"mirrorOf": "DP-1"}, {"mirrorOf": ""})):
            with self.subTest(dormant):
                self.c.reset(self.original, [monitor(), monitor("DP-2", x=1920, **dormant)])
                ident = self.call("status")["state"]["draft"][1]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": changes})["ok"])
                self.assertTrue(self.call("apply", extra={"TEST_DORMANT_MODE": "1"})["ok"])
                state = self.wait_phase("testing")["state"]
                row = json.loads(self.displays.read_text())[1]
                self.assertEqual(
                    (row["disabled"], row["mirrorOf"], row["refreshRate"], row["x"]), (False, "", 60, 1920)
                )
                self.call("revert", {"token": state["token"]})
                self.assertFalse(self.wait_phase("idle")["state"]["error"])

    def test_scale_trial_preserves_the_draft_layout_on_auto_positioned_outputs(self):
        self.c.reset(self.original, [monitor(), monitor("DP-2", x=1920)])
        ident = self.call("status")["state"]["draft"][0]["id"]
        self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.assertTrue(self.call("apply", extra={"TEST_AUTO_ARRANGE": "1"})["ok"])
        state = self.wait_phase("testing")
        self.assertEqual([(r["scale"], r["x"]) for r in json.loads(self.displays.read_text())], [(1.25, 0), (1, 1920)])
        self.call("revert", {"token": state["state"]["token"]})
        self.assertFalse(self.wait_phase("idle")["state"]["error"])

    def test_reenable_uses_the_snapshot_after_disabled_readback_loses_geometry(self):
        for mirror, crash in (("", False), ("DP-1", False), ("", True), ("DP-1", True)):
            with self.subTest(mirror=mirror, crash=crash):
                self.c.reset(
                    self.original, [monitor(), monitor("DP-2", x=1920, refreshRate=120.0, scale=1.25, mirrorOf=mirror)]
                )
                ident = self.call("status")["state"]["draft"][1]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"disabled": True, "mirrorOf": ""}})["ok"])
                result = self.call("apply", extra={"TEST_KILL_AFTER": "hyprctl eval"} if crash else {})
                self.assertTrue(result["ok"], result)
                if crash:
                    self.wait_dead(result["state"]["workerPid"])
                else:
                    self.wait_phase("testing")
                rows = json.loads(self.displays.read_text())
                self.assertTrue(rows[1]["disabled"])
                rows[1].update(width=0, height=0, refreshRate=0, scale=1, x=0, y=0)
                self.displays.write_text(json.dumps(rows))
                if not crash:
                    self.call("revert", {"token": result["state"]["token"]})
                state = self.wait_phase("idle")["state"]
                row = json.loads(self.displays.read_text())[1]
                self.assertEqual(
                    (
                        row["disabled"],
                        row["mirrorOf"],
                        row["width"],
                        row["height"],
                        row["refreshRate"],
                        row["scale"],
                        row["x"],
                    ),
                    (False, mirror, 1920, 1080, 120, 1.25, 1920),
                )
                self.assertEqual(state["error"], self.RECOVERED if crash else "")

    def test_scale_trial_leaves_display_modes_alone_when_the_worker_dies(self):
        for output in ("DP-1", "DP-2"):
            with self.subTest(output):
                self.c.reset(self.original, [monitor(), monitor("DP-2", x=1920)])
                ident = self.call("status")["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                result = self.call(
                    "apply", extra={"TEST_SUBSTITUTE_MODE_ON": output, "TEST_KILL_AFTER": "hyprctl eval"}
                )
                self.assertTrue(result["ok"], result)
                self.wait_dead(result["state"]["workerPid"])
                state = self.call("status")["state"]
                rows = json.loads(self.displays.read_text())
                self.assertEqual([(row["scale"], row["refreshRate"]) for row in rows], [(1, 60), (1, 60)])
                self.assertEqual(state["error"], self.RECOVERED)

    def test_crash_during_initial_monitor_apply_recovers_only_the_trial(self):
        before = {"TEST_KILL_CALLER": "hyprctl eval"}
        after = {"TEST_KILL_AFTER": "hyprctl eval"}
        readback = {"TEST_KILL_ON_VERIFY_RETRY": "1"}
        for stage, kill, later, expected, problem in (
            ("in preflight", {"TEST_KILL_IN_PREFLIGHT": "1"}, {"scale": 1.25}, (1.25, 60), False),
            ("before eval", before, {"refreshRate": 120}, (1, 120), True),
            ("after eval", after, {}, (1, 120), True),
            ("later rate before readback", after, {"refreshRate": 90}, (1, 90), True),
            ("failed restore", after, {}, (1, 120), True),
            ("first readback", readback, {"scale": 1.5}, (1.5, 60), False),
            ("later mode", readback, {"refreshRate": 90}, (1, 90), False),
            ("new resolution at same rate", readback, {"width": 1280, "height": 720}, (1, 120), False),
            ("confirmed", {}, {"refreshRate": 120}, (1, 120), False),
        ):
            with self.subTest(stage):
                primary = monitor()
                primary["availableModes"].extend(["1920x1080@90.00Hz", "1280x720@120.00Hz"])
                self.c.reset(self.original, [primary, monitor("DP-2", x=1920)])
                ident = self.call("status")["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                substituted = kill in (after, readback)
                if substituted:
                    self.c.wrong.touch()
                result = self.call("apply", extra=kill)
                self.assertTrue(result["ok"], result)
                pid = result["state"]["workerPid"]
                if kill:
                    self.wait_dead(pid)
                else:
                    self.wait_phase("testing")
                    self.kill_worker(pid)
                rows = json.loads(self.displays.read_text())
                if substituted:
                    self.assertEqual((rows[0]["scale"], rows[0]["refreshRate"]), (1.25, 120))
                # Another client edits the position and the untouched output.
                rows[0].update(later, y=40)
                rows[1].update(scale=1.5, refreshRate=120)
                self.displays.write_text(json.dumps(rows))
                if stage == "failed restore":
                    self.c.wrong.touch()

                state = self.call("status")["state"]
                rows = json.loads(self.displays.read_text())
                self.assertEqual((rows[0]["scale"], rows[0]["refreshRate"]), expected)
                self.assertEqual(
                    (rows[0]["width"], rows[0]["height"]), (later.get("width", 1920), later.get("height", 1080))
                )
                self.assertEqual((rows[0]["y"], rows[1]["scale"], rows[1]["refreshRate"]), (40, 1.5, 120))
                if problem:
                    self.assertTrue(state["errorProblems"], state["error"])
                    self.assertNotEqual(state["errorReason"], self.RECOVERED)
                else:
                    self.assertEqual(state["error"], self.RECOVERED)

    def test_worker_killed_before_its_gtk_scale_write_leaves_the_session_value(self):
        # GDK_SCALE is shared by the user session; here it is 3 although
        # monitors.lua says 1. The worker dies before it writes the trial's
        # 2: on the display rules, or on the GTK write itself. The recovery
        # must leave the session's value alone; the compositor gets the
        # configuration's 1.
        unchanged = dict(compositor="1", systemd="3", dbus="3")
        for where in ("hyprctl eval", "dbus-update-activation-environment"):
            with self.subTest(where):
                self.c.reset(self.original, gtk="3")
                ident = self.call("status")["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                self.assertTrue(self.call("gtk-scale", {"value": 2})["ok"])
                result = self.call("apply", extra={"TEST_KILL_CALLER": where})
                self.assertTrue(result["ok"], result)
                self.wait_dead(result["state"]["workerPid"])
                reply = self.call("status")
                self.assertEqual(reply["state"]["phase"], "idle")
                self.assertEqual(reply["state"]["error"], self.RECOVERED)
                self.assertEqual(json.loads(self.gtk_environment.read_text()), unchanged)
                self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
                self.assertEqual(reply["gtkScale"]["value"], 1)

    @staticmethod
    def everywhere(value):
        return dict.fromkeys(("compositor", "systemd", "dbus"), value)

    def gtk(self):
        return json.loads(self.gtk_environment.read_text())

    def stage_gtk_trial(self, extra=None, monitor=False):
        """Apply a trial of GTK scale 2 (and display scale 1.25 with `monitor`)."""
        ident = self.call("status")["state"]["draft"][0]["id"]
        if monitor:
            self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
        self.assertTrue(self.call("gtk-scale", {"value": 2})["ok"])
        result = self.call("apply", extra=extra)
        self.assertTrue(result["ok"], result)
        return result

    def set_session(self, value):
        """Another program sets the session's GDK_SCALE (not the compositor's)."""
        self.gtk_environment.write_text(json.dumps(dict(self.gtk(), systemd=value, dbus=value)))

    def test_worker_killed_after_its_gtk_scale_write_keeps_a_later_value(self):
        # The trial wrote 2, then another program set the session's GDK_SCALE
        # before the worker died: to 3, to an empty value (no restore of the
        # trial's had started, so it is not the restore's own), or unset it.
        # The recovery keeps it, and the compositor follows it (the
        # configuration's 1 for no value).
        for before, later, compositor in [("1", "3", "3"), (None, "", "1"), ("1", None, "1")]:
            with self.subTest(later=later):
                self.c.reset(self.original)
                self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=before, dbus="1")))
                self.stage_gtk_trial(monitor=True)
                state = self.wait_phase("testing")["state"]
                self.assertEqual(self.gtk(), self.everywhere("2"))
                self.kill_worker(state["workerPid"])
                self.set_session(later)
                reply = self.call("status")
                self.assertEqual(reply["state"]["phase"], "idle")
                self.assertEqual(self.gtk(), dict(compositor=compositor, systemd=later, dbus=later))
                self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
                self.assertEqual(self.config.read_text(), self.original)

    def test_revert_keeps_a_gtk_scale_set_after_the_trials(self):
        # The same for a running worker: Revert restores the displays and
        # leaves a GDK_SCALE that another program set or unset during the
        # test; the compositor gets the value it set, or the configuration's
        # 1 for none.
        for later, compositor in (("3", "3"), (None, "1")):
            with self.subTest(later=later):
                self.c.reset(self.original)
                state = self.start()["state"]
                self.set_session(later)
                self.call("revert", {"token": state["token"]})
                self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
                self.assertEqual(self.gtk(), dict(compositor=compositor, systemd=later, dbus=later))
                self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)

    def test_worker_killed_after_its_session_write_is_reverted(self):
        # The session took the trial's 2 and the worker died before the
        # compositor's write: that write is on record, so the recovery puts
        # the session's 1 back.
        result = self.stage_gtk_trial({"TEST_KILL_CALLER": 'hyprctl eval hl.env("GDK_SCALE", "2")'})
        self.wait_dead(result["state"]["workerPid"])
        self.assertEqual(self.gtk(), dict(compositor="1", systemd="2", dbus="2"))
        state = self.call("status")["state"]
        self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
        self.assertEqual(self.gtk(), self.everywhere("1"))

    def test_a_gtk_write_cut_short_is_not_restored_over_the_same_value_set_elsewhere(self):
        # The worker recorded that it was about to write 2 and died before
        # the write; another program then set 2. Nothing proves that the 2
        # is the trial's: it stays, and the recovery does not call itself a
        # clean restore.
        result = self.stage_gtk_trial({"TEST_KILL_CALLER": "dbus-update-activation-environment --systemd GDK_SCALE=2"})
        self.wait_dead(result["state"]["workerPid"])
        self.assertEqual(self.gtk()["systemd"], "1")
        self.gtk_environment.write_text(json.dumps(self.everywhere("2")))
        state = self.call("status")["state"]
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(self.gtk(), self.everywhere("2"))
        unproven = translated(GTK_UNPROVEN)
        reason = translated("The display test stopped unexpectedly.")
        self.assertEqual((state["errorReason"], state["errorProblems"]), (reason, [unproven]))

    def test_a_session_that_already_holds_the_trials_value_gets_no_gtk_write(self):
        # monitors.lua says 1, but the session and the compositor hold 2
        # already. The trial of 2 writes no session value, so neither a
        # worker killed at the compositor's write nor a failing session bus
        # brings 1 back to the session, and no problem is reported. The
        # session ends where it was, so the compositor gets the
        # configuration's 1.
        for extra in ({"TEST_KILL_CALLER": "hyprctl eval hl.env"}, {"TEST_FAIL_GTK": "2"}):
            with self.subTest(extra):
                self.c.reset(self.original, gtk="2")
                self.stage_gtk_trial(extra)
                deadline = time.monotonic() + 10
                state = self.call("status")["state"]
                while state["phase"] not in ("testing", "idle") and time.monotonic() < deadline:
                    time.sleep(0.1)
                    state = self.call("status")["state"]
                if state["phase"] == "testing":
                    self.call("revert", {"token": state["token"]})
                state = self.wait_phase("idle")["state"]
                self.assertEqual(state["errorProblems"], [])
                self.assertEqual(self.gtk(), dict(compositor="1", systemd="2", dbus="2"))
                self.assertNotIn("GDK_SCALE=2", self.c.calls.read_text())

    def test_a_restore_cut_short_before_unsetting_is_finished(self):
        # GDK_SCALE was unset before the trial. The revert set the empty
        # value and died before unsetting it: the recovery finishes it.
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.stage_gtk_trial({"TEST_KILL_CALLER": "systemctl --user unset-environment"})
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_dead(state["workerPid"])
        self.assertEqual(self.gtk()["systemd"], "")
        reply = self.call("status")
        self.assertEqual((reply["state"]["phase"], reply["state"]["error"]), ("idle", self.RECOVERED))
        self.assertEqual(self.gtk(), dict(compositor="1", systemd=None, dbus=""))

    def test_a_restore_cut_short_before_the_compositor_follows_is_finished(self):
        # The revert set the session's 1 and the worker died before the
        # compositor followed: the next command finishes it.
        self.stage_gtk_trial({"TEST_KILL_AFTER": "dbus-update-activation-environment --systemd GDK_SCALE=1"})
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_dead(state["workerPid"])
        self.assertEqual(self.gtk(), dict(compositor="2", systemd="1", dbus="1"))
        reply = self.call("status")
        self.assertEqual((reply["state"]["phase"], reply["state"]["error"]), ("idle", self.RECOVERED))
        self.assertEqual(self.gtk(), self.everywhere("1"))

    def test_a_revert_reports_each_gtk_restore_failure(self):
        # The session bus fails to take the old value back and the compositor
        # refuses to follow: both problems are reported.
        self.stage_gtk_trial()
        state = self.wait_phase("testing")["state"]
        self.kill_worker(state["workerPid"])
        state = self.call("status", extra={"TEST_FAIL_GTK": "1", "TEST_EVAL_ERROR": "1"})["state"]
        refused = "error: rejected by the test compositor"
        self.assertEqual(
            state["errorProblems"],
            [
                translated("Could not restore GTK scale: Session bus unavailable"),
                translated(f"Could not set GTK scale in Hyprland: {refused}"),
            ],
        )

    def test_a_failed_session_read_is_reported(self):
        # The recovery cannot read the session's GDK_SCALE: it changes
        # nothing and says so.
        self.stage_gtk_trial()
        state = self.wait_phase("testing")["state"]
        self.kill_worker(state["workerPid"])
        state = self.call("status", extra={"TEST_FAIL_SHOW": "1"})["state"]
        self.assertEqual(state["errorProblems"], [translated("Could not restore GTK scale: Failed to connect to bus")])
        self.assertEqual(self.gtk(), self.everywhere("2"))

    def test_worker_killed_after_saving_leaves_the_compositor_on_a_later_value(self):
        # Keep saved monitors.lua and reloaded it, the worker died, and
        # another update set GDK_SCALE to 3. The recovery puts monitors.lua
        # back and reloads it, which sets the compositor to the file's 1;
        # the compositor then follows the session's 3 again.
        self.c.env["TEST_KILL_AFTER"] = "hyprctl reload"
        try:
            state = self.start()["state"]
        finally:
            del self.c.env["TEST_KILL_AFTER"]
        self.call("keep", {"token": self.token})
        self.wait_dead(state["workerPid"])
        self.assertIn('hl.env("GDK_SCALE", "2")', self.config.read_text())
        self.set_session("3")
        reply = self.call("status")
        self.assertEqual(reply["state"]["phase"], "idle")
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(self.gtk(), self.everywhere("3"))
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)

    def test_no_gtk_record_outlives_its_trial(self):
        # After Keep or Revert of a GTK trial of 2 the state holds no record
        # of its GTK write. A second trial, of 3, writes none either: another
        # program sets the session to 3 while its displays are set. Its
        # worker dies, and the recovery leaves that 3 (the first trial's
        # record would put the value from before the second trial back).
        for decision in ("keep", "revert"):
            with self.subTest(decision):
                self.c.reset(self.original)
                self.stage_gtk_trial()
                state = self.wait_phase("testing")["state"]
                self.call(decision, {"token": state["token"]})
                idle = self.wait_phase("idle")
                self.assertEqual(idle["state"]["error"], "")
                ident = idle["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                self.assertTrue(self.call("gtk-scale", {"value": 3})["ok"])
                self.assertTrue(self.call("apply", extra={"TEST_SET_SESSION": "3"})["ok"])
                trial = self.wait_phase("testing")["state"]
                self.assertNotIn("GDK_SCALE=3", self.c.calls.read_text())
                self.kill_worker(trial["workerPid"])
                state = self.call("status")["state"]
                self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
                self.assertEqual(self.gtk(), self.everywhere("3"))

    def test_a_worker_whose_trial_was_taken_over_writes_no_gtk_scale(self):
        # Another trial's token replaces this one's while its displays are
        # set: the worker records and writes no GTK scale, and stops.
        path = Path(self.call("status")["statePath"])
        result = self.stage_gtk_trial({"TEST_STEAL_STATE": str(path)}, monitor=True)
        self.wait_dead(result["state"]["workerPid"])
        self.assertEqual(self.gtk(), self.everywhere("1"))

    def test_every_end_of_a_trial_puts_the_compositor_back_on_its_configuration(self):
        # monitors.lua and the compositor say 1, but the session holds 3 (it
        # took the file's value at login, before an edit). The trial wrote
        # 2; however it ends, the session holds 3 again and the compositor
        # the configuration's 1: its own value cannot be read.
        for end in ("revert", "cancel", "timeout", "recovery"):
            with self.subTest(end):
                self.c.reset(self.original)
                self.set_session("3")
                self.stage_gtk_trial(monitor=True)
                state = self.wait_phase("testing")["state"]
                self.assertEqual(self.gtk(), self.everywhere("2"))
                if end == "revert":
                    self.call("revert", {"token": state["token"]})
                elif end == "cancel":
                    os.kill(state["workerPid"], signal.SIGTERM)
                elif end == "recovery":
                    self.kill_worker(state["workerPid"])
                self.wait_phase("idle", 25)
                self.assertEqual(self.gtk(), dict(compositor="1", systemd="3", dbus="3"))

    def test_keep_leaves_the_compositor_on_a_later_session_value(self):
        # Another program set the session to 3 during the test; Keep saves 2
        # in monitors.lua and the compositor follows the session's 3.
        state = self.start()["state"]
        self.set_session("3")
        self.call("keep", {"token": state["token"]})
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertIn('hl.env("GDK_SCALE", "2")', self.config.read_text())
        self.assertEqual(self.gtk(), self.everywhere("3"))

    def test_a_kept_gtk_scale_whose_session_value_went_away_falls_back_to_the_configuration(self):
        # monitors.lua had no GDK_SCALE line (the configuration's 1). Keep
        # added 2 and reloaded it, the worker died, and another program unset
        # the session's value or emptied it. The recovery's reload of the old
        # file leaves the compositor alone, so it is set to 1 itself.
        config = 'hl.monitor({ output = "DP-1", mode = "1920x1080@60", scale = 1 })\n'
        for later in (None, ""):
            with self.subTest(later=later):
                self.c.reset(config)
                self.c.env["TEST_KILL_AFTER"] = "hyprctl reload"
                try:
                    result = self.stage_gtk_trial(monitor=True)
                finally:
                    del self.c.env["TEST_KILL_AFTER"]
                state = self.wait_phase("testing")["state"]
                self.call("keep", {"token": state["token"]})
                self.wait_dead(result["state"]["workerPid"])
                self.assertEqual(self.gtk()["compositor"], "2")
                self.set_session(later)
                self.assertEqual(self.call("status")["state"]["phase"], "idle")
                self.assertEqual(self.config.read_text(), config)
                self.assertEqual(self.gtk(), dict(compositor="1", systemd=later, dbus=later))

    def test_an_unproven_session_value_is_followed_by_the_compositor(self):
        # The worker died right after the session took 2, before it recorded
        # that: the 2 stays, and the compositor follows it.
        result = self.stage_gtk_trial({"TEST_KILL_AFTER": "dbus-update-activation-environment --systemd GDK_SCALE=2$"})
        self.wait_dead(result["state"]["workerPid"])
        self.assertEqual(self.gtk(), dict(compositor="1", systemd="2", dbus="2"))
        state = self.call("status")["state"]
        self.assertEqual(state["errorProblems"], [translated(GTK_UNPROVEN)])
        self.assertEqual(self.gtk(), self.everywhere("2"))

    def test_a_display_only_trial_never_sets_the_gtk_scale(self):
        # However a display-only trial ends, it makes no hl.env call.
        for end in ("revert", "keep", "recovery"):
            with self.subTest(end):
                self.c.reset(self.original)
                ident = self.call("status")["state"]["draft"][0]["id"]
                self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                self.assertTrue(self.call("apply")["ok"])
                state = self.wait_phase("testing")["state"]
                if end == "recovery":
                    self.kill_worker(state["workerPid"])
                else:
                    self.call(end, {"token": state["token"]})
                state = self.wait_phase("idle")["state"]
                self.assertEqual(state["error"], self.RECOVERED if end == "recovery" else "")
                self.assertNotIn("hl.env", self.c.calls.read_text())

    def test_a_recovery_cut_short_after_its_reload_is_finished(self):
        # Keep reloaded the new monitors.lua and the worker died; another
        # program set the session to 3. The first recovery dies right after
        # reloading the old file (compositor 1); the next command finishes:
        # compositor 3.
        self.c.env["TEST_KILL_AFTER"] = "hyprctl reload"
        try:
            state = self.start()["state"]
        finally:
            del self.c.env["TEST_KILL_AFTER"]
        self.call("keep", {"token": self.token})
        self.wait_dead(state["workerPid"])
        self.set_session("3")
        cut = self.c.run("status", extra={"TEST_KILL_AFTER": "hyprctl reload"})
        self.assertEqual(cut.returncode, -signal.SIGKILL)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(self.gtk()["compositor"], "1")
        self.assertEqual(self.call("status")["state"]["phase"], "idle")
        self.assertEqual(self.gtk(), self.everywhere("3"))

    def test_a_value_set_elsewhere_before_the_gtk_write_is_not_claimed(self):
        # Another program sets the session to 2 while the trial sets its
        # displays: the worker finds it and writes no value of its own, so
        # Revert leaves it; the compositor follows it throughout.
        self.stage_gtk_trial({"TEST_SET_SESSION": "2"}, monitor=True)
        state = self.wait_phase("testing")["state"]
        self.assertNotIn("GDK_SCALE=2", self.c.calls.read_text())
        self.assertEqual(self.gtk(), self.everywhere("2"))
        self.call("revert", {"token": state["token"]})
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertEqual(self.gtk(), self.everywhere("2"))

    def test_a_session_holding_the_trials_value_shows_it_in_the_compositor(self):
        # The session holds 2 and the compositor 1: the trial of 2 shows 2 in
        # the compositor, and Revert leaves the session's 2 and puts the
        # compositor back on the configuration's 1.
        self.c.reset(self.original, gtk="2")
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd="2", dbus="2")))
        self.stage_gtk_trial()
        state = self.wait_phase("testing")["state"]
        self.assertEqual(self.gtk(), self.everywhere("2"))
        self.call("revert", {"token": state["token"]})
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertEqual(self.gtk(), dict(compositor="1", systemd="2", dbus="2"))

    def test_an_empty_value_without_its_record_is_not_unset(self):
        # GDK_SCALE was unset before the trial. The revert recorded its
        # restore and died before writing the empty value; another program
        # then set one. The recovery cannot tell it from its own: it leaves
        # it and says so.
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.stage_gtk_trial({"TEST_KILL_CALLER": "dbus-update-activation-environment --systemd GDK_SCALE=$"})
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_dead(state["workerPid"])
        self.assertEqual(self.gtk()["systemd"], "2")
        self.set_session("")
        state = self.call("status")["state"]
        self.assertEqual(state["errorProblems"], [translated(GTK_UNPROVEN)])
        self.assertEqual(self.gtk(), dict(compositor="1", systemd="", dbus=""))

    def test_a_failed_recovery_sends_the_reason_and_each_problem_apart(self):
        # The compositor refuses the recovery's rollback and its GTK scale.
        # The error keeps its one text. The reason and each problem of the
        # revert also come apart, so the panel shows each known one in the
        # user's language and the compositor's answer in them as it is.
        result = self.start()
        self.kill_worker(result["state"]["workerPid"])
        state = self.call("status", extra={"TEST_EVAL_ERROR": "1"})["state"]
        self.assertEqual(state["phase"], "idle")
        refused = "error: rejected by the test compositor"
        reason = translated("The display test stopped unexpectedly.")
        problems = [
            translated(f"Could not restore displays: {refused}"),
            translated(f"Could not set GTK scale in Hyprland: {refused}"),
        ]
        self.assertEqual((state["errorReason"], state["errorProblems"]), (reason, problems))
        self.assertEqual(state["error"], " ".join([reason, *problems]))

    REFUSE_1 = {"TEST_EVAL_ERROR": 'hl.env("GDK_SCALE", "1")'}
    REFUSED_1 = translated("Could not set GTK scale in Hyprland: error: rejected by the test compositor")

    def ended_in_file(self, result):
        """The state file once the worker ended its trial. No command runs:
        one would retry the compositor's write."""
        path = Path(result["statePath"])
        deadline = time.monotonic() + 10
        while json.loads(path.read_text())["phase"] != "idle" and time.monotonic() < deadline:
            time.sleep(0.05)
        return json.loads(path.read_text())

    def refused_revert(self):
        """A trial of 2 that Revert ended with the session back on 1 and the
        compositor's 1 refused (it stays on 2); the state file after it."""
        self.stage_gtk_trial(self.REFUSE_1)
        state = self.wait_phase("testing")["state"]
        state = self.ended_in_file(self.call("revert", {"token": state["token"]}))
        self.assertEqual((state["phase"], state["errorProblems"]), ("idle", [self.REFUSED_1]))
        self.assertEqual(self.gtk(), dict(compositor="2", systemd="1", dbus="1"))
        return state

    def test_a_compositor_write_that_failed_at_the_end_of_a_trial_is_finished_later(self):
        # The trial wrote 2. Its end restored the session's 1, but the
        # compositor refused its value: in the worker's revert, or in a
        # recovery (which tries once in its command). The next command with
        # a working compositor sets it, once, and takes the problem away;
        # the rest of the error stays.
        recovered = translated("The display test stopped unexpectedly.")
        for end in ("revert", "recovery"):
            with self.subTest(end):
                self.c.reset(self.original)
                if end == "revert":
                    self.refused_revert()
                    reason = ""
                else:
                    result = self.stage_gtk_trial()
                    self.wait_phase("testing")
                    self.kill_worker(result["state"]["workerPid"])
                    state = self.call("status", extra=self.REFUSE_1)["state"]
                    self.assertEqual((state["phase"], state["errorProblems"]), ("idle", [self.REFUSED_1]))
                    self.assertEqual(self.gtk(), dict(compositor="2", systemd="1", dbus="1"))
                    self.assertEqual(self.c.calls.read_text().count('hl.env("GDK_SCALE", "1")'), 1)
                    reason = recovered
                state = self.call("status")["state"]
                self.assertEqual(self.gtk(), self.everywhere("1"))
                self.assertEqual(
                    (state["error"], state.get("errorReason", ""), state.get("errorProblems", [])), (reason, reason, [])
                )
                writes = self.c.calls.read_text().count("hl.env")
                self.call("status")
                self.assertEqual(self.c.calls.read_text().count("hl.env"), writes)

    def test_a_retry_sets_the_configurations_value_as_it_is_now(self):
        # The compositor refused the 1 at the end of the trial; then the user
        # set 3 in monitors.lua. The retry sets 3.
        self.refused_revert()
        self.config.write_text(self.original.replace('"GDK_SCALE", "1"', '"GDK_SCALE", "3"'))
        reply = self.call("status")
        self.assertEqual(reply["gtkScale"]["value"], 3)
        self.assertEqual(self.gtk()["compositor"], "3")

    def test_a_retry_that_worked_is_saved_when_the_command_fails(self):
        # The retry works and the command then fails: the record is gone all
        # the same, so a later value in the compositor is not overwritten.
        self.refused_revert()
        self.assertFalse(self.call("keep", {"token": "0" * 32})["ok"])
        self.assertEqual(self.gtk()["compositor"], "1")
        self.gtk_environment.write_text(json.dumps(dict(self.gtk(), compositor="4")))
        self.call("status")
        self.assertEqual(self.gtk()["compositor"], "4")

    def test_a_failed_retry_is_shown_unless_another_error_is(self):
        # A retry that fails again shows its problem in the reply of the
        # command, Discard too, when no other error is shown; a recovery's
        # error stays as it is.
        self.refused_revert()
        discarded = self.call("discard", extra=self.REFUSE_1)["state"]
        self.assertEqual(
            (discarded["error"], discarded["errorReason"], discarded["errorProblems"]),
            (self.REFUSED_1, "", [self.REFUSED_1]),
        )
        self.c.reset(self.original)
        result = self.stage_gtk_trial()
        self.wait_phase("testing")
        self.kill_worker(result["state"]["workerPid"])
        first = self.call("status", extra=self.REFUSE_1)["state"]
        again = self.call("status", extra=self.REFUSE_1)["state"]
        self.assertEqual(again["errorReason"], translated("The display test stopped unexpectedly."))
        self.assertEqual({k: again[k] for k in ERROR_KEYS}, {k: first[k] for k in ERROR_KEYS})

    def test_a_display_only_trial_keeps_an_earlier_compositor_record(self):
        # The compositor refused the 1 at the end of a GTK trial. A
        # display-only trial then ends by Keep or Revert while it still
        # refuses; the next command, which it takes, sets 1.
        for decision in ("keep", "revert"):
            with self.subTest(decision):
                self.c.reset(self.original)
                self.refused_revert()
                self.c.env.update(self.REFUSE_1)
                try:
                    ident = self.call("status")["state"]["draft"][0]["id"]
                    self.assertTrue(self.call("patch", {"id": ident, "changes": {"scale": 1.25}})["ok"])
                    self.assertTrue(self.call("apply")["ok"])
                    state = self.wait_phase("testing")["state"]
                    self.call(decision, {"token": state["token"]})
                    self.wait_phase("idle")
                finally:
                    del self.c.env["TEST_EVAL_ERROR"]
                writes = self.c.calls.read_text().count('hl.env("GDK_SCALE", "1")')
                self.call("status")
                self.assertEqual(self.c.calls.read_text().count('hl.env("GDK_SCALE", "1")'), writes + 1)
                self.assertEqual(self.gtk()["compositor"], "1")

    def test_a_new_gtk_trial_decides_the_compositor_from_its_own_start(self):
        # The compositor refused the 1 at the end of a trial (session 1 at
        # its start). Another program sets the session to 3, and the
        # compositor refuses that too until a new trial of 2 starts. That
        # trial is reverted: the session holds 3 again, as it did at that
        # trial's start, so the compositor gets the configuration's 1.
        self.refused_revert()
        self.set_session("3")
        self.c.env["TEST_EVAL_ERROR"] = 'hl.env("GDK_SCALE", "3")'
        try:
            self.stage_gtk_trial()
            state = self.wait_phase("testing")["state"]
            self.call("revert", {"token": state["token"]})
            self.wait_phase("idle")
        finally:
            del self.c.env["TEST_EVAL_ERROR"]
        self.call("status")
        self.assertEqual(self.gtk(), dict(compositor="1", systemd="3", dbus="3"))

    def test_an_apply_whose_worker_does_not_start_keeps_the_earlier_compositor_record(self):
        # The helper's file is gone when apply starts the worker: apply
        # fails. Its own record goes; with no earlier one no compositor
        # write follows, and an earlier one (the compositor refused the 1)
        # stays, so the next command sets 1.
        for earlier in (False, True):
            with self.subTest(earlier=earlier):
                self.c.reset(self.original)
                if earlier:
                    self.refused_revert()
                    self.c.env.update(self.REFUSE_1)
                copy = Path(self.c.directory) / "helper-copy"
                copy.write_bytes(Path(helper()[-1]).read_bytes())
                copy.chmod(0o700)
                try:
                    self.assertTrue(self.call("gtk-scale", {"value": 2})["ok"])
                    env = dict(self.c.env, TEST_UNLINK=str(copy))
                    applied = subprocess.run(
                        [*helper()[:-1], str(copy), "apply"],
                        input="{}\n",
                        text=True,
                        capture_output=True,
                        env=env,
                        timeout=15,
                    )
                finally:
                    self.c.env.pop("TEST_EVAL_ERROR", None)
                self.assertNotEqual(applied.returncode, 0, applied.stdout)
                self.assertFalse(json.loads(applied.stdout)["ok"])
                writes = self.c.calls.read_text().count('hl.env("GDK_SCALE", "1")')
                self.assertEqual(self.call("status")["state"]["phase"], "idle")
                self.assertEqual(self.c.calls.read_text().count('hl.env("GDK_SCALE", "1")'), writes + earlier)
                self.assertEqual(self.gtk()["compositor"], "1")
                if not earlier:
                    self.assertNotIn("hl.env", self.c.calls.read_text())

    def test_a_trial_started_by_the_earlier_version_is_recovered_as_it_was(self):
        # A trial that the version before the GTK records started (no
        # gtkCompositor, no step); monitors.lua and the compositor say 1,
        # the session 3. Its worker dies before its GTK write, or after it:
        # the session holds 3 again and the compositor 1.
        for kill in ("before", "after"):
            with self.subTest(kill):
                self.c.reset(self.original)
                self.set_session("3")
                if kill == "before":
                    result = self.stage_gtk_trial({"TEST_KILL_CALLER": "hyprctl eval hl.monitor"}, monitor=True)
                    self.wait_dead(result["state"]["workerPid"])
                else:
                    result = self.stage_gtk_trial(monitor=True)
                    self.wait_phase("testing")
                    self.kill_worker(result["state"]["workerPid"])
                path = Path(result["statePath"])
                saved = json.loads(path.read_text())
                for key in ("gtkCompositor", "gtkEnvironmentStep"):
                    saved.pop(key, None)
                path.write_text(json.dumps(saved))
                state = self.call("status")["state"]
                self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
                self.assertEqual(self.gtk(), dict(compositor="1", systemd="3", dbus="3"))

    def legacy(self, result):
        """The trial's state in the form the version before the GTK records
        wrote (no gtkCompositor, no step)."""
        path = Path(result["statePath"])
        saved = json.loads(path.read_text())
        for key in ("gtkCompositor", "gtkEnvironmentStep"):
            saved.pop(key, None)
        path.write_text(json.dumps(saved))

    def test_an_earlier_versions_unset_cut_short_is_finished(self):
        # GDK_SCALE was unset before a trial that the earlier version
        # started. Its worker's revert set the empty value and died before
        # the unset; or this version's recovery of it died there (after
        # recording its own step). The next command unsets it, as the
        # earlier version did.
        for cut in ("old worker", "recovery"):
            with self.subTest(cut):
                self.c.reset(self.original)
                self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
                result = self.stage_gtk_trial()
                self.wait_phase("testing")
                self.kill_worker(result["state"]["workerPid"])
                self.legacy(result)
                if cut == "old worker":
                    self.set_session("")
                else:
                    killed = self.c.run("status", extra={"TEST_KILL_CALLER": "systemctl --user unset-environment"})
                    self.assertEqual(killed.returncode, -signal.SIGKILL)
                    self.assertEqual(self.gtk()["systemd"], "")
                state = self.call("status")["state"]
                self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
                self.assertIsNone(self.gtk()["systemd"])
                self.assertEqual(self.gtk()["compositor"], "1")

    def test_interrupted_recovery_preserves_its_recorded_step_for_a_legacy_trial(self):
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        result = self.stage_gtk_trial()
        self.wait_phase("testing")
        self.kill_worker(result["state"]["workerPid"])
        self.legacy(result)
        # The recovery wrote the empty value but died before recording that
        # it did so. The next recovery has no proof that it owns that value.
        killed = self.c.run(
            "status", extra={"TEST_KILL_AFTER": "dbus-update-activation-environment --systemd GDK_SCALE=$"}
        )
        self.assertEqual(killed.returncode, -signal.SIGKILL)
        state = self.call("status")["state"]
        self.assertIn(translated(GTK_UNPROVEN), state["errorProblems"])
        self.assertEqual(self.gtk()["systemd"], "")

    def test_the_end_of_a_trial_uses_monitors_lua_as_it_is_then(self):
        # During a trial from 1 to 2 the user set 3 in monitors.lua (and
        # Hyprland loaded it). Revert and a recovery give the compositor 3.
        three = self.original.replace('"GDK_SCALE", "1"', '[=[GDK_SCALE]=], "3"')
        for end in ("revert", "recovery"):
            with self.subTest(end):
                self.c.reset(self.original)
                result = self.stage_gtk_trial()
                state = self.wait_phase("testing")["state"]
                self.config.write_text(three)
                if end == "revert":
                    self.call("revert", {"token": state["token"]})
                else:
                    self.kill_worker(result["state"]["workerPid"])
                self.wait_phase("idle")
                self.assertEqual(self.gtk(), dict(compositor="3", systemd="1", dbus="1"))

    def test_a_retry_writes_nothing_while_monitors_lua_cannot_be_read(self):
        # The compositor refused the 1; monitors.lua then sets GDK_SCALE in a
        # way the helper cannot read. The retry writes nothing, keeps its
        # record and names the file; once the file is plain again, the next
        # command sets its value.
        self.refused_revert()
        self.call("status", extra=self.REFUSE_1)
        # Lua reads LF + CR as one line break. The text reader translates
        # it to two, which makes the original long-bracket key ambiguous.
        for source in ('local key = "GDK_SCALE"\nhl.env(key, "3")\n', 'hl.env([[\n\rGDK_SCALE]], "3")\n'):
            with self.subTest(source=source):
                self.config.write_bytes(source.encode())
                writes = self.c.calls.read_text().count("hl.env")
                state = self.call("status")["state"]
                self.assertEqual(self.c.calls.read_text().count("hl.env"), writes)
                self.assertTrue(state["error"].startswith("Could not set GTK scale in Hyprland: "), state["error"])
                self.assertIn("monitors.lua", state["error"])
        self.config.write_text(self.original.replace('"GDK_SCALE", "1"', '"GDK_SCALE", "3"'))
        self.call("status")
        self.assertEqual(self.gtk()["compositor"], "3")

    def test_discard_first_after_a_trial_shows_its_problem(self):
        # The worker could not restore the session's 1, and Discard is the
        # first command after the trial ended: its reply shows the problem,
        # and so does the status after it.
        problem = translated("Could not restore GTK scale: Session bus unavailable")
        self.stage_gtk_trial({"TEST_FAIL_GTK": "1"})
        state = self.wait_phase("testing")["state"]
        self.ended_in_file(self.call("revert", {"token": state["token"]}))
        discarded = self.call("discard")
        self.assertIn(problem, discarded["state"].get("errorProblems", []))
        self.assertIn(problem, self.call("status")["state"].get("errorProblems", []))

    def test_a_failed_command_shows_a_retry_that_worked(self):
        # The retry sets the compositor and takes its problem away; the
        # command itself then fails: its reply still shows the state.
        self.refused_revert()
        applied = self.call("apply")
        self.assertEqual(applied["error"], "No unsaved changes")
        self.assertEqual(applied.get("state", {}).get("error"), "")

    def test_a_failed_session_read_in_a_retry_is_named_as_such(self):
        self.refused_revert()
        self.call("status", extra=self.REFUSE_1)
        state = self.call("discard", extra={"TEST_FAIL_SHOW": "1"})["state"]
        self.assertEqual(state["errorProblems"], [translated("Could not restore GTK scale: Failed to connect to bus")])

    def test_a_new_trial_shows_no_problem_for_the_record_it_replaced(self):
        # The compositor still refuses the 1 when a new GTK trial starts:
        # the new trial replaces that record, so its reply shows no problem.
        self.refused_revert()
        self.c.env.update(self.REFUSE_1)
        try:
            self.assertTrue(self.call("gtk-scale", {"value": 2})["ok"])
            applied = self.call("apply")
        finally:
            del self.c.env["TEST_EVAL_ERROR"]
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["state"]["error"], "")

    def test_an_invalid_compositor_record_is_dropped(self):
        # A record the helper never writes is dropped without a write.
        for record in (
            {"configured": "1", "before": "1"},
            {"configured": -1, "before": "1"},
            {"configured": 1, "before": 5},
        ):
            with self.subTest(record=record):
                self.c.reset(self.original)
                path = Path(self.call("status")["statePath"])
                saved = json.loads(path.read_text())
                saved["gtkCompositor"] = record
                path.write_text(json.dumps(saved))
                self.call("status")
                self.assertNotIn("gtkCompositor", json.loads(path.read_text()))
                self.assertNotIn("hl.env", self.c.calls.read_text())

    def test_a_retry_keeps_the_other_problems(self):
        # The end of a trial left another problem beside the compositor's,
        # with no reason. A retry that works takes only the compositor's
        # problem away.
        other = translated("Could not restore displays: a test problem")
        self.refused_revert()
        path = Path(self.call("status", extra=self.REFUSE_1)["statePath"])
        saved = json.loads(path.read_text())
        saved.update(error=f"{other} {self.REFUSED_1}", errorReason="", errorProblems=[other, self.REFUSED_1])
        path.write_text(json.dumps(saved))
        state = self.call("status")["state"]
        self.assertEqual(self.gtk()["compositor"], "1")
        self.assertEqual((state["error"], state["errorReason"], state["errorProblems"]), (other, "", [other]))

    def test_a_second_recovery_finishes_an_unset_that_a_recovery_left(self):
        # GDK_SCALE was unset before the trial, which wrote 2. The first
        # recovery set the empty value and died before unsetting it; the
        # next command finishes the unset.
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.stage_gtk_trial()
        state = self.wait_phase("testing")["state"]
        self.kill_worker(state["workerPid"])
        cut = self.c.run("status", extra={"TEST_KILL_CALLER": "systemctl --user unset-environment"})
        self.assertEqual(cut.returncode, -signal.SIGKILL)
        self.assertEqual(self.gtk()["systemd"], "")
        state = self.call("status")["state"]
        self.assertEqual((state["phase"], state["error"]), ("idle", self.RECOVERED))
        self.assertEqual(self.gtk(), dict(compositor="1", systemd=None, dbus=""))

    def test_session_values_are_restored_exactly_as_they_were(self):
        # systemctl prints a value with a space, a quote or a backslash in
        # shell quotes. The session value from before the trial goes back
        # as it was, and a later one reaches the compositor as it is.
        for value in ("3 ", "a'b\\c"):
            with self.subTest(value=value):
                self.c.reset(self.original)
                self.set_session(value)
                self.stage_gtk_trial()
                state = self.wait_phase("testing")["state"]
                self.call("revert", {"token": state["token"]})
                self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
                self.assertEqual(self.gtk(), dict(compositor="1", systemd=value, dbus=value))
                self.c.reset(self.original)
                self.stage_gtk_trial()
                state = self.wait_phase("testing")["state"]
                self.set_session(value)
                self.call("revert", {"token": state["token"]})
                self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
                self.assertEqual(self.gtk(), self.everywhere(value))

    def test_a_recovery_problem_reaches_the_reply_of_the_command_that_ran_it(self):
        # GDK_SCALE was unset before the trial. The revert wrote the empty
        # value and the worker died before recording that. Discard is the
        # first command: its reply carries the recovery's problem, and so
        # does the next status.
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.stage_gtk_trial({"TEST_KILL_AFTER": "dbus-update-activation-environment --systemd GDK_SCALE=$"})
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_dead(state["workerPid"])
        self.assertEqual(self.gtk()["systemd"], "")
        unproven = [translated(GTK_UNPROVEN)]
        discarded = self.call("discard")
        self.assertTrue(discarded["ok"], discarded)
        self.assertEqual(discarded["state"].get("errorProblems"), unproven)
        self.assertEqual(self.call("status")["state"]["errorProblems"], unproven)

    def test_a_failing_command_that_ran_a_recovery_carries_its_problem(self):
        # The same, with Keep of the ended trial as the first command: it
        # fails, and its reply carries the state with the recovery's problem.
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.stage_gtk_trial({"TEST_KILL_AFTER": "dbus-update-activation-environment --systemd GDK_SCALE=$"})
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_dead(state["workerPid"])
        kept = self.call("keep", {"token": state["token"]})
        self.assertFalse(kept["ok"])
        self.assertEqual(kept["error"], "This display test has ended")
        self.assertEqual(kept.get("state", {}).get("errorProblems"), [translated(GTK_UNPROVEN)])
        self.assertFalse(self.call("keep", {"token": state["token"]})["ok"])
        self.assertEqual(self.call("discard")["state"]["error"], "")

    def test_a_session_change_before_the_gtk_write_is_what_goes_back(self):
        # Another program sets the session from 1 to 3 while the trial sets
        # its displays, before the trial writes 2: Revert or a recovery puts
        # 3 back, which the compositor shows too.
        for end in ("revert", "recovery"):
            with self.subTest(end):
                self.c.reset(self.original)
                self.stage_gtk_trial({"TEST_SET_SESSION": "3"}, monitor=True)
                state = self.wait_phase("testing")["state"]
                self.assertEqual(self.gtk(), self.everywhere("2"))
                if end == "revert":
                    self.call("revert", {"token": state["token"]})
                else:
                    self.kill_worker(state["workerPid"])
                self.wait_phase("idle")
                self.assertEqual(self.gtk(), self.everywhere("3"))

    def test_keep_reads_the_setting_after_reload(self):
        for line, valid in [('hl.env("GDK_SCALE", "3")', True), ("-- removed", False)]:
            with self.subTest(line=line):
                self.c.reset(self.original)
                edited = self.original.replace('hl.env("GDK_SCALE", "1")', line)
                self.assertNotEqual(edited, self.original)
                self.stage_gtk_trial({"TEST_AFTER_RELOAD": edited})
                state = self.wait_phase("testing")["state"]
                saved = self.ended_in_file(self.call("keep", {"token": state["token"]}))
                self.assertEqual(self.config.read_text(), edited)
                if valid:
                    self.assertEqual(saved["error"], "")
                    self.assertEqual(self.gtk()["compositor"], "3")
                else:
                    self.assertIn("monitors.lua", saved["error"])

    def test_keep_fails_when_the_compositor_refuses_the_session_value(self):
        # Another program set the session to 3 during the test, and the
        # compositor refuses it after Keep's reload: Keep fails and the trial
        # is reverted. The compositor gets the 3 once it takes it.
        refused = "error: rejected by the test compositor"
        self.stage_gtk_trial({"TEST_EVAL_ERROR": 'hl.env("GDK_SCALE", "3")'}, monitor=True)
        state = self.wait_phase("testing")["state"]
        self.set_session("3")
        state = self.ended_in_file(self.call("keep", {"token": state["token"]}))
        self.assertEqual(state.get("errorReason"), refused)
        self.assertEqual(state["errorProblems"], [translated(f"Could not set GTK scale in Hyprland: {refused}")])
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.call("status")
        self.assertEqual(self.gtk(), self.everywhere("3"))

    def test_worker_killed_before_saving_leaves_an_identical_external_save(self):
        result = self.start()
        self.kill_worker(result["state"]["workerPid"])
        after = self.c.state_file(result)["configAfter"]
        external = self.config.with_suffix(".external")
        external.write_text(after)
        external.replace(self.config)
        reply = self.call("status")
        self.assertEqual(reply["state"]["phase"], "idle")
        self.assertEqual(self.config.read_text(), after)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)

    def test_worker_killed_after_an_external_config_edit_keeps_the_edit(self):
        result = self.start()
        self.kill_worker(result["state"]["workerPid"])
        changed = self.original + "-- edited elsewhere\n"
        self.config.write_text(changed)
        reply = self.call("status")
        self.assertEqual(reply["state"]["phase"], "idle")
        self.assertEqual(self.config.read_text(), changed)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)

    def test_a_recycled_worker_pid_does_not_hold_the_trial(self):
        result = self.start()
        self.kill_worker(result["state"]["workerPid"])
        # The pid now names another live process of this user.
        other = subprocess.Popen(["sleep", "30"])
        try:
            self.edit_state(result, workerPid=other.pid)
            reply = self.call("status")
            self.assertEqual(reply["state"]["phase"], "idle")
            self.assertEqual(reply["state"]["error"], self.RECOVERED)
            self.assertIsNone(other.poll(), "the other process is left alone")
        finally:
            other.kill()
            other.wait()

    def test_a_live_worker_keeps_its_trial(self):
        state = self.start()["state"]
        reply = self.call("status")["state"]
        # Unless the 15 s trial already ran out (a loaded machine), it is untouched.
        if time.time() < state["deadline"] - 1:
            self.assertEqual(reply["phase"], "testing")
            self.assertEqual(reply["error"], "")
        self.call("revert", {"token": self.token})  # it may have ended on its own
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")

    def test_keep_persists_description_and_readback_then_revert_stays_temporary(self):
        self.start()
        self.assertFalse(self.call("keep", {"token": "expired"})["ok"])
        self.assertFalse(self.call("apply")["ok"])
        self.assertTrue(self.call("keep", {"token": self.token})["ok"])
        state = self.wait_phase("idle")["state"]
        self.assertEqual(state["error"], "")
        self.assertEqual(state["decision"], "keep")
        self.assertIn('output = "desc:Test DP-1"', self.config.read_text())
        self.assertIn("scale = 1.25", self.config.read_text())
        self.assertIn('hl.env("GDK_SCALE", "2")', self.config.read_text())
        self.assertEqual(state["gtkScale"], {"base": 2, "value": 2})
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.25)
        backup = Path(self.c.call("status")["statePath"]).parent / "monitors.lua.backup"
        self.assertEqual(backup.read_text(), self.original)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertIn("hyprctl\treload\n", self.c.calls.read_text())
        kept = self.config.read_text()
        ident = state["draft"][0]["id"]
        self.call("patch", {"id": ident, "changes": {"scale": 1}})
        self.call("gtk-scale", {"value": 1})
        self.call("apply")
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.wait_phase("idle")
        self.assertEqual(self.config.read_text(), kept)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.25)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="2", systemd="2", dbus="2"))

    def test_keep_preserves_the_config_mode(self):
        self.config.chmod(0o640)
        self.start()
        self.assertTrue(self.call("keep", {"token": self.token})["ok"])
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)

    def test_crlf_config_is_saved_with_newlines(self):
        self.config.write_bytes(self.original.replace("\n", "\r\n").encode())
        self.start()
        self.assertTrue(self.call("keep", {"token": self.token})["ok"])
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        saved = self.config.read_bytes()
        self.assertNotIn(b"\r", saved)
        self.assertIn(b'hl.env("GDK_SCALE", "2")\n', saved)

    def test_config_errors_after_save_restore_the_previous_file(self):
        self.start()
        self.c.errors.write_text("monitors.lua:3: bad rule")
        self.assertTrue(self.call("keep", {"token": self.token})["ok"])
        result = self.wait_phase("idle")
        self.assertEqual(result["state"]["error"], "monitors.lua:3: bad rule")
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(result["gtkScale"]["value"], 1)

    def test_failed_reload_after_keep_restores_live_monitor_and_gtk_scales(self):
        self.c.env["TEST_RELOAD_ERROR"] = "1"
        self.start()
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1.25)
        self.assertTrue(self.call("keep", {"token": self.token})["ok"])
        state = self.wait_phase("idle")["state"]
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)
        self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))
        self.assertEqual(state["errorReason"], "reload refused")
        self.assertEqual(state["errorProblems"], [translated("Could not restore displays: reload refused")])

    def test_gtk_only_keep_and_discard_preserve_monitor_rules(self):
        displays = self.displays.read_text()
        self.call("gtk-scale", {"value": 2})
        result = self.call("discard")
        self.assertEqual(result["gtkScale"], {"base": 1, "value": 1, "error": ""})
        self.assertEqual(self.config.read_text(), self.original)
        self.call("gtk-scale", {"value": 2})
        self.assertTrue(self.call("apply")["ok"])
        state = self.wait_phase("testing")["state"]
        self.assertEqual(self.config.read_text(), self.original)
        self.assertEqual(self.displays.read_text(), displays)
        self.call("keep", {"token": state["token"]})
        result = self.wait_phase("idle")
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(self.config.read_text(), self.original.replace('"GDK_SCALE", "1"', '"GDK_SCALE", "2"'))
        self.assertEqual(self.displays.read_text(), displays)
        self.assertIn("hyprctl\treload\tconfig-only\n", self.c.calls.read_text())
        self.assertNotIn("hyprctl\teval\thl.monitor", self.c.calls.read_text())

    def test_partial_gtk_apply_failure_restores_runtime_and_config(self):
        # The session refuses the value, or the session takes it and the
        # compositor refuses it (and its restore): the session's value goes
        # back either way, and the next command sets the compositor's and
        # takes that problem away.
        refused = "error: rejected by the test compositor"
        for extra, error in [
            ({"TEST_FAIL_GTK": "2"}, "Session bus unavailable"),
            ({"TEST_EVAL_ERROR": "1"}, refused),
        ]:
            with self.subTest(error):
                self.c.reset(self.original)
                self.call("gtk-scale", {"value": 2})
                self.assertTrue(self.call("apply", extra=extra)["ok"])
                result = self.wait_phase("idle")
                self.assertEqual(result["state"]["error"], error)
                self.assertEqual(self.config.read_text(), self.original)
                self.assertEqual(
                    json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1")
                )
                self.assertEqual(result["gtkScale"]["value"], 1)

    def test_unset_gtk_environment_is_unset_again(self):
        self.gtk_environment.write_text(json.dumps(dict(compositor="1", systemd=None, dbus="1")))
        self.call("gtk-scale", {"value": 2})
        result = self.call("apply")
        self.assertTrue(result["ok"])
        self.assertIsNone(self.c.state_file(result)["gtkEnvironmentBefore"])
        state = self.wait_phase("testing")["state"]
        self.call("revert", {"token": state["token"]})
        self.assertEqual(self.wait_phase("idle")["state"]["error"], "")
        self.assertIsNone(json.loads(self.gtk_environment.read_text())["systemd"])
        calls = self.c.calls.read_text()
        self.assertIn('hyprctl\teval\thl.env("GDK_SCALE", "2")\n', calls)
        self.assertIn("dbus-update-activation-environment\t--systemd\tGDK_SCALE=2\n", calls)
        self.assertIn("dbus-update-activation-environment\t--systemd\tGDK_SCALE=\n", calls)
        self.assertIn("systemctl\t--user\tunset-environment\tGDK_SCALE\n", calls)

    def test_omarchy_default_gtk_scale_status_discard_revert_and_keep(self):
        self.config.write_text(OMARCHY_CONFIG)
        self.gtk_environment.write_text(json.dumps(dict(compositor="2", systemd="2", dbus="2")))
        displays = self.displays.read_text()
        self.assertEqual(self.call("status")["gtkScale"], {"base": 2, "value": 2, "error": ""})
        self.assertTrue(self.call("gtk-scale", {"value": 1})["ok"])
        self.assertEqual(self.call("discard")["gtkScale"], {"base": 2, "value": 2, "error": ""})
        for decision in ("revert", "keep"):
            self.assertTrue(self.call("gtk-scale", {"value": 1})["ok"])
            self.assertEqual(self.config.read_text(), OMARCHY_CONFIG)
            self.assertTrue(self.call("apply")["ok"])
            state = self.wait_phase("testing")["state"]
            self.assertEqual(json.loads(self.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))
            self.assertEqual(self.config.read_text(), OMARCHY_CONFIG)
            self.assertTrue(self.call(decision, {"token": state["token"]})["ok"])
            result = self.wait_phase("idle")
            self.assertEqual(result["state"]["error"], "")
            expected = 1 if decision == "keep" else 2
            self.assertEqual(result["gtkScale"], {"base": expected, "value": expected, "error": ""})
            self.assertEqual(self.config.read_text(), OMARCHY_CONFIG.replace("= 2", f"= {expected}"))
            self.assertEqual(self.displays.read_text(), displays)
            self.assertEqual(
                json.loads(self.gtk_environment.read_text()),
                dict.fromkeys(("compositor", "systemd", "dbus"), str(expected)),
            )

    def test_external_config_edit_is_preserved_and_trial_rolls_back(self):
        self.start()
        changed = self.original + "-- edited elsewhere\n"
        self.config.write_text(changed)
        self.call("keep", {"token": self.token})
        result = self.wait_phase("idle")
        self.assertEqual(result["state"]["error"], translated("monitors.lua changed during the test; try again"))
        self.assertEqual(self.config.read_text(), changed)
        self.assertEqual(json.loads(self.displays.read_text())[0]["scale"], 1)


# Omarchy 4.6: default/hypr/monitors.lua loads before monitors.lua, whose
# template sets no GTK scale; default/hypr/monitor-settings.lua applies the
# saved choices after it (the fake hyprctl's reload does the same).
OMARCHY46_DEFAULTS = """-- Omarchy's monitor defaults.
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = "auto" })
hl.env("GDK_SCALE", "2")
"""
OMARCHY46_CONFIG = """-- Scale, resolution and arrangement are set from the monitor panel.
-- hl.env("GDK_SCALE", "1")
"""
GTK_MANAGED = "GTK scale follows the display scales that Omarchy saved"
HOST_CHANGED = "Omarchy's saved display settings changed during the test; try again"


class Omarchy46Tests(unittest.TestCase):
    """Keep against Omarchy 4.6's defaults and saved monitor choices."""

    def setUp(self):
        self.c = Compositor()

    def tearDown(self):
        self.c.cleanup()

    def session(self, config=OMARCHY46_CONFIG, settings=None, displays=None, gtk="2"):
        self.c.reset(config, displays, gtk=gtk)
        self.c.defaults.parent.mkdir(parents=True)
        self.c.defaults.write_text(OMARCHY46_DEFAULTS)
        self.c.defaults.with_name("monitor-settings.lua").touch()
        if settings is not None:
            self.c.host_settings.parent.mkdir(parents=True)
            self.c.host_settings.write_text(settings)

    def displays(self):
        return {row["name"]: row for row in json.loads(self.c.displays.read_text())}

    def trial(self, patches=(), gtk=None, **apply):
        state = self.c.call("status")["state"]
        for name, changes in patches:
            ident = next(m["id"] for m in state["draft"] if m["name"] == name)
            self.assertTrue(self.c.call("patch", {"id": ident, "changes": changes})["ok"])
        if gtk is not None:
            self.assertTrue(self.c.call("gtk-scale", {"value": gtk})["ok"])
        reply = self.c.call("apply", **apply)
        self.assertTrue(reply["ok"], reply)
        return self.c.wait_phase("testing")

    def keep(self, testing):
        self.assertTrue(self.c.call("keep", {"token": testing["state"]["token"]})["ok"])
        return self.c.wait_phase("idle")

    def reload(self):
        """A later reload or login, as Hyprland runs it."""
        subprocess.run([str(self.c.bin / "hyprctl"), "reload"], env=self.c.env, check=True, capture_output=True)

    def test_omarchys_default_gtk_scale_is_the_base_and_1_can_be_kept(self):
        self.session()
        self.assertEqual(self.c.call("status")["gtkScale"], {"base": 2, "value": 2, "error": ""})
        result = self.keep(self.trial(gtk=1))
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(result["gtkScale"], {"base": 1, "value": 1, "error": ""})
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG.rstrip() + '\nhl.env("GDK_SCALE", "1")\n')
        self.reload()
        self.assertEqual(json.loads(self.c.gtk_environment.read_text()), dict(compositor="1", systemd="1", dbus="1"))
        # Omarchy 4.5 has no defaults file: no setting is GTK's own 1.
        self.c.reset(OMARCHY46_CONFIG)
        self.assertEqual(self.c.call("status")["gtkScale"], {"base": 1, "value": 1, "error": ""})

    def test_keep_removes_omarchys_saved_choices_only_for_the_saved_display(self):
        settings = "1920x1080@60\t0x0\t1.5\t0\tTest DP-1\n\t\t1\tTest DP-2\n\t\t2\tGone\n"
        displays = [monitor("DP-1", scale=1.5), monitor("DP-2", x=1280)]
        self.session(settings=settings, displays=displays)
        result = self.keep(self.trial([("DP-1", {"scale": 2})]))
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(self.displays()["DP-1"]["scale"], 2)
        self.assertEqual(self.c.host_settings.read_text(), "\t\t1\tTest DP-2\n\t\t2\tGone\n")
        backup = Path(result["statePath"]).parent / "omarchy-monitor-settings.backup"
        self.assertEqual(backup.read_text(), settings)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertIn('output = "desc:Test DP-1"', self.c.config.read_text())
        for hidden in ("hostSettingsBefore", "hostSettingsAfter"):
            self.assertNotIn(hidden, result["state"])
        # The saved scale stays the display's after the next reload too.
        self.reload()
        self.assertEqual(self.displays()["DP-1"]["scale"], 2)

    def test_position_only_keep_persists_the_effective_scale_over_local_auto(self):
        config = 'local omarchy_monitor_scale = "auto"\nhl.monitor({ output = "", scale = omarchy_monitor_scale })\n'
        self.session(config=config, settings="\t\t1.5\tTest DP-1\n", displays=[monitor("DP-1", scale=1.5)])
        self.c.env["TEST_AUTO_SCALE"] = "1"
        self.assertEqual(self.keep(self.trial([("DP-1", {"y": 10})]))["state"]["error"], "")
        self.reload()
        self.assertEqual(self.displays()["DP-1"]["scale"], 1.5)

    def test_panel_choices_are_published_before_the_config_auto_reload(self):
        self.session(settings="\t\t1.5\tTest DP-1\n", displays=[monitor("DP-1", scale=1.5)])
        testing = self.trial([("DP-1", {"scale": 2})])
        # Hyprland watches monitors.lua. Observe publication order on both
        # directories with the same Linux inotify queue, independent of polling.
        libc = ctypes.CDLL(None)
        moved_to = 0x80
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        self.assertGreaterEqual(fd, 0)
        try:
            names = {}
            for path in (self.c.host_settings, self.c.config):
                wd = libc.inotify_add_watch(fd, os.fsencode(path.parent), moved_to)
                self.assertGreaterEqual(wd, 0)
                names[wd] = os.fsencode(path.name)
            self.assertEqual(self.keep(testing)["state"]["error"], "")
            events = os.read(fd, 8192)
            found = []
            at = 0
            while at < len(events):
                wd, _, _, size = struct.unpack_from("iIII", events, at)
                name = events[at + 16 : at + 16 + size].rstrip(b"\0")
                if names.get(wd) == name:
                    found.append(name)
                at += 16 + size
            self.assertEqual(found, [b"settings", b"monitors.lua"])
        finally:
            os.close(fd)

    def test_unknown_host_gtk_default_allows_a_display_only_keep(self):
        self.session(settings="\t\t1.5\tTest DP-1\n", displays=[monitor("DP-1", scale=1.5)])
        self.c.defaults.write_text('hl.env("GDK_SCALE", user_scale())\n')
        self.assertFalse(self.c.call("gtk-scale", {"value": 2})["ok"])
        result = self.keep(self.trial([("DP-1", {"y": 100})]))
        self.assertEqual(result["state"]["error"], "")
        self.reload()
        self.assertEqual(self.displays()["DP-1"]["y"], 100)
        self.assertEqual(json.loads(self.c.gtk_environment.read_text())["compositor"], "2")

    def test_a_failed_keep_puts_omarchys_saved_choices_back(self):
        settings = "\t\t1.5\tTest DP-1\n"
        self.session(settings=settings, displays=[monitor("DP-1", scale=1.5)])
        testing = self.trial([("DP-1", {"scale": 2})])
        self.c.errors.write_text("monitors.lua:3: bad rule")
        result = self.keep(testing)
        self.assertEqual(result["state"]["error"], "monitors.lua:3: bad rule")
        self.assertEqual(self.c.host_settings.read_text(), settings)
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)
        self.assertEqual(self.displays()["DP-1"]["scale"], 1.5)

    def test_saved_choices_changed_during_the_test_are_left_alone(self):
        self.session(settings="\t\t1.5\tTest DP-1\n", displays=[monitor("DP-1", scale=1.5)])
        testing = self.trial([("DP-1", {"scale": 2})])
        changed = "\t\t1.25\tTest DP-1\n"
        self.c.host_settings.write_text(changed)
        result = self.keep(testing)
        self.assertEqual(result["state"]["error"], translated(HOST_CHANGED))
        self.assertEqual(self.c.host_settings.read_text(), changed)
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)
        self.assertEqual(self.displays()["DP-1"]["scale"], 1.5)

    def test_a_worker_killed_after_saving_gets_omarchys_saved_choices_back(self):
        settings = "\t\t1.5\tTest DP-1\n\t\t2\tGone\n"
        self.session(settings=settings, displays=[monitor("DP-1", scale=1.5)])
        testing = self.trial([("DP-1", {"scale": 2})], extra={"TEST_KILL_CALLER": "hyprctl reload"})
        self.c.call("keep", {"token": testing["state"]["token"]})
        # Wait for the real writer to publish both revisions before recovery.
        deadline = time.monotonic() + 6
        while "hyprctl\treload" not in self.c.calls.read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        reply = self.c.call("status")
        self.assertEqual(reply["state"]["phase"], "idle")
        self.assertEqual(
            reply["state"]["error"],
            translated("The display test stopped unexpectedly. The previous settings were restored."),
        )
        self.assertEqual(self.c.host_settings.read_text(), settings)
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)
        self.assertEqual(self.displays()["DP-1"]["scale"], 1.5)

    def test_recovery_preserves_a_later_identical_panel_save_after_publication(self):
        settings = "\t\t1.5\tTest DP-1\n\t\t2\tGone\n"
        self.session(settings=settings, displays=[monitor("DP-1", scale=1.5)])
        testing = self.trial([("DP-1", {"scale": 2})], extra={"TEST_KILL_CALLER": "hyprctl reload"})
        self.c.call("keep", {"token": testing["state"]["token"]})
        deadline = time.monotonic() + 6
        while "hyprctl\treload" not in self.c.calls.read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        other = self.c.host_settings.with_suffix(".external")
        other.write_text(self.c.host_settings.read_text())
        ino = other.stat().st_ino
        other.replace(self.c.host_settings)
        state = self.c.wait_phase("idle")["state"]
        journal = self.c.host_settings.parent / (".foamy-monitor-" + testing["state"]["token"])
        self.assertEqual(state["errorProblems"], [f"Configuration changed externally; its backup is in {journal}"])
        self.assertEqual((journal / "swap").read_text(), settings)
        self.assertEqual(self.c.host_settings.stat().st_ino, ino)
        self.assertEqual(self.c.host_settings.read_text(), "\t\t2\tGone\n")
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)

    def test_gtk_scale_that_saved_scales_set_is_shown_refused_and_kept(self):
        self.session(settings="\t\t1\tTest DP-1\n", gtk="1")
        gtk = self.c.call("status")["gtkScale"]
        self.assertEqual(gtk, {"base": 1, "value": 1, "error": translated(GTK_MANAGED)})
        refused = self.c.call("gtk-scale", {"value": 2})
        self.assertEqual(refused["error"], GTK_MANAGED)
        # Saving the display removes the last saved scale: GDK_SCALE keeps
        # the 1 it gave instead of falling back to Omarchy's default 2.
        result = self.keep(self.trial([("DP-1", {"scale": 1.25})]))
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), "")
        self.assertIn('hl.env("GDK_SCALE", "1")', self.c.config.read_text())
        self.assertEqual(result["gtkScale"], {"base": 1, "value": 1, "error": ""})
        self.reload()
        self.assertEqual(json.loads(self.c.gtk_environment.read_text())["compositor"], "1")

    def test_a_display_whose_scale_another_saved_choice_still_sets_gets_no_gtk_line(self):
        settings = "\t\t1\tTest DP-1\n\t\t1\tTest DP-2\n"
        self.session(settings=settings, displays=[monitor("DP-1"), monitor("DP-2", x=1920)], gtk="1")
        result = self.keep(self.trial([("DP-1", {"y": 100})]))
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), "\t\t1\tTest DP-2\n")
        self.assertNotIn("GDK_SCALE", self.c.config.read_text().replace('-- hl.env("GDK_SCALE", "1")', ""))
        self.assertEqual(result["gtkScale"]["error"], translated(GTK_MANAGED))

    def test_old_host_ignores_leftover_panel_settings(self):
        self.session(settings="\t\t3\tTest DP-1\n")
        self.c.defaults.with_name("monitor-settings.lua").unlink()
        self.c.defaults.unlink()
        self.assertEqual(self.c.call("status")["gtkScale"], {"base": 1, "value": 1, "error": ""})
        self.assertEqual(self.keep(self.trial([("DP-1", {"scale": 2})]))["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), "\t\t3\tTest DP-1\n")

    def test_panel_scale_appearing_before_worker_start_prevents_runtime_changes(self):
        self.session(settings="")
        self.assertTrue(self.c.call("gtk-scale", {"value": 1})["ok"])
        self.assertTrue(self.c.call("apply", extra={"TEST_SAVE_ON_CONFIGERRORS": "\t\t3\tTest DP-1\n"})["ok"])
        state = self.c.wait_phase("idle")["state"]
        self.assertIn(HOST_CHANGED, state["error"])
        self.assertNotIn("hyprctl\teval", self.c.calls.read_text())
        self.assertNotIn("dbus-update-activation-environment", self.c.calls.read_text())
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)

    def test_new_panel_scale_during_gtk_only_trial_cancels_keep(self):
        self.session(settings="")
        testing = self.trial(gtk=1)
        self.c.host_settings.write_text("\t\t3\tTest DP-1\n")
        state = self.keep(testing)["state"]
        self.assertIn(HOST_CHANGED, state["error"])
        self.assertEqual(self.c.config.read_text(), OMARCHY46_CONFIG)
        self.assertEqual(json.loads(self.c.gtk_environment.read_text())["compositor"], "3")

    def test_duplicate_descriptions_without_workspace_identity_preserve_both_records(self):
        settings = "\t\t1\tTwin\n\t\t2\tTwin #2\n"
        self.session(
            settings=settings,
            displays=[monitor("DP-1", description="Twin"), monitor("DP-2", description="Twin", x=1920)],
        )
        self.assertTrue(self.c.call("patch", {"id": "DP-2", "changes": {"y": 100}})["ok"])
        self.assertFalse(self.c.call("apply")["ok"])
        self.assertEqual(self.c.host_settings.read_text(), settings)

    def test_reused_connector_with_a_unique_replacement_uses_its_own_row(self):
        self.session(settings="\t\t1\tTest DP-1\n\t\t2\tPrevious\n")
        self.c.host_settings.with_name("workspaces").write_text("0\tDP-1\tPrevious\n")
        self.assertEqual(self.keep(self.trial([("DP-1", {"y": 10})]))["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), "\t\t2\tPrevious\n")

    def test_numbered_twin_history_needs_a_matching_record_on_a_reused_connector(self):
        settings = "\t\t1\tTwin\n\t\t2\tTwin #2\n"
        self.session(settings=settings, displays=[monitor(description="Twin")])
        self.c.host_settings.with_name("workspaces").write_text("0\tDP-1\tPrevious\n")
        self.assertTrue(self.c.call("patch", {"id": "desc:Twin", "changes": {"y": 20}})["ok"])
        self.assertFalse(self.c.call("apply")["ok"])
        self.assertEqual(self.c.host_settings.read_text(), settings)

    def test_unresolved_inactive_twins_do_not_own_gtk_or_another_displays_rows(self):
        twins = "\t\t2\tTwin\n\t\t3\tTwin #2\n"
        self.session(
            settings="\t\t1\tTest DP-1\n" + twins,
            displays=[
                monitor("DP-1"),
                monitor("DP-2", description="Twin", disabled=True),
                monitor("DP-3", description="Twin", mirrorOf="DP-1"),
            ],
        )
        self.assertEqual(self.c.call("status")["gtkScale"]["error"], translated(GTK_MANAGED))
        self.assertEqual(self.keep(self.trial([("DP-1", {"y": 10})]))["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), twins)
        self.assertTrue(self.c.call("patch", {"id": "DP-2", "changes": {"disabled": False, "x": 1920}})["ok"])
        self.assertFalse(self.c.call("apply")["ok"])
        self.assertEqual(self.c.host_settings.read_text(), twins)

    def test_an_unrelated_position_row_can_be_kept_while_twin_gtk_authority_is_unknown(self):
        twins = "\t\t2\tTwin #2\n"
        self.session(
            settings="\t0x0\t\tTest DP-1\n" + twins,
            displays=[
                monitor(),
                monitor("DP-2", description="Twin", x=1920),
                monitor("DP-3", description="Twin", disabled=True),
            ],
        )
        self.assertFalse(self.c.call("gtk-scale", {"value": 1})["ok"])
        self.assertEqual(self.keep(self.trial([("DP-1", {"y": 20})]))["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), twins)

    def test_stock_panel_changes_survive_reverting_another_displays_trial(self):
        self.session(settings="", displays=[monitor(), monitor("DP-2", x=1920)])
        testing = self.trial([("DP-1", {"scale": 2})])
        settings = "\t\t1.5\tTest DP-2\n"
        self.c.host_settings.write_text(settings)
        rows = self.displays()
        rows["DP-1"]["y"] = 45
        rows["DP-2"]["scale"] = 1.5
        self.c.displays.write_text(json.dumps(list(rows.values())))
        self.assertTrue(self.c.call("revert", {"token": testing["state"]["token"]})["ok"])
        self.assertEqual(self.c.wait_phase("idle")["state"]["error"], "")
        rows = self.displays()
        self.assertEqual((rows["DP-1"]["scale"], rows["DP-1"]["y"], rows["DP-2"]["scale"]), (1, 45, 1.5))
        self.assertEqual(self.c.host_settings.read_text(), settings)

    def test_worker_finishes_receipts_without_a_later_command(self):
        for error in ("", "reload failed"):
            with self.subTest(error=error):
                self.session(settings="\t\t1\tTest DP-1\n")
                testing = self.trial([("DP-1", {"scale": 2})])
                self.c.errors.write_text(error)
                pidfd = os.pidfd_open(testing["state"]["workerPid"])
                try:
                    poll = select.poll()
                    poll.register(pidfd, select.POLLIN)
                    self.assertTrue(self.c.call("keep", {"token": testing["state"]["token"]})["ok"])
                    self.assertTrue(poll.poll(10000), "worker did not exit")
                finally:
                    os.close(pidfd)
                state = self.c.state_file(testing)
                self.assertEqual((state["phase"], state["error"]), ("idle", error))
                for receipt in ("hostReceipt", "configReceipt"):
                    self.assertNotIn(receipt, state)
                for file in (self.c.host_settings, self.c.config):
                    self.assertFalse((file.parent / (".foamy-monitor-" + state["token"])).exists())

    def test_editor_can_finish_writing_the_displaced_file_after_keep(self):
        self.session(settings="\t\t1\tTest DP-1\n")
        with self.c.host_settings.open("a") as editor:
            testing = self.trial([("DP-1", {"scale": 2})])
            state = self.keep(testing)["state"]
            editor.write("edit completed after Keep\n")
        journal = self.c.host_settings.parent / (".foamy-monitor-" + testing["state"]["token"])
        self.assertEqual(state["errorProblems"], [f"Configuration changed externally; its backup is in {journal}"])
        self.assertEqual((journal / "swap").read_text(), "\t\t1\tTest DP-1\nedit completed after Keep\n")
        self.assertEqual(self.c.host_settings.read_text(), "")

    def test_keep_reports_an_edited_displacement_with_one_translatable_path(self):
        self.session(settings="\t\t1\tTest DP-1\n")
        editor = self.c.directory / "editors-open-inode"
        os.link(self.c.host_settings, editor)
        testing = self.trial([("DP-1", {"scale": 2})], extra={"TEST_EDIT_DISPLACED": str(editor)})
        state = self.keep(testing)["state"]
        journal = self.c.host_settings.parent / (".foamy-monitor-" + testing["state"]["token"])
        self.assertEqual(state["errorProblems"], [f"Configuration changed externally; its backup is in {journal}"])
        self.assertEqual((journal / "swap").read_text(), "later edit on the old inode")
        self.assertEqual(self.c.host_settings.read_text(), "")

    def test_oversize_trial_leaves_readable_state(self):
        self.session(config="--" + '"' * (5 << 20))
        status = self.c.call("status")
        self.assertTrue(self.c.call("patch", {"id": status["live"][0]["id"], "changes": {"scale": 2}})["ok"])
        self.assertFalse(self.c.call("apply")["ok"])
        self.assertEqual(self.c.call("status")["state"]["phase"], "idle")

    def test_dynamic_panel_opt_out_never_enables_gtk_editing(self):
        for config in (
            "if false then omarchy_monitor_panel_settings = false end",
            "local options = { omarchy_monitor_panel_settings = false }",
            "omarchy_monitor_panel_settings = false\nhl.config({ misc = { vrr = choose() } })",
            "omarchy_monitor_panel_settings = false\nomarchy_monitor_panel_settings = true",
            "omarchy_monitor_panel_settings = false or true",
            "local x,\nomarchy_monitor_panel_settings = false",
            "local getters = {}\ngetters.\nomarchy_monitor_panel_settings = false",
        ):
            with self.subTest(config=config):
                self.session(config=config, settings="\t\t1\tTest DP-1\n")
                self.assertFalse(self.c.call("gtk-scale", {"value": 2})["ok"])

    def test_monitors_lua_that_turns_omarchys_choices_off_leaves_them_alone(self):
        config = OMARCHY46_CONFIG + "omarchy_monitor_panel_settings = false\nhl.config({ misc = { vrr = 2 } })\n"
        settings = "\t\t1.5\tTest DP-1\n"
        self.session(config=config, settings=settings)
        self.assertEqual(self.c.call("status")["gtkScale"], {"base": 2, "value": 2, "error": ""})
        result = self.keep(self.trial([("DP-1", {"scale": 2})]))
        self.assertEqual(result["state"]["error"], "")
        self.assertEqual(self.c.host_settings.read_text(), settings)
        self.reload()
        self.assertEqual(self.displays()["DP-1"]["scale"], 2)


if __name__ == "__main__":
    unittest.main()
