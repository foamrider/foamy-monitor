//! Shared display drafts and the detached, bounded Hyprland display trial
//! (formerly `display_transaction.py`). See the contract in `main.rs`.

use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Read as _};
use std::os::unix::fs::OpenOptionsExt as _;
use std::os::unix::process::CommandExt as _;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use foamy_helper::child::Bounded;
use foamy_helper::fs::{ensure_private_dir, read_file_limited, write_atomic};
use foamy_helper::lock::{FileLock, runtime_dir};
use rustix::rand::GetRandomFlags;
use serde_json::{Map, Value, json};
use sha2::{Digest as _, Sha256};

use crate::exchange::{Exchange, Revision};
use crate::lua;
use crate::omarchy::{self, Host};
use crate::py;

type Monitor = Map<String, Value>;
type State = Map<String, Value>;

pub const ACTIONS: [&str; 8] = [
    "status",
    "patch",
    "discard",
    "apply",
    "keep",
    "revert",
    "worker",
    "gtk-scale",
];
const EDITABLE: [&str; 9] = [
    "width",
    "height",
    "refreshRate",
    "scale",
    "transform",
    "x",
    "y",
    "disabled",
    "mirrorOf",
];
const MODE: [&str; 3] = ["width", "height", "refreshRate"];
const ACTIVE: [&str; 4] = ["applying", "testing", "saving", "reverting"];
/// Per run of a system tool, as before.
const TOOL_TIMEOUT: Duration = Duration::from_secs(5);
/// Maximum wait for `state.lock` or `trial.lock` before failing explicitly.
const LOCK_TIMEOUT: Duration = Duration::from_secs(5);
/// Bounds the old helper did not have: tool output, files read, a request.
const TOOL_OUTPUT: usize = 8 << 20;
const FILE_LIMIT: u64 = crate::exchange::LIMIT;
const REQUEST_LIMIT: usize = 1 << 20;
const TRIAL: Duration = Duration::from_secs(15);
/// Omarchy's saved monitor choices before a Keep removed some (see omarchy).
const HOST_BACKUP: &str = "omarchy-monitor-settings.backup";
const GTK_MANAGED: &str = "GTK scale follows the display scales that Omarchy saved";
const CONFIG_CHANGED: &str = "monitors.lua changed during the test; try again";
const HOST_CHANGED: &str = "Omarchy's saved display settings changed during the test; try again";
const POLL: Duration = Duration::from_millis(150);

pub(crate) fn env_path(name: &str) -> Option<PathBuf> {
    std::env::var_os(name)
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

/// `$XDG_CONFIG_HOME/hypr/monitors.lua` (default `~/.config`).
fn config_path() -> PathBuf {
    let base = env_path("XDG_CONFIG_HOME")
        .or_else(|| std::env::home_dir().map(|home| home.join(".config")))
        .unwrap_or_else(|| PathBuf::from(".config"));
    base.join("hypr/monitors.lua")
}

/// A text file as Python's `Path.read_text()` returned it (symlinks
/// followed, UTF-8, newlines translated), at most 16 MiB; never blocks on a
/// FIFO.
fn read_text(path: &Path) -> Result<String, String> {
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
        .open(path)
        .map_err(|e| py::os_error(&e, path))?;
    let mut bytes = Vec::new();
    file.take(FILE_LIMIT + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| py::os_error(&e, path))?;
    if bytes.len() as u64 > FILE_LIMIT {
        return Err(format!("{} is larger than 16 MiB", path.display()));
    }
    let text = std::str::from_utf8(&bytes)
        .map_err(|e| format!("{}: {}", path.display(), py::decode_error(&bytes, &e)))?;
    Ok(py::universal_newlines(text))
}

/// A text file read as it is (UTF-8, at most 16 MiB, no symlink), None when
/// it does not exist.
fn read_optional(path: &Path) -> Result<Option<String>, String> {
    match read_file_limited(path, FILE_LIMIT) {
        Ok(bytes) => std::str::from_utf8(&bytes)
            .map(|text| Some(text.to_owned()))
            .map_err(|e| format!("{}: {}", path.display(), py::decode_error(&bytes, &e))),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.to_string()),
    }
}

/// What Omarchy's own monitor files add to `config` (monitors.lua's text)
/// for the outputs `live` (see omarchy).
fn host_of(config: &str, live: &[Monitor]) -> Result<Host, String> {
    let defaults = omarchy::defaults_path();
    let loader = defaults
        .with_file_name("monitor-settings.lua")
        .try_exists()
        .map_err(|e| e.to_string())?;
    let revision = if loader && !omarchy::panel_settings_off(config)? {
        match Revision::read(&omarchy::settings_path()) {
            Ok(revision) => Some(revision),
            Err(e) if e.kind() == io::ErrorKind::NotFound => None,
            Err(e) => return Err(e.to_string()),
        }
    } else {
        None
    };
    let (settings, settings_stamp) = revision.map(|r| (r.text, r.stamp)).unzip();
    let identities = if let Some(text) = &settings {
        let workspaces = read_optional(&omarchy::workspaces_path())?;
        omarchy::identities(live, workspaces.as_deref(), text)
    } else {
        Default::default()
    };
    let default_gtk = if loader {
        read_optional(&defaults).and_then(|text| {
            text.map(|text| lua::gtk_scale_setting(&text))
                .transpose()
                .map(|s| s.flatten().map(|(value, _)| value))
        })
    } else {
        Ok(None)
    };
    Ok(Host {
        loader,
        settings_stamp,
        settings,
        identities,
        default_gtk,
    })
}

/// The GTK scale the configuration gives the session for `monitors`:
/// Omarchy's value while its saved monitor scales set it (true), else
/// monitors.lua's setting, else Omarchy's default, else 1 (GTK's own).
fn gtk_scale_now(config: &str, host: &Host, monitors: &[Monitor]) -> Result<(u64, bool), String> {
    if let Some(value) = host.managed_gtk_scale(monitors)? {
        return Ok((value, true));
    }
    let value = match lua::gtk_scale_setting(config)? {
        Some((value, _)) => value,
        None => host.default_gtk.clone()?.unwrap_or(1),
    };
    Ok((value, false))
}

/// `after` (monitors.lua as Keep writes it) with the GTK scale that
/// Omarchy's saved monitor scales give now, when Keep leaves only `settings`
/// of them and that would make GDK_SCALE fall back to another value
/// (monitors.lua's or Omarchy's default).
fn keep_managed_gtk(
    host: &Host,
    settings: &str,
    live: &[Monitor],
    draft: &[Monitor],
    after: String,
) -> Result<String, String> {
    let Some(managed) = host.managed_gtk_scale(live)? else {
        return Ok(after);
    };
    let connected: Vec<Monitor> = draft
        .iter()
        .filter(|m| py::truthy(get(m, "connected")))
        .cloned()
        .collect();
    let left = host.with_settings(Some(settings.to_owned()));
    if left.managed_gtk_scale(&connected)?.is_some() {
        return Ok(after);
    }
    // If the host default is computed, an explicit literal still preserves
    // the known effective GTK value when the final panel scale goes away.
    match gtk_scale_now(&after, &left, &connected) {
        Ok((value, _)) if value == managed => Ok(after),
        _ => lua::set_gtk_scale(&after, managed),
    }
}

fn command_repr(args: &[&str]) -> String {
    let items: Vec<String> = args.iter().map(|a| py::repr_str(a)).collect();
    format!("({})", items.join(", "))
}

/// display_transaction.run(): a tool's stripped standard output; a nonzero
/// exit is an error with its stripped stderr (or stdout).
fn run(args: &[&str]) -> Result<String, String> {
    let output = Bounded::new(args[0])
        .args(&args[1..])
        .timeout(TOOL_TIMEOUT)
        .max_output(TOOL_OUTPUT)
        .run()
        .map_err(|e| py::os_error(&e, Path::new(args[0])))?;
    if output.timed_out {
        return Err(format!(
            "Command '{}' timed out after {} seconds",
            command_repr(args),
            TOOL_TIMEOUT.as_secs()
        ));
    }
    if output.overflowed {
        return Err(format!("{} printed more than 8 MiB", args[0]));
    }
    let text = |bytes: &[u8]| py::universal_newlines(&String::from_utf8_lossy(bytes));
    let stdout = text(&output.stdout);
    if !output.status.success() {
        let stderr = text(&output.stderr);
        let chosen = if stderr.is_empty() { &stdout } else { &stderr };
        let message = py::strip(chosen);
        if !message.is_empty() {
            return Err(message.to_owned());
        }
        let code = output.status.code().unwrap_or_else(|| {
            use std::os::unix::process::ExitStatusExt as _;
            -output.status.signal().unwrap_or(0)
        });
        return Err(format!("{} failed ({code})", args[0]));
    }
    Ok(py::strip(&stdout).to_owned())
}

fn field<'a>(monitor: &'a Monitor, key: &str) -> Result<&'a Value, String> {
    monitor
        .get(key)
        .ok_or_else(|| format!("A display entry lacks {}", py::repr_str(key)))
}

fn get<'a>(map: &'a Map<String, Value>, key: &str) -> &'a Value {
    map.get(key).unwrap_or(&Value::Null)
}

