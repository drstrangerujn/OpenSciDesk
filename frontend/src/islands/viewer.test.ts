import { describe, expect, it, vi } from "vitest";
import { isTextEditable, renderViewer, retrievalSourcePanel } from "./viewer";
import { hint } from "../features/sessions/chrome";
import { translate } from "../features/artifacts/api";
import { filesT } from "../features/artifacts/copy";
import { LANG, setLang } from "../i18n/runtime";
import { copyFailedText } from "../features/chrome/clipboard";
import { _artBust, dockArtifact } from "../stores/artifacts";
import { resetStoreFields } from "../stores/signal-field";
const menu = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../features/sessions/chrome", () => ({ openMenu: (...args: unknown[]) => menu.open(...args), hint: vi.fn() }));
vi.mock("../features/artifacts/renderers", () => ({ renderArtifactBody: vi.fn() }));
vi.mock("../features/execution/provenance", () => ({ renderProvenanceInto: vi.fn(), decorateViewerWithProvenance: vi.fn() }));
vi.mock("../features/autocomplete/editor", () => ({ edacTeardown: vi.fn(), bindEditorAutocomplete: vi.fn() }));
vi.mock("./mol", () => ({ molTeardown: vi.fn() }));
vi.mock("../features/chrome/modal", () => ({ openModalEl: vi.fn() }));

describe("isTextEditable (app.js:9458-9461)", () => {
  it("rejects images, structures, and PDFs", () => {
    expect(isTextEditable({ id: "1", filename: "plot.png" })).toBe(false);
    expect(isTextEditable({ id: "1", filename: "struct.pdb" })).toBe(false);
    expect(isTextEditable({ id: "1", filename: "paper.pdf" })).toBe(false);
    expect(isTextEditable({ id: "1", filename: "x.mol" })).toBe(false);
    expect(isTextEditable({ id: "1", content_type: "image/png", filename: "x" })).toBe(false);
  });

  it("accepts text-like extensions and content types", () => {
    expect(isTextEditable({ id: "1", filename: "notes.md" })).toBe(true);
    expect(isTextEditable({ id: "1", filename: "table.csv" })).toBe(true);
    expect(isTextEditable({ id: "1", filename: "run.py" })).toBe(true);
    expect(isTextEditable({ id: "1", filename: "blob", content_type: "text/plain" })).toBe(true);
    expect(isTextEditable({ id: "1", filename: "blob", content_type: "application/json" })).toBe(true);
  });
});


it.each([true, false])("the Viewer menu copy respects exact=%s", (exact) => {
  class Node {
    children: Node[] = [];
    innerHTML = ""; textContent = ""; className = ""; title = "";
    onclick?: () => void;
    appendChild(child: Node) { this.children.push(child); return child; }
    replaceChildren(...nodes: Node[]) { this.children = [...nodes]; }
    append(...children: Node[]) { this.children.push(...children); }
    dataset: Record<string, string> = {};
    setAttribute() {}
  }
  resetStoreFields(); menu.open.mockReset();
  const root = new Node();
  const writeText = vi.fn();
  vi.stubGlobal("document", { getElementById: () => root, createElement: () => new Node() });
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  vi.stubGlobal("location", { origin: "http://localhost", pathname: "/", search: "" });
  try {
    dockArtifact.value = { id: "a", filename: "plot.png", version_id: "v1", _exactVersion: exact };
    renderViewer();
    const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];
    walk(root).find((node) => node.innerHTML.includes('cx="12" cy="5"'))?.onclick?.();
    expect(menu.open).toHaveBeenCalledTimes(1);
    const items = menu.open.mock.calls[0]?.[1] as { icon?: string; onClick?: () => void }[];
    items.find((item) => item.icon === "link")?.onClick?.();
    expect(writeText).toHaveBeenCalledTimes(1);
    const copied = String(writeText.mock.calls[0]?.[0]);
    expect(copied).toContain("artifact=a");
    if (exact) expect(copied).toContain("version_id=v1");
    else expect(copied).not.toContain("version_id=");
  } finally { vi.unstubAllGlobals(); resetStoreFields(); }
});


