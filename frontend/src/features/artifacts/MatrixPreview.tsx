import { useEffect, useRef, useState } from "preact/hooks";
import { previewEndpoint, referenceInComposer, useInspectorRead } from "./renderers";
import { activeArtifactLocator } from "../../islands/locator";
import type { ArtifactPreviewProps } from "./types";

type Observation = {
  type: string;
  sample_rows?: number;
  sample_scope?: string;
  missing?: number;
  counts?: Record<string, number>;
  min?: number | null;
  max?: number | null;
  histogram?: { start: number; end: number; count: number }[];
};
type Point = { x: number; y: number; color?: number | string | null };
export type MatrixColumnarEmbedding = {
  format?: string;
  x?: Array<number | null>;
  y?: Array<number | null>;
  color_mode?: string;
  color_values?: Array<number | string | null>;
  color_codes?: Array<number | null>;
  categories?: Array<string | number | null>;
};
export type MatrixEmbedding = {
  key: string;
  points?: Point[];
  columnar?: MatrixColumnarEmbedding;
  sampled?: number;
  total?: number;
};
type Summary = {
  format: string; n_obs?: number; n_vars?: number;
  obsm?: string[]; layers?: string[]; uns?: string[];
  obs?: Record<string, Observation>; obs_columns?: string[];
  embedding_keys?: string[];
  embedding?: MatrixEmbedding;
  arrays?: Record<string, { shape?: number[]; dtype?: string; error?: string }>;
  bytes?: number; note?: string; metadata_only?: boolean;
};

const OKABE_ITO = ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442", "#777777"];
const CANVAS_WIDTH = 680;
const CANVAS_HEIGHT = 365;

function pixelRatio(): number {
  return typeof window !== "undefined" && typeof window.devicePixelRatio === "number" && window.devicePixelRatio > 0
    ? window.devicePixelRatio
    : 1;
}

/** Decode either the columnar_v1 wire encoding or the legacy point array. */
export function decodeMatrixEmbedding(embedding?: MatrixEmbedding): { points: Point[]; numeric: boolean } {
  if (!embedding) return { points: [], numeric: false };
  const columnar = embedding.columnar;
  if (columnar && columnar.format === "columnar_v1") {
    const xs = Array.isArray(columnar.x) ? columnar.x : [];
    const ys = Array.isArray(columnar.y) ? columnar.y : [];
    const numeric = columnar.color_mode === "numeric" || columnar.color_mode === "continuous";
    const values = Array.isArray(columnar.color_values) ? columnar.color_values : [];
    const codes = Array.isArray(columnar.color_codes) ? columnar.color_codes : [];
    const categories = Array.isArray(columnar.categories) ? columnar.categories : [];
    const count = Math.min(xs.length, ys.length, 10000);
    const points: Point[] = [];
    for (let i = 0; i < count; i++) {
      const x = xs[i], y = ys[i];
      if (typeof x !== "number" || typeof y !== "number" || !Number.isFinite(x) || !Number.isFinite(y)) continue;
      let color: number | string | null = null;
      if (numeric) {
        const value = values[i];
        color = typeof value === "number" && Number.isFinite(value) ? value : null;
      } else if (codes.length && categories.length) {
        const code = codes[i];
        if (typeof code === "number" && Number.isInteger(code) && code >= 0 && code < categories.length) {
          const category = categories[code];
          color = category == null ? null : String(category);
        }
      } else if (values.length) {
        const value = values[i];
        color = value == null ? null : typeof value === "number" ? value : String(value);
      }
      points.push({ x, y, color });
    }
    return { points, numeric };
  }
  const raw = Array.isArray(embedding.points) ? embedding.points.slice(0, 10000) : [];
  const points = raw.filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
  return { points, numeric: false };
}

export function numericBins(values: number[], length = 20) {
  if (!values.length) return [];
  const low = Math.min(...values), high = Math.max(...values);
  if (low === high) return [{ start: low, end: high, count: values.length }];
  const step = (high - low) / length;
  if (!Number.isFinite(step) || step <= 0) return [];
  const bins = Array.from({ length }, (_, i) => ({ start: low + i * step, end: low + (i + 1) * step, count: 0 }));
  values.forEach((value) => bins[Math.min(length - 1, Math.floor((value - low) / step))]!.count++);
  return bins;
}

