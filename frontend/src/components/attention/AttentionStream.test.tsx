// @vitest-environment jsdom
import { render } from "preact";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { applyApprovalsSnapshot } from "../../features/attention/api";
import { resetAttentionState } from "../../features/attention/state";
import { setLang } from "../../i18n/runtime";
import { AttentionStream } from "./AttentionStream";

describe("AttentionStream approvals & standing grants", () => {
  let host: HTMLDivElement;

  beforeEach(async () => {
    await setLang("en");
    resetAttentionState();
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    render(null, host);
    host.remove();
    resetAttentionState();
    vi.unstubAllGlobals();
  });

  it("renders inline approve/deny with scope and sends exact action_sha256", async () => {
    const sent: Array<{ url: string; method: string; body: unknown }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        sent.push({
          url: input,
          method: init?.method ?? "GET",
          body: init?.body ? JSON.parse(String(init.body)) : undefined,
        });
        if (init?.method === "POST") {
          return new Response(JSON.stringify({ id: "ap_1", status: "approved", scope: "project" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ items: [], next: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    applyApprovalsSnapshot([
      {
        id: "ap_1",
        project_id: "proj_1",
        session_id: "sess_1",
        turn_id: "turn_1",
        trigger: "install",
        rule: "pip:scipy",
        summary: "Install scipy",
        action: { pkg: "scipy" },
        action_sha256: "9".repeat(64),
        status: "pending",
        scope: "once",
        created_at: 1700000000000,
      },
      {
        id: "g_1",
        project_id: "proj_1",
        session_id: null,
        turn_id: null,
        trigger: "network",
        rule: "pypi.org",
        summary: "Allow pypi",
        action: { host: "pypi.org" },
        action_sha256: "8".repeat(64),
        status: "approved",
        scope: "project",
        created_at: 1700000000000,
      },
    ]);

    render(<AttentionStream />, host);

    const scopeSelect = host.querySelector(".attn-scope-select") as HTMLSelectElement;
    expect(scopeSelect).not.toBeNull();
    scopeSelect.value = "project";
    scopeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    await vi.waitFor(() => expect(scopeSelect.value).toBe("project"));
    await Promise.resolve();
    await new Promise((r) => setTimeout(r, 0));

    (host.querySelector(".attn-approve-btn") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(sent.length).toBeGreaterThanOrEqual(2));

    expect(sent[0]).toEqual({
      url: "/v2/approvals/ap_1/decide",
      method: "POST",
      body: {
        decision: "approved",
        action_sha256: "9".repeat(64),
        scope: "project",
      },
    });
    expect(sent[1]?.url).toBe("/v2/approvals");
  });
});