describe("Viewer Copy link (AUDIT A17, A19)", () => {
  class Node {
    children: Node[] = [];
    innerHTML = ""; textContent = ""; className = ""; title = "";
    onclick?: () => void;
    appendChild(child: Node) { this.children.push(child); return child; }
    replaceChildren(...nodes: Node[]) { this.children = [...nodes]; }
    append(...children: Node[]) { this.children.push(...children); }
    dataset: Record<string, string> = {};
    setAttribute() {}
  }
  const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];

  function mountExactViewer(clipboard: unknown): { root: Node; button: Node | undefined } {
    resetStoreFields(); vi.mocked(hint).mockClear();
    const root = new Node();
    // No `body`: the selection-copy fallback has nothing to select into.
    vi.stubGlobal("document", { getElementById: () => root, createElement: () => new Node() });
    vi.stubGlobal("navigator", { clipboard });
    vi.stubGlobal("location", { pathname: "/", search: "" });
    dockArtifact.value = { id: "a", filename: "plot.png", version_id: "v1", _exactVersion: true };
    renderViewer();
    return { root, button: walk(root).find((node) => node.textContent === filesT("files.deeplink.copy")) };
  }

  it("writes through the clipboard object and says Copied only once the write lands", async () => {
    const clipboard = {
      written: "",
      async writeText(this: { written: string }, text: string) {
        // A detached call has no receiver: browsers throw Illegal invocation.
        if (this !== clipboard) throw new TypeError("Illegal invocation");
        this.written = text;
      },
    };
    try {
      const { button } = mountExactViewer(clipboard);
      button?.onclick?.();
      await vi.waitFor(() => expect(button?.textContent).toBe(filesT("files.deeplink.copied")));
      expect(clipboard.written).toBe("/?artifact=a&version_id=v1");
      expect(hint).not.toHaveBeenCalled();
    } finally { vi.unstubAllGlobals(); resetStoreFields(); }
  });

  it("shows the link to copy by hand when the write is refused", async () => {
    try {
      const { button } = mountExactViewer({ writeText: () => Promise.reject(new Error("denied")) });
      button?.onclick?.();
      await vi.waitFor(() => expect(hint).toHaveBeenCalled());
      expect(hint).toHaveBeenCalledWith(copyFailedText() + " /?artifact=a&version_id=v1", true);
      expect(button?.textContent).toBe(filesT("files.deeplink.copy"));
    } finally { vi.unstubAllGlobals(); resetStoreFields(); }
  });

  function menuCopy(clipboard: unknown): void {
    menu.open.mockReset();
    const { root } = mountExactViewer(clipboard);
    walk(root).find((node) => node.innerHTML.includes('cx="12" cy="5"'))?.onclick?.();
    const items = menu.open.mock.calls[0]?.[1] as { icon?: string; onClick?: () => void }[];
    items.find((item) => item.icon === "link")?.onClick?.();
  }

  it("the menu reports Copied only after a confirmed write", async () => {
    const writeText = vi.fn(async () => undefined);
    try {
      menuCopy({ writeText });
      await vi.waitFor(() => expect(hint).toHaveBeenCalledWith(translate("artifact.linkCopied")));
      expect(writeText).toHaveBeenCalledWith("/?artifact=a&version_id=v1");
    } finally { vi.unstubAllGlobals(); resetStoreFields(); }
  });

  it.each([
    ["refused", { writeText: () => Promise.reject(new Error("denied")) }],
    ["insecure context", undefined],
  ])("the menu shows the link instead of Copied when the clipboard is %s", async (_label, clipboard) => {
    try {
      menuCopy(clipboard);
      await vi.waitFor(() => expect(hint).toHaveBeenCalled());
      expect(hint).toHaveBeenCalledWith(copyFailedText() + " /?artifact=a&version_id=v1", true);
      expect(hint).not.toHaveBeenCalledWith(translate("artifact.linkCopied"));
    } finally { vi.unstubAllGlobals(); resetStoreFields(); }
  });
});


it.each([true, false])("Edit is offered only on the latest tab (exact=%s)", (exact) => {
  class Node {
    children: Node[] = [];
    innerHTML = ""; textContent = ""; className = ""; title = "";
    onclick?: () => void;
    appendChild(child: Node) { this.children.push(child); return child; }
    replaceChildren(...nodes: Node[]) { this.children = [...nodes]; }
    append(...children: Node[]) { this.children.push(...children); }
    dataset: Record<string, string> = {};
    setAttribute() {}
  }
  resetStoreFields(); menu.open.mockReset();
  const root = new Node();
  vi.stubGlobal("document", { getElementById: () => root, createElement: () => new Node() });
  try {
    dockArtifact.value = { id: "a", filename: "notes.txt", content_type: "text/plain", version_id: "v1", _exactVersion: exact };
    renderViewer();
    const walk = (node: Node): Node[] => [node, ...node.children.flatMap(walk)];
    const editButtons = walk(root).filter((node) => node.className === "icon-ghost" && node.title === translate("common.edit"));
    expect(editButtons).toHaveLength(exact ? 0 : 1);
    walk(root).find((node) => node.innerHTML.includes('cx="12" cy="5"'))?.onclick?.();
    const items = menu.open.mock.calls[0]?.[1] as { label?: string; onClick?: () => void }[];
    vi.mocked(hint).mockClear();
    items.find((item) => item.label === translate("common.edit"))?.onClick?.();
    if (exact) expect(hint).toHaveBeenCalledWith(filesT("artifact.editPinned"));
    else expect(hint).not.toHaveBeenCalled();
  } finally { vi.unstubAllGlobals(); resetStoreFields(); }
});

