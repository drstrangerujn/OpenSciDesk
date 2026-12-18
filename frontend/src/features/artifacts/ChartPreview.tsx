import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { downloadPreview, referenceInComposer, usePreviewText } from "./renderers";
import type { ArtifactPreviewProps } from "./types";

type RecordValue = Record<string, unknown>;
type Axis = number | string;
type Value = { x: Axis; y: Axis; z?: number; sample?: number[]; label?: string };
type Series = { name: string; kind: "scatter" | "line" | "points-line" | "bar" | "histogram" | "box" | "heatmap"; values: Value[] };
const COLORS = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"];
const LIMIT = 3000;

function object(value: unknown): RecordValue {
  return value && typeof value === "object" && !Array.isArray(value) ? value as RecordValue : {};
}
function array(value: unknown): unknown[] { return Array.isArray(value) ? value : []; }
function number(value: unknown): value is number { return typeof value === "number" && Number.isFinite(value); }
function axis(value: unknown): value is Axis { return number(value) || typeof value === "string"; }

function histogram(input: unknown[], bins?: number): Value[] {
  const values = input.filter(number).slice(0, LIMIT);
  if (!values.length) return [];
  const min = Math.min(...values), max = Math.max(...values);
  const count = Math.max(1, Math.min(50, Math.floor(bins || Math.sqrt(values.length))));
  const width = (max - min) / count || 1;
  if (!Number.isFinite(width)) return [];
  const output = Array.from({ length: min === max ? 1 : count }, (_, i) => ({
    x: min + (i + 0.5) * width, y: 0, label: `${Number((min + i * width).toPrecision(4))}–${Number((min + (i + 1) * width).toPrecision(4))}`,
  }));
  for (const value of values) output[Math.min(output.length - 1, Math.floor((value - min) / width))]!.y++;
  return output;
}

function boxes(xs: unknown[], ys: unknown[], name: string): Value[] {
  const groups = new Map<Axis, number[]>();
  ys.slice(0, LIMIT).forEach((y, i) => {
    if (!number(y)) return;
    const x = xs[i];
    const key = axis(x) ? x : name;
    const sample = groups.get(key) ?? [];
    sample.push(y);
    groups.set(key, sample);
  });
  return Array.from(groups, ([x, sample]) => {
    sample.sort((a, b) => a - b);
    const quantile = (q: number) => {
      const index = (sample.length - 1) * q;
      const lo = sample[Math.floor(index)]!, hi = sample[Math.ceil(index)]!;
      return lo + (hi - lo) * (index % 1);
    };
    return { x, y: quantile(.5), sample: [quantile(0), quantile(.25), quantile(.5), quantile(.75), quantile(1)] };
  });
}

function heatmap(trace: RecordValue): Value[] {
  const xs = array(trace.x), ys = array(trace.y), values: Value[] = [];
  for (const [j, row] of array(trace.z).slice(0, LIMIT).entries()) {
    for (const [i, z] of array(row).slice(0, LIMIT).entries()) {
      if (values.length >= LIMIT) return values;
      const x = xs[i], y = ys[j];
      if (number(z)) values.push({ x: axis(x) ? x : i, y: axis(y) ? y : j, z });
    }
  }
  return values;
}

