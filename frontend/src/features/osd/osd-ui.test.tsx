// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Shell } from "../../components/dashboard/Shell";
import { Customize } from "../../components/customize/Customize";
import { ConnectorSettings } from "./ConnectorSettings";
import { DualSlotBar, FastReviewPill, getOutgoingTurnOptions } from "./DualSlotBar";
import { EvidenceMemoryManager } from "./EvidenceMemory";
import { LineagePane } from "./LineagePane";
import { closeCust, openCust } from "../customize/actions";
import { setCustomizeExpertMode } from "../customize/state";
import { CUST_TABS, SIMPLE_CUST_TABS } from "../customize/tabs";
import { resetStoreFields } from "../../stores/signal-field";
import { currentId } from "../../stores/session";
import { LANG, setLang } from "../../i18n/runtime";

vi.mock("../sessions/boot", () => ({ bindWorkbench: async () => undefined }));
vi.mock("../artifacts/boot", () => ({ finishArtifactsBoot: () => undefined }));

let root: HTMLElement;

beforeEach(async () => {
  root = document.createElement("div");
  document.body.append(root);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({})));
  // The workbench copy is bilingual; these tests primarily assert the zh
  // wording, so pin it before every test (the dictionaries load once).
  await setLang("zh");
});

afterEach(async () => {
  await act(() => render(null, root));
  closeCust();
  setCustomizeExpertMode(false);
  resetStoreFields();
  root.remove();
  vi.unstubAllGlobals();
});

describe("OpenSciDesk workbench", () => {
  it("brands the shell and preserves the workspace hooks", async () => {
    await act(() => render(<><Shell /><Customize /></>, root));
    expect(readFileSync("index.html", "utf8")).toContain("<title>OpenSciDesk</title>");
    expect(root.querySelector(".wm-title")?.textContent).toBe("OpenSciDesk");
    for (const id of [
      "dashboard", "workspace", "sidebar", "main", "conv-view", "messages", "composer",
      "rightdock", "dock-viewer", "dock-notebook", "dock-timeline", "dock-files",
      "cust", "cust-content", "modal", "proj-modal",
      "osd-jobs-btn", "dock-osd-review", "dock-osd-docs", "dock-osd-lineage",
    ]) {
      expect(root.querySelectorAll(`#${id}`), id).toHaveLength(1);
    }
    expect(root.querySelector("#dock-lab")).toBeNull();
    for (const id of ["sidebar", "main", "rightdock"]) {
      expect(root.querySelector(`#workspace #${id}`), id).toBeTruthy();
    }
    for (const selector of [
      ".wm-beta", ".lang-seg", "#settings-gear", "#ws-theme", ".side-foot",
      "#dash-running-count", "#dash-running", "#dash-import-operon", "#osd-archive-btn", "#dash-activity",
    ]) {
      expect(root.querySelector(selector), selector).toBeNull();
    }
  });

  it("reveals non-research dashboard and migration clutter only in Expert mode", async () => {
    await act(() => render(<Shell />, root));
    expect(root.querySelector("#dash-import-operon")).toBeNull();
    expect(root.querySelector("#osd-archive-btn")).toBeNull();
    expect(root.querySelector("#dash-activity")).toBeNull();

    await act(() => setCustomizeExpertMode(true));
    expect(root.querySelector("#dash-import-operon")).toBeNull();
    expect(root.querySelector("#osd-archive-btn")).not.toBeNull();
    await vi.waitFor(() => expect(root.querySelector("#dash-activity")).not.toBeNull());
    expect(root.querySelector(".lang-seg")).toBeNull();
  });

  it("starts in Simple mode (4 core tabs) and reveals all 10 tabs plus subsections in Expert mode (Skills hidden per G11, OperonImport removed)", async () => {
    await act(() => {
      openCust();
      render(<Customize />, root);
    });
    expect([...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.dataset.tab)).toEqual(
      SIMPLE_CUST_TABS,
    );
    expect([...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.dataset.tab)).toEqual([
      "general",
      "models",
      "compute",
      "permissions",
    ]);
    await act(() => root.querySelector<HTMLButtonElement>('[data-cust-mode="expert"]')!.click());
    const visibleTabs = CUST_TABS.filter((id) => id !== "skills");
    expect([...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.dataset.tab)).toHaveLength(
      visibleTabs.length,
    );
    expect(root.querySelector('[data-tab="skills"]')).toBeNull();
    const sections: Record<string, string[]> = {
      models: ["osd-model-slots", "osd-v2-providers", "osd-model-compare"],
      review: ["osd-review-policy", "osd-review-prompt", "osd-style-test"],
      connectors: ["osd-connector-grid", "osd-mcp-registry"],
      compute: ["osd-ssh-runbook", "osd-nim-panel"],
      memory: ["osd-evidence-memory"],
    };
    for (const id of visibleTabs) {
      const tab = root.querySelector<HTMLButtonElement>(`[data-tab="${id}"]`)!;
      await act(() => tab.click());
      expect(tab.getAttribute("aria-selected"), id).toBe("true");
      expect(root.querySelectorAll('[role="tab"][aria-selected="true"]')).toHaveLength(1);
      expect(root.querySelector("#cust-content")?.textContent?.trim(), id).toBeTruthy();
      for (const section of sections[id] ?? []) {
        expect(root.querySelector(`#cust-content #${section}`), id).toBeTruthy();
      }
    }
    await act(() => root.querySelector<HTMLButtonElement>('[data-tab="memory"]')!.click());
    expect(root.querySelector("#osd-operon-import")).toBeNull();
  });
});

