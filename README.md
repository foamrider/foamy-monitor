# Foamy Monitor

Display arrangement, safe display trials, brightness, scaling and wireless
casting for the Omarchy bar.

![The Foamy Monitor panel arranging three sample displays](preview.png)

## Install

```sh
omarchy plugin add https://github.com/foamrider/foamy-monitor.git --enable
```

Requires Omarchy 4.5 or 4.6. It replaces the stock Display widget (`omarchy.monitor`), so use one display
plugin at a time and disable any older local replacement.

Requires Hyprland, `gsettings` (cursor size) and Omarchy's
`omarchy-brightness-display` and `omarchy-display-text-size`. Brightness on
external displays goes through Omarchy's DDC helper (`ddcutil`). The display
and casting helper ships prebuilt for x86_64 and aarch64
(`bin/<arch>/foamy-monitor-helper`); on other CPUs the panel says the helper
isn't available.

Optional, for wireless casting: FluxCast (`fluxcast-git`) and FFmpeg
(`ffmpeg`).

## Use

- Left-click the widget to open the panel. Scroll on it to change the
  brightness of the display that bar is on; Omarchy's on-screen display shows
  the new level.
- **Display**: select a display in the diagram (or in the list below it for
  displays that are off, mirrored or disconnected), drag it into position, and
  set display mode, resolution, refresh rate, scale, orientation and
  brightness. **Identify** shows each display's name on it.
- **Advanced**: text size, cursor size and GTK scale.
- **Wireless**: find a receiver and cast the selected display. The search runs
  while the tab is open and stops when the panel closes; the Scan icon turns
  while it runs. Receivers it found are remembered for two minutes: reopening
  the panel shows them at once and refreshes the list in the background
  (receivers that are gone drop out when the refresh finishes). An older list
  is dropped and a new search starts.
- There are no plugin settings: the language follows Omarchy → Setup →
  Language.

**Save** starts a 15-second trial. Choose **Keep settings** to write
`~/.config/hypr/monitors.lua`, or **Revert** (or Esc) to restore the previous
configuration. The trial also reverts when it times out or a display is
unplugged. Revert reads the current display settings and restores trial fields
that still hold the tested values. Independent edits on other displays stay
active. Brightness, text size and cursor size apply immediately.

### Keyboard

One cursor, shared with the pointer: arrows or `j`/`k` move it, `h`/`l` move
along the tab row (one stop; Enter opens the tab) and step the brightness,
Enter activates (and opens a dropdown), `m` on a
display in the diagram moves it with the arrow keys (10 px per press; Enter or
Esc to drop), `w` opens Wireless, `r` refreshes, Ctrl+S saves.
Tab and Shift+Tab move to the next bar panel. Esc reverts a running trial,
otherwise closes the panel.

### IPC

`omarchy-shell foamy.monitor <command>` (4.5) or `qs ipc call foamy.monitor
<command>`: `open`, `close`, `toggle` (`show` and `hide` are aliases),
`scanWireless` (opens the Wireless tab and searches), `stopWireless` (stops a
running cast), `status` (JSON; `state` is an alias), and `brightness <percent>`
for the focused display (`40`, `+5` or `-5`; it answers with an error when the
display has no brightness control).

## How it works

- One copy of the display state, brightness queue and FluxCast processes
  serves every bar (Omarchy 4.5 draws one bar per monitor).
- Nothing polls while the panel is closed. The display helper runs once at
  start, when another panel or the trial worker changes its state file, and
  on Hyprland output events (display added or removed, config reloaded). It
  refreshes every 5 seconds while a panel is open and every second during a
  trial.
- Brightness is read only for an open panel, the scroll wheel or IPC, and one
  `omarchy-brightness-display` call runs at a time, so DDC reads and writes
  never overlap on a bus.
- The wireless search runs only while an open panel shows the Wireless tab,
  one search at a time for every bar.
- FluxCast stops when the plugin is disabled or removed, when the shell
  reloads, and when its helper is killed (it runs with a parent-death signal).
- A display trial runs in its own detached process, so it still reverts on
  its timeout when the shell reloads or quits mid-trial. If that process is
  killed (or crashes) before it reverts, the panel's next refresh runs
  recovery and reports any settings it could not restore. A display mode
  includes resolution and refresh rate. Scaling or moving an enabled display
  keeps the draft positions without reapplying the other displays’ modes.
  If the worker dies before it reads back that mode, recovery keeps an
  unexpected live mode and reports it.
  Once a readback is saved, recovery can undo the recorded mode while
  preserving a later mode selected by another client.

### monitors.lua