import { setArtifactsFetch } from "../features/artifacts/api";
import type { ArtifactRow } from "../features/artifacts/types";

class MetadataNode {
  children: MetadataNode[] = [];
  innerHTML = ""; textContent = ""; className = ""; title = "";
  href = ""; download = ""; dataset: Record<string, string> = {};
  onclick?: () => void;
  appendChild(child: MetadataNode) { this.children.push(child); return child; }
  replaceChildren(...nodes: MetadataNode[]) { this.children = [...nodes]; }
  append(...children: MetadataNode[]) { this.children.push(...children); }
  setAttribute() {}
  click() {}
}

/** Render a version's source panel with the inert DOM stub and flatten it. */
function sourcePanelNodes(src: Record<string, unknown>): MetadataNode[] {
  vi.stubGlobal("document", { createElement: () => new MetadataNode() });
  try {
    const walk = (node: MetadataNode): MetadataNode[] => [node, ...node.children.flatMap(walk)];
    return walk(retrievalSourcePanel(src) as unknown as MetadataNode);
  } finally { vi.unstubAllGlobals(); }
}

it.each(["en", "zh"] as const)("shows dataset identities, unknowns and recorded hashes in %s", async (locale) => {
  const previousLanguage = LANG;
  await setLang(locale);
  try {
    const nodes = sourcePanelNodes({
      database: "zenodo", response_sha256: "metadata-response-hash",
      dataset: {
        record_doi: "10.5281/zenodo.123", concept_doi: "10.5281/zenodo.122",
        file_key: " spectrum.csv ", declared_license: null, record_url: "https://zenodo.org/records/123",
        declared_size_bytes: 0, local_sha256: "actual-file-hash", file_verification: "not_downloaded",
        title: '<img src=x onerror="bad()">',
      },
    });
    const values = nodes.map((node) => node.textContent);
    expect(values).toContain("10.5281/zenodo.123");
    expect(values).toContain("10.5281/zenodo.122");
    expect(values).toContain('" spectrum.csv "');
    expect(values).toContain("0");
    expect(values).toContain(locale === "en" ? "Not reported" : "未提供");
    expect(values).toContain(locale === "en" ? "Record DOI" : "记录 DOI");
    expect(values).toContain(filesT("versions.datasetNotDownloaded"));
    expect(values).toContain("actual-file-hash");
    expect(values).toContain("metadata-response-hash");
    expect(values).toContain('<img src=x onerror="bad()">');
    expect(nodes.every((node) => node.innerHTML === "")).toBe(true);
    expect(nodes.find((node) => node.href === "https://zenodo.org/records/123")).toBeDefined();
  } finally { await setLang(previousLanguage); }
});

it.each(["javascript:alert(1)", "https://user:password@example.org/record"])("keeps unsafe source URL %s as text", (url) => {
  const nodes = sourcePanelNodes({ dataset: { record_url: url } });
  expect(nodes.some((node) => !!node.href)).toBe(false);
  expect(nodes.map((node) => node.textContent)).toContain(url);
});

it("does not link to a truncated record URL or infer a successful download", () => {
  const nodes = sourcePanelNodes({ dataset: {
    record_url: "https://zenodo.org/records/12", truncated_fields: ["record_url"],
    file_verification: null, local_sha256: null,
  } });
  expect(nodes.some((node) => !!node.href)).toBe(false);
  expect(nodes.map((node) => node.textContent)).toContain(filesT("versions.datasetUnknown"));
  expect(nodes.map((node) => node.textContent)).not.toContain(filesT("versions.datasetChecksMatched"));
});

it("shows a withheld response digest as hidden instead of the marker text", () => {
  const digest = "a".repeat(64);
  const hidden = sourcePanelNodes({ database: "uniprot", response_sha256: "<redacted:credential>" });
  const hiddenValues = hidden.map((node) => node.textContent);
  expect(hiddenValues).toContain(filesT("science.responseHidden"));
  expect(hiddenValues).toContain(filesT("science.responseHiddenNote"));
  expect(hiddenValues.some((value) => value.includes("<redacted"))).toBe(false);

  const marked = sourcePanelNodes({ database: "uniprot", hidden_fields: ["response_sha256"] });
  expect(marked.map((node) => node.textContent)).toContain(filesT("science.responseHidden"));

  // A published digest is still shown verbatim.
  const shown = sourcePanelNodes({ database: "uniprot", response_sha256: digest });
  expect(shown.map((node) => node.textContent)).toContain(digest);
});

