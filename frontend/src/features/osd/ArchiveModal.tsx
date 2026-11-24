import { dashT } from "../../components/dashboard/copy";
import { useState } from "preact/hooks";
import { osd, type ArchiveHit, type ArchiveKind, type LiteratureLedger } from "./api";
import { EvidenceMemoryManager } from "./EvidenceMemory";
import { Dialog, downloadText, Feedback, publicHref, Section, useAction, workspaceScope } from "./ui";

const KINDS: Record<ArchiveKind, string> = {
  project: "课题", memory: "记忆", message: "会话", compaction: "归档摘录", artifact: "产物",
};

function MixedSearch() {
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<ArchiveKind | "">("");
  const results = useAction<{ results: ArchiveHit[] }>();
  return <Section title="跨课题检索">
    <form onSubmit={(event) => {
      event.preventDefault();
      void results.run(() => osd.migration.search({ q: query.trim(), kind: kind || undefined }));
    }}>
      <label>关键词
        <input type="search" required value={query} onInput={(event) => setQuery(event.currentTarget.value)} />
      </label>
      <label>检索范围
        <select value={kind} onChange={(event) => setKind(event.currentTarget.value as ArchiveKind | "")}>
          <option value="">全部归档</option>
          {Object.entries(KINDS).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
      </label>
      <button disabled={results.busy || !query.trim()}>搜索归档</button>
    </form>
    <Feedback busy={results.busy} error={results.error} />
    {results.data && !results.data.results?.length && <p role="status">没有匹配的记录。</p>}
    <ul class="osd-list">{results.data?.results?.map((hit, index) => <li key={hit.id ?? index}>
      <span class="osd-badge">{KINDS[hit.kind]}</span>
      {hit.title && <h4>{hit.title}</h4>}
      <p class="osd-preline">{hit.snippet}</p>
      <small class="osd-muted">{[hit.project_id, hit.frame_id, hit.artifact_id].filter(Boolean).join(" / ")}</small>
    </li>)}</ul>
  </Section>;
}

function LiteratureSearch() {
  const [query, setQuery] = useState("");
  const ledger = useAction<LiteratureLedger>();
  const scope = workspaceScope();
  return <Section title="文献清单">
    <form onSubmit={(event) => {
      event.preventDefault();
      void ledger.run(() => osd.connectors.literatureReview(query.trim(), scope));
    }}>
      <label>主题
        <input type="search" value={query} required onInput={(event) => setQuery(event.currentTarget.value)} />
      </label>
      <button disabled={ledger.busy || !query.trim()}>汇集文献</button>
    </form>
    <Feedback busy={ledger.busy} error={ledger.error} />
    {ledger.data && <>
      <div class="osd-actions">
        <span role="status">{ledger.data.count} 篇文献</span>
        <button type="button" onClick={() => downloadText("literature.bib", ledger.data!.bibtex)}>下载 BibTeX</button>
        <button type="button" onClick={() => downloadText("literature.ris", ledger.data!.ris)}>下载 RIS</button>
      </div>
      <ul class="osd-list">{ledger.data.records?.map((record, index) => {
        const href = publicHref(record.url);
        const title = record.title ?? record.doi ?? record.pmid ?? record.id;
        return <li key={record.id ?? index}>
          {href ? <a href={href} target="_blank" rel="noreferrer">{title}</a> : title}
          <p class="osd-muted">{record.sources?.join(" / ")} {record.doi}</p>
        </li>;
      })}</ul>
    </>}
  </Section>;
}

const TABS = [
  ["search", "跨课题检索"],
  ["memory", "研究记录"],
  ["literature", "文献清单 (BibTeX / RIS)"],
] as const;

export function ArchiveModal({ close }: { close: () => void }) {
  const [tab, setTab] = useState<(typeof TABS)[number][0]>("search");
  return <Dialog title={dashT("dash.nav.archive")} close={close}>
    <nav class="osd-segments" aria-label="归档分类">
      {TABS.map(([id, label]) => <button key={id} type="button" aria-pressed={tab === id} onClick={() => setTab(id)}>{label}</button>)}
    </nav>
    {tab === "search" && <MixedSearch />}
    {tab === "memory" && <EvidenceMemoryManager />}
    {tab === "literature" && <LiteratureSearch />}
  </Dialog>;
}