fn id_key(monitor: &Monitor) -> String {
    match get(monitor, "id") {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn monitors(value: &Value, what: &str) -> Result<Vec<Monitor>, String> {
    let list = value
        .as_array()
        .ok_or_else(|| format!("{what} is not a list of displays"))?;
    list.iter()
        .map(|m| {
            m.as_object()
                .cloned()
                .ok_or_else(|| format!("{what} holds an invalid display"))
        })
        .collect()
}

fn to_value(list: &[Monitor]) -> Value {
    Value::Array(list.iter().cloned().map(Value::Object).collect())
}

/// `^(\d+)x(\d+)@([\d.]+)Hz$` → (width, height, rate text).
fn parse_mode(text: &str) -> Option<(&str, &str, &str)> {
    let (size, rate) = text.strip_suffix("Hz")?.split_once('@')?;
    let (width, height) = size.split_once('x')?;
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let rate_ok = !rate.is_empty() && rate.bytes().all(|b| b.is_ascii_digit() || b == b'.');
    (digits(width) && digits(height) && rate_ok).then_some((width, height, rate))
}

fn parse_int(text: &str) -> Result<i64, String> {
    py::int(&Value::String(text.to_owned()))
}

fn parse_float(text: &str) -> Result<f64, String> {
    py::float(&Value::String(text.to_owned()))
}

fn number_value(x: f64) -> Value {
    serde_json::Number::from_f64(x).map_or(Value::Null, Value::Number)
}

/// The connected outputs (`hyprctl monitors all -j`) as display entries:
/// a stable `id`/`selector` (`desc:<description>` when unique, else the
/// connector), the mode snapped to an advertised one, a mirror source by
/// connector name, and disabled outputs' positions clamped to 0.
pub fn live_monitors() -> Result<Vec<Monitor>, String> {
    let text = run(&["hyprctl", "monitors", "all", "-j"])?;
    let rows: Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    let rows = match rows {
        Value::Array(rows) if !rows.is_empty() => rows,
        _ => return Err("No connected displays".into()),
    };
    let rows: Vec<Monitor> = rows
        .into_iter()
        .map(|row| match row {
            Value::Object(row) => Ok(row),
            _ => Err("hyprctl returned an invalid display".to_owned()),
        })
        .collect::<Result<_, _>>()?;
    let description = |row: &Monitor| row.get("description").map_or(String::new(), py::to_str);
    let descriptions: Vec<String> = rows.iter().map(description).collect();
    let mut output_names: Vec<(String, Value)> = Vec::new();
    for row in &rows {
        output_names.push((py::to_str(field(row, "id")?), field(row, "name")?.clone()));
    }
    let mut result = Vec::new();
    for row in &rows {
        let description = description(row);
        let unique = !description.is_empty()
            && descriptions.iter().filter(|d| **d == description).count() == 1;
        let selector = if unique {
            Value::String(format!("desc:{description}"))
        } else {
            field(row, "name")?.clone()
        };
        let mut modes: Vec<(i64, i64, f64)> = Vec::new();
        if let Some(Value::Array(list)) = row.get("availableModes") {
            for text in list.iter().filter_map(Value::as_str) {
                if let Some((w, h, r)) = parse_mode(text) {
                    let mode = (parse_int(w)?, parse_int(h)?, parse_float(r)?);
                    if !modes.contains(&mode) {
                        modes.push(mode);
                    }
                }
            }
        }
        let (mut width, mut height) = (
            py::int(field(row, "width")?)?,
            py::int(field(row, "height")?)?,
        );
        let mut rate = py::float(field(row, "refreshRate")?)?;
        if width == 0 || height == 0 {
            (width, height, rate) = modes.first().copied().unwrap_or((0, 0, 60.0));
        }
        let mut closest: Option<f64> = None;
        for mode in modes.iter().filter(|m| (m.0, m.1) == (width, height)) {
            if closest.is_none_or(|best| (mode.2 - rate).abs() < (best - rate).abs()) {
                closest = Some(mode.2);
            }
        }
        rate = closest.unwrap_or(rate);
        let mut monitor = Monitor::new();
        for key in [
            "name",
            "make",
            "model",
            "serial",
            "scale",
            "transform",
            "disabled",
            "focused",
            "availableModes",
        ] {
            monitor.insert(key.into(), field(row, key)?.clone());
        }
        // Hyprland reports mirrorOf as a monitor ID, while hl.monitor takes a selector.
        let mirror = match row.get("mirrorOf") {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(s)) if s == "none" || s.is_empty() => String::new(),
            Some(other) => {
                let id = py::to_str(other);
                match output_names.iter().find(|(key, _)| *key == id) {
                    Some((_, name)) => py::to_str(name),
                    None => id,
                }
            }
        };
        let disabled = py::truthy(field(row, "disabled")?);
        let (x, y) = (py::int(field(row, "x")?)?, py::int(field(row, "y")?)?);
        monitor.insert("id".into(), selector.clone());
        monitor.insert("selector".into(), selector);
        monitor.insert("description".into(), Value::String(description));
        monitor.insert("width".into(), width.into());
        monitor.insert("height".into(), height.into());
        monitor.insert("refreshRate".into(), number_value(rate));
        monitor.insert("connected".into(), true.into());
        monitor.insert("mirrorOf".into(), mirror.into());
        monitor.insert("x".into(), if disabled { x.max(0) } else { x }.into());
        monitor.insert("y".into(), if disabled { y.max(0) } else { y }.into());
        result.push(monitor);
    }
    Ok(result)
}

fn num(monitor: &Monitor, key: &str) -> Result<f64, String> {
    py::number(field(monitor, key)?).ok_or_else(|| format!("Display {key} must be a number"))
}

fn footprint(m: &Monitor) -> Result<(f64, f64), String> {
    let scale = num(m, "scale")?;
    let (w, h) = (
        (num(m, "width")? / scale).round_ties_even(),
        (num(m, "height")? / scale).round_ties_even(),
    );
    Ok(if num(m, "transform")?.rem_euclid(2.0) != 0.0 {
        (h, w)
    } else {
        (w, h)
    })
}

fn ids(list: &[Monitor]) -> std::collections::HashSet<String> {
    list.iter().map(id_key).collect()
}

fn enabled(m: &Monitor) -> bool {
    !py::truthy(get(m, "disabled")) && !py::truthy(get(m, "mirrorOf"))
}

/// The draft can be tried: the same displays, one enabled, advertised modes
/// (or unchanged ones), whole-pixel scales in 0.25..=8, an enabled
/// unmirrored mirror source, no overlap.
fn validate(monitors: &[Monitor], live: &[Monitor]) -> Result<(), String> {
    if ids(monitors) != ids(live) {
        return Err("Displays changed. Discard the draft and try again".into());
    }
    if !monitors.iter().any(enabled) {
        return Err("Keep at least one display enabled".into());
    }
    for (index, m) in monitors.iter().enumerate() {
        if py::truthy(field(m, "disabled")?) {
            continue;
        }
        let (width, height, rate) = (
            field(m, "width")?,
            field(m, "height")?,
            num(m, "refreshRate")?,
        );
        let mut advertised = false;
        for text in field(m, "availableModes")?.as_array().into_iter().flatten() {
            let Some((w, h, r)) = text.as_str().and_then(parse_mode) else {
                continue;
            };
            if py::eq(&parse_int(w)?.into(), width)
                && py::eq(&parse_int(h)?.into(), height)
                && (parse_float(r)? - rate).abs() < 0.02
            {
                advertised = true;
                break;
            }
        }
        if !advertised {
            let key = id_key(m);
            let original = live
                .iter()
                .find(|v| id_key(v) == key)
                .ok_or("Displays changed. Discard the draft and try again")?;
            for k in ["width", "height", "refreshRate"] {
                if !py::same(field(m, k)?, field(original, k)?) {
                    return Err(format!(
                        "Unsupported resolution or refresh rate for {}",
                        py::to_str(field(m, "name")?)
                    ));
                }
            }
        }
        let scale = num(m, "scale")?;
        let fractional = |v: f64| (v / scale - (v / scale).round_ties_even()).abs() > 0.001;
        if !(0.25..=8.0).contains(&scale)
            || fractional(num(m, "width")?)
            || fractional(num(m, "height")?)
        {
            return Err(format!(
                "Unsupported scale for {}",
                py::to_str(field(m, "name")?)
            ));
        }
        let mirror = field(m, "mirrorOf")?;
        if py::truthy(mirror) {
            // by_name: the last display with that name.
            let target = monitors
                .iter()
                .rposition(|t| py::eq(get(t, "name"), mirror));
            let ok = target.is_some_and(|t| {
                let target = &monitors[t];
                t != index
                    && !py::truthy(get(target, "disabled"))
                    && !py::truthy(get(target, "mirrorOf"))
            });
            if !ok {
                return Err("Choose an enabled, non-mirrored source display".into());
            }
        }
    }
    let extended: Vec<&Monitor> = monitors.iter().filter(|m| enabled(m)).collect();
    for (i, a) in extended.iter().enumerate() {
        let (aw, ah) = footprint(a)?;
        for b in &extended[i + 1..] {
            let (bw, bh) = footprint(b)?;
            let (ax, ay, bx, by) = (num(a, "x")?, num(a, "y")?, num(b, "x")?, num(b, "y")?);
            if ax < bx + bw && ax + aw > bx && ay < by + bh && ay + ah > by {
                return Err("Displays overlap. Adjust their arrangement".into());
            }
        }
    }
    Ok(())
}

/// The runtime state directory, `$XDG_RUNTIME_DIR/foamy-monitor-<16 hex of
/// sha256(HYPRLAND_INSTANCE_SIGNATURE or "default")>`, and its files.
struct Store {
    directory: PathBuf,
    path: PathBuf,
}

struct StateWriter<'a> {
    bytes: &'a mut Vec<u8>,
    limit: usize,
}

impl io::Write for StateWriter<'_> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        if buf.len() > self.limit - self.bytes.len() {
            return Err(io::Error::other(
                "Display test state exceeds its size limit",
            ));
        }
        self.bytes.extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Store {
    fn open() -> Result<Store, String> {
        use std::os::unix::ffi::OsStrExt as _;
        let signature = std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE")
            .unwrap_or_else(|| OsString::from("default"));
        let digest = Sha256::digest(signature.as_bytes());
        let session: String = digest.iter().take(8).map(|b| format!("{b:02x}")).collect();
        let name = format!("foamy-monitor-{session}");
        let directory = match runtime_dir(&name) {
            Ok(directory) => directory,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let fallback = PathBuf::from(format!(
                    "/tmp/foamy-{}",
                    rustix::process::geteuid().as_raw()
                ));
                ensure_private_dir(&fallback).map_err(|e| e.to_string())?;
                let directory = fallback.join(&name);
                ensure_private_dir(&directory).map_err(|e| e.to_string())?;
                directory
            }
            Err(error) => return Err(error.to_string()),
        };
        let path = directory.join("state.json");
        Ok(Store { directory, path })
    }

    fn lock(&self, name: &str) -> Result<FileLock, String> {
        let path = self.directory.join(name);
        match FileLock::exclusive_within(&path, LOCK_TIMEOUT) {
            Ok(Some(lock)) => Ok(lock),
            Ok(None) => Err(format!(
                "Could not read display settings: timed out waiting for {}",
                path.display()
            )),
            Err(error) => Err(error.to_string()),
        }
    }

    fn read(&self) -> Result<State, String> {
        let bytes = match read_file_limited(&self.path, FILE_LIMIT) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let default =
                    json!({"phase": "idle", "base": [], "draft": [], "error": "", "revision": 0});
                return Ok(default.as_object().cloned().unwrap_or_default());
            }
            Err(error) => return Err(error.to_string()),
        };
        let text = std::str::from_utf8(&bytes).map_err(|e| py::decode_error(&bytes, &e))?;
        match serde_json::from_str(&py::universal_newlines(text)).map_err(|e| e.to_string())? {
            Value::Object(state) => Ok(state),
            _ => Err(format!(
                "{} does not hold a state object",
                self.path.display()
            )),
        }
    }

    fn write(&self, state: &mut State) -> Result<(), String> {
        let revision = match get(state, "revision") {
            Value::Number(n) if n.is_f64() => number_value(n.as_f64().unwrap_or(0.0) + 1.0),
            Value::Number(n) => n.as_i64().map_or(Value::Null, |r| (r + 1).into()),
            Value::Null => 1.into(),
            Value::Bool(b) => (i64::from(*b) + 1).into(),
            _ => return Err("The state file's revision is not a number".into()),
        };
        state.insert("revision".into(), revision);
        let mut text = Vec::new();
        // Budget escaped JSON as it is emitted. Leave room before spawning
        // for the worker PID, receipts, GTK progress and bounded diagnostics.
        let limit = if phase(state) == "applying" && !state.contains_key("workerPid") {
            FILE_LIMIT - (256 << 10)
        } else {
            FILE_LIMIT
        };
        let mut writer = StateWriter {
            bytes: &mut text,
            limit: limit as usize,
        };
        serde_json::to_writer(&mut writer, state).map_err(|e| e.to_string())?;
        write_atomic(&self.path, &text, 0o600).map_err(|e| e.to_string())
    }
}

fn phase(state: &State) -> String {
    py::to_str(get(state, "phase"))
}