Saving rewrites only literal `hl.monitor({ … })` rules (it refuses
conditional or computed configuration) and adds a rule for a display that has
none. External displays are saved by EDID description (`desc:…`), so they
keep their settings on another port. Built-in panels (`eDP`, `LVDS`, `DSI`)
are saved by connector name, which is what Omarchy's clamshell handling reads
to restore their scale and position. A display whose scale you did not change
keeps `scale = omarchy_monitor_scale`, so `omarchy hyprland monitor scaling`
and the stock scale buttons still reach it; a scale you pick in this panel is
saved as a number for that display.

On Omarchy 4.6 the display panel saves choices by physical monitor in
`~/.local/state/omarchy/monitors/settings`. Hyprland applies those choices
after monitors.lua on reload and when a monitor arrives. Keep removes just
the saved rows for the edited displays, then publishes monitors.lua. This
order also applies to automatic reloads. When a saved row supplied a
scale, Keep writes the effective numeric scale into that display's rule.
Identical displays need distinct workspace identities before Keep can use
their saved rows. Disabled and mirrored displays do not decide GTK scale.
A replacement with a unique description gets its own identity on a reused
connector. A standalone `omarchy_monitor_panel_settings = false`
leaves control with monitors.lua. Omarchy 4.5 ignores leftover panel state.

Keep stores the previous files in the helper's state directory as
`monitors.lua.backup` and `omarchy-monitor-settings.backup`. Each changed
file is exchanged with a prepared revision. Recovery checks its inode and
contents before restoring the displaced file. The trial worker removes its
journal after recording the result. If an editor still holds the previous
file open for writing, its journal entry stays available for later edits.
If another save prevents
automatic recovery, the error gives the path of a private directory beside
the affected file containing the retained revisions.

Without a GTK scale in monitors.lua, the GTK scale is Omarchy's default from
`default/hypr/monitors.lua` (2 on Omarchy 4.6; GTK's own 1 on 4.5), so
choosing 1 writes `hl.env("GDK_SCALE", "1")`. While a connected display has
a scale saved by Omarchy, Omarchy sets `GDK_SCALE` from the lowest display
scale after monitors.lua: the panel shows that value and does not change it.
When Keep removes the last such scale, it writes that value to monitors.lua,
so `GDK_SCALE` does not change.

Saving GTK scale updates `GDK_SCALE` in the Hyprland and D-Bus/systemd user
environments. The plugin reads the session value from the systemd manager's
`Environment` property (`busctl --user --json=short get-property`), which gives
it exactly as it is, to preserve the previous value, and uses
`systemctl --user unset-environment GDK_SCALE` when a rollback must restore an
unset value. A rollback restores `GDK_SCALE` only when the trial is on record
as having written it and the session still holds the trial's value, so a value
set elsewhere in the meantime stays; a trial does not write a value the session
already holds. Hyprland's copy cannot be read, so its configuration stands for
it: after a trial with a GTK change ends (Keep, Revert, timeout or recovery),
Hyprland gets the GTK scale in monitors.lua (the saved value after Keep, the
previous one otherwise), unless the session ends on a value other than the one
it held when the trial started (another program set it): then Hyprland gets
that value. When Hyprland refuses the value, the next panel command sets it,
from monitors.lua as it is then.
These operations affect the user session; they do not manage system services
or require administrator privileges.

Known limits; most need another program to change `GDK_SCALE` within a short
window, many of them while the trial's process dies:

- The systemd user environment has no compare-and-set: a change between the
  plugin's read and its write is overwritten.
- A program that sets exactly the trial's value at any time during the
  preview, or while a rollback runs, cannot be told from the trial: the
  rollback puts the previous value back over it.
- A state file that cannot be read leaves the session and Hyprland on the
  trial's value, with nothing to repair or report it. (A state file locked
  for more than 5 s is repaired by the recovery.)
- Hyprland's copy of the value cannot be read, so a change made only there is
  not seen; the session value stands for both.
- A takeover of the trial after the session write is not handled inside the
  trial's process; commands take over a trial only under its lock.

## Language

Language follows **Omarchy → Setup → Language** on Omarchy 4.5 (English and
Norwegian catalogs; other languages fall back to English, and right-to-left
languages mirror the panel).

## Verifying the helper binaries

`bin/x86_64/foamy-monitor-helper` and `bin/aarch64/foamy-monitor-helper` are compiled from the Rust source in this repository: `native/`, the
shared crate in `kit/rust/`, the dependencies locked in `Cargo.lock` and the
toolchain pinned in `rust-toolchain.toml`, with the build tool in
`kit/native/`. The build is reproducible. `native/native.pin` records the
toolchain, a hash of every build input (`source`) and the SHA-256 of each
binary.