function Embedding({ points, cluster, setCluster, numeric, offset, setOffset, zoom, setZoom }: {
  points: Point[];
  cluster: string;
  setCluster: (cluster: string) => void;
  numeric: boolean;
  offset: { x: number; y: number };
  setOffset: (updater: (offset: { x: number; y: number }) => { x: number; y: number }) => void;
  zoom: number;
  setZoom: (zoom: number) => void;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const drawn = useRef<{ x: number; y: number; source: Point }[]>([]);
  const drag = useRef<{ x: number; y: number; moved: boolean }>();
  const [hover, setHover] = useState<Point>();
  const dpr = pixelRatio();
  const categories = Array.from(new Set(points.flatMap((p) => p.color == null ? [] : [String(p.color)]))).sort();
  const colors = new Map(categories.map((category, i) => [category, OKABE_ITO[i % OKABE_ITO.length]!]));
  const values = numeric ? points.flatMap((p) => typeof p.color === "number" && Number.isFinite(p.color) ? [p.color] : []) : [];
  const low = Math.min(...values), high = Math.max(...values);
  useEffect(() => {
    const element = canvas.current;
    const ctx = element?.getContext("2d");
    if (!ctx || !element) return;
    const ratio = pixelRatio();
    const width = CANVAS_WIDTH, height = CANVAS_HEIGHT;
    element.width = Math.round(width * ratio);
    element.height = Math.round(height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    const xs = points.map((point) => point.x), ys = points.map((point) => point.y);
    const xMin = Math.min(...xs), yMin = Math.min(...ys);
    const dx = Math.max(1e-10, Math.max(...xs) - xMin), dy = Math.max(1e-10, Math.max(...ys) - yMin);
    const scale = Math.min((width - 40) / dx, (height - 40) / dy);
    ctx.clearRect(0, 0, width, height);
    drawn.current = points.map((source) => {
      const x = (source.x - xMin - dx / 2) * scale * zoom + width / 2 + offset.x;
      const y = (dy / 2 - (source.y - yMin)) * scale * zoom + height / 2 + offset.y;
      const key = source.color == null ? "" : String(source.color);
      ctx.globalAlpha = cluster && key !== cluster ? 0.15 : 0.85;
      ctx.fillStyle = numeric && typeof source.color === "number"
        ? `hsl(${245 - 185 * (source.color - low) / (high - low || 1)} 80% 47%)`
        : colors.get(key) || "#0072B2";
      ctx.beginPath();
      ctx.arc(x, y, cluster && key === cluster ? 4 : 2.8, 0, 2 * Math.PI);
      ctx.fill();
      return { x, y, source };
    });
    ctx.globalAlpha = 1;
  }, [points, cluster, offset, zoom, numeric]);
  function coordinates(event: PointerEvent, element: HTMLCanvasElement) {
    const rect = element.getBoundingClientRect();
    const width = rect.width || CANVAS_WIDTH;
    const height = rect.height || CANVAS_HEIGHT;
    return {
      x: (event.clientX - rect.left) * CANVAS_WIDTH / width,
      y: (event.clientY - rect.top) * CANVAS_HEIGHT / height,
    };
  }
  function nearest({ x, y }: { x: number; y: number }) {
    let point: Point | undefined, best = 9 ** 2;
    for (const item of drawn.current) {
      const d = (x - item.x) ** 2 + (y - item.y) ** 2;
      if (d < best) { best = d; point = item.source; }
    }
    return point;
  }
  return <>
    <div class="renderer-controls">
      <label>缩放 <input type="range" min={1} max={8} step={0.1} value={zoom} onInput={(event) => setZoom(Number(event.currentTarget.value))} /></label>
      <button class="outline-btn small" onClick={() => { setOffset(() => ({ x: 0, y: 0 })); setZoom(1); }}>重置视图</button>
    </div>
    <canvas ref={canvas} width={Math.round(CANVAS_WIDTH * dpr)} height={Math.round(CANVAS_HEIGHT * dpr)} aria-label="二维嵌入散点，拖动平移" style={{ width: "100%", maxWidth: CANVAS_WIDTH, touchAction: "none" }}
      onPointerDown={(e) => {
        e.currentTarget.setPointerCapture(e.pointerId);
        drag.current = { ...coordinates(e, e.currentTarget), moved: false };
      }}
      onPointerMove={(e) => {
        const at = coordinates(e, e.currentTarget);
        const prior = drag.current;
        if (!prior) { setHover(nearest(at)); return; }
        const x = at.x - prior.x, y = at.y - prior.y;
        drag.current = { ...at, moved: prior.moved || !!(x || y) };
        setOffset((offset) => ({ x: offset.x + x, y: offset.y + y }));
      }}
      onPointerLeave={() => setHover(undefined)}
      onPointerCancel={() => { drag.current = undefined; }}
      onPointerUp={(e) => {
        if (drag.current && !drag.current.moved && !numeric) {
          const hit = nearest(coordinates(e, e.currentTarget));
          if (hit?.color != null) setCluster(String(hit.color));
        }
        drag.current = undefined;
      }} />
    <output class="renderer-note">{hover ? `(${hover.x.toPrecision(4)}, ${hover.y.toPrecision(4)})${hover.color == null ? "" : " · " + hover.color}` : "拖动平移，指向散点查看坐标"}</output>
    {!numeric && !!categories.length && <div class="renderer-controls">
      <label>细胞群 <select value={cluster} onChange={(e) => setCluster(e.currentTarget.value)}>
        <option value="">全部</option>{categories.slice(0, 500).map((key) => <option key={key}>{key}</option>)}
      </select></label>
    </div>}
  </>;
}

function ObservationSummary({ obs, values }: { obs: Observation; values: number[] }) {
  const bins = obs.histogram ?? numericBins(values);
  const counts = Object.entries(obs.counts ?? {}).sort((a, b) => b[1] - a[1]).slice(0, 16);
  const max = Math.max(1, ...bins.map((bin) => bin.count), ...counts.map(([, count]) => count));
  return <div>
    <p class="renderer-note">{obs.sample_scope === "full" ? "完整观察统计" : "观察采样统计"} · {obs.sample_rows ?? "—"} 行 · 缺失 {obs.missing ?? "—"}</p>
    {!!counts.length && <table class="sheet"><tbody>{counts.map(([name, count]) => <tr key={name}>
      <td>{name}</td><td><meter value={count} max={max} /> {count}</td>
    </tr>)}</tbody></table>}
    {obs.type === "numeric" && <p>最小值 {obs.min ?? "—"} · 最大值 {obs.max ?? "—"}</p>}
    {!!bins.length && <svg viewBox="0 0 440 95" style={{ maxWidth: 440 }} role="img" aria-label="数值分布直方图">
      {bins.map((bin, i) => <rect key={i} x={i * 440 / bins.length} y={90 - 88 * bin.count / max}
        width={435 / bins.length} height={88 * bin.count / max} fill="#0072B2">
        <title>{bin.start.toPrecision(4)}–{bin.end.toPrecision(4)} · {bin.count}</title>
      </rect>)}
    </svg>}
    {!obs.histogram && !!bins.length && <p class="renderer-note">直方图使用返回的嵌入点。</p>}
  </div>;
}

export function MatrixPreview({ artifact, url, signal }: ArtifactPreviewProps) {
  const locator = activeArtifactLocator(artifact);
  const [color, setColor] = useState(locator?.column == null ? "" : String(locator.column));
  const [embedding, setEmbedding] = useState("");
  const [cluster, setCluster] = useState(locator?.cluster ?? (typeof locator?.target === "string" ? locator.target : ""));
  const [copy, setCopy] = useState("");
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [zoom, setZoom] = useState(1);
  const options = { max_points: "10000", format: "columnar", ...(embedding ? { embedding } : {}), ...(color ? { color } : {}) };
  const { data, error, refreshing } = useInspectorRead<Summary>(
    previewEndpoint("matrix", artifact, options),
    signal,
    { keepPrevious: true },
  );
  const decoded = decodeMatrixEmbedding(data?.embedding);
  const points = decoded.points;
  const obs = data?.obs?.[color];
  const numeric = decoded.numeric || obs?.type === "numeric";
  const embeddingKey = data?.embedding?.key ?? "";
  useEffect(() => {
    setOffset({ x: 0, y: 0 });
    setZoom(1);
  }, [embeddingKey]);
  const filename = JSON.stringify(artifact.filename || "input.rds");
  const source = /\.(rda|rdata)$/i.test(artifact.filename || "")
    ? `e <- new.env(); print(load(${filename}, envir = e))\nx <- e[[ls(e)[1L]]] `
    : `x <- readRDS(${filename})`;
  const snippet = `${source}\nif (inherits(x, "Seurat")) x <- Seurat::as.SingleCellExperiment(x)\nif (inherits(x, "SingleCellExperiment")) zellkonverter::writeH5AD(x, "preview.h5ad")\nif (is.data.frame(x) || is.matrix(x)) write.csv(x, "preview.csv", row.names = FALSE)`;
  const r = /\.(rds|rda|rdata)$/i.test(artifact.filename || "");
  return <section class="matrix-preview">
    {refreshing && <span class="renderer-refreshing" role="status" data-refreshing="1">更新中…</span>}
    {error ? <p role="alert">{error}</p> : null}
    {!data ? (error ? null : <p role="status">正在读取矩阵元数据…</p>) : <>
      <p><strong>{data.n_obs?.toLocaleString() ?? "—"} × {data.n_vars?.toLocaleString() ?? "—"}</strong> · {data.format?.toUpperCase()}
        {data.bytes != null && ` · ${data.bytes.toLocaleString()} 字节`}</p>
      {data.note && <p class="renderer-note">{data.note}</p>}
      {(data.obsm || data.layers || data.uns) && <div style={{ display: "grid", gridTemplateColumns: "repeat(3,minmax(0,1fr))", gap: 8 }}>
        {(["obsm", "layers", "uns"] as const).map((key) => <section class="renderer-note" key={key}>
          <strong>{key}</strong><p style={{ overflowWrap: "anywhere" }}>{data[key]?.join(" · ") || "—"}</p>
        </section>)}
      </div>}
      {data.arrays && <table class="sheet"><thead><tr><th>数组</th><th>尺寸</th><th>类型</th></tr></thead><tbody>
        {Object.entries(data.arrays).map(([name, array]) => <tr key={name}><td>{name}</td><td>{array.shape?.join(" × ")}</td><td>{array.error || array.dtype}</td></tr>)}
      </tbody></table>}
      <div class="renderer-controls">
        {!!data.obs_columns?.length && <label>obs 列 <select value={color} onChange={(e) => { setColor(e.currentTarget.value); setCluster(""); }}>
          <option value="">无</option>{data.obs_columns.map((name) => <option key={name} disabled={data.obs?.[name]?.type === "unsupported"}>{name}</option>)}
        </select></label>}
        {!!data.embedding_keys?.length && <label>嵌入 <select value={data.embedding?.key ?? embedding} onChange={(e) => setEmbedding(e.currentTarget.value)}>
          {data.embedding_keys.map((key) => <option key={key}>{key}</option>)}
        </select></label>}
      </div>
      {obs && <ObservationSummary obs={obs} values={points.flatMap((p) => typeof p.color === "number" && Number.isFinite(p.color) ? [p.color] : [])} />}
      {!!points.length && data.embedding ? <>
        <p class="renderer-note">{data.embedding.key} · 显示 {points.length.toLocaleString()} / {(data.embedding.total ?? points.length).toLocaleString()} 个观察</p>
        <Embedding points={points} cluster={cluster} setCluster={setCluster} numeric={numeric}
          offset={offset} setOffset={(updater) => setOffset(updater)} zoom={zoom} setZoom={setZoom} />
        {cluster && obs?.type !== "numeric" && <button class="outline-btn small"
          onClick={() => referenceInComposer(artifact, `细胞群 ${color ? color + " = " : ""}${cluster} · ${data.embedding?.key}`)}>
          引用细胞群到对话 · {cluster}</button>}
      </> : data.embedding_keys && <p class="renderer-note">没有可用的二维嵌入点。</p>}
    </>}
    {r && <>
      <pre class="renderer-source">{snippet}</pre>
      <button class="outline-btn small" onClick={async () => {
        try { await navigator.clipboard.writeText(snippet); setCopy("已复制 R 代码"); }
        catch { setCopy("请手动复制上方 R 代码"); }
      }}>复制 R 导出代码</button><output>{copy}</output>
      <a class="outline-btn small" href={url} download={artifact.filename || "matrix"}>下载原文件</a>
    </>}
  </section>;
}