fn active(state: &State) -> bool {
    ACTIVE.contains(&phase(state).as_str())
}

/// Polling keeps draft edits (fields where draft and base differ) and takes
/// every other field from the live outputs; a disconnected display with
/// edits stays, marked `connected: false`.
fn reconcile(state: &mut State, live: &[Monitor]) -> Result<(), String> {
    if active(state) {
        return Ok(());
    }
    let base = monitors(get(state, "base"), "The state's base")?;
    let draft = monitors(get(state, "draft"), "The state's draft")?;
    let last = |list: &[Monitor], key: &str| list.iter().rev().find(|m| id_key(m) == key).cloned();
    let (mut new_base, mut new_draft) = (Vec::new(), Vec::new());
    for monitor in live {
        let key = id_key(monitor);
        let old_base = last(&base, &key).unwrap_or_else(|| monitor.clone());
        let old_draft = last(&draft, &key).unwrap_or_else(|| monitor.clone());
        let (mut b, mut d) = (monitor.clone(), monitor.clone());
        for name in EDITABLE {
            let (ob, od) = (field(&old_base, name)?, field(&old_draft, name)?);
            if !py::same(ob, od) {
                b.insert(name.into(), ob.clone());
                d.insert(name.into(), od.clone());
            }
        }
        new_base.push(b);
        new_draft.push(d);
    }
    let connected = ids(live);
    let mut seen = std::collections::HashSet::new();
    for entry in &draft {
        let key = id_key(entry);
        if connected.contains(&key) || !seen.insert(key.clone()) {
            continue;
        }
        let d = last(&draft, &key).unwrap_or_default();
        let b =
            last(&base, &key).ok_or("The state's base and draft disagree; discard the draft")?;
        let mut edited = false;
        for name in EDITABLE {
            edited |= !py::same(field(&b, name)?, field(&d, name)?);
        }
        if edited {
            let (mut b, mut d) = (b, d);
            b.insert("connected".into(), false.into());
            d.insert("connected".into(), false.into());
            new_base.push(b);
            new_draft.push(d);
        }
    }
    state.insert("base".into(), to_value(&new_base));
    state.insert("draft".into(), to_value(&new_draft));
    Ok(())
}

/// Enables sources before mirrors and disables outputs last, in one
/// `hyprctl eval`.
fn apply(list: &[Monitor], previous: &[Monitor], hold_positions: bool) -> Result<(), String> {
    let mut ordered: Vec<&Monitor> = list.iter().collect();
    ordered.sort_by_key(|m| {
        (
            py::truthy(get(m, "disabled")),
            py::truthy(get(m, "mirrorOf")),
        )
    });
    let rules: Vec<String> = ordered
        .iter()
        .filter_map(|m| {
            let before = previous
                .iter()
                .find(|row| get(row, "name") == get(m, "name"));
            lua::monitor_rule(m, before, hold_positions && enabled(m)).transpose()
        })
        .collect::<Result<_, _>>()?;
    if rules.is_empty() {
        return Ok(());
    }
    let result = run(&["hyprctl", "eval", &rules.join("; ")])?;
    if result
        .get(..5)
        .is_some_and(|start| start.eq_ignore_ascii_case("error"))
    {
        return Err(result);
    }
    Ok(())
}

