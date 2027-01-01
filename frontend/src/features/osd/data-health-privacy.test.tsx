// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { resetStoreFields } from "../../stores/signal-field";
import { osdOverlay, WorkbenchOverlays } from "./WorkbenchOverlays";

vi.mock("../customize", () => ({ openCustomize: vi.fn(async () => undefined) }));

const report = {
  kind: "table",
  size_bytes: 10,
  encoding: "utf-8",
  delimiter: ",",
  row_count: 1,
  sampled: false,
  col_count: 1,
  missing_cells_pct: 0,
  duplicate_rows_sampled: 0,
  columns: [],
  warnings: [],
  pii: {
    has_pii: true,
    risk_level: "high",
    scanned_rows: 1,
    findings: [],
    warning_zh: "",
    warning_en: "",
  },
};
const original = {
  path: "cohort.csv",
  session_id: "s1",
  project_id: "p1",
  artifact_id: "art-original",
  version_id: "ver-original",
};

let root: HTMLElement;
let composer: HTMLTextAreaElement;
let continued: unknown[];
const onContinue = (event: Event) => continued.push((event as CustomEvent).detail);

beforeEach(async () => {
  root = document.createElement("div");
  composer = document.createElement("textarea");
  composer.id = "composer";
  document.body.append(root, composer);
  continued = [];
  window.addEventListener("osd:data-health-continue", onContinue);
  resetStoreFields();
  await setLang("en");
});

afterEach(async () => {
  window.removeEventListener("osd:data-health-continue", onContinue);
  osdOverlay.value = null;
  await act(() => render(null, root));
  root.remove();
  composer.remove();
  vi.unstubAllGlobals();
  await setLang("zh");
});

async function open(anonymized: object, author: object | null) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: unknown) => {
      const url = String(input);
      if (url.includes("/preview/data-health")) return Response.json(report);
      if (url.includes("/preview/anonymize")) return Response.json(anonymized);
      if (url.includes("/v2/providers") && author) {
        const rec = author as { provider?: string; base_url?: string };
        const pname = rec.provider || "local";
        return Response.json({
          providers: [{ name: pname, kind: "openai_chat", base_url: rec.base_url || "", models: ["m1"], has_credential: true, credential_name: null, is_local: String(rec.base_url || "").includes("localhost") }],
          presets: [],
          default_provider: pname,
          default_model: `${pname}/m1`,
          reviewer_model: null,
          chatgpt_plan: { state: "login_required", available: false, account_id: null },
          effort_levels: ["low", "medium", "high"],
          speed_tiers: ["standard", "fast"],
        });
      }
      if (url.includes("/v2/settings") && author) return Response.json({ settings: {} });
      return Response.json({ error: "unavailable" }, { status: 500 });
    }),
  );
  await act(() => render(<WorkbenchOverlays />, root));
  await act(() => {
    window.dispatchEvent(new CustomEvent("osd:data-health", { detail: original }));
  });
  await vi.waitFor(() => button("Anonymize locally"));
}

function button(text: string): HTMLButtonElement {
  const found = [...root.querySelectorAll("button")].find((node) =>
    node.textContent?.includes(text),
  );
  if (!found) throw new Error(`missing button ${text}`);
  return found;
}

const claude = { provider: "claude", base_url: "https://api.anthropic.com" };

it("continues with the anonymized file and never names the original", async () => {
  await open({ ok: true, out_path: "cohort_anonymized.csv" }, claude);
  await act(() => button("Anonymize locally").click());
  await vi.waitFor(() => expect(continued).toHaveLength(1));
  expect(continued[0]).toEqual({
    path: "cohort_anonymized.csv",
    session_id: "s1",
    project_id: "p1",
  });
  expect(composer.value).toBe("`cohort_anonymized.csv` ");
});

it("does not continue when no anonymized file came back", async () => {
  await open({ ok: true }, claude);
  await act(() => button("Anonymize locally").click());
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain("Local anonymization failed"),
  );
  expect(continued).toEqual([]);
  expect(composer.value).toBe("");
});

it("keeps the original only when the user says it is de-identified", async () => {
  await open({}, claude);
  await act(() => button("already de-identified").click());
  expect(continued).toEqual([original]);
  expect(composer.value).toBe("`cohort.csv` ");
});

it.each([
  ["a cloud model", claude, true],
  ["an unreadable model setting", null, true],
  ["a model on this computer", { base_url: "http://localhost:11434/v1" }, false],
])("warns about %s", async (_name, author, warned) => {
  await open({}, author);
  await vi.waitFor(() =>
    expect(root.textContent?.includes("cloud model API is currently active")).toBe(warned),
  );
});