export function parseChart(value: unknown): Series[] | null {
  const spec = object(value);
  const traces = Array.isArray(spec.data) && !spec.marks ? spec.data : Array.isArray(spec.traces) ? spec.traces : null;
  if (traces) {
    if (traces.length > 16) return null;
    const series: Series[] = [];
    for (const [i, item] of traces.entries()) {
      const trace = object(item), type = String(trace.type ?? "scatter").toLowerCase();
      const name = typeof trace.name === "string" ? trace.name.slice(0, 160) : `序列 ${i + 1}`;
      const xs = array(trace.x), ys = array(trace.y);
      let plot: Series;
      if (type === "histogram") {
        if (trace.histfunc && trace.histfunc !== "count" || trace.histnorm || trace.xbins || trace.ybins || trace.orientation === "h") return null;
        plot = { name, kind: "histogram", values: histogram(xs, number(trace.nbinsx) ? trace.nbinsx : undefined) };
      } else if (type === "box") {
        if (trace.orientation === "h" || trace.q1 || trace.median || trace.q3) return null;
        plot = { name, kind: "box", values: boxes(xs, ys, name) };
      } else if (type === "heatmap") {
        plot = { name, kind: "heatmap", values: heatmap(trace) };
      } else if (["scatter", "scattergl", "line", "bar"].includes(type)) {
        if (type === "bar" && trace.orientation === "h" || trace.transforms) return null;
        const mode = String(trace.mode ?? "markers");
        const kind = type === "bar" ? "bar" : type === "line" ? "line" :
          mode.includes("lines") ? mode.includes("markers") ? "points-line" : "line" : "scatter";
        plot = { name, kind, values: ys.slice(0, LIMIT).flatMap((y, j) => {
          const x = xs.length ? xs[j] : j;
          return axis(x) && axis(y) ? [{ x, y }] : [];
        }) };
      } else return null;
      series.push(plot);
    }
    let remaining = LIMIT;
    return series.map((s) => {
      const values = s.values.slice(0, remaining);
      remaining -= values.length;
      return { ...s, values };
    });
  }

  const encoding = object(spec.encoding);
  const mark = typeof spec.mark === "string" ? spec.mark : object(spec.mark).type;
  const x = object(encoding.x), y = object(encoding.y);
  const rows = array(object(spec.data).values);
  if (mark && rows.length && !spec.transform && !spec.layer && !spec.facet && !x.timeUnit && !y.timeUnit) {
    const xField = x.field, yField = y.field;
    if (typeof xField !== "string") return null;
    const name = typeof spec.title === "string" ? spec.title : xField;
    const local = rows.slice(0, LIMIT).map(object);
    if (mark === "bar" && x.bin && y.aggregate === "count") {
      return [{ name, kind: "histogram", values: histogram(local.map((r) => r[xField])) }];
    }
    if (typeof yField !== "string" || x.bin || y.bin || x.aggregate || y.aggregate) return null;
    const values = local.flatMap((r) => {
      const a = r[xField], b = r[yField], zField = object(encoding.color).field;
      const z = typeof zField === "string" ? r[zField] : undefined;
      return axis(a) && axis(b) ? [{ x: a, y: b, z: number(z) ? z : undefined }] : [];
    });
    if (mark === "boxplot") return [{ name, kind: "box", values: boxes(values.map((v) => v.x), values.map((v) => v.y), name) }];
    const kind = mark === "rect" ? "heatmap" : mark === "line" ? "line" : mark === "bar" ? "bar" :
      ["point", "circle", "square"].includes(String(mark)) ? "scatter" : null;
    return kind ? [{ name, kind, values: kind === "heatmap" ? values.filter((v) => v.z != null) : values }] : null;
  }

  const dataset = array(spec.data);
  const marks = array(spec.marks);
  if (!marks.length || marks.length > 16 || dataset.some((entry) => object(entry).transform || object(entry).url)) return null;
  const series: Series[] = [];
  for (const [index, value] of marks.entries()) {
    const mark = object(value);
    const kind = mark.type === "symbol" ? "scatter" : mark.type === "line" ? "line" : mark.type === "rect" ? "bar" : null;
    const name = object(mark.from).data;
    const source = dataset.map(object).find((d) => d.name === name);
    const encode = object(mark.encode);
    const channels = { ...object(encode.enter), ...object(encode.update) };
    const xField = object(channels.x).field, yField = object(channels.y).field;
    if (!kind || !source || typeof xField !== "string" || typeof yField !== "string") return null;
    const values = array(source.values).slice(0, Math.floor(LIMIT / marks.length)).map(object).flatMap((r) => {
      const x = r[xField], y = r[yField];
      return axis(x) && axis(y) ? [{ x, y }] : [];
    });
    series.push({ name: typeof name === "string" ? name : `序列 ${index + 1}`, kind, values });
  }
  return series;
}

function JsonTree({ value, name = "JSON", depth = 0 }: { value: unknown; name?: string; depth?: number }) {
  const [open, setOpen] = useState(depth === 0);
  if (!value || typeof value !== "object") return <div><strong>{name}</strong> {JSON.stringify(value)?.slice(0, 2500)}</div>;
  const entries = Object.entries(value);
  if (depth >= 12) return <div>{name} · {entries.length} 项</div>;
  return <details open={open} onToggle={(e) => setOpen(e.currentTarget.open)} style={{ marginLeft: depth ? 14 : 0 }}>
    <summary>{name} · {entries.length} 项</summary>
    {open && entries.slice(0, 100).map(([key, item]) => <JsonTree key={key} name={key} value={item} depth={depth + 1} />)}
    {open && entries.length > 100 && <p class="renderer-note">仅显示前 100 项。</p>}
  </details>;
}

