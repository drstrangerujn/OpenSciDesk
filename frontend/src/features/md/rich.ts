import { esc } from "./esc";

/**
 * KaTeX loads on demand (bundle split): the first formula imports the module
 * and its stylesheet once, and every formula rendered before that paints an
 * escaped placeholder span that the load swaps for real markup.
 */
type KatexApi = typeof import("katex");

let katexModule: KatexApi | null = null;
let katexLoading: Promise<void> | null = null;

/** Bounded LRU for rendered formulas, keyed by `${displayMode}:${source}`. */
const MATH_CACHE_LIMIT = 256;
const mathCache = new Map<string, string>();

function hydratePendingMath(): void {
  if (typeof document === "undefined" || typeof Element === "undefined") return;
  const doc = document as Document & { querySelectorAll?: unknown };
  if (typeof doc.querySelectorAll !== "function") return;
  let pending: NodeListOf<Element>;
  try {
    pending = doc.querySelectorAll(".osd-math-pending");
  } catch {
    return;
  }
  for (const node of pending) {
    const tex = node.getAttribute("data-tex") ?? "";
    const display = node.getAttribute("data-display") === "1";
    const html = renderMath(tex, display);
    if (html) {
      const holder = document.createElement("span");
      holder.innerHTML = html;
      node.replaceWith(...holder.childNodes);
    } else {
      // Not renderable: keep the escaped source text, drop the pending mark.
      node.classList.remove("osd-math-pending");
    }
  }
}

/** Import KaTeX and its stylesheet once; then hydrate every pending span. */
export function ensureKatexLoaded(): Promise<void> {
  if (katexModule) return Promise.resolve();
  if (katexLoading) return katexLoading;
  katexLoading = Promise.all([
    import("katex"),
    import("katex/dist/katex.min.css"),
  ]).then(([module]) => {
    katexModule = module;
    // Nothing real is cached before the load; this clears any placeholder
    // entries a racing render may have stored and starts the cache clean.
    mathCache.clear();
    try {
      hydratePendingMath();
    } catch {
      /* a stubbed or gone document just cannot hydrate */
    }
  }).catch((error: unknown) => {
    // A failed load is not cached as success: the next formula retries.
    katexLoading = null;
    throw error;
  });
  return katexLoading;
}

export function renderMath(source: string, displayMode: boolean): string {
  if (!source.trim() || source.length > 4096) return "";
  const key = `${displayMode ? 1 : 0}:${source}`;
  const cached = mathCache.get(key);
  if (cached !== undefined) {
    // Refresh recency so the bounded cache keeps the hot formulas.
    mathCache.delete(key);
    mathCache.set(key, cached);
    return cached;
  }
  if (!katexModule) {
    ensureKatexLoaded().catch(() => { /* the escaped source text stays visible */ });
    // The placeholder is safe escaped markup and is never cached as rendered.
    return `<span class="osd-math-pending" data-tex="${esc(source)}" data-display="${displayMode ? "1" : "0"}">${esc(source)}</span>`;
  }
  try {
    const rendered = katexModule.renderToString(source, {
      displayMode, throwOnError: false, trust: false, strict: "ignore", maxExpand: 200, maxSize: 12,
    }).replace(/ xmlns="[^"]+"/g, "");
    if (rendered) {
      mathCache.set(key, rendered);
      if (mathCache.size > MATH_CACHE_LIMIT) {
        const oldest = mathCache.keys().next().value;
        if (oldest !== undefined) mathCache.delete(oldest);
      }
    }
    return rendered;
  } catch {
    return "";
  }
}

/** Match paired dollars in text runs, where code and link destinations are already excluded. */
export function inlineMath(text: string, replace: (math: string) => string): string {
  let last = 0;
  let open = -1;
  let html = "";
  for (const match of text.matchAll(/\\.|[\uE000]\d+[\uE001]|\n|\$+/g)) {
    const i = match.index;
    if (match[0] !== "$") {
      if (!match[0].startsWith("\\")) open = -1;
      continue;
    }
    if (open >= 0) {
      const body = text.slice(open + 1, i);
      const currency = /^\d[\d,.]*(?:\s|$|[;:!?])/.test(body) && !/[\\^_{}=+*/<>-]/.test(body);
      const shell = /^[A-Z_][A-Z\d_]+(?:\s|[.,;:])/.test(body);
      if (!currency && !shell && body && /\S$/.test(body) && !/[\w]/.test(text[i + 1] ?? "")) {
        const rendered = renderMath(body, false);
        if (rendered) {
          html += text.slice(last, open) + replace(rendered);
          last = i + 1;
        }
        open = -1;
        continue;
      }
    }
    open = text[i + 1] && !/\s/.test(text[i + 1]!) ? i : -1;
  }
  return html + text.slice(last);
}

