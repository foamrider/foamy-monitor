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

use sha2::{Digest as _, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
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
    let mut fields = line.split('\t');
    let scale = fields.nth(2)?;
    let fourth = fields.next()?;
    let id = fields.next().unwrap_or(fourth);
    (!id.is_empty() && fields.next().is_none()).then(|| (id, lua_number(scale)))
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

const AMBIGUOUS: &str = "A monitor description matches multiple displays; use a unique description";

fn family(identity: &str) -> &str {
    identity
        .rsplit_once(" #")
        .filter(|(_, n)| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
        .map_or(identity, |(base, _)| base)
}

// A resolved identity, or the description whose saved rows cannot be assigned.
type Identities = HashMap<String, Result<String, String>>;

/// monitor-workspaces.lua retains a connector's identity only when its
/// description still matches. Missing assignments among twins cannot prove
/// which saved row the running compositor associated with a physical panel.
pub fn identities(live: &[Monitor], workspaces: Option<&str>, settings: &str) -> Identities {
    let mut descriptions = HashMap::new();
    let mut counts = HashMap::new();
    for m in live {
        let name = m.get("name").and_then(Value::as_str).unwrap_or_default();
        let base = m
            .get("description")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(name);
        descriptions.insert(name, base);
        *counts.entry(base).or_insert(0) += 1;
    }
    // Only a connected connector's workspace record proves which twin
    // holds an identity. The loader retains that assignment across unplug.
    let mut records = HashMap::new();
    let mut claims = HashMap::new();
    let mut duplicates = HashSet::new();
    let mut numbered = HashSet::new();
    for line in workspaces.unwrap_or_default().lines() {
        let mut fields = line.splitn(3, '\t');
        if let (Some(block), Some(name), Some(id)) = (fields.next(), fields.next(), fields.next())
            && !id.is_empty()
            && !block.is_empty()
            && block.bytes().all(|b| b.is_ascii_digit())
        {
            if family(id) != id && counts.contains_key(family(id)) {
                numbered.insert(family(id));
            }
            if let Some(&base) = descriptions.get(name) {
                if id == base || family(id) == base {
                    *claims.entry(id).or_insert(0) += 1;
                }
                if records.insert(name, id).is_some() {
                    duplicates.insert(name);
                }
            }
        }
    }
    for (id, _) in settings.split('\n').filter_map(saved_line) {
        if id != family(id) && counts.contains_key(family(id)) {
            numbered.insert(family(id));
        }
    }
    descriptions
        .into_iter()
        .map(|(name, base)| {
            let record = records
                .get(name)
                .copied()
                .filter(|id| *id == base || family(id) == base);
            let ambiguous = duplicates.contains(name)
                || match record {
                    Some(id) => claims[&id] > 1,
                    None => counts[base] > 1 || numbered.contains(base),
                };
            let id = if ambiguous {
                Err(base.to_owned())
            } else {
                Ok(record.unwrap_or(base).replace(['\t', '\n'], " "))
            };
            (name.to_owned(), id)
        })
        .collect()
}

/// Whether monitors.lua sets the global `omarchy_monitor_panel_settings =
/// false` (a `local` of that name does not reach monitor-settings.lua).
pub fn panel_settings_off(config: &str) -> Result<bool, String> {
    let tokens = lua::code_tokens(config);
    let words: Vec<_> = tokens.iter().map(|t| t.text).collect();
    let ambiguous =
        || "Conditional monitor configuration must be edited in monitors.lua".to_owned();
    let Some(at) = words.iter().position(|w| *w == PANEL_SETTINGS) else {
        if words
            .iter()
            .any(|w| w.contains(PANEL_SETTINGS) || matches!(*w, "_G" | "_ENV" | "rawset"))
        {
            return Err(ambiguous());
        }
        return Ok(false);
    };
    // Accept a single complete, unconditional directive. A table field, a
    // local, a reassignment or a longer expression cannot prove an opt-out.
    let start = if at >= 2 && words[at - 2..at] == ["_G", "."] {
        at - 2
    } else {
        at
    };
    let val = words.get(at + 2);
    if words.get(at + 1) != Some(&"=")
        || !matches!(val, Some(&"false" | &"true"))
        || words.iter().enumerate().any(|(i, w)| {
            (i != at && w.contains(PANEL_SETTINGS))
                || matches!(
                    *w,
                    "if" | "for"
                        | "while"
                        | "repeat"
                        | "function"
                        | "do"
                        | "goto"
                        | "return"
                        | "_ENV"
                        | "rawset"
                )
                || (*w == "_G" && i != start)
        })
    {
        return Err(ambiguous());
    }
    // On either side of the directive accept complete declarative
    // statements only. Newlines alone do not end a Lua assignment.
    let end = at + 3;
    for slice in [&words[..start], &words[end..]] {
        let mut tail = slice;
        while let Some((first, rest)) = tail.split_first() {
            tail = match *first {
                ";" => rest,
                "local" => {
                    let [name, "=", value, remaining @ ..] = rest else {
                        return Err(ambiguous());
                    };
                    if matches!(*name, "_G" | "hl" | "tostring") {
                        return Err(ambiguous());
                    }
                    if value.starts_with(['"', '\'']) {
                        remaining
                    } else {
                        let count = rest[2..]
                            .iter()
                            .take_while(|t| t.bytes().all(|b| b.is_ascii_digit() || b == b'.'))
                            .count();
                        if count == 0 || rest[2..2 + count].concat().parse::<f64>().is_err() {
                            return Err(ambiguous());
                        }
                        &rest[2 + count..]
                    }
                }
                "hl" => {
                    // The stock VRR example is a literal config call. An
                    // expression in its place could change the global flag.
                    if let [
                        ".",
                        "config",
                        "(",
                        "{",
                        "misc",
                        "=",
                        "{",
                        "vrr",
                        "=",
                        "0" | "1" | "2" | "3",
                        "}",
                        "}",
                        ")",
                        remaining @ ..,
                    ] = rest
                    {
                        tail = remaining;
                        continue;
                    }
                    let [".", "monitor" | "env", "(", body @ ..] = rest else {
                        return Err(ambiguous());
                    };
                    let mut depth = 1;
                    let mut end = None;
                    for (i, word) in body.iter().enumerate() {
                        match *word {
                            "(" if i > 0 && body[i - 1] == "tostring" => depth += 1,
                            "(" => return Err(ambiguous()),
                            ")" => {
                                depth -= 1;
                                if depth == 0 {
                                    end = Some(i + 1);
                                    break;
                                }
                            }
                            // A literal table or string can also call a Lua
                            // function without parentheses.
                            word if (word == "{" || word.starts_with(['"', '\'']))
                                && i > 0
                                && !matches!(body[i - 1], "=" | "," | ";" | "{" | "[" | "(") =>
                            {
                                return Err(ambiguous());
                            }
                            _ => (),
                        }
                    }
                    &body[end.ok_or_else(ambiguous)?..]
                }
                _ => return Err(ambiguous()),
            };
        }
    }
    Ok(val == Some(&"false"))
}

/// What Omarchy's monitor files add to monitors.lua on this host.
pub struct Host {
    /// The saved choices; None without the file, or when monitors.lua turns
    /// them off.
    pub settings: Option<String>,
    pub settings_stamp: Option<String>,
    pub loader: bool,
    /// Each connected monitor's identity by connector.
    pub identities: Identities,
    /// `GDK_SCALE` in Omarchy's defaults, None when they set none.
    pub default_gtk: Result<Option<u64>, String>,
}

impl Host {
    pub fn guard(&self, settings: Option<&str>) -> String {
        let mut hash = Sha256::new();
        hash.update(format!(
            "{:?}:{}:{}",
            self.default_gtk,
            self.loader,
            settings.is_some()
        ));
        let sorted: BTreeMap<_, _> = self.identities.iter().collect();
        hash.update(serde_json::to_vec(&sorted).expect("string map serializes"));
        hash.update(settings.unwrap_or_default().as_bytes());
        format!("{:x}", hash.finalize())
    }

    fn scales(&self) -> HashMap<&str, Option<f64>> {
        // The last record wins, including a later record with no scale.
        self.settings
            .as_deref()
            .unwrap_or_default()
            .split('\n')
            .filter_map(saved_line)
            .collect()
    }

    pub fn scaled_connectors(&self) -> HashSet<&str> {
        let saved = self.scales();
        self.identities
            .iter()
            .filter_map(|(name, id)| {
                saved
                    .get(id.as_ref().ok()?.as_str())
                    .copied()
                    .flatten()
                    .map(|_| name.as_str())
            })
            .collect()
    }

    /// The `GDK_SCALE` that monitor-settings.lua sets for `monitors`, when
    /// one of the enabled, unmirrored ones has a saved scale: the lowest
    /// scale among them (saved, else current), rounded, at least 1.
    pub fn managed_gtk_scale(&self, monitors: &[Monitor]) -> Result<Option<u64>, String> {
        let saved = self.scales();
        let scaled_families: HashSet<_> = saved
            .iter()
            .filter(|(_, scale)| scale.is_some())
            .flat_map(|(&id, _)| [id, family(id)])
            .collect();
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
            let own = match self.identities.get(&name) {
                Some(Ok(id)) => saved.get(id.as_str()).copied().flatten(),
                Some(Err(base)) if scaled_families.contains(base.as_str()) => {
                    return Err(AMBIGUOUS.into());
                }
                _ => None,
            };
            chosen |= own.is_some();
            if let Some(scale) = own.or_else(|| monitor.get("scale").and_then(py::number)) {
                lowest = Some(lowest.map_or(scale, |low: f64| low.min(scale)));
            }
        }
        // math.max(1, math.floor(lowest + 0.5)); a scale is positive.
        Ok(lowest
            .filter(|_| chosen)
            .map(|low| (low + 0.5).floor().max(1.0) as u64))
    }

    /// The saved choices without the lines of `monitors` (by connector);
    /// every other line stays as it is. None when nothing would change.
    pub fn without(&self, monitors: &[Monitor]) -> Result<Option<String>, String> {
        let Some(settings) = self.settings.as_deref() else {
            return Ok(None);
        };
        let saved_families: HashSet<_> = settings
            .split('\n')
            .filter_map(saved_line)
            .flat_map(|(id, _)| [id, family(id)])
            .collect();
        let mut gone = HashSet::new();
        for m in monitors {
            match self
                .identities
                .get(&m.get("name").map_or(String::new(), py::to_str))
            {
                Some(Ok(id)) => {
                    gone.insert(id.as_str());
                }
                Some(Err(base)) if saved_families.contains(base.as_str()) => {
                    return Err(AMBIGUOUS.into());
                }
                _ => (),
            }
        }
        let kept: String = settings
            .split_inclusive('\n')
            .filter(|piece| {
                let line = piece.strip_suffix('\n').unwrap_or(piece);
                saved_line(line).is_none_or(|(identity, _)| !gone.contains(identity))
            })
            .collect();
        Ok((kept != settings).then_some(kept))
    }

    /// A copy with other saved choices (for the state after a Keep).
    pub fn with_settings(&self, settings: Option<String>) -> Host {
        Host {
            settings,
            settings_stamp: None,
            loader: self.loader,
            identities: self.identities.clone(),
            default_gtk: self.default_gtk.clone(),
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
            settings_stamp: None,
            loader: true,
            identities: identities
                .iter()
                .map(|(a, b)| ((*a).to_owned(), Ok((*b).to_owned())))
                .collect(),
            default_gtk: Ok(Some(2)),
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
        let found = identities(&live, Some(workspaces), "\t\t1\tDell U2723QE\n");
        assert_eq!(found["DP-1"].as_ref().unwrap(), "Dell U2723QE");
        assert_eq!(found["DP-2"].as_ref().unwrap(), "Dell U2723QE #2");
        assert_eq!(found["HDMI-A-1"].as_ref().unwrap(), "HDMI-A-1");
        assert_eq!(
            identities(&live, None, "")["DP-2"].as_ref().unwrap_err(),
            "Dell U2723QE"
        );
    }

    #[test]
    fn panel_settings_off_needs_the_global_false() {
        assert!(panel_settings_off("omarchy_monitor_panel_settings = false\n").unwrap());
        assert!(panel_settings_off("_G.omarchy_monitor_panel_settings = false").unwrap());
        for on in [
            "",
            "-- omarchy_monitor_panel_settings = false",
            "local omarchy_monitor_panel_settings = false",
            "omarchy_monitor_panel_settings = true",
            "x = omarchy_monitor_panel_settings == false",
        ] {
            assert!(panel_settings_off(on) != Ok(true), "{on}");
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
            host("\t\t1.5\tDell\n", &ids)
                .managed_gtk_scale(&live)
                .unwrap(),
            Some(2)
        );
        assert_eq!(
            host("\t\t1.25\tDell\n", &ids)
                .managed_gtk_scale(&live)
                .unwrap(),
            Some(1)
        );
        // A later line replaces an earlier one; a line without a scale chooses none.
        assert_eq!(
            host("\t\t1.25\tDell\n\t\t\tDell\n", &ids)
                .managed_gtk_scale(&live)
                .unwrap(),
            None
        );
        // Only connected monitors count.
        assert_eq!(
            host("\t\t1\tOther\n", &ids)
                .managed_gtk_scale(&live)
                .unwrap(),
            None
        );
        let mut off = host("\t\t1\tDell\n", &ids);
        off.settings = None;
        assert_eq!(off.managed_gtk_scale(&live).unwrap(), None);
    }

    #[test]
    fn without_removes_only_the_saved_monitors_lines() {
        let ids = [("DP-1", "Dell"), ("DP-2", "LG")];
        let settings = "1920x1080@60\t0x0\t1\t0\tDell\nunparsed line\n\t\t2\tLG\n\t\t1\tDell\n";
        let h = host(settings, &ids);
        let dp1 = [monitor(json!({"name": "DP-1"}))];
        assert_eq!(
            h.without(&dp1).unwrap().as_deref(),
            Some("unparsed line\n\t\t2\tLG\n")
        );
        assert_eq!(
            h.without(&[monitor(json!({"name": "HDMI-A-1"}))]).unwrap(),
            None
        );
    }
}