function axisScale(values: Axis[], size: number, zero = false) {
  const numeric = values.every(number);
  const labels = numeric ? [] : Array.from(new Set(values));
  const numbers = numeric ? values as number[] : [];
  const min = Math.min(...numbers, ...(zero ? [0] : []));
  const max = Math.max(...numbers, ...(zero ? [0] : []));
  const span = max - min;
  if (numeric) {
    const ticks = !numbers.length ? [] : !span ? [min] : Array.from({ length: 5 }, (_, i) => min + i / 4 * span);
    return { ticks, point: (v: Axis) => span ? (Number(v) - min) / span * size : size / 2 };
  }
  const indexes = new Map(labels.map((label, i) => [label, i]));
  return { ticks: labels.filter((_, i) => i % Math.ceil(labels.length / 10) === 0),
    point: (v: Axis) => ((indexes.get(v) ?? 0) + .5) * size / labels.length };
}

function exportPng(svg: SVGSVGElement): Promise<void> {
  return new Promise((resolve, reject) => {
    const blob = new Blob([new XMLSerializer().serializeToString(svg)], { type: "image/svg+xml" });
    const href = URL.createObjectURL(blob);
    const image = new Image();
    image.onerror = () => { URL.revokeObjectURL(href); reject(new Error("无法导出 PNG")); };
    image.onload = () => {
      URL.revokeObjectURL(href);
      const canvas = document.createElement("canvas");
      canvas.width = 1360;
      canvas.height = 800;
      const ctx = canvas.getContext("2d");
      if (!ctx) { reject(new Error("Canvas 不可用")); return; }
      ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
      canvas.toBlob((result) => {
        if (!result) { reject(new Error("无法导出 PNG")); return; }
        downloadPreview(result, "chart.png");
        resolve();
      }, "image/png");
    };
    image.src = href;
  });
}

type ChartPoint = { x: number; y: number; value: Value; name: string };
const AREA = { left: 57, top: 20, width: 600, height: 320 };

