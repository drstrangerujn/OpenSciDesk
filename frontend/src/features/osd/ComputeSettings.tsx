import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";
import { copyFailedText, copyText } from "../chrome/clipboard";
import { confirmAction, hint } from "../customize/host";
import {
  osd,
  type NimResult,
  type NimStatus,
  type Runbook,
  type Scheduler,
  type SshHost,
  type SshKeyInfo,
  type SshTestResult,
} from "./api";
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

function hostSpecsList(host: SshHost, probe?: SshTestResult): string[] {
  if (probe?.ok) {
    const list: string[] = [];
    if (probe.cpus && probe.cpus > 0) list.push(plainCopy("osd.compute.specCpus", probe.cpus));
    if (probe.mem_mb && probe.mem_mb > 0) {
      const gb = Math.round(probe.mem_mb / 1024);
      if (gb > 0) list.push(plainCopy("osd.compute.specMem", gb));
    }
    if (probe.gpus) list.push(probe.gpus);
    else if (probe.gpu_count && probe.gpu_count > 0) list.push(plainCopy("osd.compute.specGpus", probe.gpu_count));
    if (probe.os) list.push(probe.os);
    return list;
  }
  const fromBook = hostSpecsFromRunbook(host.runbook?.memory_md);
  if (host.gpus && !fromBook.some((item) => item.includes("GPU"))) {
    fromBook.push(host.gpus);
  }
  return fromBook;
}

type FieldKey = "alias" | "hostname" | "user" | "port";
const ALIAS_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const HOST_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$/;
const USER_PATTERN = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/;

function fieldError(field: FieldKey, value: string): string {
  const trimmed = value.trim();
  if (field === "alias") return ALIAS_PATTERN.test(trimmed) ? "" : plainCopy("osd.compute.aliasInvalid");
  if (field === "hostname") return HOST_PATTERN.test(trimmed) ? "" : plainCopy("osd.compute.hostInvalid");
  if (field === "user") return USER_PATTERN.test(trimmed) ? "" : plainCopy("osd.compute.userInvalid");
  const num = Number(trimmed);
  return /^[0-9]{1,5}$/.test(trimmed) && num >= 1 && num <= 65535 ? "" : plainCopy("osd.compute.portInvalid");
}

function formatTestError(probe: SshTestResult): string {
  const hintText = LANG === "en" ? (probe.hint_en || probe.hint_zh) : (probe.hint_zh || probe.hint_en);
  if (hintText && probe.error && hintText !== probe.error) {
    return `${hintText}\n${probe.error}`;
  }
  return hintText || probe.error || "";
}

function formatEndpoint(host: SshHost): string {
  const target = host.hostname || host.alias;
  const userPrefix = host.user ? `${host.user}@` : "";
  const portSuffix = host.port && host.port !== 22 ? `:${host.port}` : "";
  return `${userPrefix}${target}${portSuffix}`;
}

