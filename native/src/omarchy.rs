//! Omarchy 4.6's own monitor settings, which load after monitors.lua.
//!
//! `default/hypr/monitors.lua` sets Omarchy's defaults before monitors.lua
//! (`GDK_SCALE` 2), and `default/hypr/monitor-settings.lua` applies the
//! choices that Omarchy's display commands saved in
//! `$XDG_STATE_HOME/omarchy/monitors/settings` after it, on every config
//! load and when a monitor arrives. A rule that Keep writes to monitors.lua
//! loses to a saved choice for the same monitor, and while any connected
//! monitor has a saved scale, `GDK_SCALE` follows the lowest monitor scale
//! instead of monitors.lua. `omarchy_monitor_panel_settings = false` in
//! monitors.lua leaves monitors.lua alone in charge.
//!
//! This module reads those files the way the Lua does (it never evaluates
//! them) and removes the saved choices of the monitors a Keep saves, leaving
//! every other line as it is. Omarchy 4.5 has neither file, so nothing here
//! changes its behavior.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;

use serde_json::{Map, Value};

use crate::{lua, py};

type Monitor = Map<String, Value>;

const PANEL_SETTINGS: &str = "omarchy_monitor_panel_settings";

fn state_home() -> PathBuf {
    crate::display::env_path("XDG_STATE_HOME")
        .or_else(|| std::env::home_dir().map(|home| home.join(".local/state")))
        .unwrap_or_else(|| PathBuf::from(".local/state"))
}

/// The saved choices: one line per monitor, written by
/// `omarchy-hyprland-monitor-persist`.
pub fn settings_path() -> PathBuf {
    state_home().join("omarchy/monitors/settings")
}

/// monitor-workspaces.lua's record of each monitor's identity by connector.
pub fn workspaces_path() -> PathBuf {
    state_home().join("omarchy/monitors/workspaces")
}

/// Omarchy's monitor defaults, which load before monitors.lua.
pub fn defaults_path() -> PathBuf {
    crate::display::env_path("OMARCHY_PATH")
        .unwrap_or_else(|| PathBuf::from("/usr/share/omarchy"))
        .join("default/hypr/monitors.lua")
}

/// The identity and scale of one saved line, as monitor-settings.lua's
/// load() matches it: mode, position, scale, transform, identity (older
/// lines lack the transform); the identity is not empty.
fn saved_line(line: &str) -> Option<(&str, Option<f64>)> {
    let fields: Vec<&str> = line.split('\t').collect();
    match fields.as_slice() {
        [_, _, scale, _, identity] | [_, _, scale, identity] if !identity.is_empty() => {
            Some((identity, lua_number(scale)))
        }
        _ => None,
    }
}

/// Lua's tonumber() for the decimal numbers the persist command writes; any
/// other text is no scale, as tonumber() returns nil for it.
fn lua_number(text: &str) -> Option<f64> {
    let text = text.trim_matches(|c: char| c.is_ascii_whitespace());
    let decimal = !text.is_empty()
        && text
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'.' | b'e' | b'E' | b'+' | b'-'));
    decimal
        .then(|| text.parse::<f64>().ok())
        .flatten()
        .filter(|v| v.is_finite())
}

/// Each connected monitor's identity by connector, as
/// `omarchy-hyprland-monitor-identity` resolves it: the third field of the
/// first workspaces line whose second field is the connector, else the
/// description, else the connector; tabs and newlines become spaces. The
/// command runs hyprctl and jq once per monitor, too much for every status
/// poll, so this reads the same file and the outputs already in hand.
pub fn identities(live: &[Monitor], workspaces: Option<&str>) -> HashMap<String, String> {
    let mut found = HashMap::new();
    for monitor in live {
        let name = monitor.get("name").map_or(String::new(), py::to_str);
        let recorded = workspaces.and_then(|text| {
            text.split('\n')
                .map(|line| line.split('\t').collect::<Vec<_>>())
                .find(|fields| fields.get(1) == Some(&name.as_str()))
                .map(|fields| fields.get(2).copied().unwrap_or("").to_owned())
        });
        let description = monitor.get("description").map_or(String::new(), py::to_str);
        let identity = [recorded.unwrap_or_default(), description, name.clone()]
            .into_iter()
            .find(|text| !text.is_empty())
            .unwrap_or_default()
            .replace(['\t', '\n'], " ");
        found.insert(name, identity);
    }
    found
}

