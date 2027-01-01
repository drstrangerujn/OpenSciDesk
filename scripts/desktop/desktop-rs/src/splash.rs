//! Bilingual splash page shown while the backend starts, plus the pure
//! `SplashState` reducer and JavaScript snippets used to update it.

use std::collections::VecDeque;
use std::sync::OnceLock;

/// Maximum number of technical log lines retained for replay.
#[cfg(any(target_os = "windows", test))]
pub const LOG_RING_LIMIT: usize = 200;

/// Splash UI language.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Locale {
    En,
    Zh,
}

impl Locale {
    /// Parse a locale tag such as `zh_CN.UTF-8`, `zh-Hans` or `en_US`.
    pub fn from_tag(tag: &str) -> Self {
        if tag.trim().to_ascii_lowercase().starts_with("zh") {
            Locale::Zh
        } else {
            Locale::En
        }
    }

    /// Detect the locale from `OPENSCIDESK_LOCALE`, `LC_ALL`, `LC_MESSAGES`
    /// or `LANG`; defaults to English. The splash page also re-detects from
    /// `navigator.language` at runtime.
    #[cfg(any(target_os = "windows", target_os = "macos"))]
    pub fn detect() -> Self {
        crate::config::env_first(&["OPENSCIDESK_LOCALE", "LC_ALL", "LC_MESSAGES", "LANG"])
            .map(|tag| Self::from_tag(&tag))
            .unwrap_or(Locale::En)
    }
}

/// Button actions the splash page posts through `window.ipc.postMessage`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SplashAction {
    Retry,
    EnableWsl,
    RestartWsl,
    MigrateStart,
    MigrateSkip,
    OpenBrowser,
    OpenLogs,
    CopyDiagnostics,
}

impl SplashAction {
    #[cfg(test)]
    pub fn as_message(self) -> &'static str {
        match self {
            SplashAction::Retry => "retry",
            SplashAction::EnableWsl => "enable_wsl",
            SplashAction::RestartWsl => "restart_wsl",
            SplashAction::MigrateStart => "migrate_start",
            SplashAction::MigrateSkip => "migrate_skip",
            SplashAction::OpenBrowser => "open_browser",
            SplashAction::OpenLogs => "open_logs",
            SplashAction::CopyDiagnostics => "copy_diagnostics",
        }
    }

    pub fn parse(message: &str) -> Option<Self> {
        match message.trim() {
            "retry" => Some(SplashAction::Retry),
            "enable_wsl" => Some(SplashAction::EnableWsl),
            "restart_wsl" => Some(SplashAction::RestartWsl),
            "migrate_start" => Some(SplashAction::MigrateStart),
            "migrate_skip" => Some(SplashAction::MigrateSkip),
            "open_browser" => Some(SplashAction::OpenBrowser),
            "open_logs" => Some(SplashAction::OpenLogs),
            "copy_diagnostics" => Some(SplashAction::CopyDiagnostics),
            _ => None,
        }
    }
}

/// Localised user-facing strings used by the launchers.
pub struct Strings {
    pub lang: &'static str,
    pub title: &'static str,
    pub starting: &'static str,
    pub recovering: &'static str,
    pub details: &'static str,
    pub retry: &'static str,
    pub enable_wsl: &'static str,
    pub restart_wsl: &'static str,
    pub migrate_start: &'static str,
    pub migrate_skip: &'static str,
    pub open_browser: &'static str,
    pub open_logs: &'static str,
    pub copy_diagnostics: &'static str,
}

pub fn strings(locale: Locale) -> Strings {
    match locale {
        Locale::En => Strings {
            lang: "en",
            title: "OpenSciDesk",
            starting: "Starting OpenSciDesk…",
            recovering: "Recovering previous workspace…",
            details: "Technical details",
            retry: "Retry",
            enable_wsl: "Enable WSL2",
            restart_wsl: "Restart WSL",
            migrate_start: "Migrate Data",
            migrate_skip: "Start Fresh",
            open_browser: "Open in Browser",
            open_logs: "Open Logs",
            copy_diagnostics: "Copy Diagnostics",
        },
        Locale::Zh => Strings {
            lang: "zh-CN",
            title: "OpenSciDesk",
            starting: "正在启动 OpenSciDesk…",
            recovering: "正在恢复工作区…",
            details: "技术详情",
            retry: "重试",
            enable_wsl: "启用 WSL2",
            restart_wsl: "重启 WSL",
            migrate_start: "迁移旧数据",
            migrate_skip: "全新开始",
            open_browser: "在浏览器中打开",
            open_logs: "打开日志",
            copy_diagnostics: "复制诊断信息",
        },
    }
}

