//! Bilingual splash page shown while the backend starts, plus helpers that
//! build the JavaScript snippets Rust evaluates to update it.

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
    /// or `LANG`; defaults to English.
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
    OpenBrowser,
    OpenLogs,
}

impl SplashAction {
    #[allow(dead_code)]
    pub fn as_message(self) -> &'static str {
        match self {
            SplashAction::Retry => "retry",
            SplashAction::EnableWsl => "enable_wsl",
            SplashAction::OpenBrowser => "open_browser",
            SplashAction::OpenLogs => "open_logs",
        }
    }

    pub fn parse(message: &str) -> Option<Self> {
        match message.trim() {
            "retry" => Some(SplashAction::Retry),
            "enable_wsl" => Some(SplashAction::EnableWsl),
            "open_browser" => Some(SplashAction::OpenBrowser),
            "open_logs" => Some(SplashAction::OpenLogs),
            _ => None,
        }
    }
}

/// Localised user-facing strings used by the launchers.
pub struct Strings {
    pub lang: &'static str,
    pub title: &'static str,
    pub starting: &'static str,
    pub details: &'static str,
    pub retry: &'static str,
    pub enable_wsl: &'static str,
    pub open_browser: &'static str,
    pub open_logs: &'static str,
}

pub fn strings(locale: Locale) -> Strings {
    match locale {
        Locale::En => Strings {
            lang: "en",
            title: "OpenSciDesk",
            starting: "Starting OpenSciDesk…",
            details: "Technical details",
            retry: "Retry",
            enable_wsl: "Enable WSL2",
            open_browser: "Open in Browser",
            open_logs: "Open Logs",
        },
        Locale::Zh => Strings {
            lang: "zh-CN",
            title: "OpenSciDesk",
            starting: "正在启动 OpenSciDesk…",
            details: "技术详情",
            retry: "重试",
            enable_wsl: "启用 WSL2",
            open_browser: "在浏览器中打开",
            open_logs: "打开日志",
        },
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
    <button data-action="enable_wsl" id="btn-wsl" hidden>{{ENABLE_WSL}}</button>
    <button data-action="open_browser" id="btn-browser" hidden>{{OPEN_BROWSER}}</button>
    <button data-action="open_logs">{{OPEN_LOGS}}</button>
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
  function setPercent(p) {
    if (typeof p === 'number' && isFinite(p)) {
      document.getElementById('fill').style.width = Math.max(3, Math.min(100, p)) + '%';
    }
  }
  window.osdUpdateStatus = function (text, percent) {
    card.classList.remove('error');
    document.getElementById('status').textContent = text;
    setPercent(percent);
  };
  window.osdAppendLog = function (line) {
    var log = document.getElementById('log');
    log.textContent += line + '\n';
    log.scrollTop = log.scrollHeight;
  };
  window.osdShowError = function (title, detail, showWsl, showBrowser) {
    card.classList.add('error');
    document.getElementById('status').textContent = title;
    document.getElementById('error-detail').textContent = detail || '';
    document.getElementById('btn-wsl').hidden = !showWsl;
    document.getElementById('btn-browser').hidden = !showBrowser;
    setPercent(100);
  };
})();
</script>
</body>
</html>
"#;

/// Render the splash page for `locale`.
pub fn splash_html(locale: Locale) -> String {
    let s = strings(locale);
    TEMPLATE
        .replace("{{LANG}}", s.lang)
        .replace("{{TITLE}}", s.title)
        .replace("{{STARTING}}", s.starting)
        .replace("{{RETRY}}", s.retry)
        .replace("{{ENABLE_WSL}}", s.enable_wsl)
        .replace("{{OPEN_BROWSER}}", s.open_browser)
        .replace("{{OPEN_LOGS}}", s.open_logs)
        .replace("{{DETAILS}}", s.details)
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
pub fn show_error_script(title: &str, detail: &str, show_wsl: bool, show_browser: bool) -> String {
    format!(
        "window.osdShowError && window.osdShowError({}, {}, {}, {});",
        js_string(title),
        js_string(detail),
        show_wsl,
        show_browser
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
        assert!(en.contains("Enable WSL2"));
        assert!(en.contains("window.ipc.postMessage"));
        assert!(!en.contains("{{"));
        let zh = splash_html(Locale::Zh);
        assert!(zh.contains("lang=\"zh-CN\""));
        assert!(zh.contains("正在启动"));
        assert!(!zh.contains("{{"));
    }

    #[test]
    fn every_action_has_a_button() {
        let html = splash_html(Locale::En);
        for action in [
            SplashAction::Retry,
            SplashAction::EnableWsl,
            SplashAction::OpenBrowser,
            SplashAction::OpenLogs,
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
        let e = show_error_script("T", "x\u{2028}y", true, false);
        assert!(e.contains("\"T\", \"x\\u2028y\", true, false"));
        assert!(append_log_script("line").contains("osdAppendLog(\"line\")"));
    }
}
