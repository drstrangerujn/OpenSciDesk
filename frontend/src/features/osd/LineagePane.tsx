import { useState } from "preact/hooks";
import { openTabs } from "../../stores/ui";
import { ApiError, api } from "../artifacts/api";
import { artifactTabKey } from "../artifacts/cache";
import type { ArtifactRow } from "../artifacts/types";
import { openViewer, setActiveTab } from "../artifacts/ui";
import { showToast } from "../chrome/toast";
import { osd, type FrozenPlan, type Scope } from "./api";
import { plainCopy } from "./plain-copy";
import { Feedback, jsonObject, Section, useAction, useRead } from "./ui";

function planFieldLabel(key: string): string {
  return plainCopy(`osd.plan.field.${key}`);
}

function aiMethodPrompt(): string {
  return plainCopy("osd.lineage.aiPrompt");
}

type EnvRead =
  | { kind: "captured"; environment_name?: string; env_kind?: string; sha256?: string; snapshot_id?: string }
  | { kind: "missing" };

function CopyHash({ hash }: { hash?: string | null }) {
  const [copied, setCopied] = useState(false);
  if (!hash) return <span class="osd-muted">{plainCopy("osd.hash.none")}</span>;
  const short = hash.length > 12 ? `${hash.slice(0, 8)}…` : hash;
  return (
    <button
      type="button"
      class="osd-hash-chip"
      title={hash}
      onClick={() => {
        void navigator.clipboard?.writeText(hash).catch(() => {});
        setCopied(true);
        setTimeout(() => setCopied(false), 1400);
      }}
    >
      {copied ? plainCopy("osd.hash.copied") : short}
    </button>
  );
}

function isMissingSnapshotError(error: unknown): boolean {
  if (error instanceof ApiError && (error.code === "environment_snapshot_unavailable" || error.status === 404)) {
    return true;
  }
  const msg = error && typeof error === "object" && "message" in error ? String((error as { message: unknown }).message) : String(error ?? "");
  return /no environment snapshot was recorded/i.test(msg);
}

function draftAiMethodPrompt(): void {
  if (typeof document === "undefined") return;
  const box = document.querySelector<HTMLTextAreaElement>("#composer");
  if (!box) return;
  box.value = aiMethodPrompt();
  box.dispatchEvent(new Event("input", { bubbles: true }));
  box.focus();
  showToast(plainCopy("osd.lineage.promptFilled"));
}

