//! Monotonic startup timeline instrumentation.
//!
//! Milestones are recorded relative to the first call (`t0`) and emitted as a
//! single summary line to `desktop.log` once per process.

#[cfg(any(target_os = "windows", target_os = "macos"))]
use crate::logging::Logger;
#[cfg(any(target_os = "windows", target_os = "macos"))]
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::Instant;

struct Trace {
    t0: Instant,
    marks: Mutex<Vec<(&'static str, u64)>>,
}

static TRACE: OnceLock<Trace> = OnceLock::new();
#[cfg(any(target_os = "windows", target_os = "macos"))]
static EMITTED: AtomicBool = AtomicBool::new(false);

fn trace() -> &'static Trace {
    TRACE.get_or_init(|| Trace {
        t0: Instant::now(),
        marks: Mutex::new(vec![("t0", 0)]),
    })
}

/// Start the timeline and record the `t0` milestone. Idempotent.
pub fn init() {
    let tr = trace();
    let mut marks = crate::config::lock_unpoisoned(&tr.marks);
    if !marks.iter().any(|(name, _)| *name == "t0") {
        marks.insert(0, ("t0", 0));
    }
}

/// Record a milestone once. Later calls with the same name are ignored.
pub fn mark(name: &'static str) {
    let tr = trace();
    let elapsed = tr.t0.elapsed().as_millis() as u64;
    let mut marks = crate::config::lock_unpoisoned(&tr.marks);
    if marks.iter().any(|(existing, _)| *existing == name) {
        return;
    }
    let floor = marks.last().map(|(_, ms)| *ms).unwrap_or(0);
    marks.push((name, elapsed.max(floor)));
}

/// Format the recorded milestones as a single summary line.
#[cfg(any(target_os = "windows", target_os = "macos", test))]
pub fn summary() -> String {
    let tr = trace();
    let marks = crate::config::lock_unpoisoned(&tr.marks);
    format_summary(&marks)
}

#[cfg(any(target_os = "windows", target_os = "macos", test))]
fn format_summary(marks: &[(&str, u64)]) -> String {
    let body = marks
        .iter()
        .map(|(name, ms)| format!("{name}={ms}"))
        .collect::<Vec<_>>()
        .join(" ");
    format!("startup: {body}")
}

/// Emit the summary line to `desktop.log` at most once per process.
#[cfg(any(target_os = "windows", target_os = "macos"))]
pub fn flush(logger: &Logger) {
    if EMITTED.swap(true, Ordering::SeqCst) {
        return;
    }
    logger.log(&summary());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summary_formats_milestones_monotonically() {
        let marks = [
            ("t0", 0u64),
            ("window", 42),
            ("splash_ready", 100),
            ("server_ready", 900),
            ("app_ready", 1200),
        ];
        assert_eq!(
            format_summary(&marks),
            "startup: t0=0 window=42 splash_ready=100 server_ready=900 app_ready=1200"
        );
    }

    #[test]
    fn mark_records_once_and_is_monotonic() {
        init();
        mark("window");
        let first = summary();
        let count = first.matches("window=").count();
        assert_eq!(count, 1);
        mark("window");
        let second = summary();
        assert_eq!(second.matches("window=").count(), 1);
        assert!(second.starts_with("startup: t0=0"));
    }
}
