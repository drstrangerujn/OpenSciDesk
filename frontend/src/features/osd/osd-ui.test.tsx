// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Shell } from "../../components/dashboard/Shell";
import { Customize } from "../../components/customize/Customize";
import { ConnectorSettings } from "./ConnectorSettings";
import { FastReviewPill } from "./DualSlotBar";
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
      "cust", "cust-content", "modal", "proj-modal", "dash-import-operon",
      "osd-archive-btn", "osd-jobs-btn", "dock-osd-review", "dock-osd-docs", "dock-osd-lineage",
    ]) {
      expect(root.querySelectorAll(`#${id}`), id).toHaveLength(1);
    }
    expect(root.querySelector("#dock-lab")).toBeNull();
    for (const id of ["sidebar", "main", "rightdock"]) {
      expect(root.querySelector(`#workspace #${id}`), id).toBeTruthy();
    }
  });

  it("starts in Simple mode (4 core tabs) and reveals all 10 tabs plus subsections in Expert mode", async () => {
    await act(() => {
      openCust();
      render(<Customize />, root);
    });
    expect([...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.dataset.tab)).toEqual(
      SIMPLE_CUST_TABS,
    );
    await act(() => root.querySelector<HTMLButtonElement>('[data-cust-mode="expert"]')!.click());
    expect([...root.querySelectorAll<HTMLButtonElement>(".cust-tab")].map((node) => node.dataset.tab)).toHaveLength(
      CUST_TABS.length,
    );
    const sections: Record<string, string[]> = {
      models: ["osd-model-slots", "osd-model-compare"],
      review: ["osd-review-policy", "osd-review-prompt", "osd-style-test"],
      connectors: ["osd-connector-grid", "osd-mcp-registry"],
      compute: ["osd-ssh-runbook", "osd-nim-panel"],
      skills: ["osd-domain-packs", "osd-skill-import"],
      memory: ["osd-evidence-memory", "osd-operon-import"],
    };
    for (const id of CUST_TABS) {
      const tab = root.querySelector<HTMLButtonElement>(`[data-tab="${id}"]`)!;
      await act(() => tab.click());
      expect(tab.getAttribute("aria-selected"), id).toBe("true");
      expect(root.querySelectorAll('[role="tab"][aria-selected="true"]')).toHaveLength(1);
      expect(root.querySelector("#cust-content")?.textContent?.trim(), id).toBeTruthy();
      for (const section of sections[id] ?? []) {
        expect(root.querySelector(`#cust-content #${section}`), id).toBeTruthy();
      }
    }
  });
});

