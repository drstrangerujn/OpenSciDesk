// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { artifactEditors } from "../artifacts/state";
import type { ArtifactRow } from "../artifacts/types";
import { resetCapabilitiesCache } from "./api";
import { LatexSplitEditor, parseBibtex } from "./LatexSplitEditor";
import { plainCopy } from "./plain-copy";
import { setLang } from "../../i18n/runtime";

const sha256 = async (text: string) => {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
};

function fill(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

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
  for (const draft of [...artifactEditors.drafts.values()]) artifactEditors.discard(draft);
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  resetCapabilitiesCache();
});

describe("LatexSplitEditor v2", () => {
  it("renders blocks, macros, refs, citations, safe images and debounced incremental diffs", async () => {
    const source = String.raw`\documentclass{article}
\newcommand{\R}{\mathbb{R}}
\title{Study}
\begin{document}
\maketitle
\section{Intro}\label{sec:intro}
Text \textbf{bold} \emph{em} $\R$ and \cite{smith2020} see \ref{sec:intro}.
\begin{equation}
a=b \label{eq:a}
\end{equation}
\begin{align}
x &= 1 \\
y &= 2 \nonumber
\end{align}
\begin{figure}
\includegraphics{fig.png}
\caption{Plot}\label{fig:plot}
\end{figure}
\begin{table}
\caption{Data}\label{tab:data}
\begin{tabular}{ll}
A & B \\
1 & 2
\end{tabular}
\end{table}
\begin{itemize}
\item One
\item Two
\end{itemize}
\begin{verbatim}
raw <code> % kept
\end{verbatim}
\end{document}`;
    const files: ArtifactRow[] = [
      { id: "fig-art", filename: "fig.png" },
      { id: "bib-art", filename: "refs.bib" },
    ];
    const fetchMock = vi.fn(async (input: string) => {
      if (String(input).includes("/artifacts/bib-art")) {
        return new Response("@article{smith2020, title={A Study}, author={Smith, John}, year={2020}}");
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<LatexSplitEditor filename="paper.tex" initial={source} files={files} />, host);
    });

    await vi.waitFor(() => expect(host.querySelector(".katex")).toBeTruthy());
    await vi.waitFor(() => expect(host.textContent).toContain("Smith 2020"));
    expect(host.textContent).toContain("Intro");
    expect(host.textContent).toContain("bold");
    expect(host.textContent).toContain("em");
    // \ref resolves against the parsed label table.
    expect(host.querySelector(".osd-latex-ref")?.textContent).toBe("1");
    // Numbered equations display the number recovered from the parser.
    expect(host.textContent).toContain("(1)");
    expect(host.textContent).toContain("(2)");
    // Safe include resolves through the session artifacts and artUrl.
    const image = host.querySelector<HTMLImageElement>(".osd-latex-figure-img");
    expect(image?.getAttribute("src")).toBe("/v2/artifacts/fig-art");
    // Table, list and verbatim blocks.
    expect(host.querySelectorAll(".osd-latex-table td").length).toBe(4);
    expect([...host.querySelectorAll(".osd-latex-list li")].map((li) => li.textContent)).toEqual(["One", "Two"]);
    expect(host.querySelector(".osd-latex-code")?.textContent).toContain("raw <code> % kept");
    // Block identity attributes.
    const firstBlock = host.querySelector<HTMLElement>("[data-block-id]");
    expect(firstBlock?.dataset.blockId).toMatch(/^blk-/);
    expect(firstBlock?.dataset.startLine).toBe("5");

    // Typing is parsed after the ~150 ms debounce; unchanged blocks keep their DOM nodes.
    const paragraph = host.querySelector<HTMLElement>('[data-block-id^="blk-"]');
    const textarea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    const blocksBefore = host.querySelectorAll(".osd-latex-block").length;
    const oldParagraph = [...host.querySelectorAll<HTMLElement>(".osd-latex-block-paragraph")][0]!;
    const oldParagraphId = oldParagraph.dataset.blockId;
    const appended = source.replace("\\end{document}", "\nExtra paragraph.\n\\end{document}");
    await act(() => fill(textarea, appended));
    expect(host.querySelectorAll(".osd-latex-block").length).toBe(blocksBefore);
    await vi.waitFor(() => expect(host.textContent).toContain("Extra paragraph."), { timeout: 2000 });
    expect(host.querySelector(`[data-block-id="${oldParagraphId}"]`)).toBe(oldParagraph);
    expect(paragraph).toBeTruthy();
  });

  it("rejects unsafe include paths instead of rendering them", async () => {
    const files: ArtifactRow[] = [{ id: "secret", filename: "secret.png" }];
    await act(() => {
      render(<LatexSplitEditor filename="paper.tex" files={files}
        initial={String.raw`\begin{figure}\includegraphics{../secret.png}\caption{Hidden}\end{figure}`} />, host);
    });
    expect(host.querySelector("img")).toBeNull();
    expect(host.textContent).toContain(plainCopy("osd.latex.unsafeAsset", "../secret.png"));
  });

  it("syncs preview clicks to source lines and cursor moves back to active blocks", async () => {
    const source = "\\section{One}\n\nPara one.\n\n\\section{Two}\n\nPara two.";
    const scrollIntoView = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scrollIntoView;
    try {
      await act(() => {
        render(<LatexSplitEditor filename="paper.tex" initial={source} />, host);
      });
      await vi.waitFor(() => expect(host.querySelectorAll(".osd-latex-block").length).toBe(4));
      const blocks = [...host.querySelectorAll<HTMLElement>(".osd-latex-block")];
      const secondHeading = blocks.find((node) => node.dataset.startLine === "5")!;
      await act(() => secondHeading.click());
      const textarea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
      const line5Offset = source.split("\n").slice(0, 4).join("\n").length + 1;
      expect(textarea.selectionStart).toBe(line5Offset);
      expect(document.activeElement).toBe(textarea);
      expect(secondHeading.dataset.activeBlock).toBe("true");

      const paragraph = blocks.find((node) => node.dataset.startLine === "3")!;
      const line3Offset = source.split("\n").slice(0, 2).join("\n").length + 1;
      await act(() => {
        textarea.setSelectionRange(line3Offset, line3Offset);
        textarea.dispatchEvent(new KeyboardEvent("keyup", { key: "ArrowDown", bubbles: true }));
      });
      await vi.waitFor(() => expect(paragraph.dataset.activeBlock).toBe("true"));
      expect(blocks.find((node) => node.dataset.startLine === "5")?.dataset.activeBlock).toBeUndefined();
      await vi.waitFor(() => expect(scrollIntoView).toHaveBeenCalledWith({ block: "nearest" }));
    } finally {
      HTMLElement.prototype.scrollIntoView = original;
    }
  });

  it("keeps persistent drafts, saves with expected_version_id, and preserves edits on version conflict", async () => {
    const v1 = String.raw`\section{Initial}
Body v1.`;
    const v2 = String.raw`\section{Initial}
Body v2 disk.`;
    const v3 = String.raw`\section{Initial}
Body v3 disk.`;
    const v1Hash = await sha256(v1);
    const v2Hash = await sha256(v2);
    const v3Hash = await sha256(v3);
    const c1 = "a".repeat(64);
    void c1;
    let currentText = v1;
    let diskV2 = v2;
    const versions = [
      { version_id: "v1", is_latest: true, size_bytes: new TextEncoder().encode(v1).length, checksum: v1Hash },
      { version_id: "v2", is_latest: false, size_bytes: new TextEncoder().encode(v2).length, checksum: v2Hash },
      { version_id: "v3", is_latest: false, size_bytes: new TextEncoder().encode(v3).length, checksum: v3Hash },
    ];
    const edits: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const path = url.split("?")[0]!;
      if (path === "/osd/capabilities") return jsonResponse({ ok: true });
      if (path === "/v2/artifacts/art-latex/versions") return jsonResponse({ versions });
      if (path === `/v2/blobs/${v1Hash}`) return new Response(currentText);
      if (path === `/v2/blobs/${v2Hash}`) return new Response(diskV2);
      if (path === `/v2/blobs/${v3Hash}`) return new Response(v3);
      if (path.startsWith("/v2/blobs/")) return new Response(diskV2);
      if (path === "/v2/projects/p-latex/file" && init?.method === "PUT") {
        const next = String(init?.body ?? "");
        const headers = new Headers(init?.headers);
        edits.push({ expected_if_match: headers.get("if-match"), content: next });
        diskV2 = next;
        const hash = await sha256(next);
        versions[0] = { ...versions[0]!, is_latest: false };
        versions[1] = {
          version_id: "v2", is_latest: true,
          size_bytes: new TextEncoder().encode(next).length, checksum: hash,
        };
        return new Response(
          JSON.stringify({ path: "paper.tex", size: new TextEncoder().encode(next).length, sha256: hash }),
          { status: 200, headers: { "Content-Type": "application/json", ETag: `"${hash}"` } },
        );
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const artifact: ArtifactRow = { id: "art-latex", project_id: "p-latex", filename: "paper.tex", version_id: "v1" };
    const onSaved = vi.fn();
    await act(() => {
      render(<LatexSplitEditor filename="paper.tex" artifact={artifact} sessionId="sess-latex" onSaved={onSaved} />, host);
    });
    const textarea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    await vi.waitFor(() => expect(textarea.value).toBe(v1));
    const saveButton = host.querySelector<HTMLButtonElement>('[data-action="save-latex"]')!;
    expect(saveButton.disabled).toBe(true);

    const edited = String.raw`\section{Initial}
Body mine.`;
    await act(() => fill(textarea, edited));
    await vi.waitFor(() => expect(saveButton.disabled).toBe(false));
    await act(async () => { saveButton.click(); });
    await vi.waitFor(() => expect(edits).toHaveLength(1));
    expect(edits[0]).toMatchObject({ expected_if_match: `"${v1Hash}"`, content: edited });
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));

    // The draft persists across a remount before/after another edit.
    const draft = String.raw`\section{Initial}
Body persistent draft.`;
    await vi.waitFor(() => {
      const current = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
      if (current.value !== edited) throw new Error("waiting for refreshed baseline");
      return current;
    });
    const currentArea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    await act(() => fill(currentArea, draft));
    await act(() => render(null, host));
    await act(() => {
      render(<LatexSplitEditor filename="paper.tex" artifact={artifact} sessionId="sess-latex" />, host);
    });
    await vi.waitFor(() => expect(host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")?.value).toBe(draft));

    // An incoming version while dirty shows the non-destructive conflict bar.
    const newer: ArtifactRow = { ...artifact, version_id: "v3" };
    await act(() => {
      render(<LatexSplitEditor filename="paper.tex" artifact={newer} sessionId="sess-latex" />, host);
    });
    await vi.waitFor(() => expect(host.textContent).toContain(plainCopy("osd.latex.conflictTitle")));
    const dirtyArea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    expect(dirtyArea.value).toBe(draft);

    // Reload disk discards the draft and loads v3.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-action="reload-disk"]')!.click();
    });
    await vi.waitFor(() => expect(host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")?.value).toBe(v3));
  });

  it("hides compile when unavailable and shows clickable diagnostics/results when available", async () => {
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes("/capabilities")) return jsonResponse({ tex_compile_available: false });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    await act(() => {
      render(<LatexSplitEditor filename="doc.tex" initial={String.raw`\section{Hi}`} />, host);
    });
    await vi.waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/capabilities"))).toBe(true));
    expect(host.querySelector('[data-action="compile-pdf"]')).toBeNull();
    await act(() => render(null, host));
    resetCapabilitiesCache();
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = String(input);
      if (url.includes("/capabilities")) return jsonResponse({ tex_compile_available: true });
      if (url.includes("/docs/latex/compile")) {
        return jsonResponse({
          ok: true,
          log: "! Undefined control sequence.\nl.2 \\foo\n",
          pdf_artifact: { artifact_id: "pdf-art", version_id: "pv1", filename: "doc.pdf" },
        });
      }
      return jsonResponse({});
    }));
    await act(() => {
      render(<LatexSplitEditor filename="doc.tex" initial={"\\section{Hi}\n\\foo"} />, host);
    });
    const compileButton = await vi.waitFor(() => {
      const button = host.querySelector<HTMLButtonElement>('[data-action="compile-pdf"]');
      if (!button) throw new Error("compile button not rendered yet");
      return button;
    });
    expect(compileButton.textContent).toBe(plainCopy("osd.latex.compile"));
    await act(async () => { compileButton.click(); });
    const diagnostic = await vi.waitFor(() => {
      const button = host.querySelector<HTMLButtonElement>(".osd-latex-diagnostic");
      if (!button) throw new Error("diagnostic not rendered yet");
      return button;
    });
    expect(diagnostic.dataset.line).toBe("2");
    expect(diagnostic.textContent).toContain("Undefined control sequence.");
    const textarea = host.querySelector<HTMLTextAreaElement>(".osd-latex-split textarea")!;
    await act(() => diagnostic.click());
    expect(textarea.selectionStart).toBe("\\section{Hi}\n".length);
    expect(host.textContent).toContain("doc.pdf");
    expect(host.querySelector(".osd-latex-pdf-result button")?.textContent).toBe(plainCopy("osd.latex.openPdf"));
    expect(host.querySelector(".osd-latex-pdf-result a")?.getAttribute("href")).toBe("/v2/artifacts/pdf-art/versions?version_id=pv1");
  });

  it("parses BibTeX keys, authors and titles", () => {
    const bib = parseBibtex("@article{smith2020, title={A Study}, author={Smith, John and Doe, Jane}, year={2020}}");
    expect(bib.smith2020).toEqual({ title: "A Study", author: "Smith, John and Doe, Jane", year: "2020" });
  });
});
