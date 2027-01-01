import "./compat/window-exports";
import { render } from "preact";
import { ensureSession, resetSessionState } from "./api/session";
import { setUnauthorizedHandler } from "./api/v2Client";
import { App } from "./app";
import { SignedOutScreen } from "./components/auth/SignedOutScreen";
import { bootArtifacts } from "./features/artifacts";
import { bootProvenance } from "./features/artifacts/provenance";
import { bootIslands } from "./islands";
import { bootCustomize } from "./features/customize";
import { bootOnboarding } from "./features/onboarding";
import { bootAttention } from "./features/attention";
import { bootChrome } from "./features/chrome";
import { installTheme } from "./features/theme/theme";
import { installNotebook } from "./features/notebook";
import { bootWs, disconnectWS } from "./features/ws";
import { installAutoMode } from "./features/automode";
import "./features/sessions";
import "./i18n";
import "./features/md";
import "./features/messages";
import { bindComposer } from "./features/send";
import "./features/autocomplete";
import "./features/table";

function renderSignedOut(
  mount: HTMLElement,
  reason: "signed_out" | "error" = "signed_out",
  errorMessage?: string,
): void {
  disconnectWS();
  render(
    <SignedOutScreen
      reason={reason}
      errorMessage={errorMessage}
      onRetry={() => {
        resetSessionState();
        void bootApp(mount);
      }}
    />,
    mount,
  );
}

export async function bootApp(
  mountEl?: HTMLElement | null,
): Promise<"ready" | "signed_out" | "error"> {
  installTheme();

  const mount =
    mountEl !== undefined
      ? mountEl
      : typeof document !== "undefined"
        ? document.getElementById("app")
        : null;
  if (mount === null) {
    throw new Error("frontend: missing #app mount node");
  }

  setUnauthorizedHandler(() => {
    renderSignedOut(mount, "signed_out");
  });

  let session;
  try {
    session = await ensureSession();
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    renderSignedOut(mount, "error", message);
    return "error";
  }

  if (session.status === "signed_out") {
    renderSignedOut(mount, "signed_out");
    return "signed_out";
  }

  bootWs(undefined, {
    onAuthLost: () => renderSignedOut(mount, "signed_out"),
  });
  installAutoMode();
  installNotebook();
  bootArtifacts();
  bootProvenance();
  bootIslands();
  bootCustomize();
  bootOnboarding();

  render(<App />, mount);
  // render() is synchronous, so Shell has committed the composer by now.
  bindComposer();
  bootChrome();
  bootAttention();
  return "ready";
}

if (import.meta.env.MODE !== "test") {
  void bootApp();
}