/// Whether monitors.lua sets the global `omarchy_monitor_panel_settings =
/// false` (a `local` of that name does not reach monitor-settings.lua).
pub fn panel_settings_off(config: &str) -> bool {
    let tokens = lua::code_tokens(config);
    let texts: Vec<&str> = tokens.iter().map(|t| t.text).collect();
    texts.windows(3).enumerate().any(|(i, w)| {
        let global = match i.checked_sub(1).map(|p| texts[p]) {
            Some("local") => false,
            Some(".") => i >= 2 && texts[i - 2] == "_G",
            _ => true,
        };
        w == [PANEL_SETTINGS, "=", "false"] && global
    })
}

/// What Omarchy's monitor files add to monitors.lua on this host.
pub struct Host {
    /// The saved choices; None without the file, or when monitors.lua turns
    /// them off.
    pub settings: Option<String>,
    /// Each connected monitor's identity by connector.
    pub identities: HashMap<String, String>,
    /// `GDK_SCALE` in Omarchy's defaults, None when they set none.
    pub default_gtk: Option<u64>,
}

impl Host {
    /// The `GDK_SCALE` that monitor-settings.lua sets for `monitors`, when
    /// one of the enabled, unmirrored ones has a saved scale: the lowest
    /// scale among them (saved, else current), rounded, at least 1.
    pub fn managed_gtk_scale(&self, monitors: &[Monitor]) -> Option<u64> {
        let settings = self.settings.as_deref()?;
        // A later line for the same identity replaces an earlier one.
        let mut saved: HashMap<&str, Option<f64>> = HashMap::new();
        for (identity, scale) in settings.split('\n').filter_map(saved_line) {
            saved.insert(identity, scale);
        }
        let mut chosen = false;
        let mut lowest: Option<f64> = None;
        for monitor in monitors {
            let mirrored = monitor
                .get("mirrorOf")
                .is_some_and(|m| !py::to_str(m).is_empty());
            if mirrored || monitor.get("disabled").is_some_and(py::truthy) {
                continue;
            }
            let name = monitor.get("name").map_or(String::new(), py::to_str);
            let own = self
                .identities
                .get(&name)
                .and_then(|identity| saved.get(identity.as_str()).copied().flatten());
            chosen |= own.is_some();
            if let Some(scale) = own.or_else(|| monitor.get("scale").and_then(py::number)) {
                lowest = Some(lowest.map_or(scale, |low: f64| low.min(scale)));
            }
        }
        // math.max(1, math.floor(lowest + 0.5)); a scale is positive.
        lowest
            .filter(|_| chosen)
            .map(|low| (low + 0.5).floor().max(1.0) as u64)
    }

    /// The saved choices without the lines of `monitors` (by connector);
    /// every other line stays as it is. None when nothing would change.
    pub fn without(&self, monitors: &[Monitor]) -> Option<String> {
        let settings = self.settings.as_deref()?;
        let gone: HashSet<&str> = monitors
            .iter()
            .filter_map(|m| {
                self.identities
                    .get(&m.get("name").map_or(String::new(), py::to_str))
            })
            .map(String::as_str)
            .collect();
        let kept: String = settings
            .split_inclusive('\n')
            .filter(|piece| {
                let line = piece.strip_suffix('\n').unwrap_or(piece);
                saved_line(line).is_none_or(|(identity, _)| !gone.contains(identity))
            })
            .collect();
        (kept != settings).then_some(kept)
    }

