import { useMemo, useState } from "preact/hooks";
import { scientificRenderers } from "./catalog";
import { referenceInComposer, usePreviewText } from "./renderers";
import { looksBinary } from "./api";
import type { ArtifactPreviewProps } from "./types";

const PROTEIN_MASS: Record<string, number> = {
  A: 71.08, R: 156.19, N: 114.10, D: 115.09, C: 103.14, E: 129.12, Q: 128.13, G: 57.05, H: 137.14,
  I: 113.16, L: 113.16, K: 128.17, M: 131.19, F: 147.18, P: 97.12, S: 87.08, T: 101.11, W: 186.21, Y: 163.18, V: 99.13,
};
const DNA_MASS: Record<string, number> = { A: 313.21, T: 304.20, G: 329.21, C: 289.18 };
const RNA_MASS: Record<string, number> = { A: 329.21, U: 306.17, G: 345.21, C: 305.18 };

export function longestOpenReadingFrames(dna: string) {
  const len = dna.length;
  // Code values: A=65, C=67, G=71, T=84. Scan forward and reverse complement
  // without allocating intermediate codon substrings or running regexes per base.
  const scan = (reverseStrand: boolean, frame: number) => {
    let longest = 0;
    let start = -1;
    let result: { start: number; end: number } | undefined;
    for (let i = frame; i <= len - 3; i += 3) {
      let c0: number, c1: number, c2: number;
      if (!reverseStrand) {
        c0 = dna.charCodeAt(i);
        c1 = dna.charCodeAt(i + 1);
        c2 = dna.charCodeAt(i + 2);
      } else {
        const r0 = dna.charCodeAt(len - 1 - i);
        const r1 = dna.charCodeAt(len - 2 - i);
        const r2 = dna.charCodeAt(len - 3 - i);
        c0 = r0 === 65 ? 84 : r0 === 84 ? 65 : r0 === 67 ? 71 : r0 === 71 ? 67 : 78;
        c1 = r1 === 65 ? 84 : r1 === 84 ? 65 : r1 === 67 ? 71 : r1 === 71 ? 67 : 78;
        c2 = r2 === 65 ? 84 : r2 === 84 ? 65 : r2 === 67 ? 71 : r2 === 71 ? 67 : 78;
      }
      if (
        (c0 !== 65 && c0 !== 67 && c0 !== 71 && c0 !== 84) ||
        (c1 !== 65 && c1 !== 67 && c1 !== 71 && c1 !== 84) ||
        (c2 !== 65 && c2 !== 67 && c2 !== 71 && c2 !== 84)
      ) {
        start = -1;
        continue;
      }
      if (c0 === 65 && c1 === 84 && c2 === 71 && start < 0) start = i; // ATG
      if (
        c0 === 84 &&
        ((c1 === 65 && (c2 === 65 || c2 === 71)) || (c1 === 71 && c2 === 65))
      ) {
        // TAA | TAG | TGA
        if (start >= 0 && (i - start) / 3 > longest) {
          longest = (i - start) / 3;
          result = reverseStrand
            ? { start: len - i - 2, end: len - start }
            : { start: start + 1, end: i + 3 };
        }
        start = -1;
      }
    }
    return { frame: (reverseStrand ? "-" : "+") + (frame + 1), longest, ...result };
  };
  return [
    scan(false, 0),
    scan(false, 1),
    scan(false, 2),
    scan(true, 0),
    scan(true, 1),
    scan(true, 2),
  ];
}

function residueColor(residue: string, mode: "Clustal" | "Taylor", nucleotide: boolean): string | undefined {
  const groups: Array<[string, string]> = nucleotide
    ? [["A", "#AFE38F"], ["C", "#9AD7F8"], ["G", "#F5BF77"], ["TU", "#EFACCB"]]
    : mode === "Clustal"
      ? [["AILMFWV", "#9CCBFA"], ["KR", "#FEB0BB"], ["DE", "#E5A5D7"], ["STNQ", "#AEE492"],
        ["C", "#EEABC2"], ["G", "#F9CC91"], ["P", "#F5E98C"], ["HY", "#A6DCD9"]]
      : [["AVILM", "#B8F294"], ["RKH", "#9FC4FF"], ["DE", "#F79A9D"], ["NQ", "#99F2DF"],
        ["FWY", "#E8ABF4"], ["PG", "#F4D6AF"], ["CTS", "#FCF599"]];
  return groups.find(([residues]) => residues.includes(residue))?.[1];
}