export function LineagePane({ scope, files, selected }: { scope: Scope; files: ArtifactRow[]; selected?: ArtifactRow }) {
  const [population, setPopulation] = useState("");
  const [outcome, setOutcome] = useState("");
  const [model, setModel] = useState("");
  const [notes, setNotes] = useState("");
  const [rawJson, setRawJson] = useState("");
  const scoped = !!(scope.project_id && scope.session_id);
  const plans = useRead((signal) => osd.review.plans(scope, signal), scoped ? "" : null);
  const write = useAction<{ record?: FrozenPlan; plan?: FrozenPlan }>();
  const snapshots = plans.data?.plans ?? [];
  const verified = plans.data?.verified ?? plans.data?.valid;
  const hasStructuredInput = Boolean(population.trim() || outcome.trim() || model.trim() || notes.trim());

  async function lockStructuredPlan(event: Event) {
    event.preventDefault();
    const payload: Record<string, unknown> = {};
    if (population.trim()) payload.population = population.trim();
    if (outcome.trim()) payload.primary_outcome = outcome.trim();
    if (model.trim()) payload.model = model.trim();
    if (notes.trim()) payload.notes = notes.trim();
    if (await write.run(async () => osd.review.freezePlan(scope, payload))) {
      setPopulation("");
      setOutcome("");
      setModel("");
      setNotes("");
      plans.reload();
    }
  }

  async function lockJsonPlan(event: Event) {
    event.preventDefault();
    if (await write.run(async () => osd.review.freezePlan(scope, jsonObject(rawJson)))) {
      setRawJson("");
      plans.reload();
    }
  }

  return (
    <>
      <EnvironmentSummary files={files} selected={selected} />

      <Section title={plainCopy("osd.lineage.section")}>
        <p class="osd-muted">
          {scoped
            ? plainCopy("osd.lineage.introScoped")
            : plainCopy("osd.lineage.introUnscoped")}
        </p>
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            disabled={!scoped}
            onClick={draftAiMethodPrompt}
          >
            {plainCopy("osd.lineage.aiButton")}
          </button>
          {!!snapshots.length && (
            <button type="button" class="outline-btn small" disabled={!scoped || plans.busy} onClick={plans.reload}>
              {plainCopy("osd.lineage.reverify")}
            </button>
          )}
          {verified != null && !!snapshots.length && (
            <span role="status" class="osd-badge" data-tone={verified ? "verified" : "candidate"}>
              {verified ? plainCopy("osd.lineage.verified") : plainCopy("osd.lineage.invalid")}
            </span>
          )}
        </div>

        <Feedback busy={plans.busy} error={plans.error} retry={plans.error ? plans.reload : undefined} />
        {!snapshots.length ? (
          (!plans.busy || plans.data) && !plans.error && (
            <p class="osd-muted">{plainCopy("osd.lineage.empty")}</p>
          )
        ) : (
          <div class="osd-plan-fields">
            {snapshots.map((row) => (
              <article class="osd-plan-card" key={row.sequence}>
                <div class="osd-row-between">
                  <strong>{plainCopy("osd.lineage.version", row.sequence)}</strong>
                  <CopyHash hash={row.plan_hash} />
                </div>
                <dl class="osd-metrics">
                  {Object.entries(row.plan ?? {}).map(([k, v]) => (
                    <div key={k}>
                      <dt>{planFieldLabel(k)}</dt>
                      <dd>{typeof v === "string" ? v : JSON.stringify(v)}</dd>
                    </div>
                  ))}
                </dl>
                <details class="osd-subtle-details">
                  <summary>{plainCopy("osd.lineage.hashDetails")}</summary>
                  <p class="osd-muted">{plainCopy("osd.lineage.currentHash")}<code class="osd-hash">{row.plan_hash}</code></p>
                  {row.prev_hash && <p class="osd-muted">{plainCopy("osd.lineage.prevHash")}<code class="osd-hash">{row.prev_hash}</code></p>}
                </details>
              </article>
            ))}
          </div>
        )}

        <details class="osd-subtle-details">
          <summary>{plainCopy("osd.lineage.manualTitle")}</summary>
          <form onSubmit={(event) => void lockStructuredPlan(event)}>
            <div class="osd-columns">
              <label>
                {plainCopy("osd.lineage.population")}
                <input
                  type="text"
                  value={population}
                  placeholder={plainCopy("osd.lineage.populationPh")}
                  onInput={(event) => setPopulation(event.currentTarget.value)}
                />
              </label>
              <label>
                {plainCopy("osd.lineage.outcome")}
                <input
                  type="text"
                  value={outcome}
                  placeholder={plainCopy("osd.lineage.outcomePh")}
                  onInput={(event) => setOutcome(event.currentTarget.value)}
                />
              </label>
            </div>
            <label>
              {plainCopy("osd.lineage.modelField")}
              <input
                type="text"
                value={model}
                placeholder={plainCopy("osd.lineage.modelPh")}
                onInput={(event) => setModel(event.currentTarget.value)}
              />
            </label>
            <label>
              {plainCopy("osd.lineage.notesField")}
              <textarea
                rows={2}
                value={notes}
                placeholder={plainCopy("osd.lineage.notesPh")}
                onInput={(event) => setNotes(event.currentTarget.value)}
              />
            </label>
            <button type="submit" disabled={!scoped || write.busy || !hasStructuredInput}>
              {plainCopy("osd.lineage.save")}
            </button>
          </form>
          <details class="osd-subtle-details">
            <summary>{plainCopy("osd.lineage.jsonTitle")}</summary>
            <form onSubmit={(event) => void lockJsonPlan(event)}>
              <label>
                {plainCopy("osd.lineage.jsonField")}
                <textarea
                  rows={4}
                  required
                  value={rawJson}
                  onInput={(event) => setRawJson(event.currentTarget.value)}
                  placeholder={'{"population": "", "primary_outcome": "", "model": ""}'}
                />
              </label>
              <button type="submit" disabled={!scoped || write.busy || !rawJson.trim()}>
                {plainCopy("osd.lineage.jsonSave")}
              </button>
            </form>
          </details>
          <Feedback busy={write.busy} error={write.error} />
        </details>
      </Section>
    </>
  );
}

