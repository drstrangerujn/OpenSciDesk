import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchWithTimeout } from "./http";

describe("fetchWithTimeout", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("passes through responses and clears the timer on success", async () => {
    vi.useFakeTimers();
    const ok = new Response("ok", { status: 200 });
    const mockFetch = vi.fn(async () => ok);
    const result = await fetchWithTimeout("/api/test", {}, 5000, mockFetch);
    expect(result).toBe(ok);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("rejects with a Chinese timeout error when deadline expires", async () => {
    vi.useFakeTimers();
    const mockFetch = vi.fn(
      (_input: string, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("aborted", "AbortError"));
          });
        }),
    );
    const promise = fetchWithTimeout("/api/slow", {}, 3000, mockFetch);
    vi.advanceTimersByTime(3000);
    await expect(promise).rejects.toThrow("请求超时（3s），请检查本地服务连接");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("preserves caller AbortController cancellation without rewriting to timeout", async () => {
    vi.useFakeTimers();
    const caller = new AbortController();
    const reason = new Error("user cancelled");
    const mockFetch = vi.fn(
      (_input: string, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(init.signal?.reason ?? new Error("aborted"));
          });
        }),
    );
    const promise = fetchWithTimeout("/api/cancel", { signal: caller.signal }, 5000, mockFetch);
    caller.abort(reason);
    await expect(promise).rejects.toBe(reason);
    expect(vi.getTimerCount()).toBe(0);
  });
});
