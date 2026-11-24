import { useState } from "preact/hooks";
import { t } from "../../i18n";
import { osd, type NimResult, type NimStatus, type Runbook, type Scheduler } from "./api";
import { plainCopy } from "./plain-copy";
import { Feedback, jsonObject, Section, useAction, useRead, workspaceScope } from "./ui";

/** Resolved at call time so a language switch repaints scheduler labels. */
function schedulerLabel(name: Scheduler | string): string {
  return plainCopy(`osd.compute.scheduler.${name}`);
}

function providerId(alias: string) {
  return alias.startsWith("ssh:") ? alias : `ssh:${alias}`;
}

/** Statuses that mean "nothing to report": the card stays quiet for these. */
const QUIET_STATUS = new Set(["", "configured", "已配置", "ok", "ready", "active"]);

export function hostNeedsBadge(status?: string | null): boolean {
  return !QUIET_STATUS.has(String(status ?? "").trim().toLowerCase());
}

export type RunbookSection = { title: string; rows: Array<[string, string]>; notes: string[] };

/**
 * The runbook note is markdown like "## Settings\nscratch_root: /x\n## Resources\ncpus: 96".
 * Parsed into sections of key/value rows so the read-only drawer shows a table
 * instead of raw `##` text. Returns null when nothing looks like `key: value`.
 */
export function parseRunbookMemory(md?: string | null): RunbookSection[] | null {
  if (!md || !md.trim()) return null;
  const sections: RunbookSection[] = [];
  let current: RunbookSection = { title: "", rows: [], notes: [] };
  let pairs = 0;
  for (const raw of md.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const heading = /^#{1,6}\s+(.+)$/.exec(line);
    if (heading) {
      if (current.title || current.rows.length || current.notes.length) sections.push(current);
      current = { title: heading[1]!.trim(), rows: [], notes: [] };
      continue;
    }
    const pair = /^[-*]?\s*([A-Za-z0-9_.\- ]{1,40}):\s*(.*)$/.exec(line);
    if (pair) {
      current.rows.push([pair[1]!.trim(), pair[2]!.trim()]);
      pairs += 1;
    } else {
      current.notes.push(line.replace(/^[-*]\s+/, ""));
    }
  }
  if (current.title || current.rows.length || current.notes.length) sections.push(current);
  return pairs ? sections : null;
}

function RunbookSummary({ md }: { md?: string | null }) {
  const sections = parseRunbookMemory(md);
  if (!sections) return md ? <p class="osd-preline">{md}</p> : null;
  return (
    <div class="osd-runbook-summary">
      {sections.map((section, index) => (
        <section key={section.title + index} class="osd-runbook-section">
          {section.title && <h4 class="osd-runbook-title">{section.title}</h4>}
          {section.rows.length > 0 && (
            <dl class="osd-kv">
              {section.rows.map(([key, value]) => (
                <div key={key} class="osd-kv-row">
                  <dt>{key}</dt>
                  <dd>{value || "—"}</dd>
                </div>
              ))}
            </dl>
          )}
          {section.notes.map((note) => <p key={note} class="osd-muted">{note}</p>)}
        </section>
      ))}
    </div>
  );
}

function hostSpecsFromRunbook(memoryMd?: string): string[] {
  if (!memoryMd) return [];
  const specs: string[] = [];
  const cpus = memoryMd.match(/(?:^|\n)cpus:\s*(\d+)/i)?.[1];
  const memMb = memoryMd.match(/(?:^|\n)mem_mb:\s*(\d+)/i)?.[1];
  const gpus = memoryMd.match(/(?:^|\n)gpus:\s*(\d+)/i)?.[1];
  if (cpus) specs.push(plainCopy("osd.compute.specCpus", cpus));
  if (memMb) {
    const gb = Math.round(Number(memMb) / 1024);
    if (gb > 0) specs.push(plainCopy("osd.compute.specMem", gb));
  }
  if (gpus && Number(gpus) > 0) specs.push(plainCopy("osd.compute.specGpus", gpus));
  return specs;
}