type Shape = "box" | "round" | "diamond" | "circle" | "subroutine" | "start" | "end";
type Point = { x: number; y: number };
type Node = { id: string; label: string; shape: Shape; clusters: number[] };
type Placement = Point & { w: number; h: number; shape: Shape };
type Edge = { from: string; to: string; label: string; pen: "solid" | "dash" | "heavy" | "cross" };
type Cluster = { label: string };

const PEN = 'stroke="var(--accent, #31558c)" fill="none"';
const INK = 'fill="var(--text, #20242b)"';
const BOX = 'fill="var(--panel, #ffffff)" stroke="var(--border, #8b96a5)"';
const ID = /^[A-Za-z0-9_][\w-]*?(?=--|-\.-|==|[([{\s]|$)/;
const shapes: [string, string, Shape][] = [
  ["[[", "]]", "subroutine"], ["((", "))", "circle"], ["[", "]", "box"],
  ["(", ")", "round"], ["{", "}", "diamond"],
];
const label = (raw: string) => raw.trim().replace(/^"([\s\S]*)"$/, "$1");
const linesOf = (text: string) => text.split(/<br\s*\/?>/i).slice(0, 3)
  .map((line) => Array.from(line).slice(0, 72).join(""));

function caption(text: string, x: number, y: number, align = "middle", color = INK): string {
  const lines = linesOf(text);
  return '<text x="' + x + '" y="' + (y - (lines.length - 1) * 8) + '" ' + color +
    ' text-anchor="' + align + '" dominant-baseline="central">' +
    lines.map((line, index) => '<tspan x="' + x + '" dy="' + (index ? 16 : 0) + '">' + esc(line) + "</tspan>").join("") +
    "</text>";
}

function rect(x: number, y: number, w: number, h: number, radius = 4, attrs = BOX): string {
  return '<rect x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" rx="' + radius + '" ' + attrs + "/>";
}

function polygon(points: Point[], attrs: string): string {
  return '<polygon points="' + points.map(({ x, y }) => x + "," + y).join(" ") + '" ' + attrs + "/>";
}

function circle(x: number, y: number, r: number, attrs: string): string {
  return '<circle cx="' + x + '" cy="' + y + '" r="' + r + '" ' + attrs + "/>";
}

function nodeShape(node: Node, { x, y, w, h }: Placement): string {
  if (node.shape === "start") return circle(x, y, 7, INK);
  if (node.shape === "end") return circle(x, y, 10, BOX) + circle(x, y, 6, INK);
  const outline = node.shape === "circle" ? circle(x, y, w / 2, BOX)
    : node.shape === "diamond" ? polygon([
      { x, y: y - h / 2 }, { x: x + w / 2, y }, { x, y: y + h / 2 }, { x: x - w / 2, y },
    ], BOX)
    : rect(x - w / 2, y - h / 2, w, h, node.shape === "round" ? 15 : 4);
  const inner = node.shape === "subroutine" ? rect(x - w / 2 + 6, y - h / 2, w - 12, h, 0) : "";
  return outline + inner + caption(node.label, x, y);
}

function path(points: Point[], pen: Edge["pen"] = "solid", arrow = true): string {
  const d = points.map(({ x, y }, i) => (i ? "L" : "M") + x + " " + y).join(" ");
  const dash = pen === "dash" ? ' stroke-dasharray="5 4"' : "";
  const line = '<path d="' + d + '" ' + PEN + dash + ' stroke-width="' + (pen === "heavy" ? 3 : 1.5) + '"/>';
  if (!arrow) return line;
  const tip = points.at(-1)!;
  const prev = points.at(-2)!;
  const length = Math.hypot(tip.x - prev.x, tip.y - prev.y) || 1;
  const dx = (tip.x - prev.x) / length;
  const dy = (tip.y - prev.y) / length;
  if (pen === "cross") {
    return line + path([{ x: tip.x - 4, y: tip.y - 4 }, { x: tip.x + 4, y: tip.y + 4 }], "solid", false)
      + path([{ x: tip.x - 4, y: tip.y + 4 }, { x: tip.x + 4, y: tip.y - 4 }], "solid", false);
  }
  return line + polygon([tip,
    { x: tip.x - 8 * dx + 4 * dy, y: tip.y - 8 * dy - 4 * dx },
    { x: tip.x - 8 * dx - 4 * dy, y: tip.y - 8 * dy + 4 * dx },
  ], 'fill="var(--accent, #31558c)"');
}

function svg(width: number, height: number, content: string, title: string): string {
  return '<svg class="osd-diagram" role="img" aria-label="' + title + '" viewBox="0 0 ' + width + " " + height +
    '" width="' + width + '" height="' + height + '" font-family="system-ui, sans-serif" font-size="13">' + content + "</svg>";
}

function flowNode(text: string): { id: string; label: string; shape: Shape; rest: string } | undefined {
  const id = ID.exec(text)?.[0];
  if (!id) return;
  const tail = text.slice(id.length);
  const shape = shapes.find(([open]) => tail.startsWith(open));
  if (!shape) return { id, label: id, shape: "box", rest: tail.trim() };
  const [open, close, kind] = shape;
  // A quoted label may contain the shape's closing punctuation.
  const quoted = /^"([^"]*)"[ \t]*/.exec(tail.slice(open.length));
  const end = quoted ? open.length + quoted[0].length : tail.indexOf(close, open.length);
  if (end < 0 || !tail.startsWith(close, end)) return;
  return { id, label: label(tail.slice(open.length, end)), shape: kind, rest: tail.slice(end + close.length).trim() };
}

function flowEdge(text: string): { pen: Edge["pen"]; label: string; rest: string } | undefined {
  const middle = /^(--|-\.|==)\s+(.+?)\s+(-->|\.->|==>)\s*/.exec(text);
  const arrow = /^(-->|-\.->|==>)\s*(?:\|([^|]*)\|\s*)?/.exec(text);
  const match = arrow ?? middle;
  if (!match) return;
  const style = arrow ? match[1] : match[3];
  return { pen: style?.startsWith("-") ? (style.includes(".") ? "dash" : "solid") : "heavy",
    label: label(match[2] ?? ""), rest: text.slice(match[0].length) };
}

/** Longest-path ranks over an acyclic projection, with a stable input order inside each layer. */
function layers(nodes: Iterable<string>, edges: Edge[]): string[][] {
  const pending = new Set(nodes);
  const incoming = new Map<string, number>();
  const outgoing = new Map<string, string[]>();
  const ranks = new Map<string, number>();
  for (const { from, to } of edges) {
    if (from === to) continue;
    incoming.set(to, (incoming.get(to) ?? 0) + 1);
    const targets = outgoing.get(from) ?? [];
    targets.push(to);
    outgoing.set(from, targets);
  }
  const ready = [...pending].filter((id) => !incoming.get(id));
  const result: string[][] = [];
  while (pending.size) {
    // Break a cycle at the earliest unplaced node and still draw its back edge.
    const id = ready.shift() ?? pending.values().next().value!;
    if (!pending.delete(id)) continue;
    const rank = ranks.get(id) ?? 0;
    (result[rank] ??= []).push(id);
    for (const to of outgoing.get(id) ?? []) {
      if (!pending.has(to)) continue;
      ranks.set(to, Math.max(ranks.get(to) ?? 0, rank + 1));
      const count = (incoming.get(to) ?? 1) - 1;
      incoming.set(to, count);
      if (!count) ready.push(to);
    }
  }
  return result;
}

function graph(nodes: Map<string, Node>, edges: Edge[], clusters: Cluster[], direction: string, title: string): string {
  if (!nodes.size || nodes.size > 100 || edges.length > 160) return "";
  const horizontal = direction === "LR" || direction === "RL";
  const strata = layers(nodes.keys(), edges);
  if (direction === "RL" || direction === "BT") strata.reverse();
  const breadth = Math.max(...strata.map((layer) => layer.length));
  const maxLabel = Math.max(...[...nodes.values()].flatMap((node) => linesOf(node.label).map((line) => Array.from(line).length)));
  const boxWidth = Math.min(460, Math.max(104, maxLabel * 8 + 28));
  const rankStep = horizontal ? boxWidth + 124 : 182;
  const laneStep = horizontal ? 172 : boxWidth + 78;
  const main = strata.length * rankStep + 36;
  const cross = breadth * laneStep + 36;
  const placed = new Map<string, Placement>();
  strata.forEach((layer, r) => layer.forEach((id, i) => {
    const along = 18 + (r + 0.5) * rankStep;
    const across = 18 + (i + (breadth - layer.length + 1) / 2) * laneStep;
    const node = nodes.get(id)!;
    const h = node.shape === "diamond" ? 78 : 54;
    const w = node.shape === "circle" ? Math.min(114, Math.max(54, node.label.length * 8 + 20)) : boxWidth;
    const terminal = node.shape === "start" || node.shape === "end";
    placed.set(id, { x: horizontal ? along : across, y: horizontal ? across : along,
      w: terminal ? 20 : w, h: terminal ? 20 : node.shape === "circle" ? w : h, shape: node.shape });
  }));
  const groups = clusters.map(({ label }, index) => {
    const members = [...nodes.values()].filter((node) => node.clusters.includes(index)).map((node) => placed.get(node.id)!);
    if (!members.length) return "";
    const left = Math.min(...members.map((p) => p.x - p.w / 2)) - 16;
    const top = Math.min(...members.map((p) => p.y - p.h / 2)) - 30;
    const right = Math.max(...members.map((p) => p.x + p.w / 2)) + 16;
    const bottom = Math.max(...members.map((p) => p.y + p.h / 2)) + 12;
    return rect(left, top, right - left, bottom - top, 6, BOX + ' stroke-dasharray="4 3"') +
      caption(label, left + 8, top + 14, "start");
  }).join("");
  const links = edges.map(({ from, to, label, pen }) => {
    const a = placed.get(from)!;
    const b = placed.get(to)!;
    if (a === b) {
      const x = a.x + a.w / 2;
      const y = a.y;
      return path([{ x, y: y - 9 }, { x: x + 22, y: y - 9 }, { x: x + 22, y: y + 9 }, { x, y: y + 9 }], pen)
        + caption(label, x + 23, y - 20, "start");
    }
    const across = a.x !== b.x && (horizontal || a.y === b.y);
    const inset = (p: Placement, q: Placement): Point => across
      ? { x: p.x + Math.sign(q.x - p.x) * p.w / 2, y: p.y }
      : { x: p.x, y: p.y + Math.sign(q.y - p.y) * p.h / 2 };
    const start = inset(a, b);
    const end = inset(b, a);
    const mid = { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 };
    const elbows = across ? [{ x: mid.x, y: start.y }, { x: mid.x, y: end.y }]
      : [{ x: start.x, y: mid.y }, { x: end.x, y: mid.y }];
    return path([start, ...elbows, end], pen) + caption(label, mid.x + (across ? 0 : 12), mid.y - 11, across ? "middle" : "start");
  }).join("");
  return svg(horizontal ? main : cross, horizontal ? cross : main,
    groups + links + [...nodes.values()].map((node) => nodeShape(node, placed.get(node.id)!)).join(""), title);
}

function flow(lines: string[], direction: string): string {
  const nodes = new Map<string, Node>();
  const edges: Edge[] = [];
  const clusters: Cluster[] = [];
  const stack: number[] = [];
  for (const line of lines) {
    const group = /^subgraph\s+(.+)$/.exec(line);
    if (group) {
      const title = flowNode(group[1]!);
      stack.push(clusters.length);
      clusters.push({ label: title && !title.rest && title.label !== title.id ? title.label : label(group[1]!) });
      continue;
    }
    if (line === "end") {
      if (!stack.length) return "";
      stack.pop();
      continue;
    }
    if (/^direction (TB|TD|BT|LR|RL)$/.test(line) && stack.length) continue;
    let node = flowNode(line);
    if (!node) return "";
    const record = (entry: NonNullable<typeof node>) => {
      const previous = nodes.get(entry.id);
      const explicit = entry.shape !== "box" || entry.label !== entry.id;
      nodes.set(entry.id, { id: entry.id, label: explicit ? entry.label : previous?.label ?? entry.label,
        shape: explicit ? entry.shape : previous?.shape ?? entry.shape,
        clusters: [...new Set([...(previous?.clusters ?? []), ...stack])] });
    };
    record(node);
    while (node.rest) {
      const edge = flowEdge(node.rest);
      const next = edge && flowNode(edge.rest);
      if (!edge || !next) return "";
      record(next);
      edges.push({ from: node.id, to: next.id, label: edge.label, pen: edge.pen });
      node = next;
    }
  }
  return stack.length ? "" : graph(nodes, edges, clusters, direction, "流程图");
}

function states(lines: string[]): string {
  const nodes = new Map<string, Node>();
  const edges: Edge[] = [];
  let direction = "TB";
  const state = (id: string, shape: Shape = "round", title = id) => {
    if (!nodes.has(id)) nodes.set(id, { id, label: title, shape, clusters: [] });
    return id;
  };
  for (const line of lines) {
    const orient = /^direction (TB|TD|BT|LR|RL)$/.exec(line)?.[1];
    if (orient) { direction = orient; continue; }
    const named = /^state\s+"([^"]+)"\s+as\s+([\w-]+)$/.exec(line);
    if (named) {
      nodes.set(named[2]!, { id: named[2]!, label: named[1]!, shape: "round", clusters: [] });
      continue;
    }
    const edge = /^(\[\*\]|[\w-]+?)\s*-->\s*(\[\*\]|[\w-]+)(?:\s*:\s*(.*))?$/.exec(line);
    if (edge) {
      const from = edge[1] === "[*]" ? state("[start]", "start") : state(edge[1]!);
      const to = edge[2] === "[*]" ? state("[end]", "end") : state(edge[2]!);
      edges.push({ from, to, label: edge[3] ?? "", pen: "solid" });
      continue;
    }
    const desc = /^([\w-]+)\s*:\s*(.+)$/.exec(line);
    if (!desc) return "";
    nodes.set(desc[1]!, { id: desc[1]!, label: desc[1] + "<br>" + desc[2], shape: "round", clusters: [] });
  }
  return graph(nodes, edges, [], direction, "状态图");
}