export function SshRunbook({ editable = true }: { editable?: boolean }) {
  const hosts = useRead(osd.compute.sshHosts);
  const rows = hosts.data?.hosts ?? [];
  const [selectedAlias, setSelectedAlias] = useState<string>();
  const [advancedAlias, setAdvancedAlias] = useState<string | null>(null);
  const [showAdd, setShowAdd] = useState(false);
  const [editingAlias, setEditingAlias] = useState<string | null>(null);

  const [aliasInput, setAliasInput] = useState("");
  const [hostInput, setHostInput] = useState("");
  const [userInput, setUserInput] = useState("");
  const [portInput, setPortInput] = useState("22");
  const [jumpInput, setJumpInput] = useState("");
  const [identityInput, setIdentityInput] = useState("");
  const [touched, setTouched] = useState<Partial<Record<FieldKey, boolean>>>({});
  const [submitted, setSubmitted] = useState(false);

  const aliasRef = useRef<HTMLInputElement>(null);
  const hostRef = useRef<HTMLInputElement>(null);
  const userRef = useRef<HTMLInputElement>(null);
  const portRef = useRef<HTMLInputElement>(null);

  const [keyInfo, setKeyInfo] = useState<SshKeyInfo | null>(null);
  const [keyBusy, setKeyBusy] = useState(false);
  const [keyError, setKeyError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const [addBusy, setAddBusy] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);
  const [addStatus, setAddStatus] = useState<string | null>(null);
  const [testingAlias, setTestingAlias] = useState<string | null>(null);
  const [removingAlias, setRemovingAlias] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, SshTestResult>>({});

  useEffect(() => {
    if (!showAdd) return;
    let cancelled = false;
    const customId = identityInput.trim();
    const fetchKey = () => {
      setKeyBusy(true);
      setKeyError(null);
      void osd.compute.sshKey(undefined, customId || undefined).then(
        (res) => {
          if (!cancelled) setKeyInfo(res);
        },
        (err) => {
          if (!cancelled) setKeyError(err instanceof Error ? err.message : String(err));
        },
      ).finally(() => {
        if (!cancelled) setKeyBusy(false);
      });
    };
    if (!customId) {
      fetchKey();
      return () => {
        cancelled = true;
      };
    }
    const timer = setTimeout(fetchKey, 250);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [showAdd, identityInput]);

  const activeSelected = selectedAlias ?? (rows[0] ? providerId(rows[0].alias) : hosts.data?.runbooks?.[0]?.provider ?? "");
  const activeRunbookHost = rows.find((row) => providerId(row.alias) === activeSelected);

  const resetAddForm = () => {
    setEditingAlias(null);
    setAliasInput("");
    setHostInput("");
    setUserInput("");
    setPortInput("22");
    setJumpInput("");
    setIdentityInput("");
    setTouched({});
    setSubmitted(false);
    setAddError(null);
    setAddStatus(null);
  };

  const startEditHost = (host: SshHost) => {
    setEditingAlias(host.alias);
    setAliasInput(host.alias);
    setHostInput(host.hostname ?? "");
    setUserInput(host.user ?? "ubuntu");
    setPortInput(String(host.port ?? 22));
    setJumpInput(host.proxy_jump ?? "");
    setIdentityInput(host.identity_file ?? "");
    setTouched({});
    setSubmitted(false);
    setAddError(null);
    setAddStatus(null);
    setShowAdd(true);
  };

  const handleCopy = async (tag: string, value: string | null | undefined) => {
    if (!value) return;
    if (await copyText(value)) {
      setCopiedId(tag);
      setTimeout(() => setCopiedId((prev) => (prev === tag ? null : prev)), 1800);
    } else {
      hint(copyFailedText(), true);
    }
  };

  const handleGenerateKey = async () => {
    setKeyBusy(true);
    setKeyError(null);
    try {
      const created = await osd.compute.createSshKey();
      setKeyInfo(created);
    } catch (err) {
      setKeyError(err instanceof Error ? err.message : String(err));
    } finally {
      setKeyBusy(false);
    }
  };

  const errors: Record<FieldKey, string> = {
    alias: fieldError("alias", aliasInput),
    hostname: fieldError("hostname", hostInput),
    user: fieldError("user", userInput),
    port: fieldError("port", portInput),
  };
  const showFieldError = (key: FieldKey) => Boolean((touched[key] || submitted) && errors[key]);

  const submitServer = async (withTest: boolean) => {
    setSubmitted(true);
    setAddError(null);
    setAddStatus(null);
    const ordered: [FieldKey, HTMLInputElement | null][] = [
      ["alias", aliasRef.current],
      ["hostname", hostRef.current],
      ["user", userRef.current],
      ["port", portRef.current],
    ];
    const firstInvalid = ordered.find(([key]) => Boolean(errors[key]));
    if (firstInvalid) {
      firstInvalid[1]?.focus();
      return;
    }

    setAddBusy(true);
    try {
      const res = await osd.compute.addSshHost({
        alias: aliasInput.trim(),
        hostname: hostInput.trim(),
        user: userInput.trim(),
        port: Number(portInput.trim()),
        proxy_jump: jumpInput.trim() || undefined,
        identity_file: identityInput.trim() || undefined,
        test: withTest,
      });
      if (res.test) {
        const test = res.test;
        setTestResults((prev) => ({ ...prev, [test.alias]: test }));
        if (!test.ok) {
          setAddError(formatTestError(test));
          hosts.reload();
          return;
        }
        const gb = test.mem_mb ? Math.round(test.mem_mb / 1024) : 0;
        const gpuNote = test.gpus ? ` · ${test.gpus}` : "";
        setAddStatus(plainCopy("osd.compute.testOk", test.cpus ?? "?", gb || "?", gpuNote));
      }
      resetAddForm();
      setShowAdd(false);
      hosts.reload();
    } catch (err) {
      setAddError(err instanceof Error ? err.message : String(err));
    } finally {
      setAddBusy(false);
    }
  };

  const handleTestExisting = async (alias: string) => {
    setTestingAlias(alias);
    try {
      const res = await osd.compute.testSshHost(alias);
      setTestResults((prev) => ({ ...prev, [alias]: res }));
      hosts.reload();
    } catch (err) {
      setTestResults((prev) => ({
        ...prev,
        [alias]: { ok: false, alias, error: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setTestingAlias(null);
    }
  };

  const handleRemove = async (alias: string) => {
    if (!confirmAction(plainCopy("compute.remote.confirmRemove", alias))) return;
    setRemovingAlias(alias);
    try {
      await osd.compute.deleteSshHost(alias);
      setAdvancedAlias((prev) => (prev === alias ? null : prev));
      setTestResults((prev) => {
        const next = { ...prev };
        delete next[alias];
        return next;
      });
      hosts.reload();
    } catch (err) {
      hint(err instanceof Error ? err.message : String(err), true);
    } finally {
      setRemovingAlias(null);
    }
  };

  if (!editable) {
    return (
      <Section title={plainCopy("osd.compute.sshSection")}>
        <Feedback busy={hosts.busy} error={hosts.error} retry={hosts.error ? hosts.reload : undefined} />
        <div class="osd-host-grid">
          {rows.map((host) => {
            const id = providerId(host.alias);
            const selected = id === activeSelected;
            const specs = hostSpecsList(host, testResults[host.alias]);
            return (
              <button
                key={host.alias}
                type="button"
                class="osd-host-card"
                aria-pressed={selected}
                onClick={() => setSelectedAlias(id)}
              >
                <div class="osd-row-between">
                  <strong>{host.alias}</strong>
                  {hostNeedsBadge(host.status) && <span class="osd-badge" data-tone="candidate">{host.status}</span>}
                </div>
                <small class="osd-muted">{formatEndpoint(host)}</small>
                {(specs.length > 0 || host.runbook) && (
                  <small class="osd-host-specs">
                    {[...specs, host.runbook ? schedulerLabel(host.runbook.scheduler) : ""].filter(Boolean).join(" · ")}
                  </small>
                )}
              </button>
            );
          })}
        </div>
        {hosts.data && !rows.length && <p class="osd-muted">{plainCopy("osd.compute.noHosts")}</p>}
        {activeSelected && <RunbookPanel key={activeSelected} provider={providerId(activeSelected)} editable={false} initial={activeRunbookHost?.runbook} />}
      </Section>
    );
  }

  return (
    <Section id="osd-ssh-runbook" title={plainCopy("osd.compute.sshSection")}>
      <div class="osd-row-between">
        <p class="osd-muted">{plainCopy("osd.compute.sshIntro")}</p>
        <button
          type="button"
          class="solid-btn small"
          aria-expanded={showAdd ? "true" : "false"}
          aria-controls="osd-ssh-add-panel"
          onClick={() => {
            if (showAdd) {
              resetAddForm();
              setShowAdd(false);
            } else {
              resetAddForm();
              setShowAdd(true);
            }
          }}
        >
          {showAdd ? plainCopy("osd.compute.cancel") : plainCopy("osd.compute.addServer")}
        </button>
      </div>

      <Feedback busy={hosts.busy && !rows.length} error={hosts.error} retry={hosts.error ? hosts.reload : undefined} />

      {showAdd && (
        <div id="osd-ssh-add-panel" class="osd-card osd-server-form-card">
          <h4 id="osd-ssh-add-title">
            {editingAlias ? plainCopy("osd.compute.editServerTitle") : plainCopy("osd.compute.addServerTitle")}
          </h4>
          <form
            aria-labelledby="osd-ssh-add-title"
            class="osd-server-form"
            noValidate
            onSubmit={(event) => {
              event.preventDefault();
              void submitServer(true);
            }}
          >
            <div class="osd-columns">
              <div class="osd-field">
                <label htmlFor="osd-ssh-alias">
                  {plainCopy("osd.compute.aliasField")} <span aria-hidden="true">*</span>
                </label>
                <span id="osd-ssh-alias-hint" class="osd-field-hint">{plainCopy("osd.compute.aliasHint")}</span>
                <input
                  ref={aliasRef}
                  id="osd-ssh-alias"
                  name="alias"
                  type="text"
                  required
                  readOnly={editingAlias !== null}
                  autocorrect="off"
                  autocapitalize="none"
                  spellcheck={false}
                  placeholder="lab-gpu"
                  value={aliasInput}
                  class={showFieldError("alias") ? "osd-field-invalid" : undefined}
                  aria-invalid={showFieldError("alias") ? "true" : "false"}
                  aria-describedby={showFieldError("alias") ? "osd-ssh-alias-hint osd-ssh-alias-err" : "osd-ssh-alias-hint"}
                  onInput={(event) => {
                    setAliasInput(event.currentTarget.value);
                    setAddError(null);
                  }}
                  onBlur={() => setTouched((prev) => ({ ...prev, alias: true }))}
                />
                {showFieldError("alias") && (
                  <div id="osd-ssh-alias-err" class="osd-field-error">
                    <span aria-hidden="true">!</span> {errors.alias}
                  </div>
                )}
              </div>

              <div class="osd-field">
                <label htmlFor="osd-ssh-hostname">
                  {plainCopy("osd.compute.hostField")} <span aria-hidden="true">*</span>
                </label>
                <input
                  ref={hostRef}
                  id="osd-ssh-hostname"
                  name="hostname"
                  type="text"
                  required
                  autocorrect="off"
                  autocapitalize="none"
                  spellcheck={false}
                  placeholder="192.168.1.50"
                  value={hostInput}
                  class={showFieldError("hostname") ? "osd-field-invalid" : undefined}
                  aria-invalid={showFieldError("hostname") ? "true" : "false"}
                  aria-describedby={showFieldError("hostname") ? "osd-ssh-host-err" : undefined}
                  onInput={(event) => {
                    setHostInput(event.currentTarget.value);
                    setAddError(null);
                  }}
                  onBlur={() => setTouched((prev) => ({ ...prev, hostname: true }))}
                />
                {showFieldError("hostname") && (
                  <div id="osd-ssh-host-err" class="osd-field-error">
                    <span aria-hidden="true">!</span> {errors.hostname}
                  </div>
                )}
              </div>

              <div class="osd-field">
                <label htmlFor="osd-ssh-user">
                  {plainCopy("osd.compute.userField")} <span aria-hidden="true">*</span>
                </label>
                <input
                  ref={userRef}
                  id="osd-ssh-user"
                  name="user"
                  type="text"
                  required
                  autocomplete="username"
                  autocorrect="off"
                  autocapitalize="none"
                  spellcheck={false}
                  placeholder="ubuntu"
                  value={userInput}
                  class={showFieldError("user") ? "osd-field-invalid" : undefined}
                  aria-invalid={showFieldError("user") ? "true" : "false"}
                  aria-describedby={showFieldError("user") ? "osd-ssh-user-err" : undefined}
                  onInput={(event) => {
                    setUserInput(event.currentTarget.value);
                    setAddError(null);
                  }}
                  onBlur={() => setTouched((prev) => ({ ...prev, user: true }))}
                />
                {showFieldError("user") && (
                  <div id="osd-ssh-user-err" class="osd-field-error">
                    <span aria-hidden="true">!</span> {errors.user}
                  </div>
                )}
              </div>

              <div class="osd-field">
                <label htmlFor="osd-ssh-port">
                  {plainCopy("osd.compute.portField")} <span aria-hidden="true">*</span>
                </label>
                <input
                  ref={portRef}
                  id="osd-ssh-port"
                  name="port"
                  type="text"
                  inputMode="numeric"
                  pattern="[0-9]{1,5}"
                  required
                  value={portInput}
                  class={showFieldError("port") ? "osd-field-invalid" : undefined}
                  aria-invalid={showFieldError("port") ? "true" : "false"}
                  aria-describedby={showFieldError("port") ? "osd-ssh-port-err" : undefined}
                  onInput={(event) => setPortInput(event.currentTarget.value)}
                  onBlur={() => setTouched((prev) => ({ ...prev, port: true }))}
                />
                {showFieldError("port") && (
                  <div id="osd-ssh-port-err" class="osd-field-error">
                    <span aria-hidden="true">!</span> {errors.port}
                  </div>
                )}
              </div>
            </div>

            <details class="osd-server-details">
              <summary>{plainCopy("osd.compute.advancedNet")}</summary>
              <div class="osd-columns">
                <div class="osd-field">
                  <label htmlFor="osd-ssh-jump">{plainCopy("osd.compute.jumpField")}</label>
                  <input
                    id="osd-ssh-jump"
                    name="proxy_jump"
                    type="text"
                    autocorrect="off"
                    autocapitalize="none"
                    spellcheck={false}
                    placeholder="bastion.example"
                    value={jumpInput}
                    onInput={(event) => setJumpInput(event.currentTarget.value)}
                  />
                </div>
                <div class="osd-field">
                  <label htmlFor="osd-ssh-identity">{plainCopy("osd.compute.identityField")}</label>
                  <input
                    id="osd-ssh-identity"
                    name="identity_file"
                    type="text"
                    autocorrect="off"
                    autocapitalize="none"
                    spellcheck={false}
                    placeholder="~/.ssh/id_ed25519"
                    value={identityInput}
                    onInput={(event) => setIdentityInput(event.currentTarget.value)}
                  />
                </div>
              </div>
            </details>

            <div class="osd-key-box">
              <div class="osd-row-between">
                <strong>{plainCopy("osd.compute.keyStepTitle")}</strong>
                {keyInfo?.has_key ? (
                  <div class="osd-actions">
                    <button
                      type="button"
                      class="outline-btn small"
                      onClick={() => void handleCopy("cmd", keyInfo.install_command)}
                    >
                      {plainCopy("osd.compute.copyInstallCmd")}
                    </button>
                    <button
                      type="button"
                      class="outline-btn small"
                      onClick={() => void handleCopy("pub", keyInfo.public_key)}
                    >
                      {plainCopy("osd.compute.copyPubKey")}
                    </button>
                  </div>
                ) : keyInfo?.missing_public_key ? null : (
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={keyBusy}
                    onClick={() => void handleGenerateKey()}
                  >
                    {plainCopy("osd.compute.generateKey")}
                  </button>
                )}
              </div>

              {keyError && <p class="osd-field-error" role="alert">{keyError}</p>}
              {!keyError && !keyInfo?.has_key && !keyBusy && keyInfo?.missing_public_key && (
                <p class="osd-muted">
                  {plainCopy("osd.compute.customKeyMissingPub", keyInfo.custom_identity_file ?? identityInput.trim())}
                </p>
              )}
              {!keyError && !keyInfo?.has_key && !keyBusy && !keyInfo?.missing_public_key && (
                <p class="osd-muted">{plainCopy("osd.compute.sshKeyMissing")}</p>
              )}
              {keyInfo?.has_key && (
                <>
                  <p class="osd-muted">{plainCopy("osd.compute.keyReady")}</p>
                  <pre class="osd-data osd-key-cmd">{keyInfo.install_command}</pre>
                </>
              )}
              {copiedId && (
                <span class="osd-muted" role="status" aria-live="polite">
                  {plainCopy("osd.compute.copiedStatus")}
                </span>
              )}
            </div>

            {addError && (
              <div class="osd-warning osd-preline" role="alert">
                {addError}
              </div>
            )}
            {addStatus && (
              <div class="osd-muted" role="status">
                {addStatus}
              </div>
            )}

            <div class="osd-actions">
              <button type="submit" class="osd-primary" disabled={addBusy}>
                {addBusy ? plainCopy("osd.compute.testing") : plainCopy("osd.compute.saveAndTest")}
              </button>
              <button
                type="button"
                class="outline-btn small"
                disabled={addBusy}
                onClick={() => void submitServer(false)}
              >
                {plainCopy("osd.compute.saveOnly")}
              </button>
              <button
                type="button"
                class="outline-btn small"
                disabled={addBusy}
                onClick={() => {
                  resetAddForm();
                  setShowAdd(false);
                }}
              >
                {plainCopy("osd.compute.cancel")}
              </button>
            </div>
          </form>
        </div>
      )}

      {hosts.data && !rows.length && !showAdd && (
        <article class="osd-server-card is-empty">
          <p class="osd-muted">{plainCopy("osd.compute.noHostsEmpty")}</p>
          <footer>
            <button
              type="button"
              class="outline-btn small"
              onClick={() => setShowAdd(true)}
            >
              {plainCopy("osd.compute.addServer")}
            </button>
          </footer>
        </article>
      )}

      {rows.length > 0 && (
        <div class="osd-server-grid">
          {rows.map((host) => {
            const probe = testResults[host.alias];
            const specs = hostSpecsList(host, probe);
            const advOpen = advancedAlias === host.alias;
            const badgeTone = probe
              ? (probe.ok ? "verified" : "candidate")
              : host.registered
                ? "verified"
                : undefined;
            const badgeLabel = probe
              ? (probe.ok ? `● ${plainCopy("osd.compute.statusConnected")}` : `! ${plainCopy("osd.compute.statusFailed")}`)
              : host.managed
                ? (host.registered ? `● ${plainCopy("osd.compute.statusManaged")}` : plainCopy("osd.compute.statusManaged"))
                : plainCopy("osd.compute.statusManual");

            return (
              <article key={host.alias} class="osd-server-card">
                <header class="osd-server-head">
                  <strong>{host.alias}</strong>
                  <span class="osd-badge" data-tone={badgeTone}>{badgeLabel}</span>
                </header>
                <div class="osd-server-meta">
                  <code class="osd-server-endpoint">{formatEndpoint(host)}</code>
                  {specs.length > 0 && (
                    <div class="osd-server-specs">
                      {specs.map((spec) => (
                        <span key={spec} class="osd-badge">{spec}</span>
                      ))}
                    </div>
                  )}
                  {probe && !probe.ok && (
                    <p class="osd-field-error osd-preline" role="alert">
                      {formatTestError(probe)}
                    </p>
                  )}
                </div>
                <footer class="osd-server-actions">
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={testingAlias === host.alias || removingAlias === host.alias}
                    onClick={() => void handleTestExisting(host.alias)}
                  >
                    {testingAlias === host.alias ? plainCopy("osd.compute.testing") : plainCopy("osd.compute.testBtn")}
                  </button>
                  {host.managed && (
                    <button
                      type="button"
                      class="outline-btn small"
                      disabled={testingAlias === host.alias || removingAlias === host.alias}
                      onClick={() => startEditHost(host)}
                    >
                      {plainCopy("osd.compute.editBtn")}
                    </button>
                  )}
                  <button
                    type="button"
                    class="outline-btn small"
                    aria-expanded={advOpen ? "true" : "false"}
                    onClick={() => setAdvancedAlias((prev) => (prev === host.alias ? null : host.alias))}
                  >
                    {plainCopy("osd.compute.advancedBtn")}
                  </button>
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={removingAlias === host.alias}
                    onClick={() => void handleRemove(host.alias)}
                  >
                    {plainCopy("osd.compute.removeBtn")}
                  </button>
                </footer>
                {advOpen && (
                  <div class="osd-server-advanced">
                    <RunbookPanel
                      key={host.alias}
                      provider={providerId(host.alias)}
                      editable
                      initial={host.runbook}
                    />
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </Section>
  );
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
      <label>{plainCopy("osd.compute.memoryLabel")}<textarea rows={4} value={memory} onInput={(event) => setMemory(event.currentTarget.value)} /></label>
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
      <button type="submit" disabled={save.busy}>{plainCopy("osd.compute.saveHost")}</button>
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
      <button type="submit" disabled={save.busy || !key.trim()}>{plainCopy("osd.compute.saveKey")}</button>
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
        <button type="submit" class="osd-primary" disabled={!name || !input.trim() || run.busy || !!pending}>{plainCopy("osd.compute.runTask")}</button>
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
