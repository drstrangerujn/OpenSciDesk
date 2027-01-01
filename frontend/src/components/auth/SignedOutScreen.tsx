import { useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";

type DesktopIpcWindow = {
  ipc?: {
    postMessage?: (message: string) => void;
  };
};

export function hasDesktopIpc(win?: unknown): boolean {
  const target = (win ?? (typeof window !== "undefined" ? window : undefined)) as
    | DesktopIpcWindow
    | undefined;
  return typeof target?.ipc?.postMessage === "function";
}

export function requestDesktopRelogin(win?: unknown): boolean {
  const target = (win ?? (typeof window !== "undefined" ? window : undefined)) as
    | DesktopIpcWindow
    | undefined;
  if (typeof target?.ipc?.postMessage !== "function") return false;
  target.ipc.postMessage("relogin");
  return true;
}

export interface SignedOutScreenProps {
  onRetry?: () => void;
  desktopIpc?: boolean;
  reason?: "signed_out" | "error";
  errorMessage?: string;
}

export function SignedOutScreen({
  onRetry,
  desktopIpc,
  reason = "signed_out",
  errorMessage,
}: SignedOutScreenProps) {
  const [relogging, setRelogging] = useState(false);
  const isZh = LANG === "zh";
  const inDesktop = desktopIpc ?? hasDesktopIpc();

  const title =
    reason === "error"
      ? isZh
        ? "无法连接到 OpenSciDesk 服务"
        : "Cannot reach OpenSciDesk server"
      : isZh
        ? "会话已退出或已过期"
        : "Session signed out";

  const body =
    reason === "error"
      ? errorMessage ||
        (isZh
          ? "请确认本地服务正在运行，然后重试。"
          : "Check that the local server is running, then try again.")
      : inDesktop
        ? isZh
          ? "当前桌面会话凭据已失效。点击下方按钮重新建立本地会话。"
          : "Your desktop session has expired. Click below to sign in again."
        : isZh
          ? "请在终端运行以下命令获取新的本地访问链接："
          : "Run the following command in your terminal to open a fresh launch URL:";

  const handleRelogin = () => {
    setRelogging(true);
    if (!requestDesktopRelogin()) {
      setRelogging(false);
    }
  };

  return (
    <main
      id="signed-out-screen"
      class="signed-out-screen"
      role="main"
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "24px",
        background: "var(--bg, #f7f7f5)",
        color: "var(--fg, #1b1b18)",
      }}
    >
      <section
        class="signed-out-card"
        style={{
          maxWidth: "440px",
          width: "100%",
          padding: "28px",
          borderRadius: "12px",
          border: "1px solid var(--border, #e2e2dd)",
          background: "var(--surface, #ffffff)",
          boxShadow: "0 8px 24px rgba(0, 0, 0, 0.06)",
        }}
      >
        <div
          style={{
            fontSize: "12px",
            fontWeight: 600,
            letterSpacing: "0.06em",
            textTransform: "uppercase",
            color: "var(--muted, #6b6b63)",
            marginBottom: "8px",
          }}
        >
          OpenSciDesk
        </div>
        <h1 style={{ fontSize: "20px", fontWeight: 600, margin: "0 0 12px 0" }}>
          {title}
        </h1>
        <p style={{ fontSize: "14px", lineHeight: 1.55, margin: "0 0 16px 0", color: "var(--muted, #55554f)" }}>
          {body}
        </p>

        {!inDesktop && reason === "signed_out" ? (
          <pre
            style={{
              margin: "0 0 18px 0",
              padding: "12px 14px",
              borderRadius: "8px",
              background: "var(--bg-subtle, #f1f1ed)",
              fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
              fontSize: "13px",
              overflowX: "auto",
            }}
          >
            <code>openscidesk url</code>
          </pre>
        ) : null}

        <div style={{ display: "flex", gap: "10px", alignItems: "center" }}>
          {inDesktop && reason === "signed_out" ? (
            <button
              type="button"
              class="solid-btn"
              data-action="relogin"
              disabled={relogging}
              onClick={handleRelogin}
            >
              {relogging
                ? isZh
                  ? "正在重新登录…"
                  : "Signing in…"
                : isZh
                  ? "重新登录"
                  : "Sign in again"}
            </button>
          ) : null}
          {onRetry ? (
            <button
              type="button"
              class={inDesktop && reason === "signed_out" ? "outline-btn" : "solid-btn"}
              data-action="retry-session"
              onClick={onRetry}
            >
              {isZh ? "重试连接" : "Retry"}
            </button>
          ) : null}
        </div>
      </section>
    </main>
  );
}