function sequence(lines: string[]): string {
  const participants = new Map<string, { name: string; actor: boolean }>();
  const steps: { from: string; to: string; text: string; note?: string; pen?: Edge["pen"]; arrow?: boolean }[] = [];
  const touch = (id: string) => { if (!participants.has(id)) participants.set(id, { name: id, actor: false }); };
  for (const line of lines) {
    if (line === "autonumber") continue;
    const participant = /^(participant|actor)\s+([\w-]+)(?:\s+as\s+(.+))?$/.exec(line);
    if (participant) {
      participants.set(participant[2]!, { name: label(participant[3] ?? participant[2]!), actor: participant[1] === "actor" });
      continue;
    }
    const note = /^note\s+(over|left of|right of)\s+([\w-]+)(?:\s*,\s*([\w-]+))?\s*:\s*(.*)$/i.exec(line);
    const message = /^([\w-]+?)\s*(-->>|-->|->>|->|--x|-x)\s*([\w-]+)\s*:\s*(.*)$/.exec(line);
    if (note) {
      const to = note[3] ?? note[2]!;
      touch(note[2]!);
      touch(to);
      steps.push({ from: note[2]!, to, text: note[4]!, note: note[1]!.toLowerCase() });
    } else if (message) {
      touch(message[1]!);
      touch(message[3]!);
      const op = message[2]!;
      steps.push({ from: message[1]!, to: message[3]!, text: message[4]!,
        pen: op.endsWith("x") ? "cross" : op.startsWith("--") ? "dash" : "solid", arrow: !["->", "-->"].includes(op) });
    } else return "";
  }
  if (!participants.size || participants.size > 32) return "";
  const width = participants.size * 230 + 190;
  const height = steps.length * 69 + 120;
  const positions = new Map<string, number>();
  let out = "";
  [...participants.entries()].forEach(([id, { name, actor }], i) => {
    const x = 210 + i * 230;
    positions.set(id, x);
    out += path([{ x, y: 72 }, { x, y: height - 14 }], "dash", false);
    out += actor ? circle(x, 24, 7, BOX) + path([{ x, y: 31 }, { x, y: 48 }], "solid", false)
      + path([{ x: x - 11, y: 37 }, { x: x + 11, y: 37 }], "solid", false)
      + path([{ x: x - 9, y: 55 }, { x, y: 46 }, { x: x + 9, y: 55 }], "solid", false)
      + caption(name, x, 67) : rect(x - 102, 17, 204, 56, 4) + caption(name, x, 45);
  });
  let step = 0;
  steps.forEach(({ from, to, text, note, pen, arrow }, i) => {
    const a = positions.get(from)!;
    const b = positions.get(to)!;
    const y = i * 69 + 107;
    if (note) {
      const x = note === "over" ? (a + b) / 2 : a + (note === "left of" ? -105 : 105);
      const w = note === "over" ? Math.max(184, Math.abs(b - a) + 62) : 174;
      out += rect(x - w / 2, y - 22, w, 48, 4) + caption(text, x, y + 2);
    } else {
      const textLabel = ++step + ". " + text;
      out += a === b
        ? path([{ x: a, y }, { x: a + 40, y }, { x: a + 40, y: y + 22 }, { x: a, y: y + 22 }], pen, arrow)
          + caption(textLabel, a + 46, y + 7, "start")
        : path([{ x: a, y }, { x: b, y }], pen, arrow) + caption(textLabel, (a + b) / 2, y - 14);
    }
  });
  return svg(width, height, out, "时序图");
}