**CI.** The [Verify native helpers](https://github.com/foamrider/foamy-monitor/actions/workflows/verify-native.yml)
workflow rebuilds both binaries on a GitHub-hosted runner for every push,
compares them byte for byte with `bin/`, and attests the rebuilt files. To
check the committed files against that attestation (GitHub CLI):

```sh
gh attestation verify bin/x86_64/foamy-monitor-helper --repo foamrider/foamy-monitor \
  --signer-workflow foamrider/foamy-monitor/.github/workflows/verify-native.yml \
  --deny-self-hosted-runners
gh attestation verify bin/aarch64/foamy-monitor-helper --repo foamrider/foamy-monitor \
  --signer-workflow foamrider/foamy-monitor/.github/workflows/verify-native.yml \
  --deny-self-hosted-runners
```

Add `--source-digest <commit>` to require a particular commit.

**Yourself.** You need `rustup`, Python 3.11 or newer and `file`. From a
checkout of this repository at the commit you want to check:

```sh
rustup toolchain install "$(awk '$1 == "toolchain" { print $2 }' native/native.pin)" \
  --profile minimal --target x86_64-unknown-linux-musl,aarch64-unknown-linux-musl
kit/native/build-native.sh . --verify
```

It builds both binaries from scratch in `~/.cache/foamy-native/` (nothing is
written to the checkout), compares them byte for byte with `bin/`, checks
that the kit files are unmodified and that `native.pin` matches the source,
and ends with `verify OK (foamy-monitor-helper, <toolchain>, both arches reproducible)`.

### Building the helper yourself

To run binaries you built instead of the committed ones, build them in the
installed plugin with the same toolchain, then run `omarchy restart shell`:

```sh
cd ~/.config/omarchy/plugins/foamy.monitor
kit/native/build-native.sh .
```

The build is reproducible, so `git status` shows no change when your
binaries match the release, and `omarchy plugin update` still applies.

## Remove

Finish or revert any active display trial first.

```sh
omarchy plugin remove foamy.monitor
```

Removing or disabling the plugin stops a running cast. When removing an
enabled replacement, Omarchy restores `omarchy.monitor`. Saved display
layouts, brightness, font size, cursor size and GTK scale remain as last
configured; removal does not roll them back. FluxCast and FFmpeg remain
installed.

## Development

`kit/` holds shared components copied from [foamy-kit](https://github.com/foamrider/foamy-kit); edit them there, not here.

The helper is Rust (`native/`, one binary for the display transaction and
the FluxCast bridge; its contract is the comment at the top of
`native/src/main.rs`). The committed binaries are built reproducibly with
the build tool in `kit/native/` (needs rustup):

```sh
kit/native/build-native.sh . --test    # fmt, clippy, unit tests
kit/native/build-native.sh .           # bin/x86_64, bin/aarch64, native/native.pin
kit/native/build-native.sh . --verify  # clean rebuild, byte compare
```

Set `CARGO_TARGET_DIR` outside the plugin (e.g. `~/.cache/foamy-native/foamy-monitor`)
before running cargo yourself; the shell hot-reloads plugin folders.

```sh
mise install                        # once: the linters and node that mise.toml pins
tests/validate.sh                   # every lint, format and test check (--ci, --fast)
tests/suite.sh                      # the tests alone (--ci: no Quickshell or Omarchy)
```

`tests/suite.sh` runs:

```sh
node tests/model.test.js && node tests/i18n.test.cjs
python3 -I tests/test_display_transaction.py && python3 -I tests/test_fluxcast_bridge.py
python3 tests/runtime.py            # offscreen on the installed 4.5 shell (needs foamy-kit)
python3 tests/runtime-idle.py       # commands and helper runs, CPU while every popup is closed
python3 tests/runtime-buttons.py    # the popup's buttons under a real pointer and the keys
```

and the helper suites again with the other architecture's binary when
qemu-user can run it.

The helper tests run this machine's `bin/<arch>/foamy-monitor-helper`;
`FOAMY_HELPER='["/abs/path/bin/aarch64/foamy-monitor-helper"]'` picks another
(aarch64 runs through qemu-user binfmt). They put only fake `hyprctl`,
`systemctl`, `busctl`, `dbus-update-activation-environment`, `fluxcast` and
`ffmpeg` on PATH, with temp HOME/XDG dirs; the runtime tests put fake `hyprctl`,
brightness, `gsettings`, `omarchy-display-text-size`, FluxCast and `ffmpeg`
commands, and a `bash` that logs each helper run, first on PATH. Nothing reaches the live
session, the displays or a wireless receiver. The runtime tests use the foamy-kit
harness (`FOAMY_KIT`, default `~/GitHub/Personal/foamy-kit`).

## License

Licensed under [MIT](LICENSE), with [Monitor Settings Extender](LICENSE-MONITOR-SETTINGS-EXTENDER),
[Omarchy](LICENSE-OMARCHY), and [Lucide](LICENSE-LUCIDE) notices.

Provided **as is**, without warranty or guaranteed support. Use at your own risk.