fn verify(expected: &[Monitor], actual: &[Monitor]) -> Result<bool, String> {
    for m in expected {
        let key = id_key(m);
        let Some(got) = actual.iter().rev().find(|a| id_key(a) == key) else {
            return Ok(false);
        };
        if !py::eq(get(got, "disabled"), field(m, "disabled")?) {
            return Ok(false);
        }
        if py::truthy(field(m, "disabled")?) {
            continue;
        }
        let mut fields = vec![
            "width",
            "height",
            "refreshRate",
            "scale",
            "transform",
            "mirrorOf",
        ];
        if !py::truthy(field(m, "mirrorOf")?) {
            fields.extend(["x", "y"]);
        }
        for k in fields {
            if !py::same(field(m, k)?, get(got, k)) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

fn wait_verified(expected: &[Monitor], seconds: u64) -> Result<(), String> {
    let deadline = Instant::now() + Duration::from_secs(seconds);
    while Instant::now() < deadline {
        if verify(expected, &live_monitors()?)? {
            return Ok(());
        }
        thread::sleep(POLL);
    }
    Err("The display did not accept these settings".into())
}

/// The worker's durable progress through its first compositor readback.
enum MonitorStep {
    Prepared,
    Applying,
    Readback(Vec<Monitor>),
    Confirmed,
}

impl MonitorStep {
    fn read(state: &State) -> Result<Self, String> {
        match state.get("monitorStep") {
            Some(Value::String(s)) if s == "prepared" => Ok(Self::Prepared),
            Some(Value::String(s)) if s == "applying" => Ok(Self::Applying),
            Some(v @ Value::Array(_)) => monitors(v, "The trial's readback").map(Self::Readback),
            // Older workers and verified trials use the normal field-wise revert.
            None => Ok(Self::Confirmed),
            _ => Err("Invalid display trial progress".into()),
        }
    }
}

fn same_mode(a: &Monitor, b: &Monitor) -> bool {
    MODE.iter().all(|k| py::same(get(a, k), get(b, k)))
}

/// Undo only fields the trial changed and that still hold its value.
fn rollback(snapshot: &[Monitor], proposed: &[Monitor], step: &MonitorStep) -> Result<(), String> {
    if matches!(step, MonitorStep::Prepared) {
        return Ok(());
    }
    let connected = live_monitors()?;
    let mut ambiguous = false;
    let mut restore = Vec::new();
    let mut previous = Vec::new();
    let mut has_source = false;
    for live in &connected {
        let key = id_key(live);
        let mut target = live.clone();
        let mut compare = live.clone();
        if let Some(before) = snapshot.iter().find(|m| id_key(m) == key)
            && let Some(tried) = proposed.iter().find(|m| id_key(m) == key)
        {
            let edited = EDITABLE
                .iter()
                .any(|k| !py::same(get(before, k), get(tried, k)));
            // Immediately after a rule, the compositor may report a
            // substituted mode. Only reclaim that first readback while the
            // output still holds it; later independent changes stay live.
            let observed = match step {
                MonitorStep::Readback(rows) => rows.iter().find(|row| id_key(row) == key),
                _ => None,
            };
            // Hyprland accepts a complete mode. A later resolution can share a
            // refresh rate with the first readback without being the same mode.
            let requested_mode = !same_mode(before, tried);
            let live_is_requested = same_mode(live, tried);
            let live_is_original = same_mode(live, before);
            let restore_mode = (requested_mode && live_is_requested)
                || (edited && observed.is_some_and(|row| same_mode(row, live)));
            // A disabled readback loses the previous geometry, including a
            // mirror's. A trial mirror likewise hides an independent layout.
            let reenable = if py::truthy(get(tried, "disabled")) {
                !py::truthy(get(before, "disabled")) && py::truthy(get(live, "disabled"))
            } else {
                enabled(before)
                    && py::truthy(get(tried, "mirrorOf"))
                    && !py::truthy(get(live, "disabled"))
                    && get(tried, "mirrorOf") == get(live, "mirrorOf")
            };
            ambiguous |= matches!(step, MonitorStep::Applying)
                && edited
                && !reenable
                && !live_is_requested
                && !live_is_original;
            for k in EDITABLE {
                if reenable {
                    target.insert(k.into(), get(before, k).clone());
                    continue;
                }
                if MODE.contains(&k) {
                    if restore_mode {
                        target.insert(k.into(), get(before, k).clone());
                    }
                    if !matches!(step, MonitorStep::Confirmed) && requested_mode && live_is_original
                    {
                        compare.insert(k.into(), get(tried, k).clone());
                    }
                    continue;
                }
                let (old, wanted, now) = (get(before, k), get(tried, k), get(live, k));
                let changed = !py::same(old, wanted);
                let coerced = edited
                    && observed
                        .and_then(|row| row.get(k))
                        .is_some_and(|value| py::same(value, now) && !py::same(now, wanted));
                if (changed && py::same(now, wanted)) || coerced {
                    target.insert(k.into(), old.clone());
                }
                if !matches!(step, MonitorStep::Confirmed) && changed && py::same(old, now) {
                    // Reassert the old rule when the first eval was
                    // refused; unchanged readback does not confirm the rule.
                    compare.insert(k.into(), wanted.clone());
                }
            }
        }
        if py::truthy(get(&target, "mirrorOf"))
            && !connected
                .iter()
                .any(|m| get(m, "name") == get(&target, "mirrorOf"))
        {
            target.insert("mirrorOf".into(), "".into());
        }
        has_source |= enabled(&target);
        if target != compare {
            previous.push(compare);
            restore.push(target);
        }
    }
    if !has_source {
        let internal = |m: &&Monitor| {
            let name = py::to_str(get(m, "name"));
            ["eDP-", "LVDS-", "DSI-"]
                .iter()
                .any(|p| name.starts_with(p))
        };
        let mut fallback = connected
            .iter()
            .find(internal)
            .unwrap_or(&connected[0])
            .clone();
        for (key, value) in [
            ("disabled", json!(false)),
            ("mirrorOf", json!("")),
            ("x", json!(0)),
            ("y", json!(0)),
            ("scale", json!(1)),
        ] {
            fallback.insert(key.into(), value);
        }
        restore = vec![fallback];
        previous.clear();
    }
    if !restore.is_empty() {
        apply(&restore, &previous, false)?;
        wait_verified(&restore, 4)?;
    }
    if ambiguous {
        return Err("The display mode changed before the trial could verify it".into());
    }
    Ok(())
}

fn reload_config(monitor_changes: bool) -> Result<(), String> {
    // GTK-only saves must not reapply unrelated monitor geometry.
    if monitor_changes {
        run(&["hyprctl", "reload"])
    } else {
        run(&["hyprctl", "reload", "config-only"])
    }
    .map(drop)
}

fn eval_gtk_scale(value: &Value) -> Result<(), String> {
    let source = format!(
        "hl.env(\"GDK_SCALE\", {})",
        lua::lua_string(&py::to_str(value))
    );
    let result = run(&["hyprctl", "eval", &source])?;
    if result
        .get(..5)
        .is_some_and(|start| start.eq_ignore_ascii_case("error"))
    {
        return Err(result);
    }
    Ok(())
}

/// The user session's `GDK_SCALE` as systemd holds it, Null when it is
/// unset. It comes from the manager's `Environment` property, not from
/// `systemctl show-environment`, which quotes some values (`$'3 '`).
fn session_gtk_scale() -> Result<Value, String> {
    let reply = run(&[
        "busctl",
        "--user",
        "--json=short",
        "get-property",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "Environment",
    ])?;
    session_gtk_scale_of(&reply)
}

/// `GDK_SCALE` in busctl's JSON reply for the `Environment` property
/// (`{"type":"as","data":["NAME=value", …]}`), Null when it is absent. Any
/// other shape, and more than one `GDK_SCALE` entry, is an error: the value
/// to restore must be the one systemd uses.
fn session_gtk_scale_of(reply: &str) -> Result<Value, String> {
    let invalid = || "The session environment is not a list of strings".to_owned();
    let reply: Value = serde_json::from_str(reply).map_err(|_| invalid())?;
    if reply.get("type").and_then(Value::as_str) != Some("as") {
        return Err(invalid());
    }
    let entries = reply
        .get("data")
        .and_then(Value::as_array)
        .ok_or_else(invalid)?;
    let mut value = Value::Null;
    for entry in entries {
        if let Some(scale) = entry
            .as_str()
            .ok_or_else(invalid)?
            .strip_prefix("GDK_SCALE=")
        {
            if !value.is_null() {
                return Err("The session environment sets GDK_SCALE more than once".into());
            }
            if scale.len() > 4096 {
                return Err("The session GDK_SCALE exceeds 4096 bytes".into());
            }
            value = scale.into();
        }
    }
    Ok(value)
}

fn set_session_gtk_scale(value: &str) -> Result<(), String> {
    run(&[
        "dbus-update-activation-environment",
        "--systemd",
        &format!("GDK_SCALE={value}"),
    ])
    .map(drop)
}

/// Records `value` under `key` in the trial's state (Null removes it).
type Record<'a> = dyn FnMut(&str, Value) -> Result<(), String> + 'a;

/// Puts the session's GDK_SCALE back to `before` (unset when it was unset).
/// `record` records each step first ("restoring" before the first write,
/// "emptied" after the empty value that precedes an unset); a step that
/// cannot be recorded stops the restore before its write.
fn restore_session(before: &Value, record: &mut Record<'_>) -> Result<(), String> {
    record("gtkEnvironmentStep", "restoring".into())?;
    set_session_gtk_scale(before.as_str().unwrap_or(""))?;
    if before.is_null() {
        unset_session_gtk_scale(record)?;
    }
    Ok(())
}

fn unset_session_gtk_scale(record: &mut Record<'_>) -> Result<(), String> {
    record("gtkEnvironmentStep", "emptied".into())?;
    run(&["systemctl", "--user", "unset-environment", "GDK_SCALE"]).map(drop)
}

/// The compositor's GDK_SCALE once a trial is over. Its own value cannot be
/// read, and the most likely one is what its configuration gives
/// (`configured`; the two can differ from the session's, which Omarchy
/// copies from the configuration only at login). So it gets `configured`,
/// unless the session ends on a non-empty value other than its value from
/// before the trial (another program set it, or the trial's own value
/// stays unproven): then the session's.
fn compositor_target(session: &Value, before: &Value, configured: &Value) -> Value {
    match session.as_str() {
        Some(text) if !text.is_empty() && session != before => session.clone(),
        _ => configured.clone(),
    }
}

/// Sets the compositor to compositor_target(). A reload does not count: an
/// `hl.env` call is made in every case.
fn follow_session(session: &Value, before: &Value, configured: &Value) -> Result<(), String> {
    eval_gtk_scale(&compositor_target(session, before, configured))
}

/// The configuration's GDK_SCALE for the compositor now: monitors.lua's
/// setting (the user may have changed it during or after the trial), or
/// `recorded` when the file has none. A file that cannot be read or
/// interpreted is an error: nothing is written then.
fn configured_now(recorded: Option<&Value>) -> Result<Value, String> {
    let config = read_text(&config_path())?;
    if omarchy::defaults_path()
        .with_file_name("monitor-settings.lua")
        .try_exists()
        .map_err(|e| e.to_string())?
    {
        let live = live_monitors()?;
        let host = host_of(&config, &live)?;
        return Ok(gtk_scale_now(&config, &host, &live)?.0.into());
    }
    match lua::gtk_scale_setting(&config)? {
        Some((value, _)) => Ok(value.into()),
        None => recorded
            .cloned()
            .ok_or_else(|| "The saved GDK_SCALE setting is missing from monitors.lua".into()),
    }
}

/// The record that the compositor still has to follow (see
/// finish_compositor): what a trial's end needs to compute its target.
fn compositor_record(configured: &Value, before: &Value) -> Value {
    json!({"configured": configured, "before": before})
}

/// A revert's problem when the session holds a GTK scale that may or may
/// not be the trial's.
const GTK_UNPROVEN: &str = "GTK scale was not restored because another program may have set it";

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum GtkRevert {
    Restore,
    Unset,
    Leave,
    Unproven,
}

/// What a revert does with the session's `GDK_SCALE`, from the trial's
/// `gtkEnvironmentStep` (`step`), the session value before the trial, the
/// trial's value and the live session value read just before.
///
/// GDK_SCALE belongs to the whole session; only a value that the trial is
/// known to have written goes back. "intent" is recorded before the session
/// write and "written" after it succeeded; "restoring" before a restore's
/// first write and "emptied" after the empty value that precedes an unset,
/// so a restore cut short is finished. The compositor then gets
/// compositor_target(): its configuration's value (its own value cannot be
/// read, so its configuration stands for it), or a session value other than
/// the one from before the trial, which another program (or the unproven
/// trial) left.
///
/// Limits, most needing another program's change in a short window: the
/// systemd environment has no compare-and-set, so a change between the read
/// and the write is overwritten; a program that sets exactly the trial's
/// value during the preview or a restore cannot be told from the trial and
/// is overwritten; an unreadable state file leaves the trial's value with
/// nothing to repair it; the compositor's value cannot be read, so a change made only
/// there is not seen (the session value stands for both); a token change
/// after the session write is not handled inside the worker (commands take a
/// trial over only under trial.lock).
fn gtk_revert(step: &str, before: &Value, value: &str, live: &Value) -> GtkRevert {
    let holds = |text: &str| live.as_str() == Some(text);
    match step {
        "written" | "restoring" | "legacy" if holds(value) => GtkRevert::Restore,
        "intent" if holds(value) => GtkRevert::Unproven,
        // An empty value is the restore's own only once "emptied" says so.
        "restoring" if before.is_null() && holds("") => GtkRevert::Unproven,
        "emptied" if holds("") => GtkRevert::Unset,
        // The earlier version records no step: its own revert may have
        // stopped between the empty value and the unset, and that version
        // finished the unset.
        "legacy" if before.is_null() && holds("") => GtkRevert::Unset,
        _ => GtkRevert::Leave,
    }
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

static CANCELLED: AtomicBool = AtomicBool::new(false);

extern "C" fn on_cancel(_: libc::c_int) {
    CANCELLED.store(true, Ordering::SeqCst);
}

/// SIGTERM and SIGINT end the trial early (and revert), as before.
fn trap_cancel() {
    // SAFETY: a zeroed sigaction is valid; the handler only stores to an
    // atomic, which is async-signal-safe. SA_RESTART keeps blocking calls
    // (reads, waits) from failing with EINTR; sleeps run to their end and
    // the loop checks the flag after each one.
    unsafe {
        let mut action: libc::sigaction = std::mem::zeroed();
        action.sa_sigaction = on_cancel as *const () as libc::sighandler_t;
        action.sa_flags = libc::SA_RESTART;
        libc::sigemptyset(&mut action.sa_mask);
        for signal in [libc::SIGTERM, libc::SIGINT] {
            libc::sigaction(signal, &action, std::ptr::null_mut());
        }
    }
}

/// Sets `key` to `value` in the state (Null removes it).
fn set_or_remove(state: &mut State, key: &str, value: Value) {
    if value.is_null() {
        state.remove(key);
    } else {
        state.insert(key.into(), value);
    }
}

/// Record progress under state.lock only while the trial belongs to this worker.
fn record_trial(store: &Store, token: &str, entries: Vec<(&str, Value)>) -> Result<(), String> {
    let _lock = store.lock("state.lock")?;
    let mut state = store.read()?;
    if get(&state, "token").as_str() != Some(token) {
        return Err("This display test has ended".into());
    }
    for (key, value) in entries {
        set_or_remove(&mut state, key, value);
    }
    store.write(&mut state)
}

fn check_host(config: &str, live: &[Monitor], guard: &Value) -> Result<(), String> {
    let host = host_of(config, live)?;
    if guard.as_str() != Some(&host.guard(host.settings.as_deref())) {
        return Err(HOST_CHANGED.into());
    }
    Ok(())
}

struct SavedFile {
    exchange: Exchange,
    receipt: String,
}

impl SavedFile {
    fn prepare(
        store: &Store,
        token: &str,
        key: &str,
        path: &Path,
        backup: &Path,
        stamp: &Value,
        after: &str,
    ) -> Result<Self, String> {
        let changed = if key == "configReceipt" {
            CONFIG_CHANGED
        } else {
            HOST_CHANGED
        };
        let before = Revision::read(path).map_err(|e| e.to_string())?;
        if stamp.as_str() != Some(&before.stamp) {
            return Err(changed.into());
        }
        write_atomic(backup, before.text.as_bytes(), 0o600).map_err(|e| e.to_string())?;
        let exchange = Exchange::new(path.to_owned(), token)?;
        let receipt = exchange
            .prepare(&before, after)
            .map_err(|e| e.to_string())?;
        if let Err(error) = record_trial(store, token, vec![(key, receipt.clone().into())]) {
            if exchange.cleanup(&receipt, &before.stamp).is_err() {
                return Err(exchange.conflict());
            }
            return Err(error);
        }
        Ok(Self { exchange, receipt })
    }
}

#[derive(Default)]
struct SavedFiles {
    config: Option<SavedFile>,
    host: Option<SavedFile>,
}

impl SavedFiles {
    fn retain_conflicts(&self, state: &mut State) {
        for (key, file) in [("configReceipt", &self.config), ("hostReceipt", &self.host)] {
            if file.as_ref().is_some_and(|f| f.receipt.is_empty()) {
                state.remove(key);
            }
        }
    }

    fn recover(state: &State) -> Result<Self, String> {
        let file = |key: &str, path| -> Result<Option<SavedFile>, String> {
            let Some(receipt) = get(state, key).as_str() else {
                return Ok(None);
            };
            let exchange = Exchange::new(path, get(state, "token").as_str().unwrap_or_default())?;
            Ok(Some(SavedFile {
                exchange,
                receipt: receipt.into(),
            }))
        };
        Ok(Self {
            config: file("configReceipt", config_path())?,
            host: file("hostReceipt", omarchy::settings_path())?,
        })
    }
}

/// The detached trial: apply, wait for Keep, Revert, a disconnect or the
/// 15 s deadline, then save or roll back.
fn worker(store: &Store, token: &str) -> Result<(), String> {
    let _trial = store.lock("trial.lock")?;
    let state = store.read()?;
    if !py::eq(get(&state, "token"), &Value::String(token.to_owned()))
        || phase(&state) != "applying"
    {
        return Ok(());
    }
    let snapshot = monitors(get(&state, "snapshot"), "The trial's snapshot")?;
    let mut plan = Trial::of(&state);
    let Trial {
        config_before,
        config_after,
        host_settings,
        gtk_value,
        session_at_apply,
        monitor_changes,
        ..
    } = &plan;
    let proposed = plan.proposed.as_ref().map_err(Clone::clone)?;
    let monitor_changes = *monitor_changes;
    let gtk_changed = plan.gtk_changed();
    let config = config_path();
    let backup = store.directory.join("monitors.lua.backup");
    // This worker's own GTK step (see gtk_revert); the state file's copy is
    // for a revert after its death.
    let mut gtk_step = "";
    // The session value the trial replaced, read just before its write.
    let mut session_before = None;
    let mut saved = SavedFiles::default();
    let initial = state;
    trap_cancel();

    let preflight = (|| -> Result<(), String> {
        if Revision::read(&config).map_err(|e| e.to_string())?.stamp
            != get(&initial, "configStamp").as_str().unwrap_or_default()
        {
            return Err(CONFIG_CHANGED.into());
        }
        check_host(config_before, &live_monitors()?, get(&initial, "hostGuard"))?;
        Ok(())
    })();
    if let Err(reason) = preflight {
        // Nothing was applied. Replaying the snapshot here could undo the
        // very external change that invalidated this plan.
        let _lock = store.lock("state.lock")?;
        let mut state = store.read()?;
        if get(&state, "token").as_str() == Some(token) {
            end_trial(&mut state, &plan, &snapshot, &reason, &[], None);
            store.write(&mut state)?;
        }
        return Ok(());
    }

    let mut monitor_step = MonitorStep::Prepared;
    let trial = (|| -> Result<Option<(FileLock, State)>, String> {
        if monitor_changes {
            record_trial(store, token, vec![("monitorStep", "applying".into())])?;
            monitor_step = MonitorStep::Applying;
            // A scale or position change must not recommit an unrelated mode.
            apply(proposed, &snapshot, true)?;
            let mut first = live_monitors()?;
            if !verify(proposed, &first)? {
                // Rollback compares only editable values on the same output.
                // Keep mode lists and unrelated monitor metadata out of the journal.
                first.retain_mut(|row| {
                    let Some(tried) = proposed.iter().find(|m| get(m, "id") == get(row, "id"))
                    else {
                        return false;
                    };
                    let mode_changed = !same_mode(row, tried);
                    row.retain(|k, v| {
                        k == "id"
                            || (mode_changed && MODE.contains(&k.as_str()))
                            || (EDITABLE.contains(&k.as_str()) && !py::same(v, get(tried, k)))
                    });
                    row.len() > 1
                });
                let record = to_value(&first);
                monitor_step = MonitorStep::Readback(first);
                record_trial(store, token, vec![("monitorStep", record)])?;
                wait_verified(proposed, 4)?;
            }
            monitor_step = MonitorStep::Confirmed;
            record_trial(store, token, vec![("monitorStep", Value::Null)])?;
        }
        if gtk_changed {
            // Runtime-only until Keep. Read again just before the claim: a
            // session that holds the value already (another program may have
            // set it since apply) gets no write and no step, so no revert
            // takes it back. The compositor gets the value either way (apply
            // recorded that it must get its target at the end of the trial;
            // see finish_compositor).
            let value = py::to_str(gtk_value);
            let live = session_gtk_scale()?;
            if live.as_str() != Some(value.as_str()) {
                record_trial(
                    store,
                    token,
                    vec![
                        ("gtkEnvironmentStep", "intent".into()),
                        ("gtkEnvironmentBefore", live.clone()),
                    ],
                )?;
                session_before = Some(live);
                gtk_step = "intent";
                set_session_gtk_scale(&value)?;
                gtk_step = "written";
                record_trial(store, token, vec![("gtkEnvironmentStep", "written".into())])?;
            }
            eval_gtk_scale(gtk_value)?;
        }
        let deadline = Instant::now() + TRIAL;
        {
            let _lock = store.lock("state.lock")?;
            let mut state = store.read()?;
            state.insert("phase".into(), "testing".into());
            state.insert("deadline".into(), number_value(now() + TRIAL.as_secs_f64()));
            store.write(&mut state)?;
        }
        while Instant::now() < deadline && !CANCELLED.load(Ordering::SeqCst) {
            thread::sleep(POLL);
            let state = store.read()?;
            let decision = py::to_str(get(&state, "decision"));
            if get(&state, "decision").as_str() == Some("revert") {
                break;
            }
            if ids(&live_monitors()?) != ids(&snapshot) {
                return Err("A display was disconnected during the test".into());
            }
            if decision != "keep" || !get(&state, "decision").is_string() {
                continue;
            }
            if Instant::now() >= deadline {
                break;
            }
            wait_verified(proposed, 1)?;
            check_host(config_before, &live_monitors()?, get(&initial, "hostGuard"))?;
            {
                let _lock = store.lock("state.lock")?;
                let mut state = store.read()?;
                state.insert("phase".into(), "saving".into());
                store.write(&mut state)?;
            }
            // Hyprland may auto-reload as soon as monitors.lua is exchanged.
            // Publish panel choices first, as recovery also does on rollback.
            if let Some(after) = host_settings {
                let host_stamp = get(&initial, "settingsStamp");
                let file = saved.host.insert(SavedFile::prepare(
                    store,
                    token,
                    "hostReceipt",
                    &omarchy::settings_path(),
                    &store.directory.join(HOST_BACKUP),
                    host_stamp,
                    after,
                )?);
                file.exchange.publish(
                    &file.receipt,
                    host_stamp.as_str().unwrap_or_default(),
                    HOST_CHANGED,
                )?;
            }
            let config_stamp = get(&initial, "configStamp");
            let file = saved.config.insert(SavedFile::prepare(
                store,
                token,
                "configReceipt",
                &config,
                &backup,
                config_stamp,
                config_after,
            )?);
            file.exchange.publish(
                &file.receipt,
                config_stamp.as_str().unwrap_or_default(),
                CONFIG_CHANGED,
            )?;
            check_host(
                config_after,
                &live_monitors()?,
                get(&initial, "hostGuardAfter"),
            )?;
            reload_config(monitor_changes)?;
            let errors = run(&["hyprctl", "configerrors"])?;
            if !errors.is_empty() {
                return Err(errors);
            }
            wait_verified(proposed, 4)?;
            check_host(
                &read_text(&config)?,
                &live_monitors()?,
                get(&initial, "hostGuardAfter"),
            )?;
            if gtk_changed {
                // The saved value, or a session value that another program
                // set since. A failed write fails the Keep, so the revert
                // sets the target.
                let configured = configured_now(None)?;
                let session = session_gtk_scale()?;
                if gtk_step == "written" && session.as_str() == Some(&py::to_str(gtk_value)) {
                    eval_gtk_scale(&configured)?;
                } else {
                    follow_session(&session, session_at_apply, &configured)?;
                }
            }
            let _lock = store.lock("state.lock")?;
            let mut state = store.read()?;
            state.insert("phase".into(), "idle".into());
            state.insert("base".into(), to_value(proposed));
            state.insert("draft".into(), to_value(proposed));
            clear_error(&mut state);
            state.insert("deadline".into(), 0.into());
            state.remove("gtkEnvironmentStep");
            if gtk_changed {
                // A display-only trial leaves an earlier trial's record.
                state.remove("gtkCompositor");
                state.insert(
                    "gtkScale".into(),
                    json!({"base": gtk_value.clone(), "value": gtk_value.clone()}),
                );
            }
            store.write(&mut state)?;
            return Ok(Some((_lock, state)));
        }
        Ok(None)
    })();
    let mut reason = match trial {
        Ok(Some((_lock, mut state))) => return cleanup_idle(store, &mut state),
        Ok(None) => String::new(),
        Err(error) => error,
    };
    plan.monitor_step = Ok(monitor_step);
    if let Some(before) = session_before {
        plan.environment_before = before;
    }

    // The trial lock still owns the displays. A busy state reader or a broken
    // state file must never delay restoring the snapshot held by this worker.
    let mark_reverting = || -> Result<(), String> {
        let Some(_lock) = FileLock::try_exclusive(&store.directory.join("state.lock"))
            .map_err(|error| error.to_string())?
        else {
            return Ok(());
        };
        let mut state = store.read()?;
        if get(&state, "token").as_str() == Some(token) {
            state.insert("phase".into(), "reverting".into());
            store.write(&mut state)?;
        }
        Ok(())
    };
    if let Err(error) = mark_reverting()
        && reason.is_empty()
    {
        reason = error;
    }
    let mut problems = Vec::new();
    let pending = revert(
        &plan,
        &snapshot,
        &mut saved,
        gtk_step,
        // No GTK write without its record: a busy or broken state file stops
        // the restore with a problem, and the trial stays for recovery when
        // the state cannot be ended either.
        &mut |key, value| record_trial(store, token, vec![(key, value)]),
        &mut problems,
    );
    let _lock = store.lock("state.lock")?;
    let mut state = store.read()?;
    if get(&state, "token").as_str() != Some(token) {
        return Ok(());
    }
    saved.retain_conflicts(&mut state);
    end_trial(&mut state, &plan, &snapshot, &reason, &problems, pending);
    store.write(&mut state)?;
    cleanup_idle(store, &mut state)
}

/// What a trial changed and how to undo it, from its state.
struct Trial {
    proposed: Result<Vec<Monitor>, String>,
    monitor_step: Result<MonitorStep, String>,
    config_before: String,
    config_after: String,
    /// Omarchy settings with the edited displays removed, when Keep changes them.
    host_settings: Option<String>,
    gtk_base: Value,
    gtk_value: Value,
    /// The session value that a restore puts back.
    environment_before: Value,
    /// The session value when the trial was applied, which decides the
    /// compositor's target (see compositor_target).
    session_at_apply: Value,
    /// The recorded GTK step: "", intent, written, restoring or emptied.
    environment_step: String,
    monitor_changes: bool,
}

impl Trial {
    fn of(state: &State) -> Trial {
        let gtk = get(state, "gtkScale")
            .as_object()
            .cloned()
            .unwrap_or_default();
        let mut trial = Trial {
            proposed: monitors(get(state, "draft"), "The trial's draft"),
            monitor_step: MonitorStep::read(state),
            config_before: py::to_str(get(state, "configBefore")),
            config_after: py::to_str(get(state, "configAfter")),
            host_settings: get(state, "hostSettingsAfter").as_str().map(str::to_owned),
            gtk_base: get(&gtk, "base").clone(),
            gtk_value: get(&gtk, "value").clone(),
            environment_before: get(state, "gtkEnvironmentBefore").clone(),
            session_at_apply: get(state, "gtkCompositor")
                .get("before")
                .cloned()
                .unwrap_or_default(),
            environment_step: get(state, "gtkEnvironmentStep")
                .as_str()
                .unwrap_or("")
                .to_owned(),
            monitor_changes: state.get("monitorChanges").is_none_or(py::truthy),
        };
        // A trial that the version before these records started (the plugin
        // was updated while it ran): its worker records no step ("legacy",
        // see gtk_revert; a recovery's own steps count once recorded), and
        // the value before it is the session's at apply. It reverts as that
        // version did: the session back while it holds the trial's value
        // (or an empty value that replaced an unset one), the compositor on
        // the configuration's.
        if !state.contains_key("gtkCompositor") {
            if trial.environment_step.is_empty() {
                trial.environment_step = "legacy".into();
            }
            trial.session_at_apply = trial.environment_before.clone();
        }
        trial
    }

    fn gtk_changed(&self) -> bool {
        !py::eq(&self.gtk_base, &self.gtk_value)
    }
}

/// The revert: Omarchy's saved monitor choices and monitors.lua back to
/// what they were if the trial wrote them and they still hold what the
/// trial wrote, the displays back to the snapshot, the
/// session's GTK scale as gtk_revert decides from `gtk_step` (`record`
/// records each restore step first), then the compositor's after it. Each
/// thing that failed is added to `problems`. It returns the compositor
/// record (see finish_compositor) when the compositor did not get its
/// target.
fn revert(
    trial: &Trial,
    snapshot: &[Monitor],
    saved: &mut SavedFiles,
    gtk_step: &str,
    record: &mut Record<'_>,
    problems: &mut Vec<String>,
) -> Option<Value> {
    let mut reload = false;
    for file in [&mut saved.host, &mut saved.config].into_iter().flatten() {
        match file.exchange.restore(&file.receipt) {
            Ok(restored) => reload |= restored,
            Err(error) => {
                file.exchange.report(error, problems);
                // Preserve every displaced revision for manual recovery.
                file.receipt.clear();
            }
        }
    }
    if reload && let Err(error) = reload_config(trial.monitor_changes) {
        problems.push(format!("Could not restore displays: {error}"));
    }
    // A failed config restore or reload must not leave the live trial applied.
    if trial.monitor_changes
        && let Err(error) = trial
            .proposed
            .as_ref()
            .map_err(Clone::clone)
            .and_then(|proposed| {
                rollback(
                    snapshot,
                    proposed,
                    trial.monitor_step.as_ref().map_err(Clone::clone)?,
                )
            })
    {
        problems.push(format!("Could not restore displays: {error}"));
    }
    // A display-only trial leaves GDK_SCALE alone, in the session and the
    // compositor.
    if !trial.gtk_changed() {
        return None;
    }
    let before = &trial.environment_before;
    let pending = Some(compositor_record(&trial.gtk_base, &trial.session_at_apply));
    // Read just before acting (see gtk_revert for the gaps that remain). An
    // unknown session value leaves the compositor for the next command.
    let live = match session_gtk_scale() {
        Ok(live) => live,
        Err(error) => {
            problems.push(gtk_problem(error));
            return pending;
        }
    };
    let value = py::to_str(&trial.gtk_value);
    let session = match gtk_revert(gtk_step, before, &value, &live) {
        GtkRevert::Restore => restore_session(before, record).map(|()| before.clone()),
        GtkRevert::Unset => unset_session_gtk_scale(record).map(|()| Value::Null),
        GtkRevert::Unproven => {
            problems.push(GTK_UNPROVEN.into());
            Ok(live)
        }
        GtkRevert::Leave => Ok(live),
    };
    // A restore cut short leaves the session as the next read shows it.
    let session = match session.or_else(|error| {
        problems.push(gtk_problem(error));
        session_gtk_scale()
    }) {
        Ok(session) => session,
        Err(error) => {
            problems.push(gtk_problem(error));
            return pending;
        }
    };
    let written = configured_now(Some(&trial.gtk_base))
        .and_then(|configured| follow_session(&session, &trial.session_at_apply, &configured));
    match written {
        Ok(()) => None,
        Err(error) => {
            problems.push(compositor_problem(&error));
            pending
        }
    }
}

fn gtk_problem(error: String) -> String {
    format!("Could not restore GTK scale: {error}")
}

/// The problem of a compositor write at the end of a trial; a later
/// successful write (see finish_compositor) removes it again.
fn compositor_problem(error: &str) -> String {
    format!("Could not set GTK scale in Hyprland: {error}")
}

/// Sets the compositor's GDK_SCALE that the end of a trial left undone
/// (`gtkCompositor`: the trial's configured value and the session value
/// from before it; see compositor_target), with configured_now(): a
/// monitors.lua that cannot be interpreted keeps the record and writes
/// nothing. Once the write succeeded, the
/// record and the problem of the failed write go, and the state is saved at
/// once (the command may still fail); a record that is not valid is
/// dropped the same way. It returns the problem when the write failed
/// again.
fn finish_compositor(store: &Store, state: &mut State) -> Result<Option<String>, String> {
    let Some(record) = state.get("gtkCompositor").cloned() else {
        return Ok(None);
    };
    let field = |key: &str| record.get(key).unwrap_or(&Value::Null);
    let (recorded, before) = (field("configured"), field("before"));
    // The configured value is a whole number (lua::gtk_scale_setting).
    if recorded.is_u64() && (before.is_null() || before.is_string()) {
        let written = configured_now(Some(recorded))
            .map_err(|error| compositor_problem(&error))
            .and_then(|configured| {
                // A failed session read gets the session's text.
                let session = session_gtk_scale().map_err(gtk_problem)?;
                follow_session(&session, before, &configured).map_err(|e| compositor_problem(&e))
            });
        if let Err(problem) = written {
            if update_compositor_problem(state, Some(&problem)) {
                store.write(state)?;
            }
            return Ok(Some(problem));
        }
        update_compositor_problem(state, None);
    }
    state.remove("gtkCompositor");
    store.write(state)?;
    Ok(None)
}

/// Replaces a recorded compositor problem with the latest result, preserving
/// the other problems from the trial. Returns true when the report changed.
fn update_compositor_problem(state: &mut State, latest: Option<&str>) -> bool {
    let Some(problems) = get(state, "errorProblems").as_array() else {
        return false;
    };
    let prefix = compositor_problem("");
    let mut kept: Vec<String> = problems
        .iter()
        .filter_map(Value::as_str)
        .filter(|problem| !problem.starts_with(&prefix))
        .map(str::to_owned)
        .collect();
    if kept.len() == problems.len() {
        return false;
    }
    if let Some(problem) = latest {
        kept.push(problem.to_owned());
        if problems
            .iter()
            .filter_map(Value::as_str)
            .eq(kept.iter().map(String::as_str))
        {
            return false;
        }
    }
    let reason = get(state, "errorReason").as_str().unwrap_or("").to_owned();
    if reason.is_empty() && kept.is_empty() {
        clear_error(state);
    } else {
        set_error(state, &reason, &kept);
    }
    true
}

/// The error: `reason` with each of `problems` after it; `errorReason` and
/// `errorProblems` hold the same texts apart, so the panel can translate
/// each known one.
fn set_error(state: &mut State, reason: &str, problems: &[String]) {
    // Tool failures may carry megabytes of output; reserve trial state space
    // for useful diagnostics, including their JSON escapes and duplicate UI fields.
    let bounded = |message: &str| {
        if message.len() <= 2048 {
            message.to_owned()
        } else {
            format!("{}…", &message[..message.floor_char_boundary(2048)])
        }
    };
    let reason = bounded(reason);
    let problems: Vec<_> = problems.iter().map(|p| bounded(p)).collect();
    let mut error = reason.clone();
    for problem in &problems {
        error.push(' ');
        error.push_str(problem);
    }
    state.insert("error".into(), py::strip(&error).into());
    state.insert("errorReason".into(), reason.into());
    state.insert("errorProblems".into(), problems.into());
}

/// The state after a revert: idle on the snapshot, with the error of
/// `reason` and `problems` (see set_error).
fn end_trial(
    state: &mut State,
    trial: &Trial,
    snapshot: &[Monitor],
    reason: &str,
    problems: &[String],
    pending: Option<Value>,
) {
    state.insert("phase".into(), "idle".into());
    state.insert("base".into(), to_value(snapshot));
    state.insert("draft".into(), to_value(snapshot));
    set_error(state, reason, problems);
    // Until a reply shows it (see act).
    if !reason.is_empty() || !problems.is_empty() {
        state.insert("errorUnseen".into(), true.into());
    }
    state.insert("deadline".into(), 0.into());
    state.remove("monitorStep");
    state.remove("gtkEnvironmentStep");
    if trial.gtk_changed() {
        // The compositor step outlives the trial until it succeeds. A
        // display-only trial leaves an earlier trial's record alone.
        set_or_remove(state, "gtkCompositor", pending.unwrap_or(Value::Null));
        state.insert(
            "gtkScale".into(),
            json!({"base": trial.gtk_base, "value": trial.gtk_base}),
        );
    }
}

/// No error: the parts of a trial's error go with it (see end_trial).
fn clear_error(state: &mut State) {
    state.insert("error".into(), "".into());
    state.remove("errorReason");
    state.remove("errorProblems");
    state.remove("errorUnseen");
}

/// Whether the trial's detached worker still runs: `workerPid` names a
/// process whose command line still holds this trial's `worker --token
/// <token>`. A pid that is gone has no /proc entry, a zombie has an empty
/// command line, and a recycled pid runs something else (the token is 128
/// random bits). Under qemu-user the emulator's own arguments come first, so
/// the three arguments are looked for anywhere in it.
fn worker_alive(state: &State) -> bool {
    let (Some(pid), Some(token)) = (
        get(state, "workerPid").as_u64(),
        get(state, "token").as_str(),
    ) else {
        return false;
    };
    let Ok(cmdline) = read_file_limited(Path::new(&format!("/proc/{pid}/cmdline")), 64 << 10)
    else {
        return false;
    };
    let args: Vec<&[u8]> = cmdline.split(|byte| *byte == 0).collect();
    args.windows(3)
        .any(|w| w[0] == b"worker" && w[1] == b"--token" && w[2] == token.as_bytes())
}

/// A trial whose worker died without reverting (SIGKILL, the OOM killer, a
/// crash) stayed active for good: the displays kept the trial settings and
/// every edit answered "already running". When the worker is gone and
/// trial.lock is free (the worker holds it from its start; the pid covers
/// the moment before it takes it), its revert runs here, under state.lock.
/// It returns whether it ran.
fn recover_dead_trial(store: &Store, state: &mut State) -> Result<bool, String> {
    if !active(state) || worker_alive(state) {
        return Ok(false);
    }
    let Some(_trial) =
        FileLock::try_exclusive(&store.directory.join("trial.lock")).map_err(|e| e.to_string())?
    else {
        return Ok(false);
    };
    let mut trial = Trial::of(state);
    let mut problems = Vec::new();
    let snapshot =
        monitors(get(state, "snapshot"), "The trial's snapshot").unwrap_or_else(|error| {
            // Nothing to roll back to: the next status reads the outputs as they are.
            problems.push(error);
            trial.monitor_changes = false;
            Vec::new()
        });
    let mut saved = SavedFiles::recover(state)?;
    // Older software left no inode witness. Preserve any such file and
    // point to the previous backup if a legacy save may have published it.
    if !state.contains_key("configStamp")
        && matches!(phase(state).as_str(), "saving" | "reverting")
        && trial.config_before != trial.config_after
        && read_text(&config_path()).is_ok_and(|s| s == trial.config_after)
    {
        problems.push(format!(
            "Configuration changed externally; its backup is in {}",
            store.directory.join("monitors.lua.backup").display()
        ));
    }
    let pending = revert(
        &trial,
        &snapshot,
        &mut saved,
        &trial.environment_step,
        &mut |key, value| {
            set_or_remove(state, key, value);
            store.write(state)
        },
        &mut problems,
    );
    let reason = if problems.is_empty() {
        "The display test stopped unexpectedly. The previous settings were restored."
    } else {
        "The display test stopped unexpectedly."
    };
    saved.retain_conflicts(state);
    end_trial(state, &trial, &snapshot, reason, &problems, pending);
    store.write(state)?;
    Ok(true)
}

fn patch(state: &mut State, request: &Value) -> Result<(), String> {
    let invalid = || "Invalid display change".to_owned();
    let request = request.as_object().ok_or_else(invalid)?;
    let changes = get(request, "changes").as_object().ok_or_else(invalid)?;
    let wanted = get(request, "id").clone();
    let mut draft = monitors(get(state, "draft"), "The state's draft")?;
    let monitor = draft
        .iter_mut()
        .find(|m| py::eq(get(m, "id"), &wanted))
        .filter(|m| py::truthy(get(m, "connected")))
        .ok_or("Display is disconnected")?;
    for (key, value) in changes {
        if !EDITABLE.contains(&key.as_str()) {
            return Err("Unknown display setting".into());
        }
        let valid = match key.as_str() {
            "disabled" => value.is_boolean(),
            "mirrorOf" => value.as_str().is_some_and(|s| s.chars().count() < 256),
            _ => match value {
                Value::Number(n) => {
                    let v = n.as_f64().unwrap_or(f64::NAN);
                    let mut valid = v.is_finite();
                    if valid && key != "scale" && key != "refreshRate" {
                        valid = v.fract() == 0.0 && v.abs() < 100000.0;
                    }
                    if valid && key == "transform" {
                        valid = (0.0..=7.0).contains(&v);
                    }
                    if valid && ["scale", "refreshRate", "width", "height"].contains(&key.as_str())
                    {
                        valid = v > 0.0;
                    }
                    valid
                }
                _ => false,
            },
        };
        if !valid {
            return Err(format!("Invalid display setting: {key}"));
        }
        // JSON may spell a whole number as 5.0; monitors.lua and `hyprctl
        // eval` need it written as 5.
        let value = match value.as_f64() {
            Some(v) if key != "scale" && key != "refreshRate" => (v as i64).into(),
            _ => value.clone(),
        };
        monitor.insert(key.clone(), value);
    }
    if !draft
        .iter()
        .any(|m| py::truthy(get(m, "connected")) && enabled(m))
    {
        return Err("Keep at least one display enabled".into());
    }
    state.insert("draft".into(), to_value(&draft));
    clear_error(state);
    Ok(())
}

pub(crate) fn token() -> Result<String, String> {
    let mut bytes = [0u8; 16];
    let mut filled = 0;
    while filled < bytes.len() {
        // Flags 0: block until the pool is ready. retry_on_intr repeats an
        // interrupted call; a short count continues the loop.
        filled += rustix::io::retry_on_intr(|| {
            rustix::rand::getrandom(&mut bytes[filled..], GetRandomFlags::empty())
        })
        .map_err(|e| io::Error::from(e).to_string())?;
    }
    // uuid4().hex
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// Starts this binary as `worker --token T` in a new session, with
/// /dev/null for its standard streams and no inherited descriptors, so it
/// outlives the caller (Quickshell kills the caller's process group).
fn spawn_worker(token: &str) -> Result<u32, String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let mut command = Command::new(&exe);
    command
        .args(["worker", "--token", token])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // SAFETY: runs in the forked child before exec and only makes system
    // calls (setsid, close_range or fcntl); nothing allocates or locks.
    unsafe {
        command.pre_exec(|| {
            rustix::process::setsid()?;
            close_inherited();
            Ok(())
        });
    }
    command
        .spawn()
        .map(|child| child.id())
        .map_err(|e| py::os_error(&e, &exe))
}

/// close_fds: every descriptor above 2 closes on exec (std's own
/// error-report pipe included, which is close-on-exec already).
fn close_inherited() {
    const CLOSE_RANGE_CLOEXEC: libc::c_uint = 1 << 2;
    // SAFETY: close_range and fcntl only change descriptor flags.
    unsafe {
        if libc::syscall(
            libc::SYS_close_range,
            3 as libc::c_uint,
            libc::c_uint::MAX,
            CLOSE_RANGE_CLOEXEC,
        ) == 0
        {
            return;
        }
        let mut limit: libc::rlimit = std::mem::zeroed();
        let top = if libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) == 0 {
            limit.rlim_cur.min(65536) as libc::c_int
        } else {
            1024
        };
        for fd in 3..top {
            libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC);
        }
    }
}

fn read_request() -> Result<Value, String> {
    let mut line = Vec::new();
    let mut byte = [0u8; 1];
    let mut stdin = io::stdin().lock();
    loop {
        match stdin.read(&mut byte) {
            Ok(0) => break,
            Ok(_) => {
                line.push(byte[0]);
                if byte[0] == b'\n' {
                    break;
                }
                if line.len() > REQUEST_LIMIT {
                    return Err("The request is longer than 1 MiB".into());
                }
            }
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e.to_string()),
        }
    }
    let text = std::str::from_utf8(&line).map_err(|e| py::decode_error(&line, &e))?;
    serde_json::from_str(text).map_err(|e| e.to_string())
}

/// A failed action. `state` is the state to show with it when the command
/// changed it (a recovery, a compositor retry) or it holds an error that no
/// reply showed yet, so that problem, or its removal, reaches the user.
pub struct ActionError {
    pub message: String,
    pub state: Option<Value>,
}

impl From<String> for ActionError {
    fn from(message: String) -> Self {
        ActionError {
            message,
            state: None,
        }
    }
}

/// The error parts that the end of a trial leaves (see end_trial).
const ERROR_KEYS: [&str; 3] = ["error", "errorReason", "errorProblems"];

fn cleanup_idle(store: &Store, state: &mut State) -> Result<(), String> {
    // The idle state commits the result first. Cleanup can be resumed after
    // a crash. A changed displacement is left at the reported journal path.
    if !active(state) && (state.contains_key("configReceipt") || state.contains_key("hostReceipt"))
    {
        let saved = SavedFiles::recover(state)?;
        let mut problems: Vec<String> = get(state, "errorProblems")
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s.as_str().map(str::to_owned))
            .collect();
        for (file, key) in [(saved.config, "configStamp"), (saved.host, "settingsStamp")] {
            if let Some(file) = file
                && let Err(e) = file
                    .exchange
                    .cleanup(&file.receipt, get(state, key).as_str().unwrap_or_default())
            {
                file.exchange.report(e, &mut problems);
                state.insert("errorUnseen".into(), true.into());
            }
        }
        if !problems.is_empty() {
            let reason = get(state, "errorReason")
                .as_str()
                .unwrap_or_default()
                .to_owned();
            set_error(state, &reason, &problems);
        }
        state.remove("configReceipt");
        state.remove("hostReceipt");
        store.write(state)?;
    }
    Ok(())
}

