import { useState } from "preact/hooks";
import { api, apiErrorText } from "./api";
import { previewEndpoint, referenceInComposer, useInspectorRead } from "./renderers";
import type { ArtifactPreviewProps } from "./types";

type Entry = { citekey: string; title: string; authors: string[]; year: string; journal: string; doi: string; pmid: string };
type Ledger = { entries: Entry[]; warnings?: string[]; truncated?: boolean };
type Evidence = { exists?: boolean; verified?: boolean; is_retracted?: boolean; retraction_detail?: string; title?: string };
type Verification = { busy?: boolean; reports?: string[] };

function publicIdentifier(entry: Entry) {
  const doi = /^10\.\d{1,9}\/[^\s]+$/.test(entry.doi) ? entry.doi : "";
  const pmid = /^\d{1,12}$/.test(entry.pmid) ? entry.pmid : "";
  return { doi, pmid };
}

function externalLink(host: string, path: string): string {
  return ["https:", "", host, path].join("/");
}

export function ReferenceLedger({ artifact, signal }: ArtifactPreviewProps) {
  const { data, error } = useInspectorRead<Ledger>(previewEndpoint("references", artifact), signal);
  const [query, setQuery] = useState("");
  const [verifications, setVerifications] = useState<Record<number, Verification>>({});
  async function verify(i: number, doi: string, pmid: string) {
    setVerifications((all) => ({ ...all, [i]: { busy: true } }));
    const identifiers = [["DOI", { doi }, doi], ["PMID", { pmid }, pmid]] as const;
    const reports = await Promise.all(identifiers.filter((item) => item[2]).map(async ([label, body]) => {
      try {
        const result = await api("/osd/connectors/verify-citation", { method: "POST", body: JSON.stringify(body), signal }) as Evidence;
        if (result.exists === false) return `${label} · 未找到标识符`;
        if (result.is_retracted === true) return `${label} · 已标记撤稿${result.retraction_detail ? " · " + result.retraction_detail : ""}`;
        if (result.verified !== true) return `${label} · 核验结果不可用`;
        return label === "DOI" ? "DOI · 已核对，未返回撤稿标记" : "PMID · 已核对出版记录";
      } catch (err) {
        return `${label} · 核验不可用 · ${apiErrorText(err)}`;
      }
    }));
    if (!signal?.aborted) setVerifications((all) => ({ ...all, [i]: { reports } }));
  }
  if (error) return <p role="alert">{error}</p>;
  if (!data) return <p role="status">正在读取文献…</p>;
  const entries = data.entries ?? [];
  const counts = new Map<string, number>();
  entries.forEach((entry) => {
    const { doi, pmid } = publicIdentifier(entry);
    for (const id of [doi.toLowerCase(), pmid].filter(Boolean)) counts.set(id, (counts.get(id) ?? 0) + 1);
  });
  const visible = entries.map((entry, i) => ({ entry, i })).filter(({ entry }) =>
    [entry.citekey, entry.title, entry.authors.join(" "), entry.year, entry.journal, entry.doi, entry.pmid]
      .join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  return <section class="reference-ledger">
    <label>检索文献 <input type="search" value={query} onInput={(event) => setQuery(event.currentTarget.value)} /></label>
    <p class="renderer-note">{visible.length} / {entries.length} 条{data.truncated ? " · 预览已截断" : ""}</p>
    {!!data.warnings?.length && <details><summary>{data.warnings.length} 条导入提示</summary><ul>
      {data.warnings.map((warning, i) => <li key={i}>{warning}</li>)}
    </ul></details>}
    <div style={{ overflowX: "auto" }}><table class="sheet">
      <thead><tr><th>CiteKey / 标题</th><th>年份</th><th>作者</th><th>期刊</th><th>标识符</th><th>操作</th></tr></thead>
      <tbody>{visible.map(({ entry, i }) => {
        const { doi, pmid } = publicIdentifier(entry);
        const duplicate = [doi.toLowerCase(), pmid].some((id) => (counts.get(id) ?? 0) > 1);
        const status = verifications[i];
        const citation = [entry.citekey || entry.title, doi || (pmid && "PMID " + pmid)].filter(Boolean).join(" / ");
        return <tr key={i}>
          <td><strong>{entry.citekey || "—"}</strong><div>{entry.title}</div></td><td>{entry.year}</td>
          <td>{entry.authors.join(", ")}</td><td>{entry.journal}</td>
          <td>{doi && <div><a href={externalLink("doi.org", encodeURIComponent(doi))} target="_blank" rel="noopener noreferrer">{doi}</a></div>}
            {pmid && <div><a href={externalLink("pubmed.ncbi.nlm.nih.gov", pmid + "/")} target="_blank" rel="noopener noreferrer">PMID {pmid}</a></div>}
            {duplicate && <strong>重复标识符</strong>}</td>
          <td><button class="outline-btn small" disabled={!doi && !pmid || status?.busy} onClick={() => void verify(i, doi, pmid)}>
            {status?.busy ? "核验中…" : "核验 DOI/撤稿"}</button>
            <button class="outline-btn small" disabled={!citation}
              onClick={() => referenceInComposer(artifact, `[Cite: ${citation}]`)}>引用此文献</button>
            <div aria-live="polite">{status?.reports?.map((report, j) => <div key={j}>{report}</div>)}</div></td>
        </tr>;
      })}</tbody>
    </table></div>
  </section>;
}
