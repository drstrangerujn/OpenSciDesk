import { useMemo, useState } from "preact/hooks";
import { scientificRenderers, type GenomeFeature } from "./catalog";
import { referenceInComposer, usePreviewText } from "./renderers";
import { looksBinary } from "./api";
import type { ArtifactPreviewProps } from "./types";

export function GenomePreview({ artifact, url, signal }: ArtifactPreviewProps) {
  const loaded = usePreviewText(url, signal);
  const parsed = useMemo(() => loaded.data && !looksBinary(loaded.data)
    ? scientificRenderers()?.parseGenome(loaded.data, artifact.filename, true) : null, [loaded.data, artifact.filename]);
  const [chromosome, setChromosome] = useState("");
  const [coordinate, setCoordinate] = useState("");
  const [position, setPosition] = useState<number>();
  const [selected, setSelected] = useState<GenomeFeature>();
  const [page, setPage] = useState(0);
  const chrom = chromosome || parsed?.chromosomes[0]?.chrom || "";
  const format = parsed?.format;
  const oneBased = format === "VCF" || format === "GFF" || format === "GTF";
  const features = useMemo(() => parsed?.features.filter((f) => f.chrom === chrom && (position == null || f.start <= position && f.end > position)) ?? [],
    [parsed, chrom, position]);
  const rows = features.slice(page * 60, (page + 1) * 60);
  const interval = (feature: GenomeFeature) => `${feature.chrom}:${feature.start + Number(oneBased)}${format === "VCF" ? "" : "–" + feature.end}`;
  const start = Math.min(...rows.map((f) => f.start));
  const end = Math.max(...rows.map((f) => f.end));
  const scale = 630 / (end - start || 1);
  if (loaded.error) return <p role="alert">{loaded.error}</p>;
  if (loaded.data == null) return <p role="status">正在读取基因组区间…</p>;
  if (!parsed) return <p role="status">没有可解析的基因组记录。</p>;
  return <section class="genome-tracks">
    <p class="renderer-note">{format} · {parsed.features.length.toLocaleString()} 条 · {parsed.invalid} 行无效 · {oneBased ? "1-based" : "0-based 半开区间"}</p>
    <div class="renderer-controls">
      <label>染色体 <select value={chrom} onChange={(e) => {
        setChromosome(e.currentTarget.value); setSelected(undefined); setPosition(undefined); setCoordinate(""); setPage(0);
      }}>{parsed.chromosomes.map(({ chrom, count }) => <option key={chrom} value={chrom}>{chrom} · {count}</option>)}</select></label>
      <form onSubmit={(e) => {
        e.preventDefault();
        const value = Number(coordinate) - Number(oneBased);
        setPosition(coordinate && Number.isSafeInteger(value) && value >= 0 ? value : undefined);
        setPage(0); setSelected(undefined);
      }}>
        <label>坐标 <input type="number" min={oneBased ? 1 : 0} step={1} value={coordinate} onInput={(e) => setCoordinate(e.currentTarget.value)} /></label>
        <button class="outline-btn small">跳到坐标</button>
        <button type="button" class="outline-btn small" disabled={position == null}
          onClick={() => { setPosition(undefined); setCoordinate(""); setPage(0); setSelected(undefined); }}>清除</button>
        <button type="button" class="outline-btn small" disabled={position == null}
          onClick={() => referenceInComposer(artifact, `${format} ${chrom}:${Number(position) + Number(oneBased)} · ${oneBased ? "1-based" : "0-based"}`)}>
          引用坐标</button>
      </form>
    </div>
    {!!rows.length && <svg viewBox="0 0 650 66" role="img" aria-label={chrom + " 区间轨道"} style={{ width: "100%" }}>
      <line x1={10} x2={640} y1={37} y2={37} stroke="currentColor" />
      {rows.map((f, i) => <rect key={i} x={10 + (f.start - start) * scale} y={9 + i % 4 * 7}
        width={Math.max(2, (f.end - f.start) * scale)} height={6} fill={f === selected ? "#D55E00" : "#0072B2"}
        onClick={() => setSelected(f)}><title>{interval(f)} · {f.label}</title></rect>)}
      <text x={10} y={55} fontSize={12} fill="currentColor">{start + Number(oneBased)}</text>
      <text x={640} y={55} fontSize={12} fill="currentColor" textAnchor="end">{end}</text>
    </svg>}
    <div style={{ overflow: "auto", maxHeight: "42vh" }}><table class="sheet">
      <thead><tr><th>区间</th><th>名称</th><th>{format === "VCF" ? "QUAL · FILTER" : "类型"}</th></tr></thead>
      <tbody>{rows.map((f, i) => <tr key={i}><td><button class="outline-btn small" aria-pressed={selected === f} onClick={() => setSelected(f)}>{interval(f)}</button></td>
        <td>{f.label}</td><td>{format === "VCF" ? `${f.score ?? "—"} · ${f.filter ?? "—"}` : f.type}</td></tr>)}</tbody>
    </table></div>
    {!rows.length && <p role="status">没有匹配的区间。</p>}
    <div class="renderer-controls">
      <button class="outline-btn small" disabled={page <= 0} onClick={() => setPage(page - 1)}>上一页</button>
      <span>{features.length ? page * 60 + 1 : 0}–{page * 60 + rows.length} / {features.length}</span>
      <button class="outline-btn small" disabled={(page + 1) * 60 >= features.length} onClick={() => setPage(page + 1)}>下一页</button>
    </div>
    {selected && <div>
      <p><strong>{interval(selected)}</strong> · {selected.label}{selected.source_line && ` · 原文件第 ${selected.source_line} 行`}</p>
      {format === "VCF" && <dl><dt>REF → ALT</dt><dd>{selected.ref} → {selected.alt}</dd>
        <dt>QUAL</dt><dd>{selected.score}</dd><dt>FILTER</dt><dd>{selected.filter}</dd>
        <dt>INFO</dt><dd style={{ overflowWrap: "anywhere" }}>{selected.info}</dd></dl>}
      {selected.attributes && <pre class="renderer-source">{selected.attributes}</pre>}
      <button class="outline-btn small" onClick={() => referenceInComposer(artifact, `${format} ${interval(selected)} · ${selected.label}`)}>
        引用该区间</button>
    </div>}
  </section>;
}