function SequenceProperties({ sequence, alphabet }: { sequence: string; alphabet: string }) {
  const [orfsOpen, setOrfsOpen] = useState(false);
  const stats = useMemo(() => {
    const cleaned = sequence.toUpperCase().replace(/[^A-Z]/g, "");
    const isNuc = /dna|rna|nucle/i.test(alphabet);
    const isRna = isNuc && /U/.test(cleaned) && !/T/.test(cleaned);
    const isDna = isNuc && !/U/.test(cleaned) && /[ACGT]/.test(cleaned);
    const mass = isNuc ? (isRna ? RNA_MASS : DNA_MASS) : PROTEIN_MASS;
    let molecularWeight = isNuc ? -61.96 : 18.02;
    let known = 0;
    let gc = 0;
    for (let i = 0; i < cleaned.length; i++) {
      const base = cleaned[i]!;
      const m = mass[base];
      if (m !== undefined) {
        molecularWeight += m;
        known++;
      }
      if (base === "G" || base === "C") gc++;
    }
    return { cleaned, length: cleaned.length, isNuc, isDna, known, gc, molecularWeight };
  }, [sequence, alphabet]);
  const orfs = useMemo(
    () => (stats.isDna && orfsOpen ? longestOpenReadingFrames(stats.cleaned) : []),
    [stats.cleaned, stats.isDna, orfsOpen],
  );
  const { length, isNuc, isDna, known, gc, molecularWeight } = stats;
  return <>
    <p>长度 {length.toLocaleString()} {isNuc ? "nt" : "aa"}
      {isNuc && ` · GC ${known ? (100 * gc / known).toFixed(1) + "%" : "—"}（${known} 个明确碱基）`}
      {known === length && known > 0
        ? ` · 估算 MW ${molecularWeight.toFixed(1)} Da（${isNuc ? "单链、无修饰" : "无修饰"}）`
        : " · 含不确定残基，分子量未估算"}</p>
    {isDna && <details open={orfsOpen} onToggle={(e) => setOrfsOpen(e.currentTarget.open)}>
      <summary>六读框 ORF · 标准遗传码，ATG 至终止密码子</summary>
      {orfsOpen && <table class="sheet"><thead><tr><th>阅读框</th><th>最长 ORF（aa）</th><th>原序列区间</th></tr></thead><tbody>
        {orfs.map((row) => <tr key={row.frame}><td>{row.frame}</td><td>{row.longest || "—"}</td>
          <td>{row.start ? `${row.start}–${row.end}` : "—"}</td></tr>)}
      </tbody></table>}
    </details>}
  </>;
}