fn command(store: &Store, action: &str, request: &Value) -> Result<Value, ActionError> {
    let _lock = store.lock("state.lock")?;
    let mut state = store.read()?;
    let read = state.clone();
    // A recovery's compositor step was this command's try: no retry follows.
    let retry = if recover_dead_trial(store, &mut state)? || active(&state) {
        None
    } else {
        finish_compositor(store, &mut state)?
    };
    cleanup_idle(store, &mut state)?;
    let unseen = state.contains_key("errorUnseen");
    let shown = (state != read || unseen).then(|| Value::Object(shown_state(&state)));
    match act(store, state, action, request, retry) {
        Ok(result) => Ok(result),
        Err(message) => {
            if unseen {
                // The error reply delivers this warning too. Keep any other
                // state changes the command already wrote under this lock.
                let mut current = store.read()?;
                if current.remove("errorUnseen").is_some() {
                    store.write(&mut current)?;
                }
            }
            Err(ActionError {
                message,
                state: shown,
            })
        }
    }
}

/// The state as replies show it.
fn shown_state(state: &State) -> State {
    let mut shown = state.clone();
    for hidden in [
        "configBefore",
        "configAfter",
        "configStamp",
        "configReceipt",
        "hostReceipt",
        "settingsStamp",
        "hostGuard",
        "hostGuardAfter",
        "hostSettingsBefore",
        "hostSettingsAfter",
        "snapshot",
        "monitorStep",
        "gtkEnvironmentBefore",
        "gtkEnvironmentStep",
        "gtkCompositor",
        "errorUnseen",
    ] {
        shown.remove(hidden);
    }
    shown
}

