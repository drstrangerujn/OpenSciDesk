// @vitest-environment jsdom
import { act } from "preact/test-utils";
import { render } from "preact";
import { afterEach, expect, it, vi } from "vitest";
import { useProductUpdateChecks, productUpdateStatus } from "./product-update";
function Watch() { useProductUpdateChecks(); return null; }
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); document.body.innerHTML = ""; });
it("checks while the workbench is visible, marks settings, and stops on unmount", async () => {
  const root = document.createElement("div");
  document.body.append(root);
  const settings = document.createElement("button"); settings.id = "customize-btn"; settings.textContent = "设置"; document.body.append(settings);
  let hidden = false;
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  const fetch = vi.fn(async () => Response.json({ running_version: "0.0.1", latest_version: "0.0.2", status: "update_available", can_apply: true }));
  vi.stubGlobal("fetch", fetch);
  await act(() => render(<Watch />, root));
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  await vi.waitFor(() => expect(settings.textContent).toContain("0.0.2"));
  expect(productUpdateStatus.value?.running_version).toBe("0.0.1");
  vi.useFakeTimers(); hidden = true;
  await vi.advanceTimersByTimeAsync(300000);
  expect(fetch).toHaveBeenCalledTimes(1);
  hidden = false; document.dispatchEvent(new Event("visibilitychange"));
  await vi.advanceTimersByTimeAsync(0);
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(() => render(null, root));
  await vi.advanceTimersByTimeAsync(600000);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(settings.textContent).toBe("设置");
});