it("names conflicting source fields and normalized legacy aliases", () => {
  const values = sourcePanelNodes({
    database: "uniprot",
    response_sha256: "a".repeat(64),
    conflict_fields: ["request_url"],
    normalized_fields: ["endpoint"],
  }).map((node) => node.textContent);
  expect(values).toContain(filesT("science.conflictNote", "request_url"));
  expect(values).toContain(filesT("science.aliasNote", "endpoint"));
});

it("reads the S1 projection keys for hidden digests, aliases and conflicts", () => {
  const hidden = sourcePanelNodes({
    database: "uniprot",
    response_sha256: "<redacted:credential>",
    response_sha256_state: "hidden",
  }).map((node) => node.textContent);
  expect(hidden).toContain(filesT("science.responseHidden"));
  expect(hidden.some((value) => value.includes("<redacted"))).toBe(false);

  const shown = sourcePanelNodes({
    database: "uniprot",
    response_sha256: "a".repeat(64),
    response_sha256_state: "shown",
    legacy_normalized: ["request_url"],
    alias_conflicts: ["request_url"],
  }).map((node) => node.textContent);
  expect(shown).toContain("a".repeat(64));
  expect(shown).toContain(filesT("science.aliasNote", "request_url"));
  expect(shown).toContain(filesT("science.conflictNote", "request_url"));

  // The pre-S1 spelling is still understood by an upgraded client.
  const legacy = sourcePanelNodes({
    database: "uniprot",
    response_sha256: "a".repeat(64),
    source_conflicts: ["request_url"],
  }).map((node) => node.textContent);
  expect(legacy).toContain(filesT("science.conflictNote", "request_url"));
});

it.each(["en", "zh"] as const)(
  "labels the retrieval response digest and names a conflict, in %s",
  async (locale) => {
    const previousLanguage = LANG;
    await setLang(locale);
    try {
      const values = sourcePanelNodes({
        kind: "science_search",
        database: "clinvar",
        request_url: "https://eutils.ncbi.nlm.nih.gov/example",
        response_sha256: "a".repeat(64),
        alias_conflicts: ["request_url"],
      }).map((node) => node.textContent);
      // The label says which digest this is: the recorded retrieval response,
      // separate from the Artifact file's own checksum.
      expect(values).toContain(filesT("science.field.responseSha256"));
      expect(filesT("science.field.responseSha256")).not.toBe(
        filesT("versions.datasetRecordedHash"),
      );
      if (locale === "zh") {
        expect(values).toContain("检索响应摘要（来源记录）");
        expect(values).toContain("来源字段冲突，已显示规范字段（request_url）。");
      } else {
        expect(values).toContain("Retrieval response digest (source record)");
        expect(values).toContain(
          "Source fields conflict; the canonical fields are shown (request_url).",
        );
      }
    } finally {
      await setLang(previousLanguage);
    }
  },
);

it("shows a hidden response digest as the explicit 已隐藏 state, not a verified value", () => {
  const values = sourcePanelNodes({
    kind: "science_search",
    database: "clinvar",
    response_sha256: "<redacted:credential>",
    response_sha256_state: "hidden",
  }).map((node) => node.textContent);
  expect(values).toContain(filesT("science.responseHidden"));
  expect(values).not.toContain("<redacted:credential>");
});

it.each(["en", "zh"] as const)("names a clipped dataset field by its %s row label", async (locale) => {
  const previousLanguage = LANG;
  await setLang(locale);
  try {
    const values = sourcePanelNodes({ dataset: { title: "t", record_url: "u", truncated_fields: ["title", "record_url"] } })
      .map((node) => node.textContent);
    const note = translate("versions.retrievalTruncated",
      `${filesT("versions.datasetTitle")}, ${filesT("versions.datasetRecordUrl")}`);
    expect(values).toContain(note);
    expect(values.some((value) => value.includes("record_url"))).toBe(false);
  } finally { await setLang(previousLanguage); }
});

it("does not link to a source URL whose private query was redacted", () => {
  const nodes = sourcePanelNodes({ dataset: {
    record_url: "https://zenodo.org/records/123?api_key=%3Credacted%3Aabc%3E",
    redacted_fields: ["record_url"],
  } });
  expect(nodes.some((node) => !!node.href)).toBe(false);
  expect(nodes.map((node) => node.textContent)).toContain("https://zenodo.org/records/123?api_key=%3Credacted%3Aabc%3E");
});

