import { useState } from "preact/hooks";
import { openKetcher } from "../../islands/ketcher";
import { previewEndpoint, referenceInComposer, useInspectorRead } from "./renderers";
import type { ArtifactPreviewProps } from "./types";

type Atom = { element: string; x: number; y: number };
type Bond = { source: number; target: number; order: number };
type RecordRow = {
  index: number; name?: string; error?: string; atoms?: Atom[]; bonds?: Bond[];
  descriptor_method?: string;
  descriptors?: { formula?: string; mw?: number; clogp?: number; logp?: number; tpsa?: number; hbd?: number; hba?: number; lipinski_violations?: number; smiles?: string };
};

function Skeletal({ atoms, bonds, label }: { atoms: Atom[]; bonds: Bond[]; label: string }) {
  const xs = atoms.map((a) => a.x), ys = atoms.map((a) => a.y);
  const minX = Math.min(...xs), maxY = Math.max(...ys);
  const w = Math.max(...xs) - minX, h = maxY - Math.min(...ys);
  const scale = Math.min(200 / (w || 1), 112 / (h || 1));
  const positions = atoms.map(({ x, y }) => ({ x: 120 + (x - minX - w / 2) * scale, y: 72 + (maxY - y - h / 2) * scale }));
  return <svg viewBox="0 0 240 144" role="img" aria-label={label} style={{ display: "block", width: "100%" }}>
    {bonds.map((bond, i) => {
      const a = positions[bond.source], b = positions[bond.target];
      if (!a || !b) return null;
      const length = Math.hypot(b.x - a.x, b.y - a.y) || 1;
      const count = Number.isInteger(bond.order) ? Math.min(3, Math.max(1, bond.order)) : 1;
      return <g key={i}>{Array.from({ length: count }, (_, k) => {
        const offset = 3 * (k - (count - 1) / 2);
        const x = (a.y - b.y) * offset / length, y = (b.x - a.x) * offset / length;
        return <line key={k} x1={a.x + x} x2={b.x + x} y1={a.y + y} y2={b.y + y} stroke="currentColor" strokeWidth={1.5} />;
      })}</g>;
    })}
    {atoms.map((atom, i) => {
      if (atom.element === "C" && bonds.some((bond) => bond.source === i || bond.target === i)) return null;
      const p = positions[i]!;
      return <g key={i}><circle cx={p.x} cy={p.y} r={8} class="chem-atom-bg" />
        <text x={p.x} y={p.y + 4} fill="currentColor" textAnchor="middle" fontSize={11}>{atom.element}</text></g>;
    })}
  </svg>;
}

export function MoleculeGrid({ artifact, signal }: ArtifactPreviewProps) {
  const [page, setPage] = useState(1);
  const { data, error } = useInspectorRead<{ records: RecordRow[]; total: number; has_more: boolean }>(
    previewEndpoint("chemistry", artifact, { page: String(page), page_size: "24" }), signal);
  const ketcher = /\.(mol|sdf)$/i.test(artifact.filename || "");
  return <section class="chemistry-view">
    <div class="renderer-controls">
      <button class="outline-btn small" disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页</button>
      <span>第 {page} 页{data ? ` · ${data.total} 个结构` : ""}</span>
      <button class="outline-btn small" disabled={!data?.has_more} onClick={() => setPage(page + 1)}>下一页</button>
    </div>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">正在读取分子…</p> :
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,220px),1fr))", gap: 12 }}>
        {data.records.slice(0, 24).map((row) => {
          const d = row.descriptors;
          const fields: Array<[string, string | number | undefined]> = [
            ["分子式", d?.formula], ["MW", d?.mw], ["cLogP", d?.clogp ?? d?.logp], ["TPSA", d?.tpsa], ["HBD", d?.hbd], ["HBA", d?.hba],
          ];
          const label = row.name || "结构 " + (row.index + 1);
          return <article key={row.index} style={{ border: "1px solid var(--border, #8885)", borderRadius: 6, padding: 8, minWidth: 0 }}>
            <strong>{label}</strong>
            {row.error ? <p role="status">{row.error}</p> : <>
              {!!row.atoms?.length && <Skeletal atoms={row.atoms} bonds={row.bonds ?? []} label={label} />}
              <div>{fields.map(([key, value]) => <span key={key} style={{ display: "inline-block", marginRight: 8 }}>
                {key} <strong>{typeof value === "number" ? Number(value.toFixed(2)) : value ?? "—"}</strong>
              </span>)}</div>
              <p class="renderer-note">{d?.lipinski_violations != null && `Lipinski · ${d.lipinski_violations} 项超阈值 · `}
                {row.descriptor_method === "pure_python_estimate" ? "启发式估算" : row.descriptor_method || "描述符不可用"}</p>
              {ketcher && <button class="outline-btn small" onClick={() => openKetcher(artifact, row.index)}>在 Ketcher 编辑</button>}
              <button class="outline-btn small" onClick={() => referenceInComposer(artifact,
                `分子 #${row.index + 1} · ${label}${d?.smiles ? " · " + d.smiles : ""} · 请求优化`)}>
                引用该分子优化</button>
            </>}
          </article>;
        })}
      </div>}
  </section>;
}
