// @vitest-environment jsdom
import { act } from "preact/test-utils";
import { render } from "preact";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ProductUpdate } from "./ProductUpdate";
import { productUpdateStatus } from "../../features/customize/product-update";
vi.mock("../../i18n", () => ({ LANG: "zh" }));
let root: HTMLDivElement;
beforeEach(() => { productUpdateStatus.value = undefined; root = document.createElement("div"); document.body.append(root); });
afterEach(async () => { await act(() => render(null, root)); root.remove(); vi.unstubAllGlobals(); });
it("shows the real product version, applies only on click, and reconnects after restart", async () => {
  let applied = false;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    expect(url.startsWith("/api/v1/osd/updates/")).toBe(true);
    if (url.endsWith("/apply")) {
      expect(options?.method).toBe("POST");
      expect(options?.body).toBe("{}");
      applied = true;
      return Response.json({ status: "queued" }, { status: 202 });
    }
    return Response.json({ running_version: applied ? "0.0.2" : "0.0.1", latest_version: "0.0.2", status: applied ? "up_to_date" : "update_available", can_apply: !applied });
  });
  vi.stubGlobal("fetch", fetch);
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("OpenSciDesk 0.0.1"));
  expect(fetch.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  expect(root.querySelector('[data-faq-topic="updates"]')).not.toBeNull();
  const button = [...root.querySelectorAll("button")].find((el) => el.textContent === "更新并重启")!;
  await act(() => button.click());
  await vi.waitFor(() => expect(root.textContent).toContain("OpenSciDesk 0.0.2"));
  expect(root.textContent).toContain("刷新页面");
  expect(root.querySelector("a")).toBeNull();
  expect(root.textContent).not.toContain("OpenAI4S");
});
it("keeps update actions unavailable to a member refused by the backend", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ error: "admin only" }, { status: 403 })));
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("更新由管理员管理"));
  expect(root.textContent).not.toContain("更新并重启");
  expect(root.textContent).not.toContain("1.0.1");
});
it("does not report an unknown or malformed state as current", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({})));
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("暂时无法读取更新状态"));
  expect(root.textContent).not.toContain("已是最新版本");
});

it("shows a failed update after rollback with the actual running version", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ running_version: "0.0.1", latest_version: "0.0.2", status: "failed", can_apply: true })));
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("更新失败"));
  expect(root.textContent).toContain("OpenSciDesk 0.0.1");
  expect(root.textContent).not.toContain("更新完成");
  expect([...root.querySelectorAll("button")].find((button) => button.textContent === "更新并重启")?.disabled).toBe(false);
});

it("shows a retry message when the update endpoint returns a conflict", async () => {
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/apply")) {
      return Response.json({
        error: "local update cannot start",
        status: 409,
        update_status: "failed",
        error_code: "working_tree_changed",
      }, { status: 409 });
    }
    return Response.json({
      running_version: "0.0.1",
      latest_version: "0.0.2",
      status: "update_available",
      can_apply: true,
    });
  });
  vi.stubGlobal("fetch", fetch);
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("OpenSciDesk 0.0.1"));
  const button = [...root.querySelectorAll("button")].find((el) => el.textContent === "更新并重启")!;
  await act(() => button.click());
  await vi.waitFor(() => expect(root.querySelector(".timeline-error")?.textContent).toContain("当前有任务或本地改动"));
  expect(button.disabled).toBe(true);
  const check = [...root.querySelectorAll("button")].find((el) => el.textContent === "检查更新")!;
  await act(() => check.click());
  await vi.waitFor(() => expect(button.disabled).toBe(false));
});

it("hides the local-updates FAQ when no update source is configured", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    running_version: "0.0.1", latest_version: "", status: "unconfigured", can_apply: false,
  })));
  await act(() => render(<ProductUpdate />, root));
  await vi.waitFor(() => expect(root.textContent).toContain("尚未设置本机更新源"));
  expect(root.querySelector('[data-faq-topic="updates"]')).toBeNull();
});
