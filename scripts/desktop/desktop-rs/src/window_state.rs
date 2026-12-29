//! Window geometry and zoom persistence (`<data_dir>/window-state.json`).

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

/// Physical monitor rectangle.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MonitorRect {
    pub x: i32,
    pub y: i32,
    pub w: u32,
    pub h: u32,
}

fn default_zoom() -> f64 {
    1.0
}

fn default_one() -> u32 {
    1
}

/// Persisted window state.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SavedWindowState {
    pub x: i32,
    pub y: i32,
    #[serde(default = "default_one")]
    pub w: u32,
    #[serde(default = "default_one")]
    pub h: u32,
    #[serde(default)]
    pub maximized: bool,
    #[serde(default = "default_zoom")]
    pub zoom: f64,
}

impl Default for SavedWindowState {
    fn default() -> Self {
        Self {
            x: 0,
            y: 0,
            w: 1360,
            h: 880,
            maximized: false,
            zoom: 1.0,
        }
    }
}

/// Path of the persisted window state file.
pub fn window_state_path(data_dir: &Path) -> PathBuf {
    data_dir.join("window-state.json")
}

/// Load the saved state, returning `None` when missing or malformed.
pub fn load(data_dir: &Path) -> Option<SavedWindowState> {
    let text = std::fs::read_to_string(window_state_path(data_dir)).ok()?;
    let mut state: SavedWindowState = serde_json::from_str(&text).ok()?;
    if !state.zoom.is_finite() || state.zoom <= 0.0 {
        state.zoom = 1.0;
    }
    Some(state)
}

/// Persist the state (best effort).
pub fn save(data_dir: &Path, state: &SavedWindowState) -> bool {
    let path = window_state_path(data_dir);
    let Ok(mut json) = serde_json::to_string_pretty(state) else {
        return false;
    };
    json.push('\n');
    crate::config::write_file_atomic(&path, json.as_bytes()).is_ok()
}

fn intersection_area(saved: &SavedWindowState, monitor: MonitorRect) -> u64 {
    let x1 = i64::from(saved.x);
    let y1 = i64::from(saved.y);
    let x2 = x1 + i64::from(saved.w);
    let y2 = y1 + i64::from(saved.h);
    let mx1 = i64::from(monitor.x);
    let my1 = i64::from(monitor.y);
    let mx2 = mx1 + i64::from(monitor.w);
    let my2 = my1 + i64::from(monitor.h);
    let dx = (x2.min(mx2) - x1.max(mx1)).max(0) as u64;
    let dy = (y2.min(my2) - y1.max(my1)).max(0) as u64;
    dx * dy
}

fn contains_point(monitor: MonitorRect, x: i64, y: i64) -> bool {
    x >= i64::from(monitor.x)
        && x < i64::from(monitor.x) + i64::from(monitor.w)
        && y >= i64::from(monitor.y)
        && y < i64::from(monitor.y) + i64::from(monitor.h)
}

/// What to save for a window that measures `current`, given the last saved
/// state `normal`.
///
/// A maximized window measures the whole screen. Saving that made
/// "restore down" after the next start return to a window of screen size, so
/// the previous size is kept. Its position is kept as well unless the window
/// was maximized on another monitor, which has to stay the one it opens on.
pub fn keep_normal_size(current: SavedWindowState, normal: &SavedWindowState) -> SavedWindowState {
    if !current.maximized {
        return current;
    }
    let screen = MonitorRect {
        x: current.x,
        y: current.y,
        w: current.w,
        h: current.h,
    };
    let center_x = i64::from(normal.x) + i64::from(normal.w) / 2;
    let center_y = i64::from(normal.y) + i64::from(normal.h) / 2;
    let (x, y) = if contains_point(screen, center_x, center_y) {
        (normal.x, normal.y)
    } else {
        (current.x, current.y)
    };
    SavedWindowState {
        x,
        y,
        w: normal.w,
        h: normal.h,
        ..current
    }
}