function EnvironmentSummary({ files, selected }: { files: ArtifactRow[]; selected?: ArtifactRow }) {
  const [id, setId] = useState("");
  const artifact = files.find((row) => row.id === id) ?? selected ?? files[0];
  const version = artifact?.version_id ?? artifact?.latest_version_id;
  const environment = useRead<EnvRead>(async (signal) => {
    const query = version ? `?version=${encodeURIComponent(version)}` : "";
    try {
      const data = await api(`/artifacts/${encodeURIComponent(artifact!.id)}/environment${query}`, { signal }) as {
        source?: string; snapshot_id?: string; sha256?: string; kind?: string; environment_name?: string;
      };
      if (data?.source === "captured") {
        return {
          kind: "captured",
          environment_name: data.environment_name,
          env_kind: data.kind,
          sha256: data.sha256,
          snapshot_id: data.snapshot_id,
        };
      }
      return { kind: "missing" };
    } catch (error) {
      if (isMissingSnapshotError(error)) return { kind: "missing" };
      throw error;
    }
  }, artifact && version ? `${artifact.id}:${version}` : null);
  const snapshot = environment.data;

  return (
    <Section title={plainCopy("osd.env.section")}>
      <ul class="osd-list">
        {files.map((row) => (
          <li key={artifactTabKey(row)} class="osd-row-between">
            <button
              type="button"
              class="osd-anchor-link"
              onClick={() => {
                const key = artifactTabKey(row);
                if ((openTabs.value as ArtifactRow[]).some((tab) => artifactTabKey(tab) === key)) setActiveTab(key);
                else {
                  void openViewer(
                    row._exactVersion
                      ? row
                      : { ...row, latest_version_id: row.latest_version_id ?? row.version_id, version_id: undefined },
                  );
                }
              }}
            >
              {row.filename ?? row.id}
            </button>
            <CopyHash hash={row.checksum} />
          </li>
        ))}
      </ul>
      {!files.length && !selected && <p class="osd-muted">{plainCopy("osd.env.empty")}</p>}
      {!!files.length && (
        <label>
          {plainCopy("osd.env.viewLabel")}
          <select value={artifact?.id ?? ""} onChange={(event) => setId(event.currentTarget.value)}>
            {selected && !files.some((row) => row.id === selected.id) && (
              <option value={selected.id}>{selected.filename ?? selected.id}</option>
            )}
            {files.map((row) => (
              <option key={row.id} value={row.id}>
                {row.filename ?? row.id}
              </option>
            ))}
          </select>
        </label>
      )}
      <Feedback busy={environment.busy} error={environment.error} retry={environment.error ? environment.reload : undefined} />
      {snapshot?.kind === "captured" && (
        <dl class="osd-metrics">
          <div>
            <dt>{plainCopy("osd.env.runtime")}</dt>
            <dd>{snapshot.environment_name ?? snapshot.env_kind ?? plainCopy("osd.env.managed")}</dd>
          </div>
          <div>
            <dt>{plainCopy("osd.env.fingerprint")}</dt>
            <dd><CopyHash hash={snapshot.sha256 ?? snapshot.snapshot_id} /></dd>
          </div>
        </dl>
      )}
      {snapshot?.kind === "missing" && (
        <p class="osd-info-note">
          {plainCopy("osd.env.missingNote")}
        </p>
      )}
    </Section>
  );
}