async function metadataExportFixture(art: ArtifactRow, read: (url: string) => Promise<Response>, check: (blobs: Blob[], urls: string[]) => Promise<void>) {
  resetStoreFields(); menu.open.mockReset(); vi.mocked(hint).mockClear();
  const root = new MetadataNode(); const blobs: Blob[] = []; const urls: string[] = [];
  vi.stubGlobal("document", { getElementById: () => root, createElement: () => new MetadataNode() });
  vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => { blobs.push(blob as Blob); return "blob:metadata"; });
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  setArtifactsFetch(async (url) => { urls.push(url); return read(url); });
  try {
    dockArtifact.value = art; renderViewer();
    const walk = (node: MetadataNode): MetadataNode[] => [node, ...node.children.flatMap(walk)];
    walk(root).find((node) => node.innerHTML.includes('cx="12" cy="5"'))?.onclick?.();
    const items = menu.open.mock.calls[0]?.[1] as { label?: string; onClick?: () => void }[];
    items.find((item) => item.label === translate("menu.exportMetadata"))?.onClick?.();
    await check(blobs, urls);
  } finally { setArtifactsFetch(null); vi.restoreAllMocks(); vi.unstubAllGlobals(); resetStoreFields(); }
}

it.each([
  ["versions", "http"], ["versions", {}], ["versions", { versions: [null] }],
  ["versions", { versions: [{ version_id: "" }] }],
  ["lineage", "http"], ["lineage", null], ["lineage", {}],
])("metadata export refuses required %s read failure or malformed 200: %j", async (surface, fault) => {
  await metadataExportFixture({ id: "a", filename: "plot.png" }, async (url) => {
    if (url.endsWith(`/${surface}`)) return new Response(JSON.stringify(fault === "http" ? { error: "read failed" } : fault), { status: fault === "http" ? 500 : 200 });
    return new Response(JSON.stringify(url.endsWith("/versions") ? { versions: [] } : { artifact_id: "a", interactions: [], dependency_mappings: { inputs: [] } }));
  }, async (blobs) => {
    await vi.waitFor(() => expect(hint).toHaveBeenCalled());
    expect(blobs).toHaveLength(0);
    expect(hint).toHaveBeenLastCalledWith(expect.any(String), true);
  });
});

it("metadata export freezes a known latest version and matching output identity before reads", async () => {
  const art = { id: "a", filename: "original.png", version_id: "v1", size_bytes: 10 };
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  await metadataExportFixture(art, async (url) => {
    await gate;
    return new Response(JSON.stringify(url.endsWith("/versions") ? { versions: [] } : { artifact_id: "a", version_id: "v1", interactions: [], dependency_mappings: { inputs: [] } }));
  }, async (blobs, urls) => {
    art.version_id = "v2"; art.filename = "changed.png"; art.size_bytes = 20;
    release();
    await vi.waitFor(() => expect(blobs).toHaveLength(1));
    const exported = JSON.parse(await blobs[0]!.text());
    expect(exported).toMatchObject({ version_id: "v1", filename: "original.png", size_bytes: 10, lineage: { version_id: "v1" } });
    expect(urls).toContain("/api/v1/artifacts/a/lineage?version=v1");
  });
});


it("a successful unbound legacy export stays unknown despite an available versions head", async () => {
  await metadataExportFixture({ id: "a", filename: "legacy.png" }, async (url) => new Response(JSON.stringify(
    url.endsWith("/versions") ? { versions: [{ version_id: "head", is_latest: true }] } : { artifact_id: "a", interactions: [], dependency_mappings: { inputs: [] } },
  )), async (blobs) => {
    await vi.waitFor(() => expect(blobs).toHaveLength(1));
    const exported = JSON.parse(await blobs[0]!.text());
    expect(exported.version_id).toBeNull(); expect(exported.lineage.version_id).toBeUndefined();
    expect(hint).toHaveBeenLastCalledWith(translate("artifact.metadataExported"));
  });
});

it("an exact legacy version's unknown metadata is exported without borrowing current head values", async () => {
  const { resolveArtifactVersion } = await import("../features/artifacts/deeplink");
  const result = await resolveArtifactVersion({ artifactId: "a", versionId: "v1" },
    async () => [{ version_id: "v1", filename: null, size_bytes: null, content_type: null, checksum: null, producing_cell_id: null }],
    async () => ({ id: "a", version_id: "v2", filename: "head.png", size_bytes: 100, content_type: "image/png", checksum: "head-checksum", producing_cell_id: "head-cell" }));
  expect(result.status).toBe("exact"); if (result.status !== "exact") throw new Error("expected exact version");
  expect(result.artifact).toMatchObject({ version_id: "v1", filename: null, size_bytes: null, content_type: null, checksum: null, producing_cell_id: null });
  await metadataExportFixture(result.artifact, async (url) => new Response(JSON.stringify(
    url.endsWith("/versions") ? { versions: [{ version_id: "v1", size_bytes: null }] } : { artifact_id: "a", version_id: "v1", interactions: [], dependency_mappings: { inputs: [] } },
  )), async (blobs) => {
    await vi.waitFor(() => expect(blobs).toHaveLength(1));
    expect(JSON.parse(await blobs[0]!.text())).toMatchObject({ version_id: "v1", filename: null, size_bytes: null, content_type: null });
  });
});