/// The action on `state`, after any recovery and compositor retry
/// (`retry`: the problem of a failed one, shown when the action leaves no
/// error and starts no trial).
fn act(
    store: &Store,
    mut state: State,
    action: &str,
    request: &Value,
    retry: Option<String>,
) -> Result<Value, String> {
    let previous = Value::Object(state.clone());
    // The error that the end of a trial left stays in this reply, whatever
    // the action (Discard clears errors), so the user sees it once.
    let unseen = state
        .remove("errorUnseen")
        .map(|_| ERROR_KEYS.map(|key| state.get(key).cloned()));
    let live = live_monitors()?;
    reconcile(&mut state, &live)?;
    let config = config_path();
    let config_text = read_text(&config);
    let host = config_text
        .as_ref()
        .map_err(Clone::clone)
        .and_then(|text| host_of(text, &live));
    // While Omarchy's saved monitor scales set GDK_SCALE, a value in
    // monitors.lua would not last past the next reload: show theirs and
    // refuse a change (GTK_MANAGED).
    let (current_gtk, gtk_error) = match (&config_text, &host) {
        (Ok(text), Ok(host)) => match gtk_scale_now(text, host, &live) {
            Ok((value, managed)) => (
                Value::from(value),
                if managed {
                    GTK_MANAGED.into()
                } else {
                    String::new()
                },
            ),
            Err(error) => (Value::Null, error),
        },
        (Err(error), _) | (_, Err(error)) => (Value::Null, error.clone()),
    };
    let default_gtk = json!({"base": current_gtk, "value": current_gtk});
    let mut gtk = state
        .get("gtkScale")
        .cloned()
        .unwrap_or(default_gtk.clone());
    let side = |gtk: &Value, key: &str| gtk.get(key).cloned().unwrap_or(Value::Null);
    // Polling follows external edits only while this global setting is clean.
    if !active(&state) && py::eq(&side(&gtk, "base"), &side(&gtk, "value")) {
        gtk = default_gtk.clone();
    }
    state.insert("gtkScale".into(), gtk.clone());
    if ["patch", "discard", "apply", "gtk-scale"].contains(&action) && active(&state) {
        return Err("A display test is already running".into());
    }
    let request_get = |key: &str| request.get(key).cloned().unwrap_or(Value::Null);
    match action {
        "patch" => patch(&mut state, request)?,
        "gtk-scale" => {
            if !gtk_error.is_empty() {
                return Err(gtk_error);
            }
            let value = request_get("value");
            lua::update_gtk_scale(&read_text(&config)?, &value)?;
            let mut gtk = gtk
                .as_object()
                .cloned()
                .ok_or("The state's GTK scale is invalid")?;
            gtk.insert("value".into(), value);
            state.insert("gtkScale".into(), Value::Object(gtk));
            clear_error(&mut state);
        }
        "discard" => {
            state.insert("base".into(), to_value(&live));
            state.insert("draft".into(), to_value(&live));
            clear_error(&mut state);
            state.insert("gtkScale".into(), default_gtk);
        }
        "apply" => {
            let base = monitors(get(&state, "base"), "The state's base")?;
            let draft = monitors(get(&state, "draft"), "The state's draft")?;
            validate(&draft, &live)?;
            let mut edited = Vec::new();
            for (b, d) in base.iter().zip(&draft) {
                let key = id_key(b);
                let actual = live
                    .iter()
                    .rev()
                    .find(|m| id_key(m) == key)
                    .ok_or("Displays changed. Discard the draft and try again")?;
                let mut changed = false;
                for k in EDITABLE {
                    let differs = !py::same(field(b, k)?, field(d, k)?);
                    if differs && !py::same(field(b, k)?, field(actual, k)?) {
                        return Err(
                            "Display settings changed elsewhere. Discard the draft and try again"
                                .into(),
                        );
                    }
                    changed |= differs;
                }
                if changed {
                    edited.push(d.clone());
                }
            }
            let (gtk_base, gtk_value) = (side(&gtk, "base"), side(&gtk, "value"));
            let gtk_changed = !py::eq(&gtk_base, &gtk_value);
            if gtk_changed && (!gtk_error.is_empty() || !py::eq(&current_gtk, &gtk_base)) {
                return Err(if gtk_error.is_empty() {
                    "GTK scale changed elsewhere. Discard the draft and try again".into()
                } else {
                    gtk_error
                });
            }
            if edited.is_empty() && !gtk_changed {
                return Err("No unsaved changes".into());
            }
            if config
                .symlink_metadata()
                .is_ok_and(|m| m.file_type().is_symlink())
            {
                return Err("monitors.lua must be a machine-local file outside Stow".into());
            }
            let config_text = config_text?;
            let config_rev = Revision::read(&config).map_err(|e| e.to_string())?;
            let before = py::universal_newlines(&config_rev.text);
            if config_text != before {
                return Err(CONFIG_CHANGED.into());
            }
            state.insert("configStamp".into(), config_rev.stamp.into());
            if !run(&["hyprctl", "configerrors"])?.is_empty() {
                return Err("Fix Hyprland configuration errors before saving".into());
            }
            let token = token()?;
            // The record of an earlier trial, kept when the worker does not start.
            let earlier = state.get("gtkCompositor").cloned();
            let host = host?;
            let scaled = host.scaled_connectors();
            let mut after = if edited.is_empty() {
                before.clone()
            } else {
                lua::update_config(&before, &edited, &draft, &base, &scaled)?
            };
            // Omarchy's saved choices for the displays this trial saves lose
            // their lines at Keep, or they would win over monitors.lua.
            let host_settings = if edited.is_empty() {
                None
            } else {
                let removed = host.without(&edited)?;
                // Removing a position-only row cannot remove GTK authority.
                if let Some(settings) = &removed
                    && edited
                        .iter()
                        .any(|m| get(m, "name").as_str().is_some_and(|n| scaled.contains(n)))
                {
                    after = keep_managed_gtk(&host, settings, &live, &draft, after)?;
                }
                removed
            };
            state.insert(
                "hostGuard".into(),
                host.guard(host.settings.as_deref()).into(),
            );
            state.insert(
                "hostGuardAfter".into(),
                host.guard(host_settings.as_deref().or(host.settings.as_deref()))
                    .into(),
            );
            set_or_remove(&mut state, "settingsStamp", host.settings_stamp.into());
            for key in ["configReceipt", "hostReceipt", "workerPid"] {
                state.remove(key);
            }
            state.remove("hostSettingsBefore");
            set_or_remove(&mut state, "hostSettingsAfter", host_settings.into());
            if gtk_changed {
                after = lua::update_gtk_scale(&after, &gtk_value)?;
                let session = session_gtk_scale()?;
                // The compositor gets its target at the end of the trial; the
                // record stays until that write succeeded, past the trial's
                // end (see finish_compositor). It replaces an earlier
                // trial's: this trial's end sets the compositor too (unless
                // its worker does not start).
                state.insert(
                    "gtkCompositor".into(),
                    compositor_record(&gtk_base, &session),
                );
                state.insert("gtkEnvironmentBefore".into(), session);
            }
            state.insert("phase".into(), "applying".into());
            state.insert("token".into(), token.clone().into());
            state.insert("snapshot".into(), to_value(&live));
            state.insert("decision".into(), "".into());
            clear_error(&mut state);
            state.insert("configBefore".into(), before.into());
            state.insert("configAfter".into(), after.into());
            state.insert("monitorChanges".into(), (!edited.is_empty()).into());
            if !edited.is_empty() {
                state.insert("monitorStep".into(), "prepared".into());
            }
            store.write(&mut state)?;
            match spawn_worker(&token) {
                Ok(pid) => {
                    state.insert("workerPid".into(), pid.into());
                }
                Err(error) => {
                    state.insert("phase".into(), "idle".into());
                    set_or_remove(&mut state, "gtkCompositor", earlier.unwrap_or(Value::Null));
                    store.write(&mut state)?;
                    return Err(error);
                }
            }
        }
        "keep" | "revert" => {
            if phase(&state) != "testing" || !py::eq(&request_get("token"), get(&state, "token")) {
                return Err("This display test has ended".into());
            }
            state.insert("decision".into(), action.into());
        }
        _ => {}
    }
    // Not while a trial that this action started runs: a GTK trial
    // replaced that record, and the next command after any trial retries.
    if let Some(problem) = retry
        && get(&state, "error").as_str().is_none_or(str::is_empty)
        && !active(&state)
    {
        set_error(&mut state, "", &[problem]);
    }
    if let Some(error) = unseen {
        for (key, value) in ERROR_KEYS.into_iter().zip(error) {
            set_or_remove(&mut state, key, value.unwrap_or(Value::Null));
        }
    }
    if !py::eq(&Value::Object(state.clone()), &previous) {
        store.write(&mut state)?;
    }
    let shown = shown_state(&state);
    let mut gtk = get(&state, "gtkScale")
        .as_object()
        .cloned()
        .ok_or("The state's GTK scale is invalid")?;
    gtk.insert("error".into(), gtk_error.into());
    Ok(json!({
        "ok": true,
        "state": shown,
        "live": to_value(&live),
        "gtkScale": gtk,
        // The shell watches this file instead of polling for trial and draft changes.
        "statePath": store.path.to_string_lossy(),
    }))
}

