// @vitest-environment jsdom
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { applyResearchActivity, mountResearchTrace, settleIncompleteResearch } from "./research";

const paper = {
  title: "Observed study",
  doi: "10.1234/paper",
  pmid: "12345678",
  database: "pubmed",
  record_id: "12345678",
  url: "https://pubmed.ncbi.nlm.nih.gov/12345678/",
  is_retracted: null,
};
const snapshot = {
  execution_id: "execution-1",
  sources: [paper],
  activity: [
    { id: "search-1", kind: "search", status: "completed" },
    { id: "cell-1", kind: "execution", status: "failed" },
    { id: "review-1", kind: "review", status: "cancelled" },
  ],
};
let messages: HTMLElement;
let message: HTMLElement;
let md: HTMLElement;

beforeEach(() => {
  document.body.innerHTML = '<div id="messages"><div class="msg"><div class="md"></div></div></div>';
  messages = document.querySelector("#messages")!;
  message = messages.querySelector(".msg")!;
  md = message.querySelector(".md")!;
});

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe("message research", () => {
  it("links exact identifiers and the unique recorded title, leaving unsupported references as text", async () => {
    md.innerHTML = '<p>PMID: 12345678 and Observed study. DOI: 10.1234/fake. [1] <a href="https://doi.org/10.1234/fake">Other study</a></p><code>PMID: 12345678</code>';
    await act(() => mountResearchTrace(message, snapshot, { decorate: true }));
    expect([...md.querySelectorAll("button")].map((button) => button.textContent)).toEqual([
      "PMID: 12345678", "Observed study",
    ]);
    expect(md.querySelector("a")).toBeNull();
    expect(md.textContent).toContain("DOI: 10.1234/fake. [1] Other study");
    expect(md.querySelector("code")?.textContent).toBe("PMID: 12345678");
    expect(message.querySelector('[data-status="failed"]')?.textContent).toMatch(/failed/i);
    expect(message.querySelector('[data-status="cancelled"]')?.textContent).toMatch(/cancelled/i);
  });

  it("keeps observed outcomes when a cancelled turn ends without a complete replay", async () => {
    const activity = (id: string, kind: string, status: string, execution_id = "execution-a") =>
      applyResearchActivity(message, { execution_id, item: { id, kind, status } });
    expect(message.querySelector(".research-activity")).toBeNull();
    await act(() => {
      activity("search-a", "search", "running");
      activity("search-a", "search", "completed");
      activity("execution-a", "execution", "running");
      activity("stale-review", "review", "running", "execution-b");
    });
    expect(message.querySelector(".research-activity-current")?.textContent).toBe("Code in progress");
    await act(() => settleIncompleteResearch(message, "cancelled"));
    await act(() => activity("execution-a", "execution", "completed"));
    expect([...message.querySelectorAll(".research-activity-log li")].map((item) => item.textContent))
      .toEqual(["Search completed", "Code cancelled"]);
  });

  it("goes from sources to a paper and back, restoring list and message position and focus", async () => {
    vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: true })));
    await act(() => mountResearchTrace(message, snapshot));
    const opener = message.querySelector<HTMLButtonElement>(".research-source-trigger")!;
    opener.focus();
    messages.scrollTop = 370;
    await act(() => opener.click());
    const dialog = () => document.querySelector<HTMLElement>(".research-source-panel")!;
    expect(dialog().getAttribute("aria-modal")).toBe("true");
    const source = dialog().querySelector<HTMLButtonElement>(".research-source-row")!;
    const scroller = dialog().querySelector<HTMLElement>(".research-source-scroll")!;
    scroller.scrollTop = 140;
    await act(() => source.click());
    expect(dialog().textContent).toContain("Retraction status unknown");
    expect(dialog().querySelector("a")?.getAttribute("href")).toBe(paper.url);
    await act(() => { dialog().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(document.activeElement).toBe(dialog().querySelector(".research-source-row"));
    expect(dialog().querySelector(".research-source-scroll")?.scrollTop).toBe(140);
    messages.scrollTop = 400;
    await act(() => { dialog().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(opener);
    expect(messages.scrollTop).toBe(370);
  });
});
