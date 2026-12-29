import { SshRunbook, BioNemoPanel } from "../../features/osd/ComputeSettings";
import { osd } from "../../features/osd/api";
import { SshBootstrapWizard } from "../../features/osd/SshBootstrapWizard";
import { plainCopy } from "../../features/osd/plain-copy";
import { useEffect, useRef, useState } from "preact/hooks";
import { t } from "../../i18n";
import { api, apiErrorText } from "../../features/customize/api";
import { refreshCustTab } from "../../features/customize/actions";
import { nestedEditor } from "../../features/customize/state";
import { asList, asString, dropEnvSnapshots, hint } from "../../features/customize/host";
import { currentId } from "../../stores/session";
import { standardProfileReadiness } from "../../stores/customize";
import { _jobPoll } from "../../stores/ui";
import type { StandardReadiness } from "../../features/customize/environment";
import { refreshEnvironmentStatus } from "../../features/send/environment";
import { clearLeaseTimeout, scheduleTimeout } from "../../features/customize/timers";
import { useAlive, useTimerLease } from "./use-timer-lease";
import { useTabRead } from "./hooks";
import { markCustomizeLoaded } from "../../features/customize/load";
import { EnvironmentCard } from "../onboarding/ReadinessPanel";
import { Hdr } from "./ui";

const PACKAGE_PRESETS = [
  {
    id: "stats",
    titleKey: "compute.pack.stats.title",
    descKey: "compute.pack.stats.desc",
    sizeKey: "compute.pack.stats.size",
    packages: ["numpy", "pandas", "scipy", "matplotlib", "seaborn", "statsmodels"],
    checkNames: ["numpy", "pandas", "scipy", "matplotlib", "seaborn", "statsmodels"],
  },
  {
    id: "singlecell",
    titleKey: "compute.pack.singlecell.title",
    descKey: "compute.pack.singlecell.desc",
    sizeKey: "compute.pack.singlecell.size",
    packages: ["scanpy[harmony]==1.11.5", "anndata", "leidenalg", "igraph", "pydeseq2==0.5.4", "umap-learn"],
    checkNames: ["scanpy", "anndata", "leidenalg", "igraph", "pydeseq2", "umap-learn"],
  },
  {
    id: "ml",
    titleKey: "compute.pack.ml.title",
    descKey: "compute.pack.ml.desc",
    sizeKey: "compute.pack.ml.size",
    packages: ["scikit-learn", "plotly", "networkx"],
    checkNames: ["scikit-learn", "plotly", "networkx"],
  },
  {
    id: "chem",
    titleKey: "compute.pack.chem.title",
    descKey: "compute.pack.chem.desc",
    sizeKey: "compute.pack.chem.size",
    packages: ["rdkit", "biopython"],
    checkNames: ["rdkit", "biopython"],
  },
] as const;