describe("versions modal ownership (AUDIT A29)", () => {
  class ModalNode {
    children: ModalNode[] = [];
    parent: ModalNode | null = null;
    root = false;
    className = ""; title = ""; href = ""; target = ""; disabled = false;
    dataset: Record<string, string> = {};
    style: Record<string, string> = {};
    onclick?: () => unknown;
    private text = "";
    get isConnected(): boolean {
      let node: ModalNode | null = this;
      while (node && !node.root) node = node.parent;
      return !!node;
    }
    get textContent(): string { return this.text + this.children.map((c) => c.textContent).join(""); }
    set textContent(value: string) { this.clear(); this.text = value; }
    set innerHTML(_value: string) { this.clear(); }    replaceChildren(...nodes: unknown[]): void {
      this.innerHTML = "";
      for (const node of nodes) this.appendChild(node as never);
    }

    appendChild(child: ModalNode) { child.parent = this; this.children.push(child); return child; }
    setAttribute() {}
    private clear() {
      for (const child of this.children) child.parent = null;
      this.children = []; this.text = "";
    }
  }
  const walk = (n: ModalNode): ModalNode[] => [n, ...n.children.flatMap(walk)];
  const listFor = (id: string, count: number) => ({
    versions: Array.from({ length: count }, (_, i) => ({ version_id: `${id}-v${i + 1}`, ordinal: i + 1, is_latest: i === count - 1 })),
  });

  function mountModal() {
    resetStoreFields();
    const modal = new ModalNode(); modal.root = true;
    const body = modal.appendChild(new ModalNode());
    const nodes: Record<string, ModalNode> = {
      "#modal": modal, "#modal-body": body,
      "#modal-title": modal.appendChild(new ModalNode()), "#modal-download": modal.appendChild(new ModalNode()),
    };
    vi.stubGlobal("document", { querySelector: (sel: string) => nodes[sel] ?? null, createElement: () => new ModalNode() });
    return { body, rows: () => walk(body).filter((n) => n.className.startsWith("ver-row")) };
  }

  it("drops a late list for the artifact whose modal was replaced", async () => {
    const { body, rows } = mountModal();
    let releaseA!: () => void;
    const heldA = new Promise<void>((resolve) => { releaseA = resolve; });
    setArtifactsFetch(async (url) => {
      if (url.includes("/artifacts/A/versions")) { await heldA; return new Response(JSON.stringify(listFor("A", 3))); }
      return new Response(JSON.stringify(listFor("B", 1)));
    });
    try {
      const { showVersions } = await import("./viewer");
      void showVersions({ id: "A", filename: "a.png" });
      void showVersions({ id: "B", filename: "b.png" });
      await vi.waitFor(() => expect(rows()).toHaveLength(1));
      releaseA();
      for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0));
      expect(rows()).toHaveLength(1);
      expect(body.textContent).toContain("v1");
      expect(body.textContent).not.toContain("v3");
    } finally { setArtifactsFetch(null); vi.unstubAllGlobals(); resetStoreFields(); }
  });

  it("a restore publishes a new cache-bust map (AUDIT S04)", async () => {
    const { body, rows } = mountModal();
    let listReads = 0;
    setArtifactsFetch(async (url) => {
      if (url.endsWith("/restore")) return new Response(JSON.stringify({ artifact: { id: "A", version_id: "A-v1" } }));
      listReads += 1;
      return new Response(JSON.stringify(listFor("A", 2)));
    });
    try {
      const { showVersions } = await import("./viewer");
      void showVersions({ id: "A", filename: "a.png" });
      await vi.waitFor(() => expect(rows()).toHaveLength(2));
      const before = _artBust.value;
      await walk(body).find((n) => n.textContent === translate("versions.restore"))?.onclick?.();
      expect(_artBust.value).not.toBe(before);
      expect(_artBust.value).toHaveProperty("A");
      // The restore repaints the list; let it finish before the fixture goes.
      await vi.waitFor(() => expect(listReads).toBe(2));
      for (let i = 0; i < 3; i++) await new Promise((resolve) => setTimeout(resolve, 0));
    } finally { setArtifactsFetch(null); vi.unstubAllGlobals(); resetStoreFields(); }
  });
});

