export type ResearchSource = {
  title: string;
  url?: string;
  doi?: string;
  pmid?: string;
  pmcid?: string;
  arxiv?: string;
  database?: string;
  provider?: string;
  record_id?: string;
  type?: string;
  authors?: string[];
  year?: string;
  venue?: string;
  abstract?: string;
  is_retracted?: boolean | null;
  retraction_detail?: string;
  retraction_source?: string;
};

export function safeSourceUrl(raw = ""): string | undefined {
  if (!/^https?:\/\//i.test(raw) || /[\s\\]/u.test(raw)) return;
  try {
    const url = new URL(raw);
    if (!url.username && !url.password) return url.href;
  } catch {
    // An incomplete or malformed result can still have a stable identifier.
  }
}

function path(value: string): string {
  return value.split("/").map(encodeURIComponent).join("/");
}

export function sourceHref(source: ResearchSource): string | undefined {
  return safeSourceUrl(source.url)
    ?? (source.doi && /^10\.\d{4,9}\/\S+$/i.test(source.doi) ? `https://doi.org/${path(source.doi)}` : undefined)
    ?? (source.pmid && /^\d{1,10}$/.test(source.pmid) ? `https://pubmed.ncbi.nlm.nih.gov/${source.pmid}/` : undefined)
    ?? (source.pmcid && /^PMC\d{1,12}$/i.test(source.pmcid) ? `https://pmc.ncbi.nlm.nih.gov/articles/${source.pmcid}/` : undefined)
    ?? (source.arxiv && /^(?:\d{4}\.\d{4,5}|[a-z.-]+\/\d{7})(?:v\d+)?$/i.test(source.arxiv)
      ? `https://arxiv.org/abs/${path(source.arxiv)}` : undefined);
}

type Identifier = { kind: "doi" | "pmid" | "pmcid" | "arxiv"; value: string };
type Mention = { identifier: Identifier; index: number; text: string };
const identifierPattern = /\b(?:10\.\d{4,9}\/[^\s<>\]|"'，。！？；：、）]+|PMID\s*:\s*\d{1,10}\b|PMC\d{1,12}\b|arXiv\s*:\s*(?:\d{4}\.\d{4,5}|[a-z.-]+\/\d{7})(?:v\d+)?\b)/gi;

function doiEnd(value: string): string {
  let doi = value.replace(/[.,;:!?]+$/, "");
  while (doi.endsWith(")") && (doi.match(/\)/g)?.length ?? 0) > (doi.match(/\(/g)?.length ?? 0)) {
    doi = doi.slice(0, -1);
  }
  return doi;
}

function mentions(text: string): Mention[] {
  return Array.from(text.matchAll(identifierPattern), (match) => {
    const raw = match[0];
    const value = raw.toLowerCase();
    let identifier: Identifier;
    if (value.startsWith("10.")) identifier = { kind: "doi", value: doiEnd(value) };
    else if (value.startsWith("pmid")) identifier = { kind: "pmid", value: value.replace(/^pmid\s*:\s*/, "") };
    else if (value.startsWith("arxiv")) identifier = { kind: "arxiv", value: value.replace(/^arxiv\s*:\s*/, "") };
    else identifier = { kind: "pmcid", value };
    return { identifier, index: match.index, text: raw.slice(0, value.startsWith("10.") ? identifier.value.length : undefined) };
  });
}

function urlIdentifier(href: string): Identifier | undefined {
  const safe = safeSourceUrl(href);
  if (!safe) return;
  try {
    const url = new URL(safe);
    const value = decodeURIComponent(url.pathname).toLowerCase().replace(/^\/+|\/+$/g, "");
    if (/^(?:dx\.)?doi\.org$/.test(url.hostname) && /^10\.\d{4,9}\//.test(value)) return { kind: "doi", value };
    if (url.hostname === "pubmed.ncbi.nlm.nih.gov" && /^\d{1,10}$/.test(value)) return { kind: "pmid", value };
    const pmc = /^(?:pmc\/)?articles\/(pmc\d{1,12})(?:\/|$)/.exec(value);
    if (/^(?:www\.|pmc\.)?ncbi\.nlm\.nih\.gov$/.test(url.hostname) && pmc?.[1]) return { kind: "pmcid", value: pmc[1] };
    const arxiv = /^(?:abs|pdf)\/(.+?)(?:\.pdf)?$/.exec(value);
    if (/^(?:(?:www|export)\.)?arxiv\.org$/.test(url.hostname) && arxiv?.[1]) return { kind: "arxiv", value: arxiv[1] };
  } catch {
    // Malformed percent encoding is not a usable identifier.
  }
}

function titleKey(text: string): string {
  return text.trim().replace(/\s+/gu, " ").toLowerCase();
}

function unique(indices: number[]): number {
  return indices.length === 1 ? indices[0]! : -1;
}

function citationLabel(text: string): boolean {
  return /^\[?\d{1,3}(?:\s*[-–,]\s*\d{1,3})*\]?$/.test(text.trim());
}

function citationButton(
  doc: Document,
  index: number,
  source: ResearchSource | undefined,
  open: (index: number, trigger: HTMLElement) => void,
): HTMLButtonElement {
  const button = doc.createElement("button");
  button.type = "button";
  button.className = "research-inline-citation";
  button.setAttribute("aria-haspopup", "dialog");
  button.setAttribute("aria-expanded", "false");
  if (source?.title) {
    button.dataset.previewTitle = source.title.slice(0, 200);
    const meta = [source.venue, source.year, source.database || source.provider].filter(Boolean).join(" · ");
    if (meta) button.dataset.previewMeta = meta.slice(0, 160);
    if (source.abstract) button.dataset.previewAbstract = source.abstract.slice(0, 220);
    if (source.is_retracted === true) button.dataset.previewRetracted = "true";
  }
  button.onclick = () => open(index, button);
  return button;
}

export function suppressUnresolvedCitationLinks(root: HTMLElement): void {
  // Streaming Markdown may print an explicit identifier before its source
  // arrives. Keep the href as inert metadata for the grounded final pass.
  for (const a of root.querySelectorAll?.("a[href]") ?? []) {
    const href = a.getAttribute("href") ?? "";
    const label = a.textContent ?? "";
    if (href.startsWith("#") || !(
      urlIdentifier(href) || mentions(label).length || citationLabel(label)
    )) continue;
    const span = a.ownerDocument.createElement("span");
    span.dataset.researchHref = href;
    span.replaceChildren(...a.childNodes);
    a.replaceWith(span);
  }
}

export function decorateResearchCitations(
  root: HTMLElement, sources: ResearchSource[], open: (index: number, trigger: HTMLElement) => void,
): void {
  if (typeof root.querySelectorAll !== "function") return;
  suppressUnresolvedCitationLinks(root);
  if (!sources.length) return;
  const byId = (identifier: Identifier): number => unique(sources.flatMap(
    (source, index) => source[identifier.kind]?.toLowerCase() === identifier.value ? [index] : [],
  ));
  const titles = new Map<string, number>();
  sources.forEach((source, index) => {
    const key = titleKey(source.title);
    if (key.length < 8 || key === source.doi || key === source.record_id || safeSourceUrl(key)) return;
    titles.set(key, titles.has(key) ? -1 : index);
  });

  const doc = root.ownerDocument;
  for (const node of root.querySelectorAll<HTMLElement>("a[href], [data-research-href]")) {
    const href = node.getAttribute("href") ?? node.dataset.researchHref ?? "";
    if (href.startsWith("#")) continue;
    const label = node.textContent ?? "";
    const explicit = [urlIdentifier(href), ...mentions(label).map(({ identifier }) => identifier)].filter(
      (item): item is Identifier => !!item,
    );
    const url = safeSourceUrl(href);
    const index = explicit.length
      ? byId(explicit[0]!)
      : (url ? unique(sources.flatMap((source, i) => sourceHref(source) === url ? [i] : [])) : -1);
    const resolved = explicit.length ? index : index >= 0 ? index : titles.get(titleKey(label)) ?? -1;
    if (resolved < 0 || explicit.some((item) => byId(item) !== resolved)) continue;
    const button = citationButton(doc, resolved, sources[resolved], open);
    button.replaceChildren(...node.childNodes);
    node.replaceWith(button);
  }

  const searchableTitles = [...titles].filter(([, index]) => index >= 0).map(([title]) => title);
  searchableTitles.sort((a, b) => b.length - a.length);
  const titlePattern = searchableTitles.length ? new RegExp(
    `(?<![\\p{L}\\p{N}])(?:${searchableTitles.map((title) => title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/ /g, "\\s+")).join("|")})(?![\\p{L}\\p{N}])`,
    "giu",
  ) : null;
  const tree = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const candidates: Text[] = [];
  for (let node = tree.nextNode(); node; node = tree.nextNode()) {
    if (!node.parentElement?.closest("a, button, code, pre, .katex, [data-research-href]")) candidates.push(node as Text);
  }
  for (const node of candidates) {
    const text = node.data;
    const ids = mentions(text);
    const titleMatches = titlePattern ? [...text.matchAll(titlePattern)] : [];
    const spans = [
      ...ids.map((hit) => ({ start: hit.index, text: hit.text, source: byId(hit.identifier) })),
      ...titleMatches
        .filter((hit) => !ids.some((id) => hit.index < id.index + id.text.length && id.index < hit.index + hit[0].length))
        .map((hit) => ({ start: hit.index, text: hit[0], source: titles.get(titleKey(hit[0])) ?? -1 })),
    ].filter((hit) => hit.source >= 0);
    if (!spans.length) continue;
    spans.sort((a, b) => a.start - b.start);
    const fragment = doc.createDocumentFragment();
    let offset = 0;
    for (const span of spans) {
      if (span.start < offset) continue;
      const button = citationButton(doc, span.source, sources[span.source], open);
      button.textContent = span.text;
      fragment.append(text.slice(offset, span.start), button);
      offset = span.start + span.text.length;
    }
    fragment.append(text.slice(offset));
    node.replaceWith(fragment);
  }
}
