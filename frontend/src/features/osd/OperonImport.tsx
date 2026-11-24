import { useState } from "preact/hooks";
import { osd } from "./api";
import { Dialog, Feedback, Section, useAction, useRead } from "./ui";

const COUNTS = {
  projects: "课题",
  memories: "记忆记录",
  frames: "会话",
  compaction_slices: "历史归档",
  artifacts: "产物",
} as const;
const COUNT_KEYS = Object.keys(COUNTS) as (keyof typeof COUNTS)[];

export function OperonImporter({ onImported }: { onImported?: () => void }) {
  const [path, setPath] = useState("");
  const stats = useRead(osd.migration.stats);
  const imported = useAction<Awaited<ReturnType<typeof osd.migration.importOperon>>>();
  return <Section id="osd-operon-import" title="从 Claude Science 导入">
    <form onSubmit={async (event) => {
      event.preventDefault();
      if (await imported.run(() => osd.migration.importOperon(path.trim()))) {
        stats.reload();
        onImported?.();
      }
    }}>
      <label>服务器上的 operon-cli.db 路径
        <input required value={path} placeholder="/path/to/operon-cli.db" onInput={(event) => setPath(event.currentTarget.value)} />
      </label>
      <button class="osd-primary" disabled={imported.busy || !path.trim()}>导入 operon-cli.db</button>
    </form>
    <Feedback busy={imported.busy} error={imported.error} />
    {imported.data?.result && !imported.error && <div role="status">
      <h4>本次导入</h4>
      <dl class="osd-metrics">{COUNT_KEYS.map((key) => <div key={key}>
        <dt>{COUNTS[key]}</dt><dd>{imported.data?.result[`${key}_imported`] ?? 0}</dd>
      </div>)}</dl>
    </div>}
    {stats.data?.counts && <details>
      <summary>归档总量</summary>
      <dl class="osd-metrics">{COUNT_KEYS.map((key) => <div key={key}>
        <dt>{COUNTS[key]}</dt><dd>{stats.data?.counts?.[key] ?? 0}</dd>
      </div>)}</dl>
    </details>}
  </Section>;
}

export function OperonImportDialog({ close, onImported }: { close: () => void; onImported: () => void }) {
  return <Dialog title="导入 Claude Science 归档" close={close}><OperonImporter onImported={onImported} /></Dialog>;
}
