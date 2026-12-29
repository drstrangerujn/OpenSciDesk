// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { artifacts, artifactsFrameId } from "../../stores/artifacts";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { ResearchToolkitModal } from "./ResearchToolkitModal";

let host: HTMLElement;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  resetStoreFields();
});

afterEach(async () => {
  await act(() => { render(null, host); });
  host.remove();
  resetStoreFields();
});

const failing = {
  ok: false,
  status: "fail",
  journal_id: "nature",
  format: "png",
  measured: {
    width_mm: 120.04, height_mm: 80, dpi: 150, required_dpi: 600,
    column_width_mm: 89, max_height_mm: 247,
  },
  issues: [
    { code: "dpi_too_low", severity: "error", message_zh: "dpi-zh", message_en: "Image resolution is too low." },
    { code: "no_vector_sibling", severity: "warning", message_zh: "vec-zh", message_en: "Deliver a vector version too." },
  ],
};

type Answer = Record<string, unknown> | Error | Promise<Record<string, unknown>>;

function toolkit(...answers: Answer[]) {
  const audits: Record<string, unknown>[] = [];
  const request = vi.fn(async (path: string, body?: Record<string, unknown>) => {
    if (path !== "/journals/audit") return { ok: true, journals: [], snippet: "" };
    audits.push(body!);
    const answer = answers.shift() ?? { ok: true, audit: failing };
    if (answer instanceof Error) throw answer;
    return answer;
  });
  return { request, audits };
}

const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 0)); });
const pathField = () => host.querySelector<HTMLInputElement>('[name="figure-path"]')!;
const result = () => host.querySelector<HTMLElement>("[data-preflight]");
const alert = () => host.querySelector('[role="alert"]')?.textContent ?? "";

async function open(request: ReturnType<typeof toolkit>["request"], lang: "zh" | "en" = "en") {
  await act(() => {
    render(
      <ResearchToolkitModal open initialTab="journals" lang={lang} onClose={vi.fn()} request={request} />,
      host,
    );
  });
  await settle();
}

async function setPath(value: string) {
  await act(() => {
    pathField().value = value;
    pathField().dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function run() {
  await act(() => {
    pathField().form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await settle();
}

describe("figure preflight in the journal tab", () => {
  it("sends the chosen journal, layout and session, and shows what to fix", async () => {
    currentId.value = "sess-1";
    const { request, audits } = toolkit();
    await open(request);
    const [, layout, kind] = [...host.querySelectorAll("select")];
    await act(() => {
      layout!.value = "double_column";
      layout!.dispatchEvent(new Event("change", { bubbles: true }));
      kind!.value = "photo";
      kind!.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await setPath("  results/figure 1.png ");
    await run();
    expect(audits).toEqual([{
      journal_id: "nature", layout: "double_column", kind: "photo",
      path: "results/figure 1.png", session_id: "sess-1",
    }]);
    expect(result()!.dataset.preflight).toBe("fail");
    expect(result()!.textContent).toContain("Needs fixes");
    expect(result()!.textContent).toContain("120.0 × 80.0");
    expect(result()!.textContent).toContain("89.0 × 247.0");
    expect(result()!.textContent).toContain("150 / 600");
    expect([...host.querySelectorAll("[data-issue]")].map((node) => node.textContent)).toEqual([
      "Error: Image resolution is too low.",
      "Warning: Deliver a vector version too.",
    ]);
  });

  it("refuses paths outside the workspace before asking the server", async () => {
    const { request, audits } = toolkit();
    await open(request);
    for (const path of ["", "  ", "/etc/figure.png", "\\\\host\\a.png", "C:\\a.png", "a/../../b.png", "..\\b.png"]) {
      await setPath(path);
      await run();
      expect(alert(), path).toContain("inside the workspace");
      expect(pathField().getAttribute("aria-invalid")).toBe("true");
      const described = pathField().getAttribute("aria-describedby")!.split(" ");
      expect(described.every((id) => document.getElementById(id))).toBe(true);
    }
    expect(audits).toEqual([]);
    await setPath("a..b/figure.png"); // Two dots inside a name are fine.
    expect(alert()).toBe("");
    await run();
    expect(audits).toHaveLength(1);
    expect(audits[0]).not.toHaveProperty("session_id");
  });

  it("explains a missing file and any other failure, then recovers", async () => {
    const { request } = toolkit(
      new Error("file not found in workspace"),
      new Error("session_id is required in team mode"),
      { ok: true, audit: { ...failing, status: "pass", format: "pdf", issues: [], measured: {} } },
    );
    await open(request);
    await setPath("fig.pdf");
    await run();
    expect(alert()).toBe("There is no such file in this workspace.");
    await run();
    expect(alert()).toBe("session_id is required in team mode");
    await run();
    expect(alert()).toBe("");
    expect(result()!.textContent).toContain("Passed");
    expect(result()!.textContent).toContain("photos placed inside a PDF or SVG is not checked");
  });

  it("drops a result when the journal, layout, type or file changes", async () => {
    const { request } = toolkit();
    await open(request);
    await setPath("a.png");
    const selects = () => [...host.querySelectorAll("select")];
    for (const [index, value] of [[0, "cell"], [1, "double_column"], [2, "lineart"]] as const) {
      await run();
      expect(result()).toBeTruthy();
      await act(() => {
        selects()[index]!.value = value;
        selects()[index]!.dispatchEvent(new Event("change", { bubbles: true }));
      });
      expect(result()).toBeNull();
      expect(host.textContent).toContain("The inputs have changed");
    }
    await run();
    await setPath("b.png");
    expect(result()).toBeNull();
  });

  it("does not show a late answer for the previous file as the answer for this one", async () => {
    let deliver: (value: Record<string, unknown>) => void = () => undefined;
    const { request, audits } = toolkit(new Promise((resolve) => { deliver = resolve; }));
    await open(request);
    await setPath("first.png");
    await run();
    await setPath("second.png");
    await run(); // Ignored while the first check is running.
    expect(audits).toHaveLength(1);
    await act(async () => deliver({ ok: true, audit: failing }));
    await settle();
    expect(result()).toBeNull();
    expect(host.textContent).toContain("The inputs have changed");
    await run();
    expect(audits[1]!.path).toBe("second.png");
    expect(result()).toBeTruthy();
  });

  it("suggests only the figures of the open session", async () => {
    currentId.value = "sess-1";
    artifactsFrameId.value = "sess-1";
    artifacts.value = ["fig1.pdf", "data.csv", "fig2.PNG"].map((filename) => ({
      id: filename, artifact_id: filename, filename, root_frame_id: "sess-1",
    }));
    const { request } = toolkit();
    await open(request);
    const options = () => [...host.querySelectorAll("datalist option")].map((node) => node.getAttribute("value"));
    expect(options()).toEqual(["fig1.pdf", "fig2.PNG"]);
    expect(pathField().getAttribute("list")).toBe(host.querySelector("datalist")!.id);
    await act(() => { currentId.value = "sess-2"; });
    expect(options()).toEqual([]);
  });

  it("uses the server's Chinese messages in the Chinese interface", async () => {
    const { request } = toolkit();
    await open(request, "zh");
    await setPath("a.png");
    await run();
    expect(result()!.textContent).toContain("dpi-zh");
    expect(result()!.textContent).not.toContain("too low");
  });
});