/// Clamp a saved geometry to the currently connected monitors so a window on
/// a disconnected display is moved back on-screen. Negative monitor origins
/// (monitors left of the primary) are preserved.
pub fn clamp_to_monitors(saved: &SavedWindowState, monitors: &[MonitorRect]) -> SavedWindowState {
    let mut state = *saved;
    if monitors.is_empty() {
        state.w = state.w.max(1);
        state.h = state.h.max(1);
        if !state.zoom.is_finite() || state.zoom <= 0.0 {
            state.zoom = 1.0;
        }
        return state;
    }
    let center_x = i64::from(saved.x) + i64::from(saved.w) / 2;
    let center_y = i64::from(saved.y) + i64::from(saved.h) / 2;
    let chosen = monitors
        .iter()
        .copied()
        .max_by_key(|m| intersection_area(saved, *m))
        .filter(|m| intersection_area(saved, *m) > 0)
        .or_else(|| {
            monitors
                .iter()
                .copied()
                .find(|m| contains_point(*m, center_x, center_y))
        })
        .unwrap_or(monitors[0]);

    const MIN_W: u32 = 480;
    const MIN_H: u32 = 320;
    let max_w = chosen.w.max(1);
    let max_h = chosen.h.max(1);
    state.w = saved.w.max(MIN_W.min(max_w)).min(max_w);
    state.h = saved.h.max(MIN_H.min(max_h)).min(max_h);

    let min_x = i64::from(chosen.x);
    let max_x = i64::from(chosen.x) + i64::from(chosen.w) - i64::from(state.w);
    let min_y = i64::from(chosen.y);
    let max_y = i64::from(chosen.y) + i64::from(chosen.h) - i64::from(state.h);
    state.x = (i64::from(saved.x).clamp(min_x, max_x.max(min_x))) as i32;
    state.y = (i64::from(saved.y).clamp(min_y, max_y.max(min_y))) as i32;
    if !state.zoom.is_finite() || state.zoom <= 0.0 {
        state.zoom = 1.0;
    }
    state.zoom = state.zoom.clamp(0.5, 3.0);
    state
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::test_support::TempDir;

    fn state(x: i32, y: i32, w: u32, h: u32, maximized: bool) -> SavedWindowState {
        SavedWindowState {
            x,
            y,
            w,
            h,
            maximized,
            zoom: 1.25,
        }
    }

    #[test]
    fn maximizing_keeps_the_size_to_restore() {
        let normal = state(200, 100, 1360, 880, false);
        let maximized = keep_normal_size(state(-8, -8, 1936, 1056, true), &normal);
        assert_eq!(maximized, state(200, 100, 1360, 880, true));
        // Saved again while still maximized: nothing drifts.
        assert_eq!(
            keep_normal_size(state(-8, -8, 1936, 1056, true), &maximized),
            maximized
        );
        // Restored and resized: the new size counts.
        let resized = state(50, 60, 1000, 700, false);
        assert_eq!(keep_normal_size(resized, &maximized), resized);
    }

    #[test]
    fn maximizing_on_another_monitor_stays_on_it() {
        let normal = state(200, 100, 1360, 880, false);
        let maximized = keep_normal_size(state(1920, 0, 2560, 1440, true), &normal);
        assert_eq!(maximized, state(1920, 0, 1360, 880, true));
        let monitors = [
            MonitorRect { x: 0, y: 0, w: 1920, h: 1080 },
            MonitorRect { x: 1920, y: 0, w: 2560, h: 1440 },
        ];
        assert_eq!(clamp_to_monitors(&maximized, &monitors), maximized);
    }

    #[test]
    fn window_state_roundtrip_and_clamp_offscreen() {
        let tmp = TempDir::new("wstate");
        let saved = SavedWindowState {
            x: 120,
            y: 80,
            w: 1200,
            h: 800,
            maximized: true,
            zoom: 1.25,
        };
        assert!(save(tmp.path(), &saved));
        assert_eq!(load(tmp.path()), Some(saved));

        let monitors = [
            MonitorRect { x: 0, y: 0, w: 1920, h: 1080 },
            MonitorRect { x: -2560, y: 0, w: 2560, h: 1440 },
        ];
        // Disconnected monitor position is clamped onto a connected one.
        let off = SavedWindowState { x: 5000, y: 4000, w: 1200, h: 800, ..saved };
        let clamped = clamp_to_monitors(&off, &monitors);
        assert!(clamped.x >= 0 && clamped.x + clamped.w as i32 <= 1920);
        assert!(clamped.y >= 0 && clamped.y + clamped.h as i32 <= 1080);

        // Negative coordinates on a left-side monitor stay negative.
        let left = SavedWindowState { x: -1800, y: 100, w: 1000, h: 700, ..saved };
        let clamped = clamp_to_monitors(&left, &monitors);
        assert_eq!(clamped.x, -1800);
        assert!(clamped.x >= -2560 && clamped.x + clamped.w as i32 <= 0);

        // Oversized (HiDPI-scaled) geometry shrinks to fit the monitor.
        let huge = SavedWindowState { x: 0, y: 0, w: 5000, h: 3000, ..saved };
        let clamped = clamp_to_monitors(&huge, &monitors);
        assert_eq!(clamped.w, 1920);
        assert_eq!(clamped.h, 1080);
        assert_eq!(clamped.zoom, 1.25);

        // Corrupted tiny geometry expands to minimum usable bounds.
        let tiny = SavedWindowState { x: 0, y: 0, w: 160, h: 28, ..saved };
        let clamped = clamp_to_monitors(&tiny, &monitors);
        assert_eq!(clamped.w, 480);
        assert_eq!(clamped.h, 320);
    }
}