    /// A copy with other saved choices (for the state after a Keep).
    pub fn with_settings(&self, settings: Option<String>) -> Host {
        Host {
            settings,
            identities: self.identities.clone(),
            default_gtk: self.default_gtk,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn monitor(value: Value) -> Monitor {
        value.as_object().cloned().unwrap()
    }

    fn host(settings: &str, identities: &[(&str, &str)]) -> Host {
        Host {
            settings: Some(settings.to_owned()),
            identities: identities
                .iter()
                .map(|(a, b)| ((*a).to_owned(), (*b).to_owned()))
                .collect(),
            default_gtk: Some(2),
        }
    }

    #[test]
    fn saved_lines_match_the_lua_patterns() {
        assert_eq!(
            saved_line("3840x2160@60\t0x0\t1.5\t1\tDell"),
            Some(("Dell", Some(1.5)))
        );
        assert_eq!(saved_line("\t\t2\tDell"), Some(("Dell", Some(2.0))));
        assert_eq!(saved_line("\t\t\t\tDell"), Some(("Dell", None)));
        for bad in ["", "a\tb\tc", "a\tb\tc\td\t", "a\tb\tc\td\te\tf"] {
            assert_eq!(saved_line(bad), None, "{bad:?}");
        }
        assert_eq!(lua_number("inf"), None);
        assert_eq!(lua_number(" 1.25 "), Some(1.25));
    }

    #[test]
    fn identities_follow_the_identity_command() {
        let live = [
            monitor(json!({"name": "DP-1", "description": "Dell U2723QE"})),
            monitor(json!({"name": "DP-2", "description": "Dell U2723QE"})),
            monitor(json!({"name": "HDMI-A-1", "description": ""})),
        ];
        let workspaces = "1\tDP-1\tDell U2723QE\n2\tDP-2\tDell U2723QE #2\n3\t\tGone\n";
        let found = identities(&live, Some(workspaces));
        assert_eq!(found["DP-1"], "Dell U2723QE");
        assert_eq!(found["DP-2"], "Dell U2723QE #2");
        assert_eq!(found["HDMI-A-1"], "HDMI-A-1");
        assert_eq!(identities(&live, None)["DP-2"], "Dell U2723QE");
    }

    #[test]
    fn panel_settings_off_needs_the_global_false() {
        assert!(panel_settings_off(
            "omarchy_monitor_panel_settings = false\n"
        ));
        assert!(panel_settings_off(
            "_G.omarchy_monitor_panel_settings = false"
        ));
        for on in [
            "",
            "-- omarchy_monitor_panel_settings = false",
            "local omarchy_monitor_panel_settings = false",
            "omarchy_monitor_panel_settings = true",
            "x = omarchy_monitor_panel_settings == false",
        ] {
            assert!(!panel_settings_off(on), "{on}");
        }
    }

    #[test]
    fn the_lowest_scale_sets_gtk_while_one_is_saved() {
        let live = [
            monitor(json!({"name": "eDP-1", "scale": 2.0, "mirrorOf": "", "disabled": false})),
            monitor(json!({"name": "DP-1", "scale": 1.0, "mirrorOf": "", "disabled": false})),
        ];
        let ids = [("eDP-1", "Panel"), ("DP-1", "Dell")];
        // DP-1's saved 1.5 rounds to 2; eDP-1 runs at 2 without a choice.
        assert_eq!(
            host("\t\t1.5\tDell\n", &ids).managed_gtk_scale(&live),
            Some(2)
        );
        assert_eq!(
            host("\t\t1.25\tDell\n", &ids).managed_gtk_scale(&live),
            Some(1)
        );
        // A later line replaces an earlier one; a line without a scale chooses none.
        assert_eq!(
            host("\t\t1.25\tDell\n\t\t\tDell\n", &ids).managed_gtk_scale(&live),
            None
        );
        // Only connected monitors count.
        assert_eq!(host("\t\t1\tOther\n", &ids).managed_gtk_scale(&live), None);
        let mut off = host("\t\t1\tDell\n", &ids);
        off.settings = None;
        assert_eq!(off.managed_gtk_scale(&live), None);
    }

    #[test]
    fn without_removes_only_the_saved_monitors_lines() {
        let ids = [("DP-1", "Dell"), ("DP-2", "LG")];
        let settings = "1920x1080@60\t0x0\t1\t0\tDell\nunparsed line\n\t\t2\tLG\n\t\t1\tDell\n";
        let h = host(settings, &ids);
        let dp1 = [monitor(json!({"name": "DP-1"}))];
        assert_eq!(
            h.without(&dp1).as_deref(),
            Some("unparsed line\n\t\t2\tLG\n")
        );
        assert_eq!(h.without(&[monitor(json!({"name": "HDMI-A-1"}))]), None);
    }
}