export function SshRunbook({ editable = true }: { editable?: boolean }) {
  const hosts = useRead(osd.compute.sshHosts);
  const rows = hosts.data?.hosts ?? [];
  const [alias, setAlias] = useState<string>();
  const provider = alias ?? (rows[0] ? providerId(rows[0].alias) : hosts.data?.runbooks?.[0]?.provider ?? "");
  const current = rows.find((row) => providerId(row.alias) === provider);
  return <Section id={editable ? "osd-ssh-runbook" : undefined} title={plainCopy("osd.compute.sshSection")}>
    <Feedback busy={hosts.busy} error={hosts.error} retry={hosts.error ? hosts.reload : undefined} />
    {editable ? (
      <ul class="osd-list">
        {rows.map((host) => <li key={host.alias}>
          <strong>{host.alias}</strong> <span class="osd-badge">{host.status ?? t("cust.general.apiKeyConfigured")}</span>
          <p>{host.user ? `${host.user}@` : ""}{host.hostname}{host.port ? `:${host.port}` : ""}</p>
          {host.runbook && <small>{plainCopy("osd.compute.revision", host.runbook.memory_rev, schedulerLabel(host.runbook.scheduler))}</small>}
        </li>)}
      </ul>
    ) : (
      <div class="osd-host-grid">
        {rows.map((host) => {
          const id = providerId(host.alias);
          const selected = id === provider;
          const specs = hostSpecsFromRunbook(host.runbook?.memory_md);
          return (
            <button
              key={host.alias}
              type="button"
              class="osd-host-card"
              aria-pressed={selected}
              onClick={() => setAlias(id)}
            >
              <div class="osd-row-between">
                <strong>{host.alias}</strong>
                {hostNeedsBadge(host.status) && <span class="osd-badge" data-tone="candidate">{host.status}</span>}
              </div>
              <small class="osd-muted">{host.user ? `${host.user}@` : ""}{host.hostname}{host.port ? `:${host.port}` : ""}</small>
              {(specs.length > 0 || host.runbook) && (
                <small class="osd-host-specs">
                  {[...specs, host.runbook ? schedulerLabel(host.runbook.scheduler) : ""]
                    .filter(Boolean)
                    .join(" · ")}
                </small>
              )}
            </button>
          );
        })}
      </div>
    )}
    {hosts.data && !rows.length && <p class="osd-muted">{plainCopy("osd.compute.noHosts")}</p>}
    {editable && <label>{plainCopy("osd.compute.aliasLabel")}
      <input placeholder="ssh:cluster" list="osd-ssh-aliases" value={provider} onChange={(event) => setAlias(event.currentTarget.value.trim())} />
      <datalist id="osd-ssh-aliases">
        {rows.map((host) => <option key={host.alias} value={providerId(host.alias)} />)}
        {hosts.data?.runbooks?.filter((book) => !rows.some((host) => providerId(host.alias) === book.provider))
          .map((book) => <option key={book.provider} value={book.provider} />)}
      </datalist>
    </label>}
    {provider && <RunbookPanel key={provider} provider={providerId(provider)} editable={editable} initial={current?.runbook} />}
  </Section>;
}

function RunbookPanel({ provider, editable, initial }: { provider: string; editable: boolean; initial?: Runbook }) {
  const book = useRead((signal) => osd.compute.runbook(provider, signal));
  const record = (book.data?.runbook ?? (book.data?.provider ? book.data as Runbook : undefined)) ?? initial;
  return <>
    <Feedback busy={book.busy} error={book.error} retry={book.error ? book.reload : undefined} />
    {record && <RunbookForm key={record.memory_rev} record={record} editable={editable} reload={book.reload} />}
  </>;
}

function RunbookForm({ record, editable, reload }: { record: Runbook; editable: boolean; reload: () => void }) {
  const [memory, setMemory] = useState(record.memory_md ?? "");
  const [environments, setEnvironments] = useState(record.environments?.join("\n") ?? "");
  const [roots, setRoots] = useState(record.data_roots?.join("\n") ?? "");
  const [scheduler, setScheduler] = useState<Scheduler>(record.scheduler ?? "ssh_detached");
  const [threshold, setThreshold] = useState(record.remote_residency_threshold_mb ?? 100);
  const save = useAction<Awaited<ReturnType<typeof osd.compute.saveRunbook>>>();
  return <>
    <p class="osd-muted">{plainCopy("osd.compute.residencyNote", record.remote_residency_threshold_mb ?? 100)}</p>
    <p class="osd-muted">{plainCopy("osd.compute.revision", record.memory_rev, schedulerLabel(record.scheduler))}</p>
    {editable ? <form onSubmit={async (event) => {
      event.preventDefault();
      const lines = (value: string) => value.split("\n").map((line) => line.trim()).filter(Boolean);
      if (await save.run(() => osd.compute.saveRunbook({
        provider: record.provider, memory_md: memory, environments: lines(environments),
        data_roots: lines(roots), scheduler, remote_residency_threshold_mb: threshold,
      }))) reload();
    }}>
      <label>{plainCopy("osd.compute.memoryLabel")}<textarea rows={5} value={memory} onInput={(event) => setMemory(event.currentTarget.value)} /></label>
      <div class="osd-columns">
        <label>{plainCopy("osd.compute.envsLabel")}<textarea rows={2} value={environments} onInput={(event) => setEnvironments(event.currentTarget.value)} /></label>
        <label>{plainCopy("osd.compute.rootsLabel")}<textarea rows={2} value={roots} onInput={(event) => setRoots(event.currentTarget.value)} /></label>
        <label>{plainCopy("osd.compute.schedulerLabel")}<select value={scheduler} onChange={(event) => setScheduler(event.currentTarget.value as Scheduler)}>
          {(["ssh_detached", "at", "slurm", "pbs"] as const).map((name) => <option key={name} value={name}>{schedulerLabel(name)}</option>)}
        </select></label>
        <label>{plainCopy("osd.compute.thresholdLabel")}<input type="number" min={1} required value={threshold}
          onInput={(event) => setThreshold(event.currentTarget.valueAsNumber)} />
        </label>
      </div>
      <button disabled={save.busy}>{plainCopy("osd.compute.saveHost")}</button>
      <Feedback busy={save.busy} error={save.error} />
    </form> : <RunbookSummary md={record.memory_md} />}
  </>;
}