function mockRoutes(routes: Record<string, unknown | ((init?: RequestInit) => unknown)>) {
  const fetch = vi.fn(async (input: string, init?: RequestInit) => {
    const route = input.replace(/^\/(?:osd|v2)/, "").split("?")[0]!;
    const reply = routes[route];
    return Response.json(typeof reply === "function" ? reply(init) : reply ?? {});
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function button(text: string, within: ParentNode = root): HTMLButtonElement {
  const found = [...within.querySelectorAll("button")].find((node) => node.textContent?.trim() === text);
  if (!found) throw new Error(`Missing button: ${text}`);
  return found;
}

function fill(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function submit(form: HTMLFormElement) {
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}

describe("OpenSciDesk review and documents", () => {
  it("shows local ChatGPT authorization and preserves an unavailable legacy binding", async () => {
    const requests = mockRoutes({
      "/auth/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/providers": {
        providers: [
          {
            name: "chatgpt_plan",
            kind: "chatgpt_plan",
            base_url: "",
            has_credential: false,
            is_local: false,
            models: ["saved-model"],
          },
        ],
        presets: [],
        default_provider: "chatgpt_plan",
        default_model: "chatgpt_plan/saved-model",
        reviewer_model: "",
        chatgpt_plan: { state: "login_required", available: false, models: [] },
      },
      "/settings": {
        settings: {
          "llm.default_model": "chatgpt_plan/saved-model",
          "llm.reviewer_model": "",
          "review.mode": "off",
        },
      },
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-chatgpt-plan")!;
    await vi.waitFor(() => expect(panel.textContent).toContain("openscidesk chatgpt-plan login"));
    expect(panel.textContent).toContain("Continue with ChatGPT");
    expect(panel.textContent).toContain("已有模型绑定会保留");
    expect(panel.querySelector("a")).toBeNull();
    expect(root.querySelector<HTMLOptionElement>('option[value="chatgpt_plan/saved-model"]')?.disabled).toBe(true);
    expect(requests.mock.calls.some(([url]) => url.includes("/codex-auth"))).toBe(false);
  });

  it("disables personal plan authorization controls in team mode", async () => {
    mockRoutes({
      "/auth/chatgpt-plan": { state: "team_disabled", available: false, models: [] },
      "/providers": { providers: [], presets: [], default_provider: "", default_model: "", reviewer_model: "" },
      "/settings": { settings: {} },
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-chatgpt-plan")!;
    await vi.waitFor(() => expect(panel.textContent).toContain("团队模式"));
    expect(panel.querySelector("button")).toBeNull();
    expect(panel.textContent).not.toContain("chatgpt-plan login");
  });

  it("supports one-click ChatGPT sign-in, manual callback completion, and plan-only quota guidance", async () => {
    let planState: "login_required" | "connected" = "login_required";
    let pollCount = 0;
    const opened: string[] = [];
    vi.stubGlobal("open", vi.fn((url: string) => {
      opened.push(url);
      return null;
    }));
    const planModels = [
      {
        slug: "gpt-6.2-sol",
        display_name: "GPT-6.2 Sol",
        supported_reasoning_levels: ["low", "medium", "high"],
        service_tiers: ["standard", "fast"],
      },
      {
        slug: "gpt-6-luna",
        display_name: "GPT-6 Luna",
        supported_reasoning_levels: ["low", "medium"],
        service_tiers: ["standard"],
      },
    ];
    const requests = mockRoutes({
      "/auth/chatgpt-plan": () =>
        planState === "connected"
          ? { state: "connected", available: true, models: planModels }
          : { state: "login_required", available: false, models: [] },
      "/auth/chatgpt-plan/login/start": () => ({
        ok: true,
        attempt_id: "att-1",
        mode: "loopback",
        state: "pending",
        start_url: "http://127.0.0.1:41234/start/abc",
        authorization_url: "https://auth.openai.com/api/accounts/authorize?state=s",
        redirect_uri: "http://127.0.0.1:41234/auth/callback",
        expires_in: 300,
      }),
      "/auth/chatgpt-plan/login/status": () => {
        pollCount += 1;
        return { active: true, attempt_id: "att-1", mode: "loopback", state: "pending" };
      },
      "/auth/chatgpt-plan/login/complete": () => {
        planState = "connected";
        return { state: "connected", available: true, models: planModels };
      },
      "/providers": () => ({
        providers:
          planState === "connected"
            ? [
                {
                  name: "chatgpt_plan",
                  kind: "chatgpt_plan",
                  base_url: "",
                  has_credential: true,
                  is_local: false,
                  models: ["gpt-6.2-sol", "gpt-6-luna"],
                },
              ]
            : [],
        presets: [],
        default_provider: "chatgpt_plan",
        default_model: "",
        reviewer_model: "",
        chatgpt_plan: { state: planState, available: planState === "connected", models: planState === "connected" ? planModels : [] },
      }),
      "/settings": () => ({
        settings: {
          "llm.default_model": "",
          "llm.reviewer_model": "",
          "review.mode": "auto_fix",
          "review.reviewer_token_ratio_cap": 0.15,
          "review.max_repair_rounds": 5,
        },
      }),
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const planPanel = root.querySelector("#osd-chatgpt-plan")!;
    const signInBtn = await vi.waitFor(() => button("使用 ChatGPT 账号登录", planPanel));
    await act(async () => {
      signInBtn.click();
    });
    await vi.waitFor(() => expect(opened).toEqual(["http://127.0.0.1:41234/start/abc"]));
    const toggle = await vi.waitFor(() => button("无法自动完成？粘贴回调链接", planPanel));
    await act(() => toggle.click());
    const input = planPanel.querySelector<HTMLInputElement>('input[type="url"]')!;
    await act(async () => {
      fill(input, "http://127.0.0.1:41234/auth/callback?code=c&state=s");
    });
    const form = planPanel.querySelector("form")!;
    await act(async () => {
      submit(form);
    });
    await vi.waitFor(() => expect(planPanel.textContent).toContain("已获得 ChatGPT 订阅授权"));
    expect(planPanel.textContent).toContain("GPT-6.2 Sol");
    expect(planPanel.textContent).toContain("low/medium/high");
    expect(pollCount).toBeGreaterThanOrEqual(0);
    expect(
      requests.mock.calls.some(([url]) => url === "/v2/auth/chatgpt-plan/login/complete"),
    ).toBe(true);
    const slotsPanel = root.querySelector("#osd-model-slots")!;
    await vi.waitFor(() => expect(slotsPanel.textContent).toContain("上限为 2 轮"));
  });

  it("allows an explicit same-model reviewer with a truthful separate-call note", async () => {
    mockRoutes({
      "/providers": {
        providers: [
          { name: "openai", kind: "openai_chat", base_url: "https://api.openai.com/v1", has_credential: true, is_local: false, models: ["same-model"] },
          { name: "openai-fast", kind: "openai_chat", base_url: "https://api.openai.com/v1", has_credential: true, is_local: false, models: ["same-model"] },
        ],
        presets: [],
        default_provider: "openai",
        default_model: "openai/same-model",
        reviewer_model: "",
      },
      "/auth/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/settings": {
        settings: {
          "llm.default_model": "openai/same-model",
          "llm.reviewer_model": "",
          "review.mode": "auto_fix",
          "review.reviewer_token_ratio_cap": 0.15,
          "review.max_repair_rounds": 2,
        },
      },
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    expect(panel.textContent).not.toContain("SAME_MODEL_REVIEW_FORBIDDEN");
    const select = panel.querySelectorAll("select")[1]!;
    await vi.waitFor(() => expect([...select.options].map((option) => option.value)).toContain("openai/same-model"));
    expect(select.value).toBe("");
    await act(() => {
      select.value = "openai/same-model";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(panel.querySelector("[role=note]")?.textContent).toContain("建议换用不同模型以减少盲区");
    expect(panel.querySelector("[role=alert]")).toBeNull();
    expect(button("保存绑定", panel).disabled).toBe(false);
  });

  it("keeps the L2 reviewer automatic by default and reports the effective model", async () => {
    const requests = mockRoutes({
      "/providers": {
        providers: [
          { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["gpt-6.2-sol"] },
          { name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["glm-5.3-flash"] },
        ],
        presets: [],
        default_provider: "openai",
        default_model: "openai/gpt-6.2-sol",
        reviewer_model: "",
      },
      "/auth/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/settings": (init?: RequestInit) => ({
        settings: init?.method === "PATCH"
          ? JSON.parse(String(init.body || "{}"))
          : {
              "llm.default_model": "openai/gpt-6.2-sol",
              "llm.reviewer_model": "",
              "review.mode": "auto_fix",
              "review.reviewer_token_ratio_cap": 0.15,
              "review.max_repair_rounds": 2,
            },
      }),
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    await vi.waitFor(() => {
      const reviewerSelect = panel.querySelectorAll("select")[1]!;
      expect([...reviewerSelect.options][0]?.textContent).toContain("自动选择独立审阅模型");
      expect(reviewerSelect.value).toBe("");
    });
    await vi.waitFor(() =>
      expect(
        [...panel.querySelectorAll("[role=status]")].find((node) =>
          node.textContent?.includes("当前审阅模型"),
        )?.textContent,
      ).toContain("当前审阅模型：glm-5.3-flash（自动选择）"),
    );
    const save = button("保存绑定", panel);
    expect(save.disabled).toBe(false);
    await act(() => save.click());
    await vi.waitFor(() =>
      expect(requests.mock.calls.some(([url, init]) =>
        url === "/v2/settings" && init?.method === "PATCH" &&
        JSON.parse(String(init.body))["llm.reviewer_model"] === "",
      )).toBe(true),
    );
  });

  it("preserves an explicit reviewer and lets the user return to automatic", async () => {
    const requests = mockRoutes({
      "/providers": {
        providers: [
          { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["gpt-6.2-sol"] },
          { name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["glm-5.3"] },
        ],
        presets: [],
        default_provider: "openai",
        default_model: "openai/gpt-6.2-sol",
        reviewer_model: "glm/glm-5.3",
      },
      "/settings": (init?: RequestInit) => ({
        settings: init?.method === "PATCH"
          ? JSON.parse(String(init.body || "{}"))
          : {
              "llm.default_model": "openai/gpt-6.2-sol",
              "llm.reviewer_model": "glm/glm-5.3",
              "review.mode": "auto_fix",
              "review.reviewer_token_ratio_cap": 0.15,
              "review.max_repair_rounds": 2,
            },
      }),
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    const reviewerSelect = panel.querySelectorAll("select")[1]!;
    await vi.waitFor(() => expect(reviewerSelect.value).toBe("glm/glm-5.3"));
    expect(panel.textContent).toContain("当前审阅模型：glm-5.3（显式指定）");
    await act(() => {
      reviewerSelect.value = "";
      reviewerSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const save = button("保存绑定", panel);
    expect(save.disabled).toBe(false);
    await act(() => save.click());
    await vi.waitFor(() =>
      expect(requests.mock.calls.some(([url, init]) =>
        url === "/v2/settings" && init?.method === "PATCH" &&
        JSON.parse(String(init.body))["llm.reviewer_model"] === "",
      )).toBe(true),
    );
  });

  it("offers a configured local profile and retains a missing bound reviewer", async () => {
    const authorId = "ollama_local/gemma4:31b";
    mockRoutes({
      "/providers": {
        providers: [
          { name: "ollama_local", kind: "openai_chat", base_url: "http://127.0.0.1:11434/v1", has_credential: false, is_local: true, models: ["gemma4:31b"] },
        ],
        presets: [],
        default_provider: "ollama_local",
        default_model: authorId,
        reviewer_model: "",
      },
      "/settings": {
        settings: {
          "llm.default_model": authorId,
          "llm.reviewer_model": "missing-reviewer",
          "review.mode": "auto_fix",
          "review.reviewer_token_ratio_cap": 0.15,
          "review.max_repair_rounds": 2,
        },
      },
      "/credentials": { names: [] },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    await vi.waitFor(() => {
      const selects = panel.querySelectorAll("select");
      expect(selects.length).toBeGreaterThanOrEqual(4);
      const authorSelect = selects[0]!;
      const reviewerSelect = selects[1]!;
      expect([...authorSelect.options].map((option) => option.value)).toEqual(["", authorId]);
      expect([...reviewerSelect.options].map((option) => option.value)).toEqual(["", authorId, "missing-reviewer"]);
      expect(reviewerSelect.value).toBe("missing-reviewer");
      expect(button("保存绑定", panel).disabled).toBe(true);
    });
  });

  it("a home card keeps the text already typed in the message box", async () => {
    await act(() => render(<Shell />, root));
    const box = root.querySelector<HTMLTextAreaElement>("#composer")!;
    const cards = [...root.querySelectorAll<HTMLButtonElement>(".osd-home-card")];
    await act(() => cards[0]!.click());
    const first = box.value;
    expect(first).toBeTruthy();
    await act(() => cards[1]!.click());
    const second = box.value;
    expect(second).not.toContain(first);

    box.value = "Half an hour of typing";
    await act(() => cards[0]!.click());
    expect(box.value).toBe(`Half an hour of typing\n\n${first}`);
    await act(() => cards[1]!.click());
    expect(box.value).toBe(`Half an hour of typing\n\n${second}`);
  });

  it("jumps from cold review to the indexed DOCX paragraph and sends a prose-only edit", async () => {
    const markup = '<article><p data-paragraph-index="1">First</p><p data-paragraph-index="2" onclick="alert(1)">Claim <span class="osd-citation">[1]</span></p><script>unsafe()</script><img src="/untrusted"></article>';
    const requests = mockRoutes({
      "/review/check": {
        status: "completed_with_issues",
        gate_receipt: { passed: true, tokens_used: 0, citation_checks: [], table_summaries: [], docx_checks: [], style_violations: [] },
        audit: {
          verdict: "fail",
          findings: [{
            severity: "high", category: "unsupported_claim", claim_ref: "Claim", evidence: "Unclear denominator.",
            suggested_fix: "Report the sample size.",
            anchor: { kind: "docx_paragraph", target: "paper.docx", index: 2 },
          }],
        },
      },
      "/docs/docx/preview-html": { html: markup },
      "/docs/docx/inspect": { paragraphs: [{ index: 2, text: "Claim [1]", citation_count: 1 }] },
      "/docs/docx/edit": { ok: true, path: "paper.docx", version_id: "v2" },
    });
    await act(() => render(<Shell />, root));
    await act(() => button("核查").click());
    const review = root.querySelector("#dock-osd-review")!;
    // ReviewPane is a lazy chunk: wait for it to mount instead of assuming
    // the first paint already carries the form.
    const form = await vi.waitFor(() => {
      const found = review.querySelector<HTMLFormElement>("form");
      if (!found) throw new Error("ReviewPane has not mounted yet");
      return found;
    });
    await act(() => fill(form.querySelector("textarea")!, "Claim [1]"));
    await act(() => submit(form));
    await vi.waitFor(() => expect(review.textContent).toContain("发现待处理问题"));
    expect(review.textContent).toContain("Report the sample size.");
    await act(() => review.querySelector<HTMLElement>(".osd-finding")!.click());

    const viewer = root.querySelector("#dock-osd-docs")!;
    expect(viewer.classList.contains("hidden")).toBe(false);
    expect(review.classList.contains("hidden")).toBe(true);
    await vi.waitFor(() => expect(viewer.querySelector('[data-paragraph-index="2"].osd-anchor-active')).toBeTruthy());
    const paragraph = viewer.querySelector<HTMLElement>('[data-paragraph-index="2"]')!;
    expect(paragraph.classList.contains("osd-anchor-active")).toBe(true);
    expect(document.activeElement).toBe(paragraph);
    expect(viewer.querySelectorAll(".osd-anchor-active")).toHaveLength(1);
    expect(paragraph.querySelector(".osd-citation")?.textContent).toBe("[1]");
    expect(paragraph.hasAttribute("onclick")).toBe(false);
    expect(viewer.querySelector("script, img")).toBeNull();

    await act(() => paragraph.click());
    await vi.waitFor(() => expect(viewer.querySelector(".osd-docx-editor form")).toBeTruthy());
    const edit = viewer.querySelector<HTMLFormElement>(".osd-docx-editor form")!;
    await act(() => fill(edit.querySelector("textarea")!, "The sample count was 25 [1]."));
    await act(() => submit(edit));
    const mutation = requests.mock.calls.find(([path]) => path === "/osd/docs/docx/edit")?.[1];
    expect(mutation).toMatchObject({ method: "POST", credentials: "same-origin" });
    expect(JSON.parse(String(mutation?.body))).toMatchObject({
      path: "paper.docx", in_place: true, edits: { 2: "The sample count was 25 [1]." },
    });
    await vi.waitFor(() => expect(requests.mock.calls.filter(([path]) => path === "/osd/docs/docx/preview-html").length).toBeGreaterThanOrEqual(2));
  });

  it("keeps LaTeX edits in the current session across Inspector modes", async () => {
    await act(() => render(<Shell />, root));
    await act(() => button("文稿").click());
    await act(() => button("编辑 LaTeX").click());
    const viewer = root.querySelector("#dock-osd-docs")!;
    await vi.waitFor(() => expect(viewer.querySelector(".osd-latex-split textarea")).toBeTruthy());
    const source = viewer.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    await act(() => fill(source, String.raw`\section{Results} $\frac{1}{2}$`));
    await vi.waitFor(() => expect(viewer.querySelector("math mfrac")).toBeTruthy());
    await act(() => button("画布").click());
    expect(viewer.classList.contains("hidden")).toBe(true);
    await act(() => button("文稿").click());
    expect(viewer.classList.contains("hidden")).toBe(false);
    expect(source.value).toContain("Results");
    await vi.waitFor(() => expect(viewer.querySelector("math mfrac")).toBeTruthy());
  });

  it("jumps to a PDF page and highlights the verified quote across layout whitespace", async () => {
    mockRoutes({
      "/docs/pdf/pages": { pages: [{ page_number: 1, text: "Cover" }, { page_number: 2, text: "The observed\nchange was small." }] },
      "/docs/pdf/find-quote": { found: true, matches: [{ page_number: 2, start: 4, end: 19, text: "observed\nchange" }] },
    });
    await act(() => render(<Shell />, root));
    await act(() => button("文稿").click());
    const viewer = root.querySelector("#dock-osd-docs")!;
    const open = viewer.querySelector<HTMLFormElement>(".osd-open-document")!;
    await act(() => fill(open.querySelector("input")!, "notes.pdf"));
    await act(() => submit(open));
    await vi.waitFor(() => expect(viewer.querySelector('[data-page-number="1"]')?.textContent).toContain("Cover"));
    const search = viewer.querySelector<HTMLInputElement>('input[type="search"]')!;
    await act(() => fill(search, "observed change"));
    await act(() => submit(search.form!));
    await vi.waitFor(() => expect(viewer.querySelector('[data-page-number="2"] mark')?.textContent).toBe("observed\nchange"));
  });

  it("does not duplicate sessionLatest when the inspector and review pane both mount", async () => {
    currentId.value = "sess-dup-1";
    const requests = mockRoutes({
      "/review/session-latest": { status: "verified", session_id: "sess-dup-1" },
    });
    await act(() => render(<Shell />, root));
    await act(() => button("核查").click());
    const review = root.querySelector("#dock-osd-review")!;
    await vi.waitFor(() => expect(review.querySelector("form")).toBeTruthy());
    await vi.waitFor(() => expect(review.textContent).toContain("已通过审阅"));
    await new Promise((resolve) => setTimeout(resolve, 30));
    const latestCalls = requests.mock.calls.filter(([url]) => String(url).includes("/review/session-latest"));
    expect(latestCalls).toHaveLength(1);
  });

  it("routes non-rich artifact anchors without forcing the docs tab", async () => {
    currentId.value = "sess-loc-1";
    const locators: unknown[] = [];
    const onReveal = (event: Event) => locators.push((event as CustomEvent).detail);
    window.addEventListener("osd:reveal-locator", onReveal);
    try {
      mockRoutes({
        "/review/session-latest": {
          status: "completed_with_issues",
          findings: [{
            severity: "high",
            category: "figure_issue",
            evidence: "Check figure axes.",
            anchor: { kind: "image", target: "fig.png", index: 0 },
          }],
        },
      });
      await act(() => render(<Shell />, root));
      await act(() => button("核查").click());
      const review = root.querySelector("#dock-osd-review")!;
      await vi.waitFor(() => expect(review.textContent).toContain("Check figure axes."));
      await act(() => review.querySelector<HTMLElement>(".osd-finding")!.click());
      expect(locators).toHaveLength(1);
      expect(locators[0]).toMatchObject({ kind: "image", target: "fig.png", index: 0 });
      expect(review.classList.contains("hidden")).toBe(false);
      expect(root.querySelector("#dock-osd-docs")!.classList.contains("hidden")).toBe(true);
    } finally {
      window.removeEventListener("osd:reveal-locator", onReveal);
    }
  });
});


describe("OpenSciDesk quick slot bar", () => {
  const slotPayload = (
    reviewerModel: string,
    opts: { reviewMode?: string; secondProvider?: boolean } = {},
  ) => ({
    "/providers": {
      providers: [
        { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["a"] },
        ...(opts.secondProvider
          ? [{ name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["glm-5.3"] }]
          : []),
      ],
      presets: [],
      default_provider: "openai",
      default_model: "openai/a",
      reviewer_model: reviewerModel,
    },
    "/settings": {
      settings: {
        "llm.default_model": "openai/a",
        "llm.reviewer_model": reviewerModel,
        "review.mode": opts.reviewMode ?? "auto_fix",
        "review.reviewer_token_ratio_cap": 0.15,
        "review.max_repair_rounds": 2,
      },
    },
  });

  it("reflects automatic, explicit, missing, and off reviewer states on the review pill", async () => {
    mockRoutes(slotPayload("", { secondProvider: true }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：开"));
    await act(() => render(null, root));

    mockRoutes(slotPayload("glm/glm-5.3", { secondProvider: true }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：开"));
    await act(() => render(null, root));

    mockRoutes(slotPayload("", { secondProvider: false }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：仅基础核查"));
    await act(() => render(null, root));

    mockRoutes(slotPayload("", { reviewMode: "off" }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：关"));
  });

  it("hides the dual-slot bar in Simple mode unless a second model slot is configured", async () => {
    const unconfigured = mockRoutes(slotPayload("", { secondProvider: false }));
    await act(() => render(<DualSlotBar />, root));
    await vi.waitFor(() => expect(unconfigured).toHaveBeenCalled());
    await vi.waitFor(() => expect(root.querySelector(".osd-dual-slot")).toBeNull());

    await act(() => render(null, root));
    await act(() => setCustomizeExpertMode(true));
    await act(() => render(<DualSlotBar />, root));
    await vi.waitFor(() => expect(root.querySelector(".osd-dual-slot")).not.toBeNull());

    await act(() => render(null, root));
    await act(() => setCustomizeExpertMode(false));
    const configured = mockRoutes(slotPayload("glm/glm-5.3", { secondProvider: true }));
    await act(() => render(<DualSlotBar />, root));
    await vi.waitFor(() => expect(configured).toHaveBeenCalled());
    await vi.waitFor(() => expect(root.querySelector(".osd-dual-slot")).not.toBeNull());
  });
});


describe("connector settings", () => {
  it("updates a connector preference", async () => {
    const requests = mockRoutes({
      "/connectors/catalog": { enabled_count: 1, categories: [{ id: "literature", label_zh: "文献", total: 1, enabled: 1 }], databases: [{ id: "pubmed", label: "PubMed", description: "文献检索", category: "literature", category_label_zh: "文献", enabled: true, default_enabled: true }] },
      "/connectors/preferences": { ok: true },
    });
    await act(() => render(<ConnectorSettings />, root));
    await vi.waitFor(() => expect(root.querySelector('[aria-label="PubMed 开关"]')).toBeTruthy());
    await act(() => root.querySelector<HTMLButtonElement>('[aria-label="PubMed 开关"]')!.click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/connectors/preferences", expect.objectContaining({ method: "PUT", body: JSON.stringify({ id: "pubmed", enabled: false }) })));
  });

  it("preserves masked search pool keys when left blank and replaces them when entered", async () => {
    const requests = mockRoutes({
      "/connectors/web-pool": (init?: RequestInit) => init?.method === "PUT" ? { web_pool: {} } : { web_pool: { providers: [{ name: "tavily", enabled: true, key_count: 1, ready: true, priority: 7 }], keyless_fallback: true } },
    });
    await act(() => render(<ConnectorSettings />, root));
    await vi.waitFor(() => expect(root.textContent).toContain("已配置 1 个密钥"));
    expect(button("保存搜索引擎").disabled).toBe(false);
    await act(() => button("保存搜索引擎").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/connectors/web-pool", expect.objectContaining({ method: "PUT", body: JSON.stringify({ web_pool: { providers: [{ name: "tavily", enabled: true, keys: [], preserve_keys: true, priority: 7 }], keyless_fallback: true } }) })));
    await vi.waitFor(() => expect(requests.mock.calls.filter(([url]) => url === "/osd/connectors/web-pool")).toHaveLength(3));
    await vi.waitFor(() => expect(button("保存搜索引擎").disabled).toBe(false));
    await act(() => fill(root.querySelector<HTMLTextAreaElement>('[aria-label="tavily API 密钥"]')!, "first,second"));
    await act(() => button("保存搜索引擎").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/connectors/web-pool", expect.objectContaining({ method: "PUT", body: JSON.stringify({ web_pool: { providers: [{ name: "tavily", enabled: true, keys: ["first", "second"], priority: 7 }], keyless_fallback: true } }) })));
  });

  it("updates and removes an installed MCP server", async () => {
    const requests = mockRoutes({
      "/mcp/servers": { servers: [{ id: "example", name: "Example", transport: "stdio", enabled: true }] },
      "/mcp/servers/example": { server: {}, deleted: true },
    });
    vi.stubGlobal("confirm", () => true);
    await act(() => render(<ConnectorSettings />, root));
    await vi.waitFor(() => expect(root.querySelector('[aria-label="Example 开关"]')).toBeTruthy());
    await act(() => root.querySelector<HTMLButtonElement>('[aria-label="Example 开关"]')!.click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/mcp/servers/example", expect.objectContaining({ method: "PATCH", body: JSON.stringify({ enabled: false }) })));
    await vi.waitFor(() => expect(button("删除").disabled).toBe(false));
    await act(() => button("删除").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/mcp/servers/example", expect.objectContaining({ method: "DELETE" })));
  });

  it("hides 62-connector grid and MCP in Simple mode while keeping WebPool accessible", async () => {
    mockRoutes({
      "/connectors/catalog": { enabled_count: 21, categories: [], databases: [{ id: "pubmed", label: "PubMed", category: "literature", category_label_zh: "文献", enabled: true, default_enabled: true }] },
      "/connectors/web-pool": { web_pool: { providers: [{ name: "tavily", enabled: false, key_count: 0, ready: false }], keyless_fallback: true } },
    });
    await act(() => render(<ConnectorSettings expert={false} />, root));
    await vi.waitFor(() => expect(root.textContent).toContain("已启用 21 / 1 个科研数据库"));
    expect(root.textContent).not.toContain("测一测");
    expect(root.querySelector("#osd-mcp-registry")).toBeNull();
    expect(root.querySelector(".osd-grid")).toBeNull();
    expect(root.querySelector('textarea[aria-label="tavily API 密钥"]')).toBeTruthy();
  });

  it("renders ToolUniverse card in Simple mode and handles install and ready controls", async () => {
    const tuPreset = (ready: boolean, enabled: boolean, phase = "idle") => ({
      presets: [
        {
          id: "tooluniverse",
          name: "ToolUniverse",
          description: "Compact Mode 2,700+ tools",
          estimated_size_mb: 586,
          optional_env_keys: ["NCBI_API_KEY"],
          runtime: {
            status: ready ? "managed_venv" : "not_installed",
            ready,
            platform_supported: true,
            managed_installed: ready,
            estimated_size_mb: 586,
          },
          install_status: { phase, message: phase === "installing" ? "正在安装…" : "", log_tail: [] },
          installed: ready,
          enabled,
          server_id: "tooluniverse",
          server: ready ? { id: "tooluniverse", env: { NCBI_API_KEY: "***" } } : null,
        },
      ],
    });
    let installed = false;
    const requests = mockRoutes({
      "/mcp/presets": () => tuPreset(installed, installed),
      "/mcp/presets/tooluniverse/install": () => {
        installed = true;
        return { ok: true, preset_id: "tooluniverse", runtime: { status: "managed_venv", ready: true, platform_supported: true }, install_status: { phase: "ready" }, server: { id: "tooluniverse" } };
      },
      "/mcp/presets/tooluniverse/status": () => ({ preset: tuPreset(true, true).presets[0], runtime: { status: "managed_venv", ready: true, platform_supported: true }, install_status: { phase: "ready" }, server: { id: "tooluniverse" } }),
      "/mcp/servers/tooluniverse/probe": { ok: true, tools: [{ name: "find_tools" }, { name: "execute_tool" }] },
      "/mcp/servers/tooluniverse": (init?: RequestInit) => ({ server: { id: "tooluniverse", enabled: init?.method === "PATCH" ? false : true } }),
    });
    await act(() => render(<ConnectorSettings expert={false} />, root));
    await vi.waitFor(() => expect(root.querySelector("#osd-tooluniverse-card")).toBeTruthy());
    expect(root.textContent).toContain("待一键安装（约 586 MB）");
    await act(() => button("一键安装并启用").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/mcp/presets/tooluniverse/install", expect.objectContaining({ method: "POST" })));
    await vi.waitFor(() => expect(root.querySelector('[aria-label="ToolUniverse 开关"]')).toBeTruthy());
    expect(root.textContent).toContain("已就绪 · Compact Mode");
    await act(() => button("测试连接").click());
    await vi.waitFor(() => expect(root.textContent).toContain("find_tools、execute_tool"));
    await act(() => root.querySelector<HTMLButtonElement>('[aria-label="ToolUniverse 开关"]')!.click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/osd/mcp/servers/tooluniverse", expect.objectContaining({ method: "PATCH", body: JSON.stringify({ enabled: false }) })));
  });

  it("loads and saves critical review prompt settings and project redlines", async () => {
    const promptPayload = {
      ok: true,
      config: {
        rigor_profile: "brutal_peer_review",
        custom_reviewer_prompt: "",
        project_redlines: "",
        enable_pushback_protocol: true,
      },
      profiles: [
        { id: "brutal_peer_review", label_zh: "严格批判同行审阅（默认）", label_en: "Adversarial", description_zh: "对抗式审阅", description_en: "Adversarial" },
        { id: "strict_submission", label_zh: "投稿与标书预检", label_en: "Strict", description_zh: "投稿预检", description_en: "Strict" },
      ],
      active_domain_pack: { id: "test_pack", name_zh: "示例领域包", review_checklist: ["核验示例测量"] },
      effective_system_prompt: "Adversarial rubric + 核验示例测量",
      effective_repair_prompt: "Push back with falsifiable evidence",
    };
    const requests = mockRoutes({
      "/models/slots": { slots: { author_profile_id: "a", reviewer_profile_id: "b", review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2 } },
      "/packs/list": { packs: [{ id: "test_pack", name_zh: "示例领域包" }], active: { id: "test_pack", name_zh: "示例领域包" } },
      "/review/prompt": (init?: RequestInit) => init?.method === "PUT"
        ? { ...promptPayload, config: { ...promptPayload.config, project_redlines: "Check pseudobulk" } }
        : promptPayload,
    });
    await act(() => {
      openCust("review");
      render(<Customize />, root);
    });
    await vi.waitFor(() => expect(root.querySelector("#osd-review-prompt")?.textContent).toContain("Adversarial rubric"));
    const areas = root.querySelectorAll<HTMLTextAreaElement>("#osd-review-prompt textarea");
    await act(() => fill(areas[0]!, "Check pseudobulk"));
    await act(() => button("保存审阅提示词").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith(
      "/osd/review/prompt",
      expect.objectContaining({ method: "PUT" }),
    ));
  });

  it("loads and saves Voice x Tone x Surface writing profile and GitHub skill hub", async () => {
    const writingPayload = {
      ok: true,
      profile: {
        voice_rules: "",
        default_tone: "lab_notebook",
        default_surface: "analysis_report",
        dont_use_words: [],
        preferred_terms: [],
      },
      tones: [
        { id: "lab_notebook", label_zh: "实验记录本（直接克制，默认）", label_en: "Lab Notebook" },
        { id: "academic", label_zh: "学术期刊投稿（严谨实证）", label_en: "Academic" },
      ],
      surfaces: [
        { id: "analysis_report", label_zh: "分析报告（Markdown / 表格）", label_en: "Analysis Report" },
      ],
      rendered_prompt: "Tone: Lab Notebook",
    };
    const requests = mockRoutes({
      "/models/slots": { slots: { author_profile_id: "a", reviewer_profile_id: "b", review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2 } },
      "/packs/list": { packs: [{ id: "general_science", name_zh: "通用科研默认包" }], active: { id: "general_science", name_zh: "通用科研默认包" } },
      "/review/prompt": { ok: true, config: { rigor_profile: "brutal_peer_review", custom_reviewer_prompt: "", project_redlines: "", enable_pushback_protocol: true }, profiles: [], effective_system_prompt: "", effective_repair_prompt: "" },
      "/review/writing-profile": (init?: RequestInit) => init?.method === "PUT"
        ? { ...writingPayload, profile: { ...writingPayload.profile, dont_use_words: ["delve into"] } }
        : writingPayload,
      "/skills/catalog": { skills: [] },
      "/skills/github/bundles": { ok: true, bundles: [] },
      "/skills/github/preview": {
        ok: true,
        repo: "example/skills",
        ref: "HEAD",
        skills: [
          { name: "mit-skill", license: "MIT", permitted: true, description: "Good" },
          { name: "closed-skill", license: "Proprietary", permitted: false, blocked_reason: "disallowed license: Proprietary" },
        ],
      },
      "/skills/github/install": { ok: true, installed: [{ name: "mit-skill" }] },
    });
    await act(() => {
      openCust("review");
      render(<Customize />, root);
    });
    await vi.waitFor(() => expect(root.querySelector<HTMLTextAreaElement>("#osd-writing-profile textarea")?.disabled).toBe(false));
    const wpAreas = root.querySelectorAll<HTMLTextAreaElement>("#osd-writing-profile textarea");
    await act(() => fill(wpAreas[1]!, "delve into"));
    await vi.waitFor(() => expect(button("保存写作偏好").disabled).toBe(false));
    await act(() => button("保存写作偏好").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith(
      "/osd/review/writing-profile",
      expect.objectContaining({ method: "PUT" }),
    ));

    // Skills tab is hidden per G11 and redirects back to General.
    await act(() => {
      openCust("skills");
      render(<Customize />, root);
    });
    expect(root.querySelector("#osd-github-skills")).toBeNull();
  });

  it("loads and switches active session specialist from SpecialistPill", async () => {
    currentId.value = "sess-spec-1";
    let active: { name: string; source: string } | null = null;
    const requests = mockRoutes({
      "/providers": {
        providers: [
          { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["a"] },
          { name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["b"] },
        ],
        presets: [],
        default_provider: "openai",
        default_model: "openai/a",
        reviewer_model: "glm/b",
      },
      "/settings": {
        settings: {
          "llm.default_model": "openai/a",
          "llm.reviewer_model": "glm/b",
          "review.mode": "auto_fix",
          "review.reviewer_token_ratio_cap": 0.15,
          "review.max_repair_rounds": 2,
        },
      },
      "/specialists/session": (init?: RequestInit) => {
        if (init?.method === "PUT") {
          const body = JSON.parse(String(init.body || "{}"));
          active = body.name ? { name: body.name, source: body.name === "DOCKING_QA" ? "custom" : "builtin" } : null;
        }
        return {
          ok: true,
          session_id: "sess-spec-1",
          active,
          available: [
            { name: "DOCKING_QA", description: "Docking audit", source: "custom", enabled: true },
            { name: "SCIENTIST", description: "Primary research agent", source: "builtin", enabled: true },
          ],
        };
      },
    });
    await act(() => render(<Shell />, root));
    const select = await vi.waitFor(() => {
      const found = root.querySelector<HTMLSelectElement>(".osd-specialist-select");
      expect(found).toBeTruthy();
      return found!;
    });
    await vi.waitFor(() => expect([...select.options].map((o) => o.value)).toContain("DOCKING_QA"));
    await act(() => {
      select.value = "DOCKING_QA";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await vi.waitFor(() =>
      expect(requests).toHaveBeenCalledWith(
        "/osd/specialists/session",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
    expect(select.value).toBe("DOCKING_QA");
  });

  it("renders merged L1+L2 findings in ReviewPane and saves Expert short_turn_min_tokens", async () => {
    currentId.value = "sess-rev-1";
    const locators: unknown[] = [];
    const onReveal = (event: Event) => locators.push((event as CustomEvent).detail);
    window.addEventListener("osd:reveal-locator", onReveal);
    try {
      const requests = mockRoutes({
        "/providers": {
          providers: [
            { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["a"] },
            { name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["b"] },
          ],
          presets: [],
          default_provider: "openai",
          default_model: "openai/a",
          reviewer_model: "glm/b",
        },
        "/settings": (init?: RequestInit) => {
          if (init?.method === "PATCH") {
            const body = JSON.parse(String(init.body || "{}"));
            return {
              settings: {
                "llm.default_model": "openai/a",
                "llm.reviewer_model": "glm/b",
                "review.mode": "auto_fix",
                "review.reviewer_token_ratio_cap": 0.15,
                "review.max_repair_rounds": 2,
                "review.short_turn_min_tokens": body["review.short_turn_min_tokens"] ?? 0,
              },
            };
          }
          return {
            settings: {
              "llm.default_model": "openai/a",
              "llm.reviewer_model": "glm/b",
              "review.mode": "auto_fix",
              "review.reviewer_token_ratio_cap": 0.15,
              "review.max_repair_rounds": 2,
              "review.short_turn_min_tokens": 0,
            },
          };
        },
        "/packs/list": { packs: [{ id: "general_science", name_zh: "通用科研默认包" }], active: { id: "general_science", name_zh: "通用科研默认包" } },
        "/review/session-latest": {
          status: "completed_with_issues",
          gate_receipt: {
            passed: false,
            tokens_used: 0,
            findings: [{
              severity: "high",
              category: "row_count_mismatch",
              claim_ref: "N=10",
              evidence: "Declared N=10 but table has 5 rows.",
              anchor: { kind: "csv_cell", target: "cohort.csv", index: 1 },
            }],
          },
          audit: {
            verdict: "fail",
            findings: [{
              severity: "medium",
              category: "uncontrolled_confounder",
              claim_ref: "Batch",
              evidence: "Batch effect unadjusted.",
              anchor: { kind: "markdown_line", target: "candidate", index: 2 },
            }],
          },
        },
      });
      await act(() => render(<Shell />, root));
      await act(() => button("文稿").click());
      const readiness = root.querySelector("#dock-osd-docs .osd-readiness");
      expect(readiness?.textContent).toContain("交付前核对");
      await act(() => button("核查").click());
      const review = root.querySelector("#dock-osd-review")!;
      await vi.waitFor(() => expect(review.textContent).toContain("Declared N=10"));
      expect(review.textContent).toContain("Batch effect unadjusted.");
      await act(() => review.querySelector<HTMLElement>(".osd-finding")!.click());
      expect(locators).toHaveLength(1);

      await act(() => {
        openCust("review");
        render(<Customize />, root);
      });
      await act(() => root.querySelector<HTMLButtonElement>('[data-cust-mode="expert"]')!.click());
      const shortSelect = root.querySelector<HTMLSelectElement>('select[aria-label="短回复独立审阅最低配额"]')!;
      expect(shortSelect).toBeTruthy();
      await act(() => {
        shortSelect.value = "384";
        shortSelect.dispatchEvent(new Event("change", { bubbles: true }));
      });
      await vi.waitFor(() => expect(button("保存审阅策略").disabled).toBe(false));
      await act(() => button("保存审阅策略").click());
      await vi.waitFor(() =>
        expect(requests).toHaveBeenCalledWith(
          "/v2/settings",
          expect.objectContaining({
            method: "PATCH",
            body: expect.stringContaining('"review.short_turn_min_tokens":384'),
          }),
        ),
      );
    } finally {
      window.removeEventListener("osd:reveal-locator", onReveal);
    }
  });

  it("uses natural Chinese labels, separates hard review rules from personal writing preferences, and uses local system CJK typography", async () => {
    const prevLang = LANG;
    await setLang("zh");
    try {
      mockRoutes({
        "/models/slots": { slots: { author_profile_id: "a", reviewer_profile_id: "b", review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2 } },
        "/packs/list": { packs: [{ id: "general_science", name_zh: "通用科研" }], active: { id: "general_science", name_zh: "通用科研" } },
        "/review/prompt": { ok: true, config: { rigor_profile: "brutal_peer_review", custom_reviewer_prompt: "", project_redlines: "", enable_pushback_protocol: true }, profiles: [], effective_system_prompt: "", effective_repair_prompt: "" },
        "/review/writing-profile": {
          ok: true,
          profile: { voice_rules: "", default_tone: "lab_notebook", default_surface: "analysis_report", dont_use_words: [], preferred_terms: [] },
          tones: [{ id: "lab_notebook", label_zh: "实验记录本（直接克制，默认）" }],
          surfaces: [{ id: "analysis_report", label_zh: "分析报告（Markdown / 表格）" }],
        },
        "/connectors/catalog": { enabled_count: 1, categories: [], databases: [] },
        "/connectors/web-pool": { web_pool: { providers: [{ name: "tavily", enabled: false, key_count: 0, ready: false }], keyless_fallback: true } },
        "/migration/memories": { memories: [] },
        "/compute/ssh-hosts": { hosts: [], runbooks: [] },
        "/compute/nim/catalog": { models: [] },
      });
      await act(() => {
        openCust("review");
        setCustomizeExpertMode(true);
        render(<Customize />, root);
      });
      const tabLabels = [...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.textContent?.trim());
      expect(tabLabels).toContain("审阅与写作");
      expect(tabLabels).toContain("研究记录");
      expect(tabLabels).toContain("计算与服务器");
      for (const jargon of ["禁词", "兜底", "证据记忆", "远端算力", "审阅与红线"]) {
        expect(tabLabels.join(" ")).not.toContain(jargon);
      }

      const promptSection = root.querySelector("#osd-review-prompt")!;
      const writingSection = root.querySelector("#osd-writing-profile")!;
      expect(promptSection).toBeTruthy();
      expect(writingSection).toBeTruthy();
      expect(promptSection.contains(writingSection)).toBe(false);
      expect(promptSection.textContent).toContain("审阅规则（每行一条）");
      expect(promptSection.textContent).not.toContain("硬规则");
      expect(root.textContent).not.toContain(".openai4s");
      expect(writingSection.textContent).toContain("禁用词");
      expect(writingSection.textContent).not.toContain("禁词");
      expect(writingSection.textContent).not.toContain("黑名单");

      await act(() => root.querySelector<HTMLButtonElement>('[data-tab="connectors"]')!.click());
      await vi.waitFor(() => expect(root.querySelector("#osd-connector-grid")?.textContent).toContain("自动使用公开检索"));
      expect(root.querySelector("#osd-connector-grid")?.textContent).not.toContain("兜底");

      await act(() => root.querySelector<HTMLButtonElement>('[data-tab="memory"]')!.click());
      await vi.waitFor(() => expect(root.querySelector("#osd-evidence-memory")?.textContent).toContain("研究记录"));
      expect(root.querySelector("#osd-evidence-memory")?.textContent).not.toContain("证据记忆");
      expect(root.querySelector("#osd-evidence-memory")?.textContent).not.toContain("[stated]");

      await act(() => root.querySelector<HTMLButtonElement>('[data-tab="compute"]')!.click());
      await vi.waitFor(() => expect(root.querySelector("#osd-ssh-runbook")?.textContent).toContain("远程服务器"));
      expect(root.querySelector("#osd-local-packages")?.textContent).toContain("单细胞与转录组");
      expect(root.querySelector("#cust-content")?.textContent).not.toContain("远端算力");

      const osdCss = readFileSync("src/styles/osd.css", "utf8");
      const customizeCss = readFileSync("src/components/customize/customize.css", "utf8");
      const onboardingCss = readFileSync("src/components/onboarding/onboarding.css", "utf8");
      for (const css of [osdCss, customizeCss, onboardingCss]) {
        expect(css).not.toMatch(/https?:\/\//i);
        expect(css).not.toMatch(/@import/i);
      }
      const motionCss = readFileSync("src/styles/motion.css", "utf8");
      expect(motionCss).not.toMatch(/https?:\/\//i);
      expect(motionCss).not.toMatch(/@import/i);
    } finally {
      await setLang(prevLang);
    }
  });

  it("switches sidebar host label, renders local/remote host tabs, structured reproducibility form, and calm missing-snapshot notice", async () => {
    const requests = mockRoutes({
      "/compute/local-host": {
        os_label: "Linux 5.15.0 (x86_64)",
        python_version: "3.10.12",
        cpu: { cores: 4, load_1m: 0.4, load_5m: 0.5, load_15m: 0.3 },
        memory: { total_gb: 8.3, used_gb: 3.2, available_gb: 5.1, used_pct: 38.6 },
        disk: { total_gb: 120.0, used_gb: 42.0, free_gb: 78.0, used_pct: 35.0 },
        gpu: { available: false, name: null, count: 0 },
        sandbox: { backend: "bubblewrap", available: true },
        active_kernels: 1,
        environments: [{ name: "python", language: "python", version: "3.11.18", package_count: 299, runnable: true }],
      },
      "/compute/ssh-hosts": {
        hosts: [{
          alias: "cluster", provider: "ssh:cluster", hostname: "cluster.example", user: "analyst", port: 22,
          runbook: { provider: "ssh:cluster", memory_md: "cpus: 96\nmem_mb: 386600\n", memory_rev: 2, environments: [], data_roots: [], scheduler: "at", remote_residency_threshold_mb: 100 },
        }],
        runbooks: [],
      },
      "/models/slots": { slots: { author_profile_id: "a", reviewer_profile_id: "b", review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2 } },
      "/review/plans": { plans: [], verified: true },
      "/review/freeze-plan": { record: { sequence: 1, plan_hash: "abcdef1234567890", plan: { population: "OA" } } },
    });
    if (!("showModal" in HTMLDialogElement.prototype)) {
      Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, writable: true, value: () => {} });
    }
    if (!("close" in HTMLDialogElement.prototype)) {
      Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, writable: true, value: () => {} });
    }
    const showModalSpy = vi.spyOn(HTMLDialogElement.prototype, "showModal").mockImplementation(() => {});
    const closeSpy = vi.spyOn(HTMLDialogElement.prototype, "close").mockImplementation(() => {});
    try {
      currentId.value = "sess-host-1";
      await act(() => render(<Shell />, root));
      const hostBtn = root.querySelector<HTMLButtonElement>("#osd-jobs-btn")!;
      expect(hostBtn.textContent?.trim()).toBe("主机");
      expect(root.querySelector(".osd-pill-caret")).toBeTruthy();
      expect(root.querySelector(".osd-pill-dot")).toBeTruthy();

      await act(() => hostBtn.click());
      await vi.waitFor(() => expect(root.textContent).toContain("38.6%"));
      expect(root.textContent).toContain("本地主机");
      expect(root.textContent).toContain("远程主机");
      expect(root.textContent).toContain("299 个包");

      await act(() => button("远程主机").click());
      await vi.waitFor(() => expect(root.textContent).toContain("96 核 CPU"));
      expect(root.textContent).not.toContain("切换主机说明");

      await act(() => button("复现").click());
      const lineagePane = root.querySelector("#dock-osd-lineage")!;
      await vi.waitFor(() => expect(lineagePane.textContent).toContain("让 AI 评估并整理方案"));
      const summary = Array.from(lineagePane.querySelectorAll("summary")).find((el) =>
        el.textContent?.includes("手动记录分析方案"),
      )!;
      await act(() => summary.click());
      const popInput = lineagePane.querySelector<HTMLInputElement>("input")!;
      await act(() => fill(popInput, "OA cohort (n=38)"));
      await act(() => submit(lineagePane.querySelector("form")!));
      await vi.waitFor(() =>
        expect(requests).toHaveBeenCalledWith(
          "/osd/review/freeze-plan",
          expect.objectContaining({ method: "POST", body: JSON.stringify({ session_id: "sess-host-1", plan: { population: "OA cohort (n=38)" } }) }),
        ),
      );
    } finally {
      showModalSpy.mockRestore();
      closeSpy.mockRestore();
    }
  });

  it("renders calm Chinese missing-environment note instead of raw English retry box", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.includes("/environment")) {
          return Response.json(
            { error: "no environment snapshot was recorded for this version", code: "environment_snapshot_unavailable" },
            { status: 404 },
          );
        }
        return Response.json({ plans: [], verified: true });
      }),
    );
    await act(() =>
      render(
        <LineagePane
          scope={{ project_id: "p1", session_id: "s1" }}
          files={[{ id: "a1", filename: "OA_SF_lipids.csv", version_id: "v1", checksum: "d4565dd9f9093a5b" }]}
        />,
        root,
      ),
    );
    await vi.waitFor(() => expect(root.textContent).toContain("未关联代码运行环境"));
    expect(root.textContent).not.toContain("no environment snapshot");
    expect(root.textContent).not.toContain("重试");
    expect(root.textContent).toContain("d4565dd9…");
  });

  it("switches right-dock tabs, DualSlotBar, and LineagePane to English when lang is en", async () => {
    const prevLang = LANG;
    await setLang("en");
    try {
      currentId.value = "sess-en-1";
      mockRoutes({
        "/providers": {
          providers: [
            { name: "openai", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["a"] },
            { name: "glm", kind: "openai_chat", base_url: "", has_credential: true, is_local: false, models: ["b"] },
          ],
          presets: [],
          default_provider: "openai",
          default_model: "openai/a",
          reviewer_model: "glm/b",
        },
        "/settings": {
          settings: {
            "llm.default_model": "openai/a",
            "llm.reviewer_model": "glm/b",
            "review.mode": "auto_fix",
            "review.reviewer_token_ratio_cap": 0.15,
            "review.max_repair_rounds": 2,
          },
        },
        "/specialists/session": { ok: true, session_id: "sess-en-1", active: null, available: [] },
        "/review/plans": { plans: [], verified: true },
        "/review/session-latest": { status: "not_reviewed" },
      });
      await act(() => render(<Shell />, root));
      for (const label of ["Canvas", "Docs", "Review", "Repro"]) {
        expect(button(label, root.querySelector(".osd-dock-head")!)).toBeTruthy();
      }
      expect(root.querySelector(".osd-specialist-pill .osd-pill-label")?.textContent?.trim()).toBe("Role");
      expect(button("Review: On", root.querySelector(".osd-dual-slot")!)).toBeTruthy();

      await act(() => button("Repro").click());
      const lineage = root.querySelector("#dock-osd-lineage")!;
      await vi.waitFor(() => {
        expect(lineage.textContent).toContain("Analysis method & records");
        expect(lineage.textContent).toContain("Let AI assess and draft the plan");
        expect(lineage.textContent).toContain("No frozen plan saved yet; AI currently picks the analysis method from the data.");
      });
    } finally {
      await setLang(prevLang);
    }
  });

  it("supports viewing, adding, and superseding user-confirmed profile memories", async () => {
    const requests: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let profileRows = [
      { id: 101, body: "姓名：张明（生物信息学研究员）", evidence_tier: "stated", scope: "profile", origin: "user" },
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const method = init?.method ?? "GET";
        const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
        requests.push({ url: input, method, body });
        if (input.includes("/migration/memories/supersede")) {
          profileRows = [{ id: 102, body: String(body?.new_body ?? ""), evidence_tier: "stated", scope: "profile", origin: "user" }];
          return Response.json({ ok: true, memory: profileRows[0] });
        }
        if (input.includes("/migration/memories") && method === "POST") {
          const added = { id: 103, body: String(body?.body ?? ""), evidence_tier: "stated", scope: "profile", origin: "user" };
          profileRows = [...profileRows, added];
          return Response.json({ ok: true, memory: added });
        }
        if (input.includes("/migration/memories")) {
          const isProfile = input.includes("scope=profile");
          return Response.json({ ok: true, memories: isProfile ? profileRows : [] });
        }
        return Response.json({ ok: true });
      }),
    );

    await act(() => render(<EvidenceMemoryManager />, root));
    expect(root.querySelector('input[placeholder="留空查看全部课题"]')).not.toBeNull();

    await act(() => button("个人档案（跨课题）", root).click());
    await vi.waitFor(() => expect(root.textContent).toContain("个人档案仅由您本人维护"));
    expect(root.querySelector('input[placeholder="留空查看全部课题"]')).toBeNull();
    await vi.waitFor(() => expect(root.textContent).toContain("张明（生物信息学研究员）"));
    expect(requests.some((r) => r.method === "GET" && r.url.includes("scope=profile"))).toBe(true);

    const textarea = root.querySelector<HTMLTextAreaElement>("#osd-evidence-memory textarea")!;
    await act(() => {
      textarea.value = "主要研究方向：转录组与临床队列统计";
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(() => button("添加记录", root).click());
    await vi.waitFor(() =>
      expect(requests.some((r) => r.method === "POST" && !r.url.includes("/supersede") && r.body?.scope === "profile")).toBe(true),
    );
    await vi.waitFor(() => expect(root.textContent).toContain("主要研究方向：转录组与临床队列统计"));

    await act(() => button("更新并替代", root).click());
    await act(() => {
      textarea.value = "张明（生物信息学研究员、临床数据中心课题组）";
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(() => button("保存更新", root).click());
    await vi.waitFor(() =>
      expect(requests.some((r) => r.url.includes("/supersede") && r.body?.scope === "profile" && r.body?.old_id === 101)).toBe(true),
    );
  });

  it("supports foolproof GUI SSH server setup, key generation, connection testing, and on-demand package presets in Simple mode", async () => {
    const requests: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let hasKey = false;
    let hosts: Array<Record<string, unknown>> = [];
    vi.stubGlobal("confirm", vi.fn(() => true));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const method = init?.method ?? "GET";
        const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
        requests.push({ url: input, method, body });
        if (input === "/osd/compute/ssh-key") {
          if (method === "POST") hasKey = true;
          return Response.json(
            hasKey
              ? {
                  has_key: true,
                  public_key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest openscidesk",
                  fingerprint: "SHA256:test",
                  install_command: "mkdir -p ~/.ssh && printf ok >> ~/.ssh/authorized_keys",
                }
              : { has_key: false },
          );
        }
        if (input === "/osd/compute/ssh-hosts" && method === "GET") {
          return Response.json({ hosts, runbooks: [] });
        }
        if (input === "/osd/compute/ssh-hosts" && method === "POST") {
          hosts = [
            {
              alias: body?.alias,
              provider: `ssh:${String(body?.alias ?? "")}`,
              hostname: body?.hostname,
              user: body?.user,
              port: body?.port ?? 22,
              managed: true,
              registered: true,
              runbook: {
                provider: `ssh:${String(body?.alias ?? "")}`,
                memory_md: "## Resources\ncpus: 32\nmem_mb: 65536\n",
                memory_rev: 1,
                environments: [],
                data_roots: [],
                scheduler: "ssh_detached",
                remote_residency_threshold_mb: 100,
              },
            },
          ];
          return Response.json({
            ok: true,
            host: hosts[0],
            test: { ok: true, alias: body?.alias, cpus: 32, mem_mb: 65536, gpu_count: 0, os: "Linux" },
            hosts,
          });
        }
        if (input === "/osd/compute/ssh-hosts/test" && method === "POST") {
          return Response.json({ ok: true, alias: body?.alias, cpus: 32, mem_mb: 65536, gpu_count: 0 });
        }
        if (input.startsWith("/osd/compute/ssh-hosts") && method === "DELETE") {
          hosts = [];
          return Response.json({ ok: true, hosts });
        }
        if (input === "/osd/compute/kernel/install" && method === "POST") {
          return Response.json({ ok: true, installed: body?.packages ?? [] });
        }
        if (input === "/osd/compute/local/hostinfo") {
          return Response.json({ python: "3.13.18", cpu_count: 8, ram_gb: 16 });
        }
        if (input === "/osd/compute/gpu") {
          return Response.json({ available: false });
        }
        if (input.includes("/environments") || input.includes("/osd/doctor")) {
          return Response.json({ environments: [] });
        }
        return Response.json({ ok: true });
      }),
    );

    await act(() => {
      openCust("compute");
      render(<Customize />, root);
    });
    expect(root.querySelector("#osd-nim-panel")).toBeNull();
    const sshPanel = root.querySelector("#osd-ssh-runbook")!;
    await vi.waitFor(() => expect(sshPanel.textContent).toContain("还没有添加远程服务器"));

    await act(() => button("+ 添加服务器", sshPanel).click());
    expect(sshPanel.querySelectorAll(".osd-field-error")).toHaveLength(0);

    await act(() => submit(sshPanel.querySelector("form")!));
    expect(sshPanel.textContent).toContain("请填写以字母或数字开头的英文名称");

    await vi.waitFor(() => expect(button("一键生成本机密钥", sshPanel).disabled).toBe(false));
    await act(() => button("一键生成本机密钥", sshPanel).click());
    await vi.waitFor(() => expect(sshPanel.textContent).toContain("复制一键授权命令"));

    await act(() => {
      fill(sshPanel.querySelector<HTMLInputElement>("#osd-ssh-alias")!, "lab-srv");
      fill(sshPanel.querySelector<HTMLInputElement>("#osd-ssh-hostname")!, "203.0.113.10");
      fill(sshPanel.querySelector<HTMLInputElement>("#osd-ssh-user")!, "alice");
      fill(sshPanel.querySelector<HTMLInputElement>("#osd-ssh-port")!, "22");
    });
    await act(() => submit(sshPanel.querySelector("form")!));

    await vi.waitFor(() => expect(sshPanel.textContent).toContain("lab-srv"));
    expect(sshPanel.textContent).toContain("32 核 CPU");
    expect(sshPanel.textContent).toContain("64 GB 内存");

    await act(() => button("测试连接", sshPanel).click());
    expect(requests.some((r) => r.url === "/osd/compute/ssh-hosts/test" && r.body?.alias === "lab-srv")).toBe(true);

    // Wait for test probe state to settle, then edit existing managed server connection
    await vi.waitFor(() => expect(button("编辑连接", sshPanel).disabled).toBe(false));
    await act(() => button("编辑连接", sshPanel).click());
    expect(sshPanel.textContent).toContain("编辑服务器连接信息");
    const editAliasInput = sshPanel.querySelector<HTMLInputElement>("#osd-ssh-alias")!;
    expect(editAliasInput.readOnly).toBe(true);
    await act(() => fill(sshPanel.querySelector<HTMLInputElement>("#osd-ssh-hostname")!, "203.0.113.11"));
    await act(() => submit(sshPanel.querySelector("form")!));
    await vi.waitFor(() =>
      expect(
        requests.some(
          (r) => r.url === "/osd/compute/ssh-hosts" && r.body?.alias === "lab-srv" && r.body?.hostname === "203.0.113.11",
        ),
      ).toBe(true),
    );

    const localPacks = root.querySelector("#osd-local-packages")!;
    const singleCellCard = [...localPacks.querySelectorAll(".osd-pack-card")].find((node) =>
      node.textContent?.includes("单细胞与转录组"),
    )!;
    expect(singleCellCard.textContent).toContain("约 280 MB");
    expect(singleCellCard.textContent).toContain("scanpy[harmony]==1.11.5");
    expect(localPacks.textContent).toContain("./scripts/setup.sh --with-kernel-envs");
    expect(requests.some((r) => r.url === "/osd/compute/kernel/install")).toBe(false);

    await act(() => button("移除", sshPanel).click());
    await vi.waitFor(() =>
      expect(requests.some((r) => r.method === "DELETE" && r.url.includes("alias=lab-srv"))).toBe(true),
    );
  });

  it("reads local host info from /osd/compute/local-host and syncs custom identity_file SSH key status", async () => {
    currentId.value = "sess-pkg-1";
    const requests: Array<{ url: string; method: string }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        const method = init?.method ?? "GET";
        requests.push({ url: input, method });
        if (input.startsWith("/osd/compute/ssh-key")) {
          if (input.includes("identity_file=")) {
            return Response.json({
              has_key: false,
              custom_identity_file: "~/.ssh/custom_ed25519",
              missing_public_key: true,
            });
          }
          return Response.json({ has_key: false });
        }
        if (input === "/osd/compute/ssh-hosts") {
          return Response.json({ hosts: [], runbooks: [] });
        }
        if (input === "/osd/compute/local-host") {
          return Response.json({
            python_version: "3.13.18",
            cpu: { cores: 8 },
            memory: { total_gb: 16 },
            gpu: { available: false },
          });
        }
        if (input.includes("/environments") || input.includes("/osd/doctor")) {
          return Response.json({
            environments: [
              {
                language: "python",
                packages: [
                  { name: "scikit-learn", installed: true },
                  { name: "plotly", installed: true },
                  { name: "networkx", installed: true },
                ],
              },
            ],
          });
        }
        return Response.json({ ok: true });
      }),
    );

    await act(() => {
      openCust("compute");
      render(<Customize />, root);
    });

    const localPacks = root.querySelector("#osd-local-packages")!;
    await vi.waitFor(() => expect(localPacks.textContent).toContain("Python 3.13.18"));
    expect(localPacks.textContent).toContain("8 CPU");
    expect(localPacks.textContent).toContain("16 GB RAM");
    const mlCard = [...localPacks.querySelectorAll(".osd-pack-card")].find((node) =>
      node.textContent?.includes("机器学习与交互图"),
    )!;
    await vi.waitFor(() => expect(mlCard.textContent).toContain("已安装"));
    expect(requests.some((r) => r.url === "/osd/compute/kernel/install")).toBe(false);

    const sshPanel = root.querySelector("#osd-ssh-runbook")!;
    await act(() => button("+ 添加服务器", sshPanel).click());
    const idInput = sshPanel.querySelector<HTMLInputElement>("#osd-ssh-identity")!;
    await act(() => fill(idInput, "~/.ssh/custom_ed25519"));
    await vi.waitFor(() =>
      expect(requests.some((r) => r.url.includes("/compute/ssh-key?identity_file="))).toBe(true),
    );
    await vi.waitFor(() => expect(sshPanel.textContent).toContain("没有找到对应的 .pub 公钥文件"));
  });

  it("supports v2 provider live probe, write-only credential storage/deletion with immediate input clearing, and Effort/Thinking/Speed controls", async () => {
    const storedCreds = new Set<string>(["existing_key"]);
    const savedSettings: Record<string, unknown> = {
      "llm.default_model": "openai/gpt-5",
      "llm.reviewer_model": "",
      "llm.effort": "medium",
      "llm.thinking": false,
      "llm.speed": "standard",
      "review.mode": "auto_fix",
    };
    const requests = mockRoutes({
      "/auth/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/providers": {
        providers: [
          {
            name: "openai",
            kind: "openai_chat",
            base_url: "https://api.openai.com/v1",
            has_credential: true,
            credential_name: "existing_key",
            is_local: false,
            models: ["gpt-5"],
          },
        ],
        presets: [
          {
            id: "deepseek",
            label: "DeepSeek",
            kind: "openai_chat",
            base_url: "https://api.deepseek.com/v1",
            default_credential_name: "deepseek_api_key",
            default_model: "deepseek-chat",
            reviewer_model: "deepseek-chat",
          },
        ],
        default_provider: "openai",
        default_model: "openai/gpt-5",
        reviewer_model: "",
        effort_levels: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        speed_tiers: ["standard", "fast", "priority", "flex"],
      },
      "/credentials": () => ({ names: [...storedCreds] }),
      "/credentials/deepseek_api_key": (init?: RequestInit) => {
        if (init?.method === "PUT") {
          storedCreds.add("deepseek_api_key");
          return { name: "deepseek_api_key", stored: true };
        }
        if (init?.method === "DELETE") {
          storedCreds.delete("deepseek_api_key");
          return { name: "deepseek_api_key", deleted: true };
        }
        return {};
      },
      "/providers/probe": () => ({
        ok: true,
        kind: "openai_chat",
        base_url: "https://api.deepseek.com/v1",
        models: [{ id: "deepseek-chat" }, { id: "deepseek-reasoner" }],
        model_ids: ["deepseek-chat", "deepseek-reasoner"],
        latency_ms: 88,
      }),
      "/settings": (init?: RequestInit) => {
        if (init?.method === "PATCH") {
          Object.assign(savedSettings, JSON.parse(String(init.body || "{}")));
        }
        return { settings: { ...savedSettings } };
      },
    });

    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });

    // 1. Apply preset, probe with transient key, verify immediate clearing + discovered model picker
    const provSection = root.querySelector("#osd-v2-providers")!;
    const presetBtn = await vi.waitFor(() => button("DeepSeek", provSection));
    await act(() => presetBtn.click());

    const keyInput = provSection.querySelector<HTMLInputElement>('input[type="password"]')!;
    const fakeKey = "sk-" + "live-secret-do-not-persist";
    await act(() => fill(keyInput, fakeKey));
    await act(() => button("测试连接并拉取模型", provSection).click());
    await vi.waitFor(() => expect(provSection.textContent).toContain("deepseek-reasoner"));
    // Secret input must be cleared immediately after POST /v2/providers/probe
    expect(keyInput.value).toBe("");

    // 2. Save credential via PUT /v2/credentials/{name}, verify immediate clearing
    await act(() => fill(keyInput, fakeKey));
    await act(() => button("仅保存密钥", provSection).click());
    await vi.waitFor(() =>
      expect(
        requests.mock.calls.some(
          ([url, init]) => url === "/v2/credentials/deepseek_api_key" && init?.method === "PUT",
        ),
      ).toBe(true),
    );
    expect(keyInput.value).toBe("");

    // 3. Save provider via PATCH /v2/settings and verify secret NEVER appears in settings payload
    await act(() => button("保存提供商配置", provSection).click());
    await vi.waitFor(() =>
      expect(
        requests.mock.calls.some(
          ([url, init]) => url === "/v2/settings" && init?.method === "PATCH" && String(init.body).includes("deepseek"),
        ),
      ).toBe(true),
    );
    const settingsPatches = requests.mock.calls.filter(
      ([url, init]) => url === "/v2/settings" && init?.method === "PATCH",
    );
    for (const [, init] of settingsPatches) {
      expect(String(init?.body ?? "")).not.toContain(fakeKey);
    }

    // 4. Adjust Effort, Thinking, and Speed controls and persist via PATCH /v2/settings
    const slotsPanel = root.querySelector("#osd-model-slots")!;
    const effortSelect = slotsPanel.querySelector<HTMLSelectElement>('select[aria-label="推理强度"]')!;
    const speedSelect = slotsPanel.querySelector<HTMLSelectElement>('select[aria-label="响应速度档位"]')!;
    const thinkingBox = slotsPanel.querySelector<HTMLInputElement>('input[type="checkbox"]')!;

    await act(() => {
      effortSelect.value = "xhigh";
      effortSelect.dispatchEvent(new Event("change", { bubbles: true }));
      speedSelect.value = "priority";
      speedSelect.dispatchEvent(new Event("change", { bubbles: true }));
      thinkingBox.checked = true;
      thinkingBox.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(() => button("保存绑定", slotsPanel).click());
    await vi.waitFor(() =>
      expect(
        requests.mock.calls.some(([url, init]) => {
          if (url !== "/v2/settings" || init?.method !== "PATCH") return false;
          const body = JSON.parse(String(init.body || "{}"));
          return body["llm.effort"] === "xhigh" && body["llm.thinking"] === true && body["llm.speed"] === "priority";
        }),
      ).toBe(true),
    );
    await vi.waitFor(() =>
      expect(getOutgoingTurnOptions()).toEqual({
        effort: "xhigh",
        thinking: true,
        speed: "priority",
      }),
    );
  });

  it("exportScience routes through /v2/exports/preflight and /v2/exports instead of dead /docs/export-rocrate", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/v2/exports/preflight" && init?.method === "POST") {
        return new Response(
          JSON.stringify({ preflight_sha256: "pf_abc123", hits: [], counts: {}, not_scanned: [], open_findings: [] }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url === "/v2/exports" && init?.method === "POST") {
        const payload = JSON.parse(String(init.body || "{}"));
        expect(payload.preflight_sha256).toBe("pf_abc123");
        expect(payload.spec.session_id).toBe("sess-exp-1");
        return new Response(
          JSON.stringify({ id: "exp_99", format: "zip", file_sha256: "sha_99", size: 1024 }),
          { status: 201, headers: { "content-type": "application/json" } },
        );
      }
      throw new Error(`unexpected request: ${init?.method ?? "GET"} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const { osd } = await import("./api");
    const result = await osd.docs.exportScience({
      session_id: "sess-exp-1",
      include: {
        notebook: true,
        artifacts: true,
        provenance: true,
        frozen_plan: true,
        review_receipt: true,
        aside: false,
      },
    });
    expect(result.download_url).toBe("/v2/exports/exp_99/file");
    expect(result.sha256).toBe("sha_99");
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes("export-rocrate"))).toBe(false);
  });
});