/// One display action (not the worker): the request (patch, keep, revert,
/// gtk-scale) is one JSON line on standard input.
pub fn run_action(action: &str) -> Result<Value, ActionError> {
    let store = Store::open()?;
    let request = if ["patch", "keep", "revert", "gtk-scale"].contains(&action) {
        read_request()?
    } else {
        json!({})
    };
    command(&store, action, &request)
}

/// The detached trial worker.
pub fn run_worker(token: &str) -> Result<(), String> {
    let store = Store::open()?;
    worker(&store, token)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn monitor(value: Value) -> Monitor {
        value.as_object().cloned().unwrap()
    }

    #[test]
    fn modes_parse_like_the_old_pattern() {
        assert_eq!(
            parse_mode("1920x1080@60.00Hz"),
            Some(("1920", "1080", "60.00"))
        );
        for bad in [
            "1920x1080@60.00",
            "1920x@60Hz",
            "x1080@60Hz",
            "1920x1080@Hz",
            "1920x1080@6a0Hz",
            "1920 x1080@60Hz",
        ] {
            assert_eq!(parse_mode(bad), None, "{bad}");
        }
    }

    #[test]
    fn footprints_are_logical_and_swap_when_rotated() {
        let m = monitor(json!({"width": 2560, "height": 1600, "scale": 1.6, "transform": 1}));
        assert_eq!(footprint(&m).unwrap(), (1000.0, 1600.0));
    }

    #[test]
    fn gtk_reverts_restore_only_what_the_trial_wrote() {
        use GtkRevert::{Leave, Restore, Unproven, Unset};
        let one = json!("1");
        let unset = Value::Null;
        for (step, before, live, expected) in [
            ("written", &one, json!("2"), Restore),
            ("written", &one, json!("3"), Leave),
            ("written", &one, json!("1"), Leave),
            ("written", &unset, json!(""), Leave),
            ("intent", &one, json!("1"), Leave),
            ("intent", &one, json!("2"), Unproven),
            ("intent", &one, json!("3"), Leave),
            ("restoring", &one, json!("2"), Restore),
            ("restoring", &one, json!("1"), Leave),
            ("restoring", &one, json!("3"), Leave),
            ("restoring", &one, json!(""), Leave),
            ("restoring", &unset, Value::Null, Leave),
            ("restoring", &unset, json!(""), Unproven),
            ("emptied", &unset, json!(""), Unset),
            ("emptied", &unset, Value::Null, Leave),
            ("emptied", &unset, json!("2"), Leave),
            ("emptied", &unset, json!("3"), Leave),
            ("", &one, json!("2"), Leave),
            ("legacy", &one, json!("2"), Restore),
            ("legacy", &one, json!("3"), Leave),
            ("legacy", &unset, json!("2"), Restore),
            ("legacy", &unset, json!(""), Unset),
            ("legacy", &one, json!(""), Leave),
            ("legacy", &unset, Value::Null, Leave),
        ] {
            assert_eq!(
                gtk_revert(step, before, "2", &live),
                expected,
                "{step} {before} {live}"
            );
        }
    }

    #[test]
    fn the_compositor_gets_its_configuration_unless_the_session_moved() {
        let configured = json!(1);
        for (session, before, expected) in [
            // The session ends where it was before the trial.
            (json!("3"), json!("3"), json!(1)),
            (json!("2"), json!("2"), json!(1)),
            (Value::Null, Value::Null, json!(1)),
            // Another program (or the unproven trial) left another value.
            (json!("3"), json!("1"), json!("3")),
            (json!("2"), Value::Null, json!("2")),
            // Unset or empty, and not so before.
            (Value::Null, json!("1"), json!(1)),
            (json!(""), json!("1"), json!(1)),
            (json!(""), Value::Null, json!(1)),
        ] {
            assert_eq!(
                compositor_target(&session, &before, &configured),
                expected,
                "{session} {before}"
            );
        }
    }

    #[test]
    fn the_session_value_is_read_only_from_a_list_of_strings() {
        let reply = |data: Value| json!({"type": "as", "data": data}).to_string();
        for (data, expected) in [
            (json!(["HOME=/home/a", "PATH=/usr/bin"]), Value::Null),
            (json!(["GDK_SCALE="]), json!("")),
            (json!(["GDK_SCALE=a=b"]), json!("a=b")),
            (json!(["GDK_SCALE_X=4", "GDK_SCALE=2"]), json!("2")),
            (json!([]), Value::Null),
        ] {
            assert_eq!(
                session_gtk_scale_of(&reply(data.clone())),
                Ok(expected),
                "{data}"
            );
        }
        for rejected in [
            json!({"type": "s", "data": ["GDK_SCALE=2"]}).to_string(),
            json!({"data": ["GDK_SCALE=2"]}).to_string(),
            json!({"type": "as", "data": "GDK_SCALE=2"}).to_string(),
            json!({"type": "as"}).to_string(),
            reply(json!(["HOME=/home/a", 2])),
            reply(json!(["GDK_SCALE=1", "GDK_SCALE=4"])),
            "GDK_SCALE=2".to_owned(),
            "{\"type\": \"as\", \"data\": [".to_owned(),
        ] {
            assert!(session_gtk_scale_of(&rejected).is_err(), "{rejected}");
        }
    }

    #[test]
    fn tokens_are_random_lowercase_hex() {
        let token = token().unwrap();
        assert_eq!(token.len(), 32);
        assert!(
            token
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
            "{token}"
        );
        assert_ne!(token, super::token().unwrap());
    }
}
