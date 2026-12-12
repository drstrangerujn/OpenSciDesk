import { SshRunbook, BioNemoPanel } from "../../features/osd/ComputeSettings";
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
    packages: ["numpy", "pandas", "scipy", "matplotlib", "seaborn", "statsmodels"],
  },
  {
    id: "singlecell",
    titleKey: "compute.pack.singlecell.title",
    descKey: "compute.pack.singlecell.desc",
    packages: ["scanpy", "anndata", "leidenalg", "igraph", "pydeseq2", "umap-learn"],
  },
  {
    id: "ml",
    titleKey: "compute.pack.ml.title",
    descKey: "compute.pack.ml.desc",
    packages: ["scikit-learn", "plotly", "networkx"],
  },
  {
    id: "chem",
    titleKey: "compute.pack.chem.title",
    descKey: "compute.pack.chem.desc",
    packages: ["rdkit", "biopython"],
  },
] as const;

function normalizePkgName(name: string): string {
  return name.trim().toLowerCase().replace(/[-_.]+/g, "-");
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
  const [jobKind, setJobKind] = useState("bash");
  const [jobCmd, setJobCmd] = useState("");
  const [jobBusy, setJobBusy] = useState(false);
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
      hint(
        r.ok
          ? t(
              "step.env.installed",
              asList(r.installed).join("、") +
                (r.restarted ? t("cust.compute.kernelRestarted") : ""),
            )
          : t(
              "toast.compute.installFailed",
              (asList(r.failed)[0] as { error?: string } | undefined)?.error ||
                t("toast.compute.installSeeLogs"),
            ),
      );
      if (r.ok) {
        dropEnvSnapshots();
        if (tag === "custom") setPkg("");
      }
      refreshCustTab("compute");
    } catch (e) {
      hint(t("toast.compute.installFailed", apiErrorText(e)), true);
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

        {summaryParts.length > 0 && (
          <div class="osd-local-summary">
            {summaryParts.map((part) => (
              <span key={part} class="osd-badge">{part}</span>
            ))}
          </div>
        )}

        <div class="osd-pack-grid">
          {PACKAGE_PRESETS.map((preset) => {
            const allInstalled = preset.packages.every((name) =>
              installedSet.has(normalizePkgName(name)),
            );
            const busy = installingTag === preset.id;
            return (
              <article key={preset.id} class="osd-pack-card">
                <header class="osd-row-between">
                  <strong>{plainCopy(preset.titleKey)}</strong>
                  {allInstalled && (
                    <span class="osd-badge" data-tone="verified">
                      {plainCopy("compute.local.installed")}
                    </span>
                  )}
                </header>
                <p class="osd-muted">{plainCopy(preset.descKey)}</p>
                <footer>
                  <button
                    type="button"
                    class="outline-btn small"
                    disabled={installingTag !== null}
                    onClick={() => void installPackages([...preset.packages], preset.id)}
                  >
                    {busy
                      ? plainCopy("compute.local.installing")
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
