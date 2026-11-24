import { useRef, useState } from "preact/hooks";
import { downloadPreview, previewEndpoint, useInspectorRead } from "./renderers";
import type { ArtifactPreviewProps } from "./types";

type Clade = { name: string; branch_length?: number | null; confidence?: number | null; children: Clade[]; leaf_count: number; truncated?: boolean };
type Positioned = { id: number; clade: Clade; level: number; distance: number; slot: number; parent?: Positioned; match: boolean };
type Tree = { root: Clade; leaf_count: number; node_count: number; truncated?: boolean };

export function treeLayout(root: Clade, query: string) {
  const positions: Positioned[] = [];
  let leaves = 0, validLengths = true;
  const visit = (clade: Clade, parent: Positioned | undefined, level = 0): Positioned => {
    const length = clade.branch_length;
    if (parent && (typeof length !== "number" || !Number.isFinite(length) || length < 0)) validLengths = false;
    const node = { id: positions.length, clade, level, distance: (parent?.distance ?? 0) + (parent ? length ?? 0 : 0),
      slot: 0, parent, match: !!query && clade.name.toLowerCase().includes(query) };
    positions.push(node);
    const children = clade.children.map((child) => visit(child, node, level + 1));
    node.slot = children.length ? (children[0]!.slot + children.at(-1)!.slot) / 2 : leaves++;
    node.match ||= children.some((child) => child.match);
    return node;
  };
  visit(root, undefined);
  const distance = Math.max(...positions.map((n) => n.distance));
  const scaled = validLengths && distance > 0;
  const depth = scaled ? distance : Math.max(1, ...positions.map((n) => n.level));
  return { positions, leaves, scaled, depth };
}

export function TreePreview({ artifact, signal }: ArtifactPreviewProps) {
  const { data, error } = useInspectorRead<Tree>(previewEndpoint("tree", artifact), signal);
  const [radial, setRadial] = useState(false);
  const [query, setQuery] = useState("");
  const svg = useRef<SVGSVGElement>(null);
  if (error) return <p role="alert">{error}</p>;
  if (!data?.root) return <p role="status">正在读取系统发育树…</p>;
  const { positions, leaves, scaled, depth } = treeLayout(data.root, query.trim().toLowerCase());
  const width = 820, height = radial ? 820 : Math.max(170, 50 + leaves * 22);
  const drawable = radial ? 285 : 540;
  const radius = (node: Positioned) => (scaled ? node.distance : node.level) * drawable / depth;
  const theta = (node: Positioned) => node.slot / Math.max(1, leaves) * Math.PI * 2 - Math.PI / 2;
  const polar = (r: number, a: number) => [width / 2 + Math.cos(a) * r, height / 2 + Math.sin(a) * r] as const;
  const point = (node: Positioned) => radial ? polar(radius(node), theta(node)) : [28 + radius(node), 23 + node.slot * 22] as const;
  const rawScale = depth / 5;
  const unit = 10 ** Math.floor(Math.log10(rawScale));
  const scale = Math.floor(rawScale / unit) * unit;
  return <section>
    <div class="renderer-controls">
      <button class="outline-btn small" aria-pressed={!radial} onClick={() => setRadial(false)}>矩形</button>
      <button class="outline-btn small" aria-pressed={radial} onClick={() => setRadial(true)}>径向</button>
      <label>查找分支 <input type="search" value={query} onInput={(e) => setQuery(e.currentTarget.value)} /></label>
      <button class="outline-btn small" onClick={() => {
        if (svg.current) downloadPreview(new Blob([new XMLSerializer().serializeToString(svg.current)], { type: "image/svg+xml" }), "tree.svg");
      }}>下载 SVG</button>
    </div>
    <p class="renderer-note">{data.leaf_count} 个叶节点 · 显示 {data.node_count} 个节点{data.truncated ? " · 部分分支已折叠" : ""} · {scaled ? "按分支长度" : "按拓扑深度"}</p>
    <div style={{ overflow: "auto", maxHeight: "65vh" }}>
      <svg ref={svg} viewBox={`0 0 ${width} ${height}`} width={width} height={height} role="img" aria-label="系统发育树" style={{ color: "inherit" }}>
        {positions.map((node) => {
          const [x, y] = point(node);
          const parent = node.parent;
          let path = "";
          if (parent) {
            const [px, py] = point(parent);
            if (radial) {
              const r = radius(parent);
              const angle = theta(node) - theta(parent);
              const p = polar(r, theta(node));
              path = r ? `M${px},${py} A${r},${r} 0 ${Math.abs(angle) > Math.PI ? 1 : 0} ${angle >= 0 ? 1 : 0} ${p[0]},${p[1]} L${x},${y}`
                : `M${px},${py} L${x},${y}`;
            } else path = `M${px},${py} V${y} H${x}`;
          }
          const label = node.clade.name || (node.clade.truncated ? `折叠 · ${node.clade.leaf_count} 叶` : "");
          const conf = node.clade.confidence;
          const color = node.match ? "#D55E00" : "currentColor";
          const left = radial && x < width / 2;
          return <g key={node.id} fill={color}>
            {path && <path d={path} fill="none" stroke={color} strokeWidth={node.match ? 2.5 : 1} />}
            {label && <text x={x + (left ? -5 : 5)} y={y + 3} textAnchor={left ? "end" : "start"} fontSize={radial ? 10 : 12}>
              <title>{label}</title>{label.slice(0, radial ? 19 : 34)}</text>}
            {typeof conf === "number" && <g><title>分支支持度 {conf}</title>
              <rect x={x - 19} y={y - 13} width={25} height={12} rx={3} fill="#0072B2" />
              <text x={x - 6} y={y - 4} textAnchor="middle" fill="white" fontSize={8}>{Number(conf.toPrecision(3))}</text></g>}
          </g>;
        })}
        {scaled && scale > 0 && <g fill="currentColor"><line x1={28} x2={28 + drawable * scale / depth}
          y1={height - 22} y2={height - 22} stroke="currentColor" strokeWidth={2} />
          <text x={28} y={height - 7} fontSize={12}>{Number(scale.toPrecision(3))} 分支长度</text></g>}
      </svg>
    </div>
  </section>;
}