function normalizePkgName(name: string): string {
  const base = name.trim().split(/[<>=!~;\[]/, 1)[0] ?? "";
  return base.toLowerCase().replace(/[-_.]+/g, "-");
}

export function ComputeTab({ expert = true }: { expert?: boolean } = {}) {
  const alive = useAlive();
  const lease = useTimerLease();
  const [err, setErr] = useState<string | null>(null);
  const [gpu, setGpu] = useState<Record<string, unknown>>({ available: false });
  const [host, setHost] = useState<Record<string, unknown>>({});
  const [envs, setEnvs] = useState<Record<string, unknown>[]>([]);
  const [jobs, setJobs] = useState<Record<string, unknown>[]>([]);
  const [pkg, setPkg] = useState("");
  const [installingTag, setInstallingTag] = useState<string | null>(null);
  const [packErrors, setPackErrors] = useState<Record<string, string>>({});
  const [jobKind, setJobKind] = useState("bash");
  const [jobCmd, setJobCmd] = useState("");
  const [jobBusy, setJobBusy] = useState(false);
  const [wizardOpen, setWizardOpen] = useState(false);
  const mountedExpertRef = useRef(expert);

  // One poll chain: each read supersedes the one before it and owns the next
  // tick. Submit and Cancel read too, and every read used to arm a timer of
  // its own, so N chains polled at once and answered out of order.
  const jobPoll = useRef<{ seq: number; timer: ReturnType<typeof setTimeout> | 0 }>({
    seq: 0,
    timer: 0,
  });

  const loadJobs = async () => {
    const poll = jobPoll.current;
    const seq = ++poll.seq;
    clearLeaseTimeout(lease, poll.timer);
    poll.timer = 0;
    let d: Record<string, unknown>;
    try {
      d = await api("/compute/jobs");
    } catch {
      d = { jobs: [] };
    }
    if (!alive() || seq !== poll.seq) return;
    const list = asList(d.jobs) as Record<string, unknown>[];
    setJobs(list);
    const anyRunning = list.some(
      (j) => j.status === "running" || j.status === "queued",
    );
    if (anyRunning) {
      poll.timer = scheduleTimeout(
        lease,
        () => {
          poll.timer = 0;
          void loadJobs();
        },
        1500,
      );
      _jobPoll.value = poll.timer;
    }
  };

  useTabRead(
    "compute",
    async (current) => {
      const [g, env, h] = await Promise.all([
        api("/compute/gpu").catch(() => ({ available: false })),
        refreshEnvironmentStatus().then(
          (status) => (status as Record<string, unknown> | null) || { environments: [] },
        ),
        api("/compute/local/hostinfo").catch(() => ({})),
      ]);
      if (!current()) return;
      setGpu(g);
      setHost(h);
      setEnvs(asList(env && env.environments) as Record<string, unknown>[]);
      markCustomizeLoaded();
      if (current() && expert) await loadJobs();
    },
    setErr,
  );

  useEffect(() => {
    if (expert && !mountedExpertRef.current) {
      mountedExpertRef.current = true;
      void loadJobs();
    } else if (!expert) {
      mountedExpertRef.current = false;
    }
  }, [expert]);

  useEffect(
    () => () => {
      _jobPoll.value = null;
    },
    [],
  );

  if (err) return <div>{err}</div>;

  const readiness = standardProfileReadiness.value as StandardReadiness | null;
  const installedSet = new Set<string>();
  for (const env of envs) {
    for (const rawPkg of asList(env.packages)) {
      const item = rawPkg as Record<string, unknown>;
      if (item.installed && item.name) {
        installedSet.add(normalizePkgName(String(item.name)));
      }
    }
  }

  const installPackages = async (pkgs: string[], tag: string) => {
    if (!pkgs.length || installingTag) return;
    setInstallingTag(tag);
    setPackErrors((prev) => {
      if (!(tag in prev)) return prev;
      const next = { ...prev };
      delete next[tag];
      return next;
    });
    try {
      const r = currentId.value
        ? await api(`/frames/${currentId.value}/kernel/install`, {
            method: "POST",
            body: JSON.stringify({ packages: pkgs, restart: true }),
          })
        : await api(`/kernel/install`, {
            method: "POST",
            body: JSON.stringify({ packages: pkgs }),
          });
      if (!r.ok) {
        const failDetail =
          (asList(r.failed)[0] as { error?: string } | undefined)?.error ||
          asString(r.error) ||
          t("toast.compute.installSeeLogs");
        const msg = t("toast.compute.installFailed", failDetail);
        hint(msg, true);
        setPackErrors((prev) => ({ ...prev, [tag]: msg }));
      } else if (r.restart_error) {
        const restartMsg = plainCopy("compute.local.restartFailed", String(r.restart_error));
        hint(restartMsg, true);
        setPackErrors((prev) => ({ ...prev, [tag]: restartMsg }));
        dropEnvSnapshots();
        if (tag === "custom") setPkg("");
      } else {
        hint(
          t(
            "step.env.installed",
            asList(r.installed).join("、") +
              (r.restarted ? t("cust.compute.kernelRestarted") : ""),
          ),
        );
        dropEnvSnapshots();
        if (tag === "custom") setPkg("");
      }
      refreshCustTab("compute");
    } catch (e) {
      const msg = t("toast.compute.installFailed", apiErrorText(e));
      hint(msg, true);
      setPackErrors((prev) => ({ ...prev, [tag]: msg }));
    } finally {
      setInstallingTag(null);
    }
  };

  const pythonVer = host.python ? `Python ${asString(host.python)}` : "";
  const cpuText = host.cpu_count ? `${asString(host.cpu_count)} CPU` : "";
  const ramText = host.ram_gb ? `${asString(host.ram_gb)} GB RAM` : "";
  const gpuText = gpu.available
    ? asString(gpu.gpu_name) || t("cust.compute.gpuAvailable")
    : plainCopy("compute.gpuUnavailable");
  const summaryParts = [pythonVer, cpuText, ramText, gpuText].filter(Boolean);

  return (
    <div>
      <Hdr title={plainCopy("compute.title")} sub={plainCopy("compute.desc")} />

      <SshRunbook />

      <details
        class="osd-section"
        onToggle={(event) => setWizardOpen((event.currentTarget as HTMLDetailsElement).open)}
      >
        <summary>零基础配置远程服务器 / 国内镜像科研环境向导</summary>
        {wizardOpen ? (
          <SshBootstrapWizard
            onDeploy={(input) => osd.computeExtra.sshBootstrap(input)}
            onProbe={(alias) => osd.computeExtra.sshProbe(alias)}
            loadCatalog={() => osd.computeExtra.envPresets()}
            onInstallPreset={async (presetId, mirror, includeR) => {
              const plan = await osd.computeExtra.envPresetPlan({
                preset_id: presetId,
                mirror,
                include_r: includeR,
              });
              const count = Array.isArray(plan.steps) ? plan.steps.length : 0;
              hint(`已生成 ${presetId}（${mirror}）安装方案，共 ${count} 步`);
              return plan;
            }}
          />
        ) : null}
      </details>

      <section id="osd-local-packages" class="osd-section">
        <div class="osd-row-between">
          <h3>{plainCopy("compute.local.title")}</h3>
          {readiness && readiness.enabled && (
            <button
              type="button"
              class="outline-btn small"
              onClick={() => refreshCustTab("compute")}
            >
              {plainCopy("compute.readiness.refresh")}
            </button>
          )}
        </div>
        <p class="osd-muted">{plainCopy("compute.local.desc")}</p>
        {currentId.value && (
          <p class="osd-muted">{plainCopy("compute.local.restartWarn")}</p>
        )}

        {summaryParts.length > 0 && (
          <div class="osd-local-summary">
            {summaryParts.map((part) => (
              <span key={part} class="osd-badge">{part}</span>
            ))}
          </div>
        )}

        <div class="osd-pack-grid">
          {PACKAGE_PRESETS.map((preset) => {
            const allInstalled = preset.checkNames.every((name) =>
              installedSet.has(normalizePkgName(name)),
            );
            const busy = installingTag === preset.id;
            const packErr = packErrors[preset.id];
            return (
              <article key={preset.id} class="osd-pack-card">
                <header class="osd-row-between">
                  <strong>{plainCopy(preset.titleKey)}</strong>
                  <div class="osd-pack-badges">
                    <span class="osd-badge">{plainCopy(preset.sizeKey)}</span>
                    {allInstalled && (
                      <span class="osd-badge" data-tone="verified">
                        {plainCopy("compute.local.installed")}
                      </span>
                    )}
                  </div>
                </header>
                <p class="osd-muted">{plainCopy(preset.descKey)}</p>
                {packErr && (
                  <p class="osd-field-error osd-preline" role="alert">
                    {packErr}
                  </p>
                )}
                <footer>
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={installingTag !== null}
                    onClick={() => void installPackages([...preset.packages], preset.id)}
                  >
                    {busy
                      ? plainCopy("compute.local.installing")
                      : packErr
                        ? plainCopy("compute.local.retryPack")
                        : allInstalled
                          ? plainCopy("compute.local.installed")
                          : plainCopy("compute.local.installPack")}
                  </button>
                </footer>
              </article>
            );
          })}
        </div>

        <form
          class="osd-local-custom"
          onSubmit={(event) => {
            event.preventDefault();
            const pkgs = pkg.trim().split(/\s+/).filter(Boolean);
            if (!pkgs.length) return;
            void installPackages(pkgs, "custom");
          }}
        >
          <label htmlFor="osd-custom-pkg-input">{plainCopy("compute.local.customLabel")}</label>
          <div class="osd-actions">
            <input
              id="osd-custom-pkg-input"
              name="packages"
              class="cust-input"
              placeholder={t("cust.compute.installPlaceholder") || plainCopy("compute.local.customPlaceholder")}
              value={pkg}
              onInput={(e) => setPkg((e.target as HTMLInputElement).value)}
            />
            <button
              type="submit"
              class="outline-btn small"
              disabled={installingTag !== null}
            >
              {installingTag === "custom" ? t("cust.compute.installingBtn") : t("cust.compute.installBtn")}
            </button>
          </div>
          {packErrors.custom && (
            <p class="osd-field-error osd-preline" role="alert">
              {packErrors.custom}
            </p>
          )}
        </form>

        {readiness && readiness.enabled && readiness.state !== "ready" ? (
          <EnvironmentCard readiness={readiness} />
        ) : null}
      </section>

      {expert && (
        <>
          <BioNemoPanel settings />
          <Hdr title={plainCopy("compute.jobs.title")} sub={t("cust.jobs.desc")} />
          <div class="cust-row">
            <div class="info">
              <div class="nm">{t("cust.jobs.submitName")}</div>
              <div class="job-submit">
                <select
                  class="cust-input"
                  style={{ flex: "0 0 92px" }}
                  value={jobKind}
                  onChange={(e) => setJobKind((e.target as HTMLSelectElement).value)}
                >
                  <option value="bash">bash</option>
                  <option value="python">python</option>
                </select>
                <input
                  class="cust-input"
                  placeholder={t("cust.jobs.cmdPlaceholder")}
                  value={jobCmd}
                  onInput={(e) => setJobCmd((e.target as HTMLInputElement).value)}
                />
                <button
                  type="button"
                  class="solid-btn small"
                  disabled={jobBusy}
                  onClick={async () => {
                    const command = jobCmd.trim();
                    if (!command) return;
                    setJobBusy(true);
                    try {
                      await api("/compute/jobs", {
                        method: "POST",
                        body: JSON.stringify({ command, kind: jobKind }),
                      });
                      setJobCmd("");
                      await loadJobs();
                    } catch (e) {
                      hint(t("toast.submitFailed", apiErrorText(e)), true);
                    }
                    setJobBusy(false);
                  }}
                >
                  {t("cust.jobs.runBtn")}
                </button>
              </div>
            </div>
          </div>
          <div class="job-list">
            {!jobs.length ? (
              <div class="dock-empty">{t("cust.jobs.empty")}</div>
            ) : (
              jobs.map((j) => (
                <div class="cust-row" key={asString(j.id)}>
                  <div class="info">
                    <div class="nm">
                      <span class={"job-badge " + asString(j.status)}>{asString(j.status)}</span>{" "}
                      <span class="job-cmd">
                        {(asString(j.kind) + "  " + asString(j.command)).slice(0, 80)}
                      </span>
                    </div>
                    <div class="ds">
                      {(j.duration_s != null ? j.duration_s + "s" : "") +
                        (j.exit_code != null ? " · exit " + j.exit_code : "") +
                        (j.truncated
                          ? " " + t("cust.jobs.dropped", (j.dropped_bytes || 0).toLocaleString())
                          : "")}
                    </div>
                  </div>
                  <button
                    type="button"
                    class="outline-btn small"
                    onClick={() => {
                      nestedEditor.value = { kind: "job", id: asString(j.id) };
                    }}
                  >
                    {t("cust.jobs.viewOutput")}
                  </button>
                  {j.status === "running" || j.status === "queued" ? (
                    <button
                      type="button"
                      class="outline-btn small"
                      onClick={async () => {
                        try {
                          await api(`/compute/jobs/${j.id}/cancel`, { method: "POST" });
                        } catch (e) {
                          hint(t("toast.failed", apiErrorText(e)), true);
                        }
                        await loadJobs();
                      }}
                    >
                      {t("common.cancel")}
                    </button>
                  ) : null}
                </div>
              ))
            )}
          </div>
        </>
      )}
    </div>
  );
}