/** Deliberately small grammar. No directives, HTML, remote resources or executable labels. */
export function mermaidSvg(source: string): string {
  if (source.length > 16_384) return "";
  const [header, ...lines] = source.split(/\r?\n/).map((line) => line.trim())
    .filter((line) => line && !line.startsWith("%%"));
  if (!header || lines.length > 160) return "";
  try {
    const direction = /^(?:flowchart|graph)(?:\s+(TD|TB|BT|LR|RL))?$/.exec(header);
    if (direction) return flow(lines, direction[1] ?? "TB");
    if (header === "sequenceDiagram") return sequence(lines);
    if (header === "stateDiagram-v2" || header === "stateDiagram") return states(lines);
  } catch { /* unsupported or malformed diagrams retain their source */ }
  return "";
}

function encodeSource(source: string): string {
  return btoa(Array.from(new TextEncoder().encode(source), (byte) => String.fromCharCode(byte)).join(""));
}

export function renderMermaid(source: string, code: string): string {
  const diagram = mermaidSvg(source);
  if (!diagram) return '<div class="osd-mermaid-fallback"><p>无法绘制此 Mermaid 语法，已保留源码。</p>' + code + "</div>";
  return '<div class="osd-mermaid-card" data-mermaid-b64="' + encodeSource(source) + '">' +
    '<div class="osd-mermaid-toolbar"><button type="button" data-mermaid-action="toggle" aria-pressed="false">图表 / 源码</button>' +
    '<button type="button" data-mermaid-action="export">导出 SVG</button></div>' +
    '<div class="osd-mermaid-visual">' + diagram + '</div><div class="osd-mermaid-source" hidden>' + code + "</div></div>";
}

