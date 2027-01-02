import { SshRunbook, BioNemoPanel } from "../../features/osd/ComputeSettings";
import { osd } from "../../features/osd/api";
import { SshBootstrapWizard } from "../../features/osd/SshBootstrapWizard";
import { plainCopy } from "../../features/osd/plain-copy";
import { useState } from "preact/hooks";
import { LANG, t } from "../../i18n";
import { api } from "../../features/customize/api";
import { refreshCustTab } from "../../features/customize/actions";
import { asList, asString, hint } from "../../features/customize/host";
import { standardProfileReadiness } from "../../stores/customize";
import type { StandardReadiness } from "../../features/customize/environment";
import { refreshEnvironmentStatus } from "../../features/send/environment";
import { useTabRead } from "./hooks";
import { markCustomizeLoaded } from "../../features/customize/load";
import { EnvironmentCard } from "../onboarding/ReadinessPanel";
import { Hdr, Note } from "./ui";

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

type LocalHostPayload = {
  python_version?: string;
  cpu?: { cores?: number };
  memory?: { total_gb?: number | null };
  gpu?: { available?: boolean; name?: string | null };
};

export function ComputeTab({ expert = true }: { expert?: boolean } = {}) {
  const [err, setErr] = useState<string | null>(null);
  const [host, setHost] = useState<LocalHostPayload>({});
  const [envs, setEnvs] = useState<Record<string, unknown>[]>([]);
  const [wizardOpen, setWizardOpen] = useState(false);

  useTabRead(
    "compute",
    async (current) => {
      const [h, env] = await Promise.all([
        api("/osd/compute/local-host").catch(() => ({} as LocalHostPayload)),
        refreshEnvironmentStatus().then(
          (status) => (status as Record<string, unknown> | null) || { environments: [] },
        ),
      ]);
      if (!current()) return;
      setHost((h && typeof h === "object" ? h : {}) as LocalHostPayload);
      setEnvs(asList(env && env.environments) as Record<string, unknown>[]);
      markCustomizeLoaded();
    },
    setErr,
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

  const pythonVer = host.python_version ? `Python ${asString(host.python_version)}` : "";
  const cpuText = typeof host.cpu?.cores === "number" ? `${host.cpu.cores} CPU` : "";
  const ramText = typeof host.memory?.total_gb === "number" ? `${host.memory.total_gb} GB RAM` : "";
  const gpuText = host.gpu?.available
    ? asString(host.gpu.name) || t("cust.compute.gpuAvailable")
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
                <p class="osd-muted mono" style={{ fontSize: "12px" }}>
                  {preset.packages.join(" ")}
                </p>
              </article>
            );
          })}
        </div>

        <Note>
          {LANG === "en"
            ? "Install or update Python/R kernel packages with uv, mamba, or conda (or ./scripts/setup.sh --with-kernel-envs), then refresh."
            : "请使用 uv、mamba 或 conda（或 ./scripts/setup.sh --with-kernel-envs）安装/更新本地 Python/R 内核依赖包，完成后刷新查看状态。"}
        </Note>

        {readiness && readiness.enabled && readiness.state !== "ready" ? (
          <EnvironmentCard readiness={readiness} />
        ) : null}
      </section>

      {expert && <BioNemoPanel settings />}
    </div>
  );
}