it.each(["en", "zh"] as const)("distinguishes unknown verification from unreported metadata in %s", async (locale) => {
  const previousLanguage = LANG;
  await setLang(locale);
  try {
    const rows = sourcePanelNodes({ dataset: { declared_license: null, file_verification: null } })
      .filter((node) => node.className === "ver-src-row");
    const valueFor = (label: string) => rows.find((node) => node.children[0]?.textContent === label)?.children[1]?.textContent;
    expect(valueFor(filesT("versions.datasetRecordedCheck")))
      .toBe(locale === "en" ? "Verification status unknown" : "核验状态未知");
    expect(valueFor(filesT("versions.datasetLicense")))
      .toBe(locale === "en" ? "Not reported" : "未提供");
  } finally { await setLang(previousLanguage); }
});

describe("Wave 3A ViewerHost, Follow/Pinned, Split Canvas & Local Preview", () => {
  class RichNode {
    children: RichNode[] = [];
    parentNode: RichNode | null = null;
    parentElement: RichNode | null = null;
    innerHTML = "";
    textContent = "";
    className = "";
    title = "";
    id = "";
    href = "";
    download = "";
    type = "";
    value = "";
    selected = false;
    disabled = false;
    tabIndex = 0;
    hidden = false;
    dataset: Record<string, string> = {};
    style: Record<string, string> = {};
    attrs: Record<string, string> = {};
    listeners: Record<string, Array<(e: unknown) => void>> = {};
    onclick?: () => void;
    onchange?: () => void;
    constructor(readonly tagName = "div") {}
    get isConnected(): boolean {
      let cur: RichNode | null = this;
      while (cur) {
        if (cur.id === "dock-viewer" || cur.tagName === "BODY") return true;
        cur = cur.parentNode;
      }
      return false;
    }
    classList = {
      add: (...tokens: string[]) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean));
        tokens.forEach((tok) => set.add(tok));
        this.className = [...set].join(" ");
      },
      remove: (...tokens: string[]) => {
        const drop = new Set(tokens);
        this.className = this.className.split(/\s+/).filter((tok) => tok && !drop.has(tok)).join(" ");
      },
      toggle: (tok: string, force?: boolean) => {
        const has = this.classList.contains(tok);
        const on = force !== undefined ? force : !has;
        if (on) this.classList.add(tok);
        else this.classList.remove(tok);
        return on;
      },
      contains: (tok: string) => this.className.split(/\s+/).filter(Boolean).includes(tok),
    };
    appendChild(child: RichNode) {
      if (child.parentNode && child.parentNode !== this) child.remove();
      child.parentNode = this;
      child.parentElement = this;
      this.children.push(child);
      return child;
    }
    append(...children: RichNode[]) {
      for (const child of children) this.appendChild(child);
    }
    replaceChildren(...nodes: RichNode[]) {
      for (const child of this.children) {
        child.parentNode = null;
        child.parentElement = null;
      }
      this.children = [];
      for (const node of nodes) this.appendChild(node);
    }
    remove() {
      if (this.parentNode) {
        this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      }
      this.parentNode = null;
      this.parentElement = null;
    }
    setAttribute(k: string, val: string) {
      this.attrs[k] = val;
    }
    getAttribute(k: string) {
      return this.attrs[k] ?? null;
    }
    addEventListener(type: string, fn: (e: unknown) => void) {
      (this.listeners[type] ||= []).push(fn);
    }
    removeEventListener(type: string, fn: (e: unknown) => void) {
      if (!this.listeners[type]) return;
      this.listeners[type] = this.listeners[type]!.filter((item) => item !== fn);
    }
    querySelector(sel: string): RichNode | null {
      return this.querySelectorAll(sel)[0] ?? null;
    }
    querySelectorAll(sel: string): RichNode[] {
      const walk = (n: RichNode): RichNode[] => [n, ...n.children.flatMap(walk)];
      const all = this.children.flatMap(walk);
      const attr = /\[data-action=["']([^"']+)["']\]/.exec(sel);
      if (attr) return all.filter((n) => n.dataset.action === attr[1]);
      if (sel.startsWith("#")) return all.filter((n) => n.id === sel.slice(1));
      if (sel.startsWith(".")) return all.filter((n) => n.classList.contains(sel.slice(1)));
      return all;
    }
  }

  function setupDom() {
    const body = new RichNode("BODY");
    const root = new RichNode("div");
    root.id = "dock-viewer";
    body.appendChild(root);
    vi.stubGlobal("document", {
      body,
      getElementById: (id: string) => (id === "dock-viewer" ? root : null),
      querySelector: (sel: string) => body.querySelector(sel.replace(/^#dock-viewer\s+/, "")),
      createElement: (tag: string) => new RichNode(tag.toUpperCase()),
    });
    return { root, body };
  }

  it("mounts ViewerHost on DOM panes, queues pending when pinned, and applies/dismisses pending pill", async () => {
    const {
      resetViewerSessionUi,
      toggleFollowLatest,
    } = await import("./viewer");
    const { notifyViewerVersion, viewerSnapshot, PRIMARY_PANE } = await import("../features/artifacts/viewer-session");
    const { renderArtifactBody } = await import("../features/artifacts/renderers");
    vi.mocked(renderArtifactBody).mockClear();
    resetStoreFields();
    resetViewerSessionUi();
    const { root } = setupDom();
    try {
      dockArtifact.value = { id: "fig1", filename: "plot.png", version_id: "v1" };
      renderViewer();
      await vi.waitFor(() => expect(viewerSnapshot(PRIMARY_PANE)?.committedTarget?.versionId).toBe("v1"));
      expect(renderArtifactBody).toHaveBeenCalledTimes(1);

      const followBtn = root.querySelector('[data-action="toggle-follow-mode"]');
      expect(followBtn).not.toBeNull();
      expect(followBtn!.getAttribute("aria-pressed")).toBe("true");
      toggleFollowLatest();
      expect(viewerSnapshot(PRIMARY_PANE)?.followMode).toBe("pinned");
      expect(followBtn!.getAttribute("aria-pressed")).toBe("false");

      expect(notifyViewerVersion({ id: "fig1", version_id: "v2" })).toBe("handled");
      const pill = root.querySelector(".viewer-pending-pill");
      expect(pill).not.toBeNull();
      expect(pill!.classList.contains("hidden")).toBe(false);
      expect(pill!.querySelector(".viewer-pending-msg")?.textContent).toContain("v2");

      root.querySelector('[data-action="apply-pending-version"]')?.onclick?.();
      await vi.waitFor(() => expect(viewerSnapshot(PRIMARY_PANE)?.committedTarget?.versionId).toBe("v2"));
      expect(pill!.classList.contains("hidden")).toBe(true);

      expect(notifyViewerVersion({ id: "fig1", version_id: "v3" })).toBe("handled");
      expect(pill!.classList.contains("hidden")).toBe(false);
      root.querySelector('[data-action="dismiss-pending-version"]')?.onclick?.();
      expect(pill!.classList.contains("hidden")).toBe(true);
      expect(viewerSnapshot(PRIMARY_PANE)?.pendingTarget).toBeNull();
    } finally {
      resetViewerSessionUi();
      vi.unstubAllGlobals();
      resetStoreFields();
    }
  });

  it("opens 2-pane split canvas alongside primary pane and renders local previews", async () => {
    const { openTabs } = await import("../stores/ui");
    const { resetViewerSessionUi, toggleSplitCanvas, openArtifactInSplitPane } = await import("./viewer");
    const { viewerSnapshot, PRIMARY_PANE, SPLIT_PANE } = await import("../features/artifacts/viewer-session");
    resetStoreFields();
    resetViewerSessionUi();
    const { root } = setupDom();
    try {
      const a1 = { id: "a1", filename: "first.md", version_id: "v1" };
      const a2 = { id: "a2", filename: "second.md", version_id: "v1" };
      openTabs.value = [a1, a2];
      dockArtifact.value = a1;
      renderViewer();
      toggleSplitCanvas();
      await vi.waitFor(() => expect(viewerSnapshot(PRIMARY_PANE)?.committedTarget?.artifactId).toBe("a1"));
      await vi.waitFor(() => expect(viewerSnapshot(SPLIT_PANE)?.committedTarget?.artifactId).toBe("a2"));
      expect(root.querySelector(".viewer-split-grid")).not.toBeNull();
      expect(root.querySelector("#dock-viewer-split")).not.toBeNull();

      openArtifactInSplitPane({ id: "a3", filename: "third.md", version_id: "v4" });
      await vi.waitFor(() => expect(viewerSnapshot(SPLIT_PANE)?.committedTarget?.artifactId).toBe("a3"));

      toggleSplitCanvas(false);
      expect(root.querySelector(".viewer-split-grid")).toBeNull();
      expect(viewerSnapshot(SPLIT_PANE)).toBeNull();

      dockArtifact.value = {
        id: "local-preview-1",
        filename: "draft.txt",
        _localPreview: true,
        _localKind: "text",
        _localText: "hello local preview",
        _localUploadPending: true,
      };
      renderViewer();
      expect(root.querySelector(".local-preview-badge")).not.toBeNull();
      expect(root.querySelector(".renderer-source")?.textContent).toBe("hello local preview");
    } finally {
      resetViewerSessionUi();
      vi.unstubAllGlobals();
      resetStoreFields();
    }
  });
});