export function ChartPreview({ artifact, url, signal, text }: ArtifactPreviewProps & { text?: string }) {
  const fetched = usePreviewText(text == null ? url : null, signal);
  const source = text ?? fetched.data;
  const parsed = useMemo(() => {
    if (source == null) return {};
    try { return { value: JSON.parse(source) as unknown }; }
    catch { return { error: "无法解析图表 JSON" }; }
  }, [source]);
  const chart = useMemo(() => parseChart(parsed.value), [parsed.value]);
  const [hidden, setHidden] = useState<number[]>([]);
  const [raw, setRaw] = useState(false);
  const [exportError, setExportError] = useState("");
  const [hover, setHover] = useState<ChartPoint>();
  const [selected, setSelected] = useState<ChartPoint>();
  const svg = useRef<SVGSVGElement>(null);
  const pendingPointer = useRef<{ clientX: number; clientY: number; element: SVGSVGElement } | null>(null);
  const hoverFrame = useRef<number | null>(null);
  const chooseRef = useRef<(clientX: number, clientY: number, element: SVGSVGElement) => ChartPoint | undefined>(() => undefined);

  const visible = useMemo(
    () => (chart ?? []).flatMap((series, i) => hidden.includes(i) ? [] : [{ ...series, i }]),
    [chart, hidden],
  );

  const geometry = useMemo(() => {
    const all = visible.flatMap((item) => item.values);
    const firstKind = visible[0]?.kind;
    const heat = firstKind === "heatmap";
    const xs: Axis[] = all.map((p) => p.x);
    const ys: Axis[] = all.flatMap((p) => p.sample ?? [p.y]);
    const cellPads = (values: Axis[]) => {
      const distinct = Array.from(new Set(values.filter(number))).sort((a, b) => a - b);
      const first = distinct[0], last = distinct.at(-1);
      return first != null && last != null ? [first - ((distinct[1] ?? first + 1) - first) / 2,
        last + (last - (distinct.at(-2) ?? last - 1)) / 2] : [];
    };
    const xAxis = axisScale(heat && xs.every(number) ? [...xs, ...cellPads(xs)] : xs, AREA.width);
    const yAxis = axisScale(heat && ys.every(number) ? [...ys, ...cellPads(ys)] : ys, AREA.height,
      visible.some((s) => s.kind === "bar" || s.kind === "histogram"));
    const xOf = (v: Axis) => AREA.left + xAxis.point(v);
    const yOf = (v: Axis) => AREA.top + AREA.height - yAxis.point(v);
    const marks = visible.flatMap((s) => s.values.map((value) => ({ x: xOf(value.x), y: yOf(value.y), value, name: s.name })));
    const z = all.flatMap((v) => v.z == null ? [] : [v.z]);
    const zMin = Math.min(...z), zMax = Math.max(...z);
    const w = AREA.width / Math.max(1, new Set(xs).size);
    const h = AREA.height / Math.max(1, new Set(all.map((p) => p.y)).size);
    return { all, visible, xAxis, yAxis, xOf, yOf, marks, zMin, zMax, w, h };
  }, [visible]);

  const label = (v: Axis) => typeof v === "string" ? v.slice(0, 20) : String(Number(v.toPrecision(4)));
  const pointTitle = (p: Value) => p.label || [p.x, p.y, p.z].filter((x) => x != null).join(", ");

  const choose = (clientX: number, clientY: number, element: SVGSVGElement): ChartPoint | undefined => {
    const rect = element.getBoundingClientRect();
    const x = 680 * (clientX - rect.left) / rect.width;
    const y = 400 * (clientY - rect.top) / rect.height;
    let hit: ChartPoint | undefined;
    let best = Infinity;
    for (const point of geometry.marks) {
      const distance = Math.hypot(point.x - x, point.y - y);
      if (distance < best) { best = distance; hit = point; }
    }
    return x >= AREA.left && x <= AREA.left + AREA.width && y >= AREA.top && y <= AREA.top + AREA.height ? hit : undefined;
  };
  chooseRef.current = choose;

  const gridMarks = useMemo(() => (
    <g>
      {geometry.xAxis.ticks.map((x) => <g key={String(x)}><path d={`M${geometry.xOf(x)},20 v320`} stroke="#ececec" />
        <text x={geometry.xOf(x)} y={359} fill="#333" fontSize={10} textAnchor="middle">{label(x)}</text></g>)}
      {geometry.yAxis.ticks.map((y) => <g key={String(y)}><path d={`M57,${geometry.yOf(y)} h600`} stroke="#ececec" />
        <text x={51} y={geometry.yOf(y) + 3} fill="#333" fontSize={10} textAnchor="end">{label(y)}</text></g>)}
    </g>
  ), [geometry]);

  const axes = useMemo(() => <path d="M57,20 v320 h600" fill="none" stroke="#555" />, []);

  const seriesMarks = useMemo(() => geometry.visible.map((series) => {
    const color = COLORS[series.i % COLORS.length];
    const path = series.values.map((v) => `${geometry.xOf(v.x)},${geometry.yOf(v.y)}`).join(" ");
    const bars = geometry.visible.filter((s) => s.kind === "bar" || s.kind === "histogram");
    const barWidth = Math.min(40, geometry.w * .8) / Math.max(1, bars.length);
    const base = geometry.yOf(0);
    const shift = bars.filter((s) => s.i < series.i).length * barWidth;
    return <g key={series.i}>
      {(series.kind === "line" || series.kind === "points-line") && <polyline points={path} fill="none" stroke={color} strokeWidth={1.5} />}
      {series.values.map((v, i) => {
        const x = geometry.xOf(v.x), y = geometry.yOf(v.y);
        if (series.kind === "heatmap") return <rect key={i} x={x - geometry.w / 2} y={y - geometry.h / 2} width={geometry.w} height={geometry.h}
          fill={`hsl(${248 - 196 * ((v.z ?? geometry.zMin) - geometry.zMin) / (geometry.zMax - geometry.zMin || 1)} 76% 47%)`} />;
        if (series.kind === "bar" || series.kind === "histogram") {
          return <rect key={i} x={x - Math.min(40, geometry.w * .8) / 2 + shift} y={Math.min(y, base)}
            height={Math.max(1, Math.abs(base - y))} width={barWidth} fill={color} opacity={0.8} />;
        }
        if (v.sample) {
          const [min, q1, median, q3, max] = v.sample.map(geometry.yOf);
          return <g key={i} fill="none" stroke={color}>
            <path d={`M${x},${min} V${q1} M${x},${q3} V${max} M${x - 10},${median} h20`} />
            <rect x={x - 10} y={q3} width={20} height={(q1 ?? 0) - (q3 ?? 0)} />
          </g>;
        }
        return series.kind === "line" ? null : <circle key={i} cx={x} cy={y} r={3} fill={color} />;
      })}
    </g>;
  }), [geometry]);

  const cancelHoverFrame = () => {
    pendingPointer.current = null;
    if (hoverFrame.current != null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(hoverFrame.current);
    }
    hoverFrame.current = null;
  };
  useEffect(() => () => cancelHoverFrame(), []);

  const flushHover = () => {
    hoverFrame.current = null;
    const pending = pendingPointer.current;
    pendingPointer.current = null;
    if (pending) setHover(chooseRef.current(pending.clientX, pending.clientY, pending.element));
  };
  const onPointerMove = (event: PointerEvent) => {
    pendingPointer.current = {
      clientX: event.clientX,
      clientY: event.clientY,
      element: event.currentTarget as SVGSVGElement,
    };
    if (hoverFrame.current != null) return;
    if (typeof requestAnimationFrame !== "function") {
      flushHover();
      return;
    }
    let ran = false;
    const frame = requestAnimationFrame(() => {
      ran = true;
      flushHover();
    });
    if (!ran) hoverFrame.current = frame;
  };

  const selectedIndex = selected
    ? geometry.marks.findIndex((point) => point.value === selected.value)
    : -1;
  const stepSelected = (delta: number) => {
    const list = geometry.marks;
    if (!list.length) return;
    const current = selected ? list.findIndex((point) => point.value === selected.value) : -1;
    const next = current < 0
      ? (delta > 0 ? 0 : list.length - 1)
      : Math.max(0, Math.min(list.length - 1, current + delta));
    setSelected(list[next]);
  };

  if (fetched.error || parsed.error) return <p role="alert">{fetched.error || parsed.error}</p>;
  if (source == null) return <p role="status">正在读取图表…</p>;
  return <section class="chart-preview">
    <div class="renderer-controls">
      <button class="outline-btn small" aria-pressed={raw} onClick={() => setRaw(!raw)}>{raw ? "查看图表" : "原始 JSON"}</button>
      {!raw && chart && <>
        <button class="outline-btn small" onClick={() => {
          if (svg.current) downloadPreview(new Blob([new XMLSerializer().serializeToString(svg.current)], { type: "image/svg+xml" }), "chart.svg");
        }}>下载 SVG</button>
        <button class="outline-btn small" onClick={() => {
          if (svg.current) void exportPng(svg.current).catch((error: unknown) => setExportError(String(error)));
        }}>下载 PNG</button>
      </>}
    </div>
    {exportError && <p role="alert">{exportError}</p>}
    {raw || !chart ? <>
      {!chart && <p class="renderer-note">此图表规格超出本地绘图支持范围，可浏览 JSON 数据。</p>}
      <JsonTree value={parsed.value} />
      <a class="outline-btn small" href={url} download={artifact.filename || "chart.json"}>下载 JSON</a>
    </> : <>
      <div class="renderer-controls" aria-label="图例">{chart.map((series, i) =>
        <button class="outline-btn small" key={i} aria-pressed={!hidden.includes(i)} onClick={() => {
          setHidden(hidden.includes(i) ? hidden.filter((j) => i !== j) : [...hidden, i]); setHover(undefined); setSelected(undefined);
        }}><span style={{ color: COLORS[i % COLORS.length] }}>●</span> {series.name}</button>)}</div>
      <svg ref={svg} viewBox="0 0 680 400" width={680} height={400} role="img" aria-label="交互图表" style={{ width: "100%", height: "auto" }}
        onPointerMove={onPointerMove} onPointerLeave={() => { cancelHoverFrame(); setHover(undefined); }}
        onClick={(e) => setSelected(choose(e.clientX, e.clientY, e.currentTarget))}>
        <rect width={680} height={400} fill="var(--panel, #fff)" />
        {gridMarks}
        {axes}
        {seriesMarks}
        {hover && <path d={`M${hover.x},20 v320 M57,${hover.y} h600`} stroke="#444" strokeDasharray="4 3" pointerEvents="none" />}
        {selected && <circle cx={selected.x} cy={selected.y} r={6} fill="none" stroke="#222" strokeWidth={2} />}
      </svg>
      <p class="renderer-note">{hover ? hover.name + " · " + pointTitle(hover.value) : `显示 ${geometry.all.length} 项（本地绘图最多 ${LIMIT} 项）`}</p>
      <div class="renderer-controls">
        <button type="button" class="outline-btn small" aria-label="上一个数据点" disabled={!geometry.marks.length}
          onClick={() => stepSelected(-1)}>←</button>
        <span class="renderer-note" aria-live="polite">
          {selected
            ? `${selectedIndex >= 0 ? `${selectedIndex + 1} / ${geometry.marks.length} · ` : ""}${selected.name} · ${pointTitle(selected.value)}`
            : geometry.marks.length ? `数据点 ${geometry.marks.length} 个` : "无数据点"}
        </span>
        <button type="button" class="outline-btn small" aria-label="下一个数据点" disabled={!geometry.marks.length}
          onClick={() => stepSelected(1)}>→</button>
        <button class="outline-btn small" disabled={!selected} onClick={() => {
          if (selected) referenceInComposer(artifact, `数据点 · ${selected.name} · ${pointTitle(selected.value)}`);
        }}>引用选中数据点</button>
      </div>
    </>}
  </section>;
}