function mockRoutes(routes: Record<string, unknown | ((init?: RequestInit) => unknown)>) {
  const fetch = vi.fn(async (input: string, init?: RequestInit) => {
    const route = input.replace(/^\/api\/v1(\/osd)?/, "").split("?")[0]!;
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
    const legacy = {
      id: "legacy", provider: "chatgpt_plan", model: "saved-model",
      available: false, availability_reason: "reauthorization_required",
    };
    const requests = mockRoutes({
      "/models/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/models/profiles": { profiles: [legacy] },
      "/models/slots": {
        slots: { author_profile_id: legacy.id, reviewer_profile_id: "", review_mode: "off" },
        author: legacy,
      },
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
    expect(root.querySelector<HTMLOptionElement>('option[value="legacy"]')?.disabled).toBe(true);
    expect(requests.mock.calls.some(([url]) => url.includes("/codex-auth"))).toBe(false);
  });

  it("disables personal plan authorization controls in team mode", async () => {
    mockRoutes({
      "/models/chatgpt-plan": { state: "team_disabled", available: false, models: [] },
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

  it("allows an explicit same-model reviewer with a truthful separate-call note", async () => {
    const author = { id: "mp-author", model: "same-model", provider: "openai", model_fingerprint: "abc", available: true };
    const reviewer = { ...author, id: "reviewer", is_fast_tier: true };
    mockRoutes({
      "/models/profiles": { profiles: [author, reviewer] },
      "/models/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/models/slots": {
        slots: {
          author_profile_id: author.id, reviewer_profile_id: "",
          review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
        },
        author, reviewer: null,
      },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    expect(panel.textContent).not.toContain("SAME_MODEL_REVIEW_FORBIDDEN");
    const select = panel.querySelectorAll("select")[1]!;
    await vi.waitFor(() => expect([...select.options].map((option) => option.value)).toContain(reviewer.id));
    expect(select.value).toBe("");
    await act(() => {
      select.value = reviewer.id;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(panel.querySelector("[role=note]")?.textContent).toContain("建议换用不同模型以减少盲区");
    expect(panel.querySelector("[role=alert]")).toBeNull();
    expect(button("保存绑定", panel).disabled).toBe(false);
  });

  it("keeps the L2 reviewer automatic by default and reports the effective model", async () => {
    const author = { id: "mp-author", model: "gpt-6.2-sol", provider: "openai", available: true };
    const fast = { id: "mp-fast", model: "glm-5.3-flash", provider: "glm", is_fast_tier: true, available: true };
    const requests = mockRoutes({
      "/models/profiles": { profiles: [author, fast] },
      "/models/chatgpt-plan": { state: "login_required", available: false, models: [] },
      "/models/slots": {
        slots: {
          author_profile_id: author.id, reviewer_profile_id: "",
          review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
        },
        author, reviewer: null,
        effective_reviewer_profile_id: fast.id,
        reviewer_selection: "auto",
      },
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
        url === "/api/v1/osd/models/slots" && init?.method === "PUT" &&
        JSON.parse(String(init.body)).reviewer_profile_id === "",
      )).toBe(true),
    );
  });

  it("preserves an explicit reviewer and lets the user return to automatic", async () => {
    const author = { id: "mp-author", model: "gpt-6.2-sol", provider: "openai", available: true };
    const other = { id: "mp-other", model: "glm-5.3", provider: "glm", available: true };
    const requests = mockRoutes({
      "/models/profiles": { profiles: [author, other] },
      "/models/slots": {
        slots: {
          author_profile_id: author.id, reviewer_profile_id: other.id,
          review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
        },
        author, reviewer: other,
      },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    const reviewerSelect = panel.querySelectorAll("select")[1]!;
    await vi.waitFor(() => expect(reviewerSelect.value).toBe(other.id));
    expect(panel.textContent).toContain("当前审阅模型：glm-5.3（已绑定）");
    await act(() => {
      reviewerSelect.value = "";
      reviewerSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const save = button("保存绑定", panel);
    expect(save.disabled).toBe(false);
    await act(() => save.click());
    await vi.waitFor(() =>
      expect(requests.mock.calls.some(([url, init]) =>
        url === "/api/v1/osd/models/slots" && init?.method === "PUT" &&
        JSON.parse(String(init.body)).reviewer_profile_id === "",
      )).toBe(true),
    );
  });

  it("offers a configured local profile and retains a missing bound reviewer", async () => {
    const author = { id: "ollama_local:gemma4:31b", model: "gemma4:31b", provider: "ollama_local", available: true };
    mockRoutes({
      "/models/profiles": { profiles: [author] },
      "/models/slots": {
        slots: {
          author_profile_id: author.id, reviewer_profile_id: "missing-reviewer",
          review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
        },
        author, reviewer: null,
      },
    });
    await act(() => {
      openCust("models");
      render(<Customize />, root);
    });
    const panel = root.querySelector("#osd-model-slots")!;
    await vi.waitFor(() => {
      const selects = panel.querySelectorAll("select");
      expect(selects).toHaveLength(2);
      const authorSelect = selects[0]!;
      const reviewerSelect = selects[1]!;
      expect([...authorSelect.options].map((option) => option.value)).toEqual(["", author.id]);
      expect([...reviewerSelect.options].map((option) => option.value)).toEqual(["", author.id, "missing-reviewer"]);
      expect(reviewerSelect.value).toBe("missing-reviewer");
      expect(button("保存绑定", panel).disabled).toBe(true);
    });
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
      "/docs/docx/edit": { ok: true, path: "paper.revised.docx" },
    });
    await act(() => render(<Shell />, root));
    await act(() => button("核查").click());
    const review = root.querySelector("#dock-osd-review")!;
    const form = review.querySelector("form")!;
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
    const mutation = requests.mock.calls.find(([path]) => path === "/api/v1/osd/docs/docx/edit")?.[1];
    expect(mutation).toMatchObject({ method: "POST", credentials: "same-origin" });
    expect(JSON.parse(String(mutation?.body))).toMatchObject({
      path: "paper.docx", dst_path: "paper.revised.docx", edits: { 2: "The sample count was 25 [1]." },
    });
    await vi.waitFor(() => expect(viewer.textContent).toContain("paper.revised.docx"));
  });

  it("keeps LaTeX edits in the current session across Inspector modes", async () => {
    await act(() => render(<Shell />, root));
    await act(() => button("文稿").click());
    await act(() => button("编辑 LaTeX").click());
    const viewer = root.querySelector("#dock-osd-docs")!;
    await vi.waitFor(() => expect(viewer.querySelector(".osd-latex-split textarea")).toBeTruthy());
    const source = viewer.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    await act(() => fill(source, String.raw`\section{Results} $\frac{1}{2}$`));
    expect(viewer.querySelector("math mfrac")).toBeTruthy();
    await act(() => button("画布").click());
    expect(viewer.classList.contains("hidden")).toBe(true);
    await act(() => button("文稿").click());
    expect(viewer.classList.contains("hidden")).toBe(false);
    expect(source.value).toContain("Results");
    expect(viewer.querySelector("math mfrac")).toBeTruthy();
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
});


describe("OpenSciDesk quick slot bar", () => {
  const slotPayload = (reviewer_profile_id: string, extra: Record<string, unknown> = {}) => ({
    "/models/slots": {
      slots: {
        author_profile_id: "a", reviewer_profile_id,
        review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
      },
      ...extra,
    },
  });

  it("reflects automatic, explicit, missing, and off reviewer states on the review pill", async () => {
    mockRoutes(slotPayload("", { effective_reviewer_profile_id: "fast", reviewer_selection: "auto" }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：开"));
    await act(() => render(null, root));

    mockRoutes(slotPayload("b", { reviewer: { id: "b", model: "glm-5.3", provider: "glm" } }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：开"));
    await act(() => render(null, root));

    mockRoutes(slotPayload("", { reviewer: null, effective_reviewer_profile_id: "", reviewer_selection: "none" }));
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：仅基础核查"));
    await act(() => render(null, root));

    mockRoutes({
      "/models/slots": {
        slots: {
          author_profile_id: "a", reviewer_profile_id: "",
          review_mode: "off", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2,
        },
      },
    });
    await act(() => render(<FastReviewPill />, root));
    await vi.waitFor(() => expect(root.textContent).toBe("审阅：关"));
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
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/v1/osd/connectors/preferences", expect.objectContaining({ method: "PUT", body: JSON.stringify({ id: "pubmed", enabled: false }) })));
  });

  it("preserves masked search pool keys when left blank and replaces them when entered", async () => {
    const requests = mockRoutes({
      "/connectors/web-pool": (init?: RequestInit) => init?.method === "PUT" ? { web_pool: {} } : { web_pool: { providers: [{ name: "tavily", enabled: true, key_count: 1, ready: true, priority: 7 }], keyless_fallback: true } },
    });
    await act(() => render(<ConnectorSettings />, root));
    await vi.waitFor(() => expect(root.textContent).toContain("已配置 1 个密钥"));
    expect(button("保存搜索引擎").disabled).toBe(false);
    await act(() => button("保存搜索引擎").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/v1/osd/connectors/web-pool", expect.objectContaining({ method: "PUT", body: JSON.stringify({ web_pool: { providers: [{ name: "tavily", enabled: true, keys: [], preserve_keys: true, priority: 7 }], keyless_fallback: true } }) })));
    await vi.waitFor(() => expect(requests.mock.calls.filter(([url]) => url === "/api/v1/osd/connectors/web-pool")).toHaveLength(3));
    await vi.waitFor(() => expect(button("保存搜索引擎").disabled).toBe(false));
    await act(() => fill(root.querySelector<HTMLTextAreaElement>('[aria-label="tavily API 密钥"]')!, "first,second"));
    await act(() => button("保存搜索引擎").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/v1/osd/connectors/web-pool", expect.objectContaining({ method: "PUT", body: JSON.stringify({ web_pool: { providers: [{ name: "tavily", enabled: true, keys: ["first", "second"], priority: 7 }], keyless_fallback: true } }) })));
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
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/v1/osd/mcp/servers/example", expect.objectContaining({ method: "PATCH", body: JSON.stringify({ enabled: false }) })));
    await vi.waitFor(() => expect(button("删除").disabled).toBe(false));
    await act(() => button("删除").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/v1/osd/mcp/servers/example", expect.objectContaining({ method: "DELETE" })));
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
      "/api/v1/osd/review/prompt",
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
      "/api/v1/osd/review/writing-profile",
      expect.objectContaining({ method: "PUT" }),
    ));

    await act(() => {
      openCust("skills");
      render(<Customize />, root);
    });
    await vi.waitFor(() => expect(root.querySelector("#osd-github-skills")).toBeTruthy());
    const repoInput = root.querySelector<HTMLInputElement>('#osd-github-skills input[placeholder="owner/repo"]')!;
    await act(() => fill(repoInput, "example/skills"));
    await act(() => button("预览技能").click());
    await vi.waitFor(() => expect(root.textContent).toContain("mit-skill"));
    expect(root.textContent).toContain("已拦截");
    await act(() => button("导入所选").click());
    await vi.waitFor(() => expect(requests).toHaveBeenCalledWith(
      "/api/v1/osd/skills/github/install",
      expect.objectContaining({ method: "POST" }),
    ));
  });

  it("loads and switches active session specialist from SpecialistPill", async () => {
    currentId.value = "sess-spec-1";
    let active: { name: string; source: string } | null = null;
    const requests = mockRoutes({
      "/models/slots": { slots: { author_profile_id: "a", reviewer_profile_id: "b", review_mode: "auto_fix", reviewer_token_ratio_cap: 0.15, max_repair_rounds: 2 } },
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
    const select = root.querySelector<HTMLSelectElement>(".osd-specialist-select")!;
    expect(select).toBeTruthy();
    await vi.waitFor(() => expect([...select.options].map((o) => o.value)).toContain("DOCKING_QA"));
    await act(() => {
      select.value = "DOCKING_QA";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await vi.waitFor(() =>
      expect(requests).toHaveBeenCalledWith(
        "/api/v1/osd/specialists/session",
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
        "/models/slots": (init?: RequestInit) => {
          if (init?.method === "PUT") {
            const body = JSON.parse(String(init.body || "{}"));
            return {
              slots: {
                author_profile_id: "a",
                reviewer_profile_id: "b",
                review_mode: "auto_fix",
                reviewer_token_ratio_cap: 0.15,
                max_repair_rounds: 2,
                short_turn_min_tokens: body.short_turn_min_tokens ?? 0,
              },
            };
          }
          return {
            slots: {
              author_profile_id: "a",
              reviewer_profile_id: "b",
              review_mode: "auto_fix",
              reviewer_token_ratio_cap: 0.15,
              max_repair_rounds: 2,
              short_turn_min_tokens: 0,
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
          "/api/v1/osd/models/slots",
          expect.objectContaining({
            method: "PUT",
            body: expect.stringContaining('"short_turn_min_tokens":384'),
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
      expect(tabLabels).toContain("计算环境");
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
      await vi.waitFor(() => expect(root.querySelector("#osd-ssh-runbook")?.textContent).toContain("SSH 远程主机配置"));
      expect(root.querySelector("#cust-content")?.textContent).not.toContain("远端算力");

      const osdCss = readFileSync("src/styles/osd.css", "utf8");
      const customizeCss = readFileSync("src/components/customize/customize.css", "utf8");
      const onboardingCss = readFileSync("src/components/onboarding/onboarding.css", "utf8");
      const sharedStyleCss = readFileSync("../openai4s/server/webui/style.css", "utf8");
      for (const css of [osdCss, customizeCss, onboardingCss]) {
        expect(css).not.toMatch(/https?:\/\//i);
        expect(css).not.toMatch(/@import/i);
      }
      for (const css of [osdCss, customizeCss, onboardingCss, sharedStyleCss]) {
        expect(css).not.toMatch(/Songti|STSong|SimSun|Noto Serif|Source Han Serif/i);
      }
      expect(osdCss).toContain('"OpenSciDesk Sans SC"');
      expect(sharedStyleCss).toContain('"OpenSciDesk Sans SC"');
      expect(osdCss).toContain('"Noto Sans CJK SC"');
      expect(osdCss).toContain('"Microsoft YaHei UI"');
      expect(osdCss).toContain('"PingFang SC"');
      expect(osdCss).toContain("--osd-math:");
      expect(osdCss).toContain("--osd-mono-zh:");
      expect(osdCss).toContain("line-break: strict;");
      expect(osdCss).toContain("html:lang(zh) .md");
      expect(osdCss).toContain("prefers-reduced-motion: reduce");
      expect(customizeCss).toContain("@media (max-width: 640px)");
      const motionCss = readFileSync("src/styles/motion.css", "utf8");
      expect(motionCss).not.toMatch(/https?:\/\//i);
      expect(motionCss).not.toMatch(/@import/i);
      expect(motionCss).toContain("prefers-reduced-motion: reduce");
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
      expect(lineagePane.textContent).toContain("让 AI 评估并整理方案");
      const summary = Array.from(lineagePane.querySelectorAll("summary")).find((el) =>
        el.textContent?.includes("手动记录分析方案"),
      )!;
      await act(() => summary.click());
      const popInput = lineagePane.querySelector<HTMLInputElement>("input")!;
      await act(() => fill(popInput, "OA cohort (n=38)"));
      await act(() => submit(lineagePane.querySelector("form")!));
      await vi.waitFor(() =>
        expect(requests).toHaveBeenCalledWith(
          "/api/v1/osd/review/freeze-plan",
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
        "/models/slots": {
          slots: {
            author_profile_id: "a",
            reviewer_profile_id: "b",
            review_mode: "auto_fix",
            reviewer_token_ratio_cap: 0.15,
            max_repair_rounds: 2,
          },
          effective_reviewer_profile_id: "b",
          reviewer_selection: "explicit",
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
      expect(lineage.textContent).toContain("Analysis method & records");
      expect(lineage.textContent).toContain("Let AI assess and draft the plan");
      expect(lineage.textContent).toContain("No frozen plan saved yet; AI currently picks the analysis method from the data.");
    } finally {
      await setLang(prevLang);
    }
  });
});
