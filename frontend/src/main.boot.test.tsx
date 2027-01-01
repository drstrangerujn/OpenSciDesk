// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetSessionState } from "./api/session";
import { clearWsPing, setWebSocketImpl } from "./features/ws/connect";
import { resetStoreFields } from "./stores/signal-field";
import { SignedOutScreen } from "./components/auth/SignedOutScreen";
import { render } from "preact";

const callOrder: string[] = [];

vi.mock("./api/session", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api/session")>();
  return {
    ...actual,
    ensureSession: vi.fn(async () => {
      callOrder.push("ensureSession");
      return mockSessionResult;
    }),
  };
});

vi.mock("./features/ws", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./features/ws")>();
  return {
    ...actual,
    bootWs: vi.fn((...args: unknown[]) => {
      callOrder.push("bootWs");
      return actual.bootWs(...(args as Parameters<typeof actual.bootWs>));
    }),
    disconnectWS: vi.fn(() => {
      callOrder.push("disconnectWS");
    }),
  };
});

vi.mock("./features/customize", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./features/customize")>();
  return {
    ...actual,
    bootCustomize: vi.fn(() => {
      callOrder.push("bootCustomize");
    }),
  };
});

vi.mock("./features/onboarding", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./features/onboarding")>();
  return {
    ...actual,
    bootOnboarding: vi.fn(() => {
      callOrder.push("bootOnboarding");
    }),
  };
});

vi.mock("./app", () => ({
  App: () => {
    callOrder.push("renderApp");
    return <div id="mock-app-shell">Ready Shell</div>;
  },
}));

vi.mock("./features/chrome", () => ({
  bootChrome: vi.fn(() => callOrder.push("bootChrome")),
}));

vi.mock("./features/attention", () => ({
  bootAttention: vi.fn(() => callOrder.push("bootAttention")),
}));

let mockSessionResult: { status: "ready"; boot: Record<string, unknown> } | { status: "signed_out" } = {
  status: "signed_out",
};

import { bootApp } from "./main";

describe("main.tsx v1.0 boot & signed_out wiring", () => {
  let mount: HTMLDivElement;

  beforeEach(() => {
    callOrder.length = 0;
    resetStoreFields();
    resetSessionState();
    document.body.innerHTML = "";
    mount = document.createElement("div");
    mount.id = "app";
    document.body.appendChild(mount);
  });

  afterEach(() => {
    render(null, mount);
    clearWsPing();
    setWebSocketImpl(undefined);
    vi.restoreAllMocks();
    delete (window as unknown as Record<string, unknown>).ipc;
  });

  it("renders signed_out browser instructions without booting WS or loaders", async () => {
    mockSessionResult = { status: "signed_out" };
    const status = await bootApp(mount);
    expect(status).toBe("signed_out");
    expect(callOrder).toEqual(["ensureSession", "disconnectWS"]);
    expect(mount.querySelector("#signed-out-screen")).not.toBeNull();
    expect(mount.textContent).toContain("openscidesk url");
    expect(mount.querySelector('[data-action="relogin"]')).toBeNull();
  });

  it("renders desktop IPC relogin button when window.ipc.postMessage is present", async () => {
    const postMessage = vi.fn();
    (window as unknown as Record<string, unknown>).ipc = { postMessage };
    mockSessionResult = { status: "signed_out" };

    const status = await bootApp(mount);
    expect(status).toBe("signed_out");
    const reloginBtn = mount.querySelector<HTMLButtonElement>('[data-action="relogin"]');
    expect(reloginBtn).not.toBeNull();
    reloginBtn!.click();
    expect(postMessage).toHaveBeenCalledWith("relogin");
  });

  it("awaits ensureSession() BEFORE bootWs(), bootCustomize(), bootOnboarding(), and App mount", async () => {
    mockSessionResult = { status: "ready", boot: { app: "openscidesk", version: "1.0.0" } };
    const status = await bootApp(mount);
    expect(status).toBe("ready");
    expect(callOrder[0]).toBe("ensureSession");
    expect(callOrder.indexOf("ensureSession")).toBeLessThan(callOrder.indexOf("bootWs"));
    expect(callOrder.indexOf("bootWs")).toBeLessThan(callOrder.indexOf("bootCustomize"));
    expect(callOrder.indexOf("bootCustomize")).toBeLessThan(callOrder.indexOf("renderApp"));
    expect(mount.querySelector("#mock-app-shell")?.textContent).toBe("Ready Shell");
  });

  it("SignedOutScreen standalone renders error reason with retry callback", () => {
    const onRetry = vi.fn();
    render(
      <SignedOutScreen reason="error" errorMessage="daemon offline" onRetry={onRetry} desktopIpc={false} />,
      mount,
    );
    expect(mount.textContent).toContain("daemon offline");
    mount.querySelector<HTMLButtonElement>('[data-action="retry-session"]')?.click();
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});