/// Error state rendered by the splash page.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplashError {
    pub title: String,
    pub detail: String,
    pub show_wsl: bool,
    pub show_browser: bool,
    pub show_restart_wsl: bool,
    pub show_migrate: bool,
}

/// Pure reducer holding everything the splash page needs. Updates can arrive
/// before the page script has loaded; [`SplashState::replay_script`] then
/// replays the full state once the page reports `splash_ready`.
#[derive(Debug, Clone)]
pub struct SplashState {
    pub status: String,
    pub pct: u8,
    pub log: VecDeque<String>,
    pub error: Option<SplashError>,
}

impl SplashState {
    pub fn new(locale: Locale) -> Self {
        Self {
            status: strings(locale).starting.to_string(),
            pct: 3,
            log: VecDeque::new(),
            error: None,
        }
    }

    pub fn set_status(&mut self, text: impl Into<String>, pct: u8) {
        self.status = text.into();
        self.pct = pct.min(100);
        self.error = None;
    }

    #[cfg(any(target_os = "windows", test))]
    pub fn push_log(&mut self, line: impl Into<String>) {
        if self.log.len() >= LOG_RING_LIMIT {
            self.log.pop_front();
        }
        self.log.push_back(line.into());
    }

    pub fn fail(&mut self, error: SplashError) {
        self.error = Some(error);
        self.pct = 100;
    }

    /// Combined script that brings a freshly loaded splash page up to date.
    /// Technical log lines are batched into a single JS call.
    pub fn replay_script(&self) -> String {
        let mut parts = Vec::with_capacity(3);
        parts.push(update_status_script(&self.status, self.pct));
        if !self.log.is_empty() {
            let joined = self.log.iter().map(String::as_str).collect::<Vec<_>>().join("\n");
            parts.push(append_log_script(&joined));
        }
        if let Some(error) = &self.error {
            parts.push(show_error_script(
                &error.title,
                &error.detail,
                error.show_wsl,
                error.show_browser,
                error.show_restart_wsl,
                error.show_migrate,
            ));
        }
        parts.join("\n")
    }
}

