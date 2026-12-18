// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { resetCapabilitiesCache } from "./api";
import { PdfPageViewer } from "./PdfPageViewer";
import { plainCopy } from "./plain-copy";

function jsonResponse(body: unknown, status = 200): Response {
  return Response.json(body, { status });
}

let host: HTMLElement;

beforeEach(async () => {
  host = document.createElement("div");
  document.body.appendChild(host);
  await setLang("zh");
  resetCapabilitiesCache();
});

afterEach(async () => {
  await act(() => render(null, host));
  host.remove();
  vi.unstubAllGlobals();
  resetCapabilitiesCache();
});

const pages = [
  { page_number: 1, text: "Page one text." },
  { page_number: 2, text: "Page two text." },
  { page_number: 3, text: "Page three text." },
];

describe("PdfPageViewer upgrades", () => {
  it("renders the server page image above text when available and falls back on error", async () => {
    const fetchMock = vi.fn(async (input: string) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/capabilities")) return jsonResponse({ pdf_render_available: true });
      if (path.endsWith("/docs/pdf/pages")) return jsonResponse({ pages });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const document = {
      path: "paper.pdf", artifact_id: "a1", version_id: "v1",
      session_id: "s1", project_id: "p1",
    };
    await act(() => {
      render(<PdfPageViewer document={document} page={1} />, host);
    });
    await vi.waitFor(() => expect(host.querySelector(".osd-pdf-page-img")).toBeTruthy());
    const image = host.querySelector<HTMLImageElement>(".osd-pdf-page-img")!;
    const url = new URL(image.getAttribute("src")!, "http://localhost");
    expect(url.pathname).toBe("/api/v1/osd/docs/pdf/page-image");
    expect(url.searchParams.get("path")).toBe("paper.pdf");
    expect(url.searchParams.get("page")).toBe("1");
    expect(url.searchParams.get("artifact_id")).toBe("a1");
    expect(url.searchParams.get("version_id")).toBe("v1");
    expect(url.searchParams.get("session_id")).toBe("s1");
    expect(url.searchParams.get("project_id")).toBe("p1");
    expect(image.getAttribute("alt")).toBe(plainCopy("osd.pdf.pageImageAlt", 1));
    // Text layer stays beneath the image.
    expect(host.querySelector(".osd-preline")?.textContent).toBe("Page one text.");
    const article = host.querySelector("article")!;
    expect(article.firstElementChild?.nextElementSibling).toBe(image);

    await act(() => { image.dispatchEvent(new Event("error")); });
    await vi.waitFor(() => expect(host.querySelector(".osd-pdf-page-img")).toBeNull());
    expect(host.querySelector(".osd-preline")?.textContent).toBe("Page one text.");
  });

  it("steps pages with [ and ] shortcuts while ignoring form controls", async () => {
    const fetchMock = vi.fn(async (input: string) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/capabilities")) return jsonResponse({ pdf_render_available: false });
      if (path.endsWith("/docs/pdf/pages")) return jsonResponse({ pages });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<PdfPageViewer document={{ path: "paper.pdf" }} page={1} />, host);
    });
    await vi.waitFor(() => expect(host.querySelector('[data-page-number="1"]')).toBeTruthy());
    const viewer = host.querySelector<HTMLElement>(".osd-pdf-viewer")!;
    expect(host.querySelector(".osd-pdf-page-img")).toBeNull();

    await act(() => {
      viewer.dispatchEvent(new KeyboardEvent("keydown", { key: "]", bubbles: true }));
    });
    await vi.waitFor(() => expect(host.querySelector('[data-page-number="2"]')).toBeTruthy());
    expect(host.querySelector(".osd-preline")?.textContent).toBe("Page two text.");

    await act(() => {
      viewer.dispatchEvent(new KeyboardEvent("keydown", { key: "[", bubbles: true }));
    });
    await vi.waitFor(() => expect(host.querySelector('[data-page-number="1"]')).toBeTruthy());

    const input = host.querySelector<HTMLInputElement>('input[type="number"]')!;
    await act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "]", bubbles: true }));
    });
    expect(host.querySelector('[data-page-number="1"]')).toBeTruthy();
  });
});