const bound = new WeakSet<EventTarget>();

/** One listener handles existing, live and future cards, including Markdown previews. */
export function bindRichMarkdown(root: Document | HTMLElement): void {
  if (bound.has(root)) return;
  bound.add(root);
  root.addEventListener("click", (event) => {
    if (typeof Element === "undefined" || !(event.target instanceof Element)) return;
    const button = event.target.closest("button[data-mermaid-action]");
    const card = button?.closest(".osd-mermaid-card");
    const visual = card?.querySelector<HTMLElement>(".osd-mermaid-visual");
    const source = card?.querySelector<HTMLElement>(".osd-mermaid-source");
    if (!button || !visual || !source) return;
    if (button.getAttribute("data-mermaid-action") === "toggle") {
      source.hidden = !source.hidden;
      visual.hidden = !source.hidden;
      button.setAttribute("aria-pressed", String(!source.hidden));
    } else {
      const svg = visual.querySelector("svg");
      if (!svg || typeof URL.createObjectURL !== "function") return;
      const clone = svg.cloneNode(true) as SVGSVGElement;
      const theme = getComputedStyle(svg);
      for (const prop of ["--text", "--panel", "--border", "--accent"]) {
        const color = theme.getPropertyValue(prop).trim();
        if (color) clone.style.setProperty(prop, color);
      }
      const serialized = new XMLSerializer().serializeToString(clone);
      const url = URL.createObjectURL(new Blob([serialized], { type: "image/svg+xml" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "diagram.svg";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  });
}