export function SequencePreview({ artifact, url, signal, alignment = false }: ArtifactPreviewProps & { alignment?: boolean }) {
  const loaded = usePreviewText(url, signal);
  const parsed = useMemo(() => {
    if (!loaded.data || looksBinary(loaded.data)) return null;
    const runtime = scientificRenderers();
    return alignment ? runtime?.parseAlignment(loaded.data, artifact.filename) : runtime?.parseSequence(loaded.data, artifact.filename);
  }, [loaded.data, alignment, artifact.filename]);
  const [selected, setSelected] = useState(0);
  const [start, setStart] = useState(1);
  const [end, setEnd] = useState(60);
  const [offset, setOffset] = useState(0);
  const [mode, setMode] = useState<"Clustal" | "Taylor">("Clustal");
  const records = parsed?.records ?? [];
  const record = records[selected];
  const sequence = record?.sequence ?? "";
  const max = parsed && "columns" in parsed ? parsed.columns : sequence.length;
  const count = Math.min(72, Math.max(0, max - offset));
  const rangeStart = Math.min(start, end), rangeEnd = Math.max(start, end);
  const selectionLimit = alignment ? max : sequence.length;
  const shown = alignment ? records.slice(0, 48) : record ? [record] : [];
  const cells = Array.from({ length: count }, (_, i) => offset + i);
  const conservation = alignment ? cells.map((i) => {
    const tally = new Map<string, number>();
    for (const row of shown) {
      const base = row.sequence[i];
      if (base && /[A-Z]/.test(base)) tally.set(base, (tally.get(base) ?? 0) + 1);
    }
    return Array.from(tally.entries()).sort((a, b) => b[1] - a[1])[0] ?? ["·", 0];
  }) : [];
  if (loaded.error) return <p role="alert">{loaded.error}</p>;
  if (loaded.data == null) return <p role="status">正在读取序列…</p>;
  if (!parsed || !record) return <p role="status">没有可解析的序列。</p>;
  return <section class={alignment ? "msa-view" : "sequence-view"}>
    <p class="bio-summary">{parsed.format} · {parsed.alphabet} · {records.length.toLocaleString()} 条{alignment ? ` · ${max} 列` : ""}</p>
    <label>序列 <select value={selected} onChange={(e) => {
      setSelected(Number(e.currentTarget.value)); setOffset(0); setStart(1); setEnd(60);
    }}>{records.slice(0, 2000).map((item, i) => <option value={i} key={i}>{item.name || "序列 " + (i + 1)}</option>)}</select></label>
    <SequenceProperties sequence={sequence} alphabet={parsed.alphabet ?? ""} />
    {alignment && <div class="renderer-controls">
      <label>残基配色 <select value={mode} onChange={(e) => setMode(e.currentTarget.value === "Taylor" ? "Taylor" : "Clustal")}>
        <option>Clustal</option><option>Taylor</option></select></label>
      <span>保守度 · 频率最高的字母 / 显示的 {shown.length} 条序列，含缺口</span>
    </div>}
    {parsed.format === "A3M" && <p class="renderer-note">比对列跳过小写插入。当前序列有 {record.insertions ?? 0} 个插入残基。</p>}
    <div class="renderer-controls">
      <button class="outline-btn small" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 72))}>前 72 位</button>
      <label>从 <input type="number" min={1} max={max || 1} value={offset + 1}
        onChange={(e) => setOffset(Math.min(max - 1, Math.max(0, Number(e.currentTarget.value) - 1)))} /> 开始显示</label>
      <button class="outline-btn small" disabled={offset + count >= max} onClick={() => setOffset(offset + 72)}>后 72 位</button>
    </div>
    {!!cells.length && <div style={{ overflow: "auto", maxHeight: "42vh" }}><table class="sheet" style={{ fontFamily: "monospace", whiteSpace: "nowrap" }}>
      <tbody>
        {alignment && <tr><th>保守度</th>{conservation.map(([base, score], i) => <td key={i}
          title={`第 ${offset + i + 1} 列 · ${score}/${shown.length}`}
          style={{ background: `rgb(0 114 178 / ${0.06 + 0.75 * Number(score) / shown.length})` }}>{base}</td>)}</tr>}
        {shown.map((row, i) => <tr key={i}><th>{row.name || i + 1}</th>{cells.map((position) => {
          const base = row.sequence[position] || " ";
          const color = residueColor(base, mode, /dna|rna|nucle/i.test(parsed.alphabet || ""));
          const marked = position + 1 >= rangeStart && position + 1 <= rangeEnd;
          return <td key={position} aria-selected={marked || undefined} title={String(position + 1)} onClick={(e) => {
            if (!e.shiftKey) setStart(position + 1);
            setEnd(position + 1);
          }} style={{ background: color, color: color ? "#17232b" : undefined, fontWeight: marked ? "bold" : undefined,
            borderBottom: marked ? "2px solid #0072B2" : undefined, cursor: "pointer", textAlign: "center" }}>{base}</td>;
        })}</tr>)}
      </tbody>
    </table></div>}
    {alignment && records.length > shown.length && <p class="renderer-note">显示前 {shown.length} 条序列。</p>}
    <div class="renderer-controls">
      <label>起始 <input type="number" min={1} max={selectionLimit} value={start} onInput={(e) => setStart(Number(e.currentTarget.value))} /></label>
      <label>结束 <input type="number" min={1} max={selectionLimit} value={end} onInput={(e) => setEnd(Number(e.currentTarget.value))} /></label>
      <button class="outline-btn small" disabled={!Number.isInteger(rangeStart) || !Number.isInteger(rangeEnd) || rangeStart < 1 || rangeEnd > selectionLimit}
        onClick={() => referenceInComposer(artifact, `${alignment ? "比对列" : "序列区间"} ${record.name ?? selected + 1}:${rangeStart}–${rangeEnd}（1-based）`)}>
        引用序列区间</button>
    </div>
  </section>;
}
