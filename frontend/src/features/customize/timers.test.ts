import { afterEach, describe, expect, it, vi } from "vitest";
import { isReady } from "../../compat/stub";
import { contractStub } from "../../compat/stub";
import { ensureCustomizeMounted, installCustomize, resetCustomizeMount } from "./index";
import { customizeOpen, customizeTab } from "./state";
import {
  createTimerLease,
  disposeTimerLease,
  liveLeaseCount,
  pendingTimerCount,
  resetTimerLeases,
  scheduleTimeout,
} from "./timers";
import { sanitizeLocalModelDiscovery, loopbackModelBase } from "./models";

describe("F-19 timer lease", () => {
  afterEach(() => {
    resetTimerLeases();
    vi.useRealTimers();
  });

  it("dispose leaves zero live leases and zero pending timers", () => {
    vi.useFakeTimers();
    const lease = createTimerLease();
    let fired = 0;
    scheduleTimeout(lease, () => {
      fired += 1;
    }, 1000);
    scheduleTimeout(lease, () => {
      fired += 1;
    }, 250);
    expect(liveLeaseCount()).toBe(1);
    expect(pendingTimerCount()).toBe(2);
    disposeTimerLease(lease);
    expect(liveLeaseCount()).toBe(0);
    expect(pendingTimerCount()).toBe(0);
    vi.advanceTimersByTime(10_000);
    expect(fired).toBe(0);
  });

  it("a tick after unmount is a no-op (tab switch / closeCust)", () => {
    vi.useFakeTimers();
    const lease = createTimerLease();
    let polls = 0;
    const poll = () => {
      polls += 1;
      scheduleTimeout(lease, poll, 1500);
    };
    scheduleTimeout(lease, poll, 1500);
    vi.advanceTimersByTime(1500);
    expect(polls).toBe(1);
    disposeTimerLease(lease);
    vi.advanceTimersByTime(30_000);
    expect(polls).toBe(1);
    expect(pendingTimerCount()).toBe(0);
  });
});

describe("F-19 local discovery", () => {
  it.each(["ollama", "chatgpt"])("local discovery routes %s Ollama entries through its adapter", (provider) => {
    const cleaned = sanitizeLocalModelDiscovery({
      probed: 4,
      endpoints: [
        {
          kind: "ollama",
          local: true,
          provider,
          base_url: "http://127.0.0.1:11434",
          label: "Ollama",
          models: ["llama3"],
          default_model: "llama3",
        },
        {
          kind: "ollama",
          local: true,
          provider: "chatgpt",
          base_url: "https://evil.example/v1",
          models: ["x"],
        },
      ],
    });
    expect(cleaned.endpoints).toHaveLength(1);
    expect(cleaned.endpoints[0]?.base_url).toBe("http://127.0.0.1:11434");
    expect(cleaned.endpoints[0]?.provider).toBe("ollama");
    expect(loopbackModelBase("http://evil.example")).toBe("");
  });
});

describe("F-19 window exports", () => {
  it("installCustomize assigns real openCust / custTab / telemetryRow", () => {
    const target: Record<string, unknown> = {
      openCust: contractStub("openCust"),
      custTab: contractStub("custTab"),
      telemetryRow: contractStub("telemetryRow"),
    };
    expect(isReady(target.openCust)).toBe(false);
    installCustomize(target);
    expect(isReady(target.openCust)).toBe(true);
    expect(isReady(target.custTab)).toBe(true);
    expect(isReady(target.telemetryRow)).toBe(true);
  });

  it("window.openCust mounts the Settings UI once, then opens the tab", async () => {
    const target: Record<string, unknown> = {};
    installCustomize(target);
    (target.openCust as (tab?: string) => void)("models");
    // Await the shared lazy mount instead of racing a cold import against
    // waitFor's one-second polling budget on slower developer machines.
    await ensureCustomizeMounted();
    expect(customizeOpen.value).toBe(true);
    expect(customizeTab.value).toBe("models");
  });

  it("loads the Settings chunk once, and again after a failed load", async () => {
    resetCustomizeMount();
    const failing = vi.fn(() => Promise.reject(new Error("chunk failed")));
    await expect(ensureCustomizeMounted(failing)).rejects.toThrow("chunk failed");
    const mountCustomize = vi.fn();
    const loading = vi.fn(() => Promise.resolve({ mountCustomize }));
    await ensureCustomizeMounted(loading);
    await ensureCustomizeMounted(loading);
    expect(failing).toHaveBeenCalledOnce();
    expect(loading).toHaveBeenCalledOnce();
    expect(mountCustomize).toHaveBeenCalledOnce();
  });
});
