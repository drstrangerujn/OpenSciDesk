// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { DocxViewerEditor, docxInspectCacheKey, invalidateDocxInspectCache } from "./DocxViewerEditor";
import { plainCopy } from "./plain-copy";

function jsonResponse(body: unknown, status = 200): Response {
  return Response.json(body, { status });
}

function fill(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function submit(form: HTMLFormElement) {
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
}

let host: HTMLElement;

beforeEach(async () => {
  host = document.createElement("div");
  document.body.appendChild(host);
  await setLang("zh");
  invalidateDocxInspectCache();
});

afterEach(async () => {
  await act(() => render(null, host));
  host.remove();
  invalidateDocxInspectCache();
  vi.unstubAllGlobals();
});

function button(text: string, within: ParentNode = host): HTMLButtonElement {
  const found = [...within.querySelectorAll("button")].find((node) => node.textContent?.trim() === text);
  if (!found) throw new Error(`Missing button: ${text}`);
  return found;
}

describe("DocxViewerEditor upgrades", () => {
  it("keys the preview on path and version so a new version under the same path refreshes", async () => {
    const previews: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/docs/docx/preview-html")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        previews.push(body);
        return jsonResponse({
          html: `<article><p data-paragraph-index="1">${body.version_id === "v2" ? "Second version" : "First version"}</p></article>`,
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", version_id: "v1" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("First version"));
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", version_id: "v2" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("Second version"));
    expect(previews).toHaveLength(2);
    expect(previews[1]?.version_id).toBe("v2");
    expect(docxInspectCacheKey({ path: "paper.docx", artifact_id: "a1", version_id: "v2" }))
      .toBe("a1::v2::paper.docx");
  });

  it("caches inspectDocx by version and invalidates it on save", async () => {
    let inspectCalls = 0;
    const previewHtml = () => host.querySelector(".osd-docx")?.textContent ?? "";
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/docs/docx/preview-html")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse({
          html: `<article><p data-paragraph-index="1">${body.version_id === "v2" ? "Updated paragraph" : "Original paragraph"}</p></article>`,
        });
      }
      if (path.endsWith("/docs/docx/inspect")) {
        inspectCalls += 1;
        const body = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse({
          paragraphs: [{
            index: 1,
            text: body.version_id === "v2" ? "Updated paragraph" : "Original paragraph",
          }],
        });
      }
      if (path.endsWith("/docs/docx/edit")) {
        return jsonResponse({ ok: true, path: "paper.docx", version_id: "v2" });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", artifact_id: "a1", version_id: "v1" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("Original paragraph"));
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    await vi.waitFor(() => expect(host.querySelector(".osd-docx-editor textarea")).toBeTruthy());
    expect(inspectCalls).toBe(1);
    await act(() => button(plainCopy("osd.docx.closeEditor")).click());
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    await vi.waitFor(() => expect(host.querySelector(".osd-docx-editor textarea")).toBeTruthy());
    expect(inspectCalls).toBe(1);

    // Saving invalidates the paragraph cache so reopening fetches fresh text.
    const form = host.querySelector<HTMLFormElement>(".osd-docx-editor form")!;
    await act(() => fill(form.querySelector("textarea")!, "Updated paragraph"));
    await act(() => submit(form));
    await vi.waitFor(() => expect(host.querySelector(".osd-docx-editor")).toBeNull());
    await vi.waitFor(() => expect(previewHtml()).toContain("Updated paragraph"));
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    await vi.waitFor(() => expect(host.querySelector<HTMLTextAreaElement>(".osd-docx-editor textarea")?.value).toBe("Updated paragraph"));
    expect(inspectCalls).toBe(2);
  });

  it("defaults to in-place versioned save, shows a word diff, and preserves scrollTop", async () => {
    const edits: Record<string, unknown>[] = [];
    const previews: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/docs/docx/preview-html")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        previews.push(body);
        return jsonResponse({
          html: `<article><p data-paragraph-index="1">${body.version_id === "v2" ? "Second text" : "First text"}</p></article>`,
        });
      }
      if (path.endsWith("/docs/docx/inspect")) {
        return jsonResponse({ paragraphs: [{ index: 1, text: "First text" }] });
      }
      if (path.endsWith("/docs/docx/edit")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        edits.push(body);
        return jsonResponse({ ok: true, path: "paper.docx", version_id: "v2" });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", version_id: "v1" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("First text"));
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    const form = await vi.waitFor(() => {
      const found = host.querySelector<HTMLFormElement>(".osd-docx-editor form");
      if (!found) throw new Error("editor form not mounted");
      return found;
    });
    await act(() => fill(form.querySelector("textarea")!, "Second text"));
    await vi.waitFor(() => expect(host.querySelector(".osd-docx-diff del")?.textContent).toContain("First"));
    expect(host.querySelector(".osd-docx-diff ins")?.textContent).toContain("Second");
    const view = host.querySelector<HTMLElement>(".osd-docx")!;
    view.scrollTop = 140;
    await act(() => submit(form));
    await vi.waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0]).toMatchObject({
      path: "paper.docx", in_place: true, expected_version_id: "v1", edits: { 1: "Second text" },
    });
    expect(edits[0]).not.toHaveProperty("dst_path");
    await vi.waitFor(() => expect(host.querySelector(".osd-docx-editor")).toBeNull());
    await vi.waitFor(() => expect(host.querySelector(".osd-docx")?.textContent).toContain("Second text"));
    await vi.waitFor(() => expect(previews.some((body) => body.version_id === "v2")).toBe(true));
    await vi.waitFor(() => expect(host.querySelector<HTMLElement>(".osd-docx")!.scrollTop).toBe(140));
  });

  it("offers save-as-copy with dst_path and in_place false", async () => {
    const edits: Record<string, unknown>[] = [];
    const previews: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/docs/docx/preview-html")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        previews.push(body);
        return jsonResponse({
          html: `<article><p data-paragraph-index="1">${body.path === "paper.revised.docx" ? "Copied text" : "First text"}</p></article>`,
        });
      }
      if (path.endsWith("/docs/docx/inspect")) {
        return jsonResponse({ paragraphs: [{ index: 1, text: "First text" }] });
      }
      if (path.endsWith("/docs/docx/edit")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        edits.push(body);
        return jsonResponse({ ok: true, path: "paper.revised.docx", output_path: "paper.revised.docx" });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", version_id: "v1" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("First text"));
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    const form = await vi.waitFor(() => {
      const found = host.querySelector<HTMLFormElement>(".osd-docx-editor form");
      if (!found) throw new Error("editor form not mounted");
      return found;
    });
    await act(() => button(plainCopy("osd.docx.modeCopy"), form).click());
    const destination = form.querySelector<HTMLInputElement>(".osd-docx-editor input, form input")!;
    expect(destination.value).toBe("paper.revised.docx");
    await act(() => fill(form.querySelector("textarea")!, "Copied text"));
    await act(() => submit(form));
    await vi.waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0]).toMatchObject({
      path: "paper.docx", dst_path: "paper.revised.docx", in_place: false, edits: { 1: "Copied text" },
    });
    expect(edits[0]).not.toHaveProperty("expected_version_id");
    await vi.waitFor(() => expect(host.textContent).toContain("paper.revised.docx"));
    await vi.waitFor(() => expect(previews.some((body) => body.path === "paper.revised.docx")).toBe(true));
  });

  it("reports a 409 version conflict clearly without losing edits", async () => {
    const fetchMock = vi.fn(async (input: string, _init?: RequestInit) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/docs/docx/preview-html")) {
        return jsonResponse({ html: '<article><p data-paragraph-index="1">First text</p></article>' });
      }
      if (path.endsWith("/docs/docx/inspect")) {
        return jsonResponse({ paragraphs: [{ index: 1, text: "First text" }] });
      }
      if (path.endsWith("/docs/docx/edit")) {
        return jsonResponse({ error: "version conflict", code: "artifact_version_conflict" }, 409);
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<DocxViewerEditor document={{ path: "paper.docx", version_id: "v1" }} />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain("First text"));
    await act(() => host.querySelector<HTMLElement>('[data-paragraph-index="1"]')!.click());
    const form = await vi.waitFor(() => {
      const found = host.querySelector<HTMLFormElement>(".osd-docx-editor form");
      if (!found) throw new Error("editor form not mounted");
      return found;
    });
    await act(() => fill(form.querySelector("textarea")!, "My kept text"));
    await act(() => submit(form));
    const alert = await vi.waitFor(() => {
      const found = host.querySelector<HTMLElement>('[data-conflict="409"]');
      if (!found) throw new Error("conflict alert not shown");
      return found;
    });
    expect(alert.textContent).toContain(plainCopy("osd.docx.versionConflict"));
    expect(form.querySelector("textarea")?.value).toBe("My kept text");
    expect(host.querySelector(".osd-docx-diff")).toBeTruthy();
  });
});