export function BioNemoPanel({ settings = false }: { settings?: boolean }) {
  const scope = workspaceScope();
  const catalog = useRead(osd.compute.nimCatalog);
  const models = catalog.data?.models ?? catalog.data?.catalog ?? [];
  const [choice, setChoice] = useState("");
  const [input, setInput] = useState("");
  const [key, setKey] = useState("");
  const save = useAction<NimStatus & { key_status?: NimStatus }>();
  const run = useAction<NimResult>();
  const name = choice || models[0]?.id || "";
  const model = models.find((row) => row.id === name);
  const keyStatus = catalog.data?.key_status ?? save.data?.key_status ?? save.data;
  const pending = run.data?.request_id && ["pending", "running", "accepted", "queued", "processing"].includes(run.data.status?.toLowerCase() ?? "pending");
  const [runningModel, setRunningModel] = useState("");
  return <Section id={settings ? "osd-nim-panel" : undefined} title="NVIDIA BioNeMo NIM">
    <p class="osd-muted">{plainCopy("osd.compute.nimDesc")}</p>
    <Feedback busy={catalog.busy} error={catalog.error} retry={catalog.error ? catalog.reload : undefined} />
    <p class="osd-badge" data-tone={keyStatus?.configured ? "verified" : undefined}>NVIDIA_API_KEY {keyStatus?.configured ? plainCopy("osd.compute.keyConfigured") : keyStatus ? plainCopy("osd.compute.keyMissing") : plainCopy("osd.compute.keyUnknown")}</p>
    {settings && <form onSubmit={async (event) => {
      event.preventDefault();
      if (await save.run(() => osd.compute.nimKey(key.trim()))) {
        setKey("");
        catalog.reload();
      }
    }}>
      <label>NVIDIA_API_KEY
        <input type="password" autoComplete="off" required value={key} onInput={(event) => setKey(event.currentTarget.value)} />
      </label>
      <button disabled={save.busy || !key.trim()}>{plainCopy("osd.compute.saveKey")}</button>
      <Feedback busy={save.busy} error={save.error} />
    </form>}
    <form onSubmit={(event) => {
      event.preventDefault();
      setRunningModel(name);
      void run.run(async () => osd.compute.nimInvoke({ ...scope, model: name, inputs: jsonObject(input) }));
    }}>
      <label>{plainCopy("osd.compute.chooseModel")}
        <select value={name} disabled={!models.length || run.busy || !!pending}
          onChange={(event) => { setChoice(event.currentTarget.value); setInput(""); }}>
          {models.map((row) => <option key={row.id} value={row.id}>{row.label ?? row.name ?? row.id}</option>)}
        </select>
      </label>
      {model?.description && <p class="osd-muted">{model.description}</p>}
      {model?.input_schema && <details><summary>{plainCopy("osd.compute.inputFields")}</summary><pre class="osd-data">{JSON.stringify(model.input_schema, null, 2)}</pre></details>}
      <label>{plainCopy("osd.compute.taskInput")}<textarea rows={4} required value={input} onInput={(event) => setInput(event.currentTarget.value)} /></label>
      <div class="osd-actions">
        <button class="osd-primary" disabled={!name || !input.trim() || run.busy || !!pending}>{plainCopy("osd.compute.runTask")}</button>
        {pending && <button type="button" disabled={run.busy} onClick={() => void run.run(() =>
          osd.compute.nimInvoke({ ...scope, model: runningModel, request_id: run.data?.request_id }))}>{plainCopy("osd.compute.refreshStatus")}</button>}
      </div>
    </form>
    <Feedback busy={run.busy} error={run.error} />
    {run.data && <div role="status">
      <p>{run.data.status ?? plainCopy("osd.compute.resultReturned")} {run.data.request_id}</p>
      <ul class="osd-list">{run.data.artifacts?.map((artifact, index) => <li key={artifact.path ?? index}>
        {artifact.filename ?? artifact.path} {artifact.sha256 && <code class="osd-hash">{artifact.sha256}</code>}
      </li>)}</ul>
      {(run.data.result != null || run.data.output != null) && <details>
        <summary>{plainCopy("osd.compute.jobResult")}</summary><pre class="osd-data">{JSON.stringify(run.data.result ?? run.data.output, null, 2)}</pre>
      </details>}
    </div>}
  </Section>;
}