const TEMPLATE: &str = r#"<!doctype html>
<html lang="{{LANG}}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>{{TITLE}}</title>
<style>
  :root { color-scheme: light dark; --bg:#f5f6f8; --card:#ffffff; --fg:#1f2328; --muted:#656d76; --line:#d8dee4; --accent:#2f6feb; --danger:#cf222e; }
  @media (prefers-color-scheme: dark) { :root { --bg:#16181d; --card:#1f232a; --fg:#e6edf3; --muted:#8d96a0; --line:#30363d; --accent:#4c8dff; --danger:#ff7b72; } }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { display: flex; align-items: center; justify-content: center; background: var(--bg); color: var(--fg);
         font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", Roboto, "Helvetica Neue", Arial, sans-serif; }
  .card { width: min(460px, calc(100vw - 48px)); background: var(--card); border: 1px solid var(--line); border-radius: 12px;
          padding: 28px 28px 22px; box-shadow: 0 8px 24px rgba(0,0,0,.06); }
  h1 { font-size: 18px; font-weight: 600; margin: 0 0 16px; letter-spacing: .2px; }
  .bar { height: 4px; border-radius: 2px; background: var(--line); overflow: hidden; }
  .fill { height: 100%; width: 3%; background: var(--accent); transition: width .35s ease; }
  #status { margin: 12px 0 0; color: var(--muted); min-height: 21px; overflow-wrap: anywhere; }
  .error #status { color: var(--danger); }
  .error .fill { background: var(--danger); }
  #error-detail { display: none; margin: 8px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }
  .error #error-detail { display: block; }
  .actions { display: none; flex-wrap: wrap; gap: 8px; margin-top: 18px; }
  .error .actions { display: flex; }
  button { font: inherit; padding: 6px 14px; border-radius: 6px; border: 1px solid var(--line); background: transparent; color: var(--fg); cursor: pointer; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button:hover { filter: brightness(1.08); }
  button[hidden] { display: none; }
  details { margin-top: 16px; color: var(--muted); }
  summary { cursor: pointer; user-select: none; }
  #log { margin: 8px 0 0; max-height: 180px; overflow: auto; padding: 8px 10px; border: 1px solid var(--line); border-radius: 6px;
         font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
</head>
<body>
<main class="card" id="card">
  <h1 id="title">{{TITLE}}</h1>
  <div class="bar"><div class="fill" id="fill"></div></div>
  <p id="status" role="status" aria-live="polite">{{STARTING}}</p>
  <p id="error-detail"></p>
  <div class="actions">
    <button class="primary" data-action="retry">{{RETRY}}</button>
    <button class="primary" data-action="migrate_start" id="btn-migrate-start" hidden>{{MIGRATE_START}}</button>
    <button data-action="migrate_skip" id="btn-migrate-skip" hidden>{{MIGRATE_SKIP}}</button>
    <button data-action="enable_wsl" id="btn-wsl" hidden>{{ENABLE_WSL}}</button>
    <button data-action="restart_wsl" id="btn-restart-wsl" hidden>{{RESTART_WSL}}</button>
    <button data-action="open_browser" id="btn-browser" hidden>{{OPEN_BROWSER}}</button>
    <button data-action="open_logs">{{OPEN_LOGS}}</button>
    <button data-action="copy_diagnostics">{{COPY_DIAGNOSTICS}}</button>
  </div>
  <details id="details"><summary>{{DETAILS}}</summary><pre id="log"></pre></details>
</main>
<script>
(function () {
  var card = document.getElementById('card');
  function post(msg) { try { window.ipc.postMessage(msg); } catch (e) {} }
  document.querySelectorAll('button[data-action]').forEach(function (b) {
    b.addEventListener('click', function () { post(b.getAttribute('data-action')); });
  });
  var ACTIVE_LOCALE = "{{LOCALE_KEY}}";
  var I18N = {{I18N_JSON}};
  function applyLocale() {
    var t = ACTIVE_LOCALE === 'zh' ? I18N.zh : I18N.en;
    document.documentElement.lang = t.lang;
    document.title = t.title;
    document.getElementById('title').textContent = t.title;
    var statusEl = document.getElementById('status');
    if (!statusEl.getAttribute('data-updated')) statusEl.textContent = t.starting;
    document.querySelector('[data-action="retry"]').textContent = t.retry;
    document.getElementById('btn-migrate-start').textContent = t.migrate_start;
    document.getElementById('btn-migrate-skip').textContent = t.migrate_skip;
    document.getElementById('btn-wsl').textContent = t.enable_wsl;
    document.getElementById('btn-restart-wsl').textContent = t.restart_wsl;
    document.getElementById('btn-browser').textContent = t.open_browser;
    document.querySelector('[data-action="open_logs"]').textContent = t.open_logs;
    document.querySelector('[data-action="copy_diagnostics"]').textContent = t.copy_diagnostics;
    document.getElementById('details').querySelector('summary').textContent = t.details;
  }
  applyLocale();
  function setPercent(p) {
    if (typeof p === 'number' && isFinite(p)) {
      document.getElementById('fill').style.width = Math.max(3, Math.min(100, p)) + '%';
    }
  }
  window.osdUpdateStatus = function (text, percent) {
    card.classList.remove('error');
    var statusEl = document.getElementById('status');
    statusEl.textContent = text;
    statusEl.setAttribute('data-updated', '1');
    setPercent(percent);
  };
  window.osdAppendLog = function (line) {
    var log = document.getElementById('log');
    log.textContent += line + '\n';
    log.scrollTop = log.scrollHeight;
  };
  window.osdShowError = function (title, detail, showWsl, showBrowser, showRestartWsl, showMigrate) {
    card.classList.add('error');
    document.getElementById('status').textContent = title;
    document.getElementById('status').setAttribute('data-updated', '1');
    document.getElementById('error-detail').textContent = detail || '';
    document.getElementById('btn-wsl').hidden = !showWsl;
    document.getElementById('btn-restart-wsl').hidden = !showRestartWsl;
    document.getElementById('btn-browser').hidden = !showBrowser;
    document.getElementById('btn-migrate-start').hidden = !showMigrate;
    document.getElementById('btn-migrate-skip').hidden = !showMigrate;
    setPercent(100);
  };
  var readySent = false;
  function notifyReady() {
    if (readySent) return;
    readySent = true;
    post('splash_ready');
  }
  requestAnimationFrame(function () {
    requestAnimationFrame(notifyReady);
  });
  setTimeout(notifyReady, 50);
})();
</script>
</body>
</html>
"#;

fn i18n_json() -> String {
    let table = |locale: Locale| {
        let s = strings(locale);
        serde_json::json!({
            "lang": s.lang,
            "title": s.title,
            "starting": s.starting,
            "recovering": s.recovering,
            "details": s.details,
            "retry": s.retry,
            "enable_wsl": s.enable_wsl,
            "restart_wsl": s.restart_wsl,
            "migrate_start": s.migrate_start,
            "migrate_skip": s.migrate_skip,
            "open_browser": s.open_browser,
            "open_logs": s.open_logs,
            "copy_diagnostics": s.copy_diagnostics,
        })
    };
    let value = serde_json::json!({"en": table(Locale::En), "zh": table(Locale::Zh)});
    serde_json::to_string(&value)
        .unwrap_or_else(|_| "{}".to_string())
        .replace('<', "\\u003c")
        .replace('\u{2028}', "\\u2028")
        .replace('\u{2029}', "\\u2029")
}

/// Render (and cache) the splash page for `locale`.
pub fn splash_html(locale: Locale) -> &'static str {
    static EN_HTML: OnceLock<String> = OnceLock::new();
    static ZH_HTML: OnceLock<String> = OnceLock::new();
    let render = |loc: Locale| {
        let s = strings(loc);
        let locale_key = match loc {
            Locale::En => "en",
            Locale::Zh => "zh",
        };
        TEMPLATE
            .replace("{{LANG}}", s.lang)
            .replace("{{TITLE}}", s.title)
            .replace("{{STARTING}}", s.starting)
            .replace("{{RETRY}}", s.retry)
            .replace("{{MIGRATE_START}}", s.migrate_start)
            .replace("{{MIGRATE_SKIP}}", s.migrate_skip)
            .replace("{{ENABLE_WSL}}", s.enable_wsl)
            .replace("{{RESTART_WSL}}", s.restart_wsl)
            .replace("{{OPEN_BROWSER}}", s.open_browser)
            .replace("{{OPEN_LOGS}}", s.open_logs)
            .replace("{{COPY_DIAGNOSTICS}}", s.copy_diagnostics)
            .replace("{{DETAILS}}", s.details)
            .replace("{{LOCALE_KEY}}", locale_key)
            .replace("{{I18N_JSON}}", &i18n_json())
    };
    match locale {
        Locale::En => EN_HTML.get_or_init(|| render(Locale::En)).as_str(),
        Locale::Zh => ZH_HTML.get_or_init(|| render(Locale::Zh)).as_str(),
    }
}

fn js_string(text: &str) -> String {
    // serde_json escapes quotes, backslashes and control characters; also
    // escape `<` and U+2028/2029 so the literal is safe in any JS context.
    serde_json::to_string(text)
        .unwrap_or_else(|_| "\"\"".to_string())
        .replace('<', "\\u003c")
        .replace('\u{2028}', "\\u2028")
        .replace('\u{2029}', "\\u2029")
}

/// Script that updates the status line and progress bar.
pub fn update_status_script(text: &str, percent: u8) -> String {
    format!(
        "window.osdUpdateStatus && window.osdUpdateStatus({}, {});",
        js_string(text),
        percent.min(100)
    )
}

/// Script that appends one line to the technical log.
pub fn append_log_script(line: &str) -> String {
    format!(
        "window.osdAppendLog && window.osdAppendLog({});",
        js_string(line)
    )
}

/// Script that switches the splash into its error state.
pub fn show_error_script(
    title: &str,
    detail: &str,
    show_wsl: bool,
    show_browser: bool,
    show_restart_wsl: bool,
    show_migrate: bool,
) -> String {
    format!(
        "window.osdShowError && window.osdShowError({}, {}, {}, {}, {}, {});",
        js_string(title),
        js_string(detail),
        show_wsl,
        show_browser,
        show_restart_wsl,
        show_migrate
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_both_locales_without_placeholders() {
        let en = splash_html(Locale::En);
        assert!(en.contains("lang=\"en\""));
        assert!(en.contains("Starting OpenSciDesk"));
        assert!(en.contains("Recovering previous workspace"));
        assert!(en.contains("Enable WSL2"));
        assert!(en.contains("window.ipc.postMessage"));
        assert!(en.contains("ACTIVE_LOCALE = \"en\""));
        assert!(!en.contains("navigator.language"));
        assert!(en.contains("splash_ready"));
        assert!(!en.contains("{{"));
        let zh = splash_html(Locale::Zh);
        assert!(zh.contains("lang=\"zh-CN\""));
        assert!(zh.contains("正在启动"));
        assert!(zh.contains("正在恢复工作区"));
        assert!(zh.contains("ACTIVE_LOCALE = \"zh\""));
        assert!(!zh.contains("{{"));
    }

    #[test]
    fn every_action_has_a_button() {
        let html = splash_html(Locale::En);
        for action in [
            SplashAction::Retry,
            SplashAction::EnableWsl,
            SplashAction::RestartWsl,
            SplashAction::MigrateStart,
            SplashAction::MigrateSkip,
            SplashAction::OpenBrowser,
            SplashAction::OpenLogs,
            SplashAction::CopyDiagnostics,
        ] {
            assert!(html.contains(&format!("data-action=\"{}\"", action.as_message())));
            assert_eq!(SplashAction::parse(action.as_message()), Some(action));
        }
        assert_eq!(SplashAction::parse("rm -rf"), None);
    }

    #[test]
    fn locale_detection_from_tags() {
        assert_eq!(Locale::from_tag("zh_CN.UTF-8"), Locale::Zh);
        assert_eq!(Locale::from_tag("ZH-Hans"), Locale::Zh);
        assert_eq!(Locale::from_tag("en_US.UTF-8"), Locale::En);
        assert_eq!(Locale::from_tag(""), Locale::En);
    }

    #[test]
    fn scripts_escape_untrusted_text() {
        let s = update_status_script("a\"b</script>\n", 250);
        assert_eq!(
            s,
            "window.osdUpdateStatus && window.osdUpdateStatus(\"a\\\"b\\u003c/script>\\n\", 100);"
        );
        let e = show_error_script("T", "x\u{2028}y", true, false, true, true);
        assert!(e.contains("\"T\", \"x\\u2028y\", true, false, true, true"));
        assert!(append_log_script("line").contains("osdAppendLog(\"line\")"));
    }

    #[test]
    fn splash_state_replays_error_and_last_status() {
        let mut state = SplashState::new(Locale::En);
        state.set_status("Starting OpenSciDesk server…", 30);
        for i in 0..250 {
            state.push_log(format!("line {i}"));
        }
        assert_eq!(state.log.len(), LOG_RING_LIMIT);
        assert_eq!(state.log.front().map(String::as_str), Some("line 50"));
        assert_eq!(state.log.back().map(String::as_str), Some("line 249"));
        state.fail(SplashError {
            title: "Could not start".into(),
            detail: "missing runtime".into(),
            show_wsl: false,
            show_browser: true,
            show_restart_wsl: false,
            show_migrate: false,
        });
        let script = state.replay_script();
        assert!(script.contains("Starting OpenSciDesk server"));
        assert!(script.contains("Could not start"));
        assert!(script.contains("missing runtime"));
        assert!(script.contains("line 249"));
        assert!(!script.contains("line 0\\n"));
        assert_eq!(script.matches("osdAppendLog").count(), 2);
        assert_eq!(state.pct, 100);
        assert_eq!(script.lines().count(), 3);
    }
}
