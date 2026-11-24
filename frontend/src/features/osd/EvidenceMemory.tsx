import { useState } from "preact/hooks";
import { osd, type EvidenceMemory, type Tier } from "./api";
import { Feedback, Section, useAction, useRead } from "./ui";

const TIERS: Record<Tier, string> = {
  stated: "用户说明",
  observed: "直接观察",
  inferred: "推导结论",
  hypothesis: "待验证假设",
};

export function EvidenceMemoryManager() {
  const [tier, setTier] = useState<Tier>("stated");
  const [projectId, setProjectId] = useState("");
  const [history, setHistory] = useState(false);
  const [body, setBody] = useState("");
  const [previous, setPrevious] = useState<EvidenceMemory>();
  const rows = useRead((signal) => osd.migration.memories({
    tier, project_id: projectId.trim(), include_superseded: history,
  }, signal), JSON.stringify([tier, projectId.trim(), history]));
  const save = useAction<{ memory: EvidenceMemory }>();
  return <Section id="osd-evidence-memory" title="研究记录">
    <div class="osd-segments" aria-label="记忆可靠度层级">
      {Object.entries(TIERS).map(([id, label]) => <button type="button" key={id} aria-pressed={tier === id}
        onClick={() => { setTier(id as Tier); setPrevious(undefined); setBody(""); }}>{label}</button>)}
    </div>
    <div class="osd-columns">
      <label>课题 ID
        <input value={projectId} placeholder="留空查看全部课题" onInput={(event) => {
          setProjectId(event.currentTarget.value); setPrevious(undefined); setBody("");
        }} />
      </label>
      <label class="osd-check"><input type="checkbox" checked={history} onChange={(event) => setHistory(event.currentTarget.checked)} />显示已被更新替代的旧记录</label>
    </div>
    <Feedback busy={rows.busy} error={rows.error} retry={rows.error ? rows.reload : undefined} />
    {rows.data && !rows.data.memories?.length && <p class="osd-muted">这一分类暂无记录。</p>}
    <ul class="osd-list">{rows.data?.memories?.map((memory) => <li key={memory.id}>
      <p class="osd-preline">{memory.body}</p>
      <span class="osd-muted">{memory.subject_project_id ?? memory.project_id ?? "全局"} {memory.origin}</span>
      {memory.superseded_by == null
        ? <button type="button" disabled={save.busy} onClick={() => { setPrevious(memory); setBody(memory.body); }}>更新并替代</button>
        : <span class="osd-badge">已由 #{memory.superseded_by} 更新</span>}
    </li>)}</ul>
    <form onSubmit={async (event) => {
      event.preventDefault();
      const text = body.trim();
      if (!text) return;
      const result = await save.run(() => previous
        ? osd.migration.supersedeMemory({ old_id: previous.id, new_body: text, evidence_tier: tier })
        : osd.migration.addMemory({ body: text, evidence_tier: tier, project_id: projectId.trim() || undefined }));
      if (result) {
        setPrevious(undefined); setBody(""); rows.reload();
      }
    }}>
      <label>{previous ? `更新 #${previous.id} 的记录内容` : `新增「${TIERS[tier]}」记录`}
        <textarea rows={3} required value={body} onInput={(event) => setBody(event.currentTarget.value)} />
      </label>
      <div class="osd-actions">
        <button disabled={save.busy || !body.trim()}>{previous ? "保存更新" : "添加记录"}</button>
        {previous && <button type="button" onClick={() => { setPrevious(undefined); setBody(""); }}>取消更新</button>}
      </div>
    </form>
    <Feedback busy={save.busy} error={save.error} />
  </Section>;
}
