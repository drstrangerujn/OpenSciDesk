import { dashT } from "../../components/dashboard/copy";
import { useState } from "preact/hooks";
import { openCustomize } from "../customize";
import { AnimatedNumber } from "../motion/AnimatedNumber";
import { osd } from "./api";
import { plainCopy } from "./plain-copy";
import { SshRunbook } from "./ComputeSettings";
import { Dialog, Feedback, Section, useRead } from "./ui";

function Meter({ pct }: { pct: number | null | undefined }) {
  const safe = Math.max(0, Math.min(100, Number.isFinite(pct ?? NaN) ? Number(pct) : 0));
  return (
    <div class="osd-meter" aria-hidden="true">
      <div class="osd-meter-fill" style={{ width: `${safe}%` }} />
    </div>
  );
}

function LocalHostPanel({ close }: { close: () => void }) {
  const info = useRead(osd.compute.localHost);
  const d = info.data?.cpu && info.data?.memory && info.data?.disk && info.data?.gpu ? info.data : undefined;
  const loadPct = d?.cpu?.load_1m != null && d.cpu.cores > 0 ? Math.min(100, Math.round((d.cpu.load_1m / d.cpu.cores) * 100)) : 0;

  return (
    <>
      <Section title={plainCopy("osd.jobs.hardwareSection")}>
        <div class="osd-row-between">
          <p class="osd-muted">
            {d
              ? plainCopy(
                "osd.jobs.hostLine",
                d.os_label,
                d.python_version,
                d.sandbox?.available ? plainCopy("osd.jobs.sandboxOn") : plainCopy("osd.jobs.sandboxOff"),
                d.active_kernels,
              )
              : plainCopy("osd.jobs.reading")}
          </p>
          <button type="button" class="outline-btn small" disabled={info.busy} onClick={info.reload}>
            {plainCopy("osd.jobs.refresh")}
          </button>
        </div>
        <Feedback busy={info.busy && !d} error={info.error} retry={info.error ? info.reload : undefined} />
        {d && (
          <div class="osd-host-grid">
            <article class="osd-host-card">
              <div class="osd-row-between">
                <strong>{plainCopy("osd.jobs.cpu")}</strong>
                <span class="osd-badge">
                  <AnimatedNumber value={d.cpu.cores} suffix={plainCopy("osd.jobs.coresSuffix")} />
                </span>
              </div>
              <Meter pct={loadPct} />
              <small class="osd-muted">
                {d.cpu.load_1m != null
                  ? plainCopy("osd.jobs.loadAvg", d.cpu.load_1m, d.cpu.load_5m, d.cpu.load_15m)
                  : plainCopy("osd.jobs.noLoad")}
              </small>
            </article>
            <article class="osd-host-card">
              <div class="osd-row-between">
                <strong>{plainCopy("osd.jobs.memory")}</strong>
                <span class="osd-badge">
                  {d.memory.used_pct != null ? (
                    <AnimatedNumber value={d.memory.used_pct} decimals={1} suffix="%" />
                  ) : (
                    plainCopy("osd.jobs.unknown")
                  )}
                </span>
              </div>
              <Meter pct={d.memory.used_pct} />
              <small class="osd-muted">
                {d.memory.used_gb != null && d.memory.total_gb != null
                  ? plainCopy("osd.jobs.memUsed", d.memory.used_gb, d.memory.total_gb, d.memory.available_gb)
                  : d.memory.total_gb != null
                    ? plainCopy("osd.jobs.memTotal", d.memory.total_gb)
                    : plainCopy("osd.jobs.noMemory")}
              </small>
            </article>
            <article class="osd-host-card">
              <div class="osd-row-between">
                <strong>{plainCopy("osd.jobs.disk")}</strong>
                <span class="osd-badge">
                  <AnimatedNumber value={d.disk.used_pct} decimals={1} suffix="%" />
                </span>
              </div>
              <Meter pct={d.disk.used_pct} />
              <small class="osd-muted">
                {plainCopy("osd.jobs.diskUsed", d.disk.used_gb, d.disk.total_gb, d.disk.free_gb)}
              </small>
            </article>
            <article class="osd-host-card">
              <div class="osd-row-between">
                <strong>{plainCopy("osd.jobs.gpu")}</strong>
                <span class="osd-badge" data-tone={d.gpu.available ? "verified" : undefined}>
                  {d.gpu.available ? plainCopy("osd.jobs.gpuCount", d.gpu.count) : plainCopy("osd.jobs.gpuNone")}
                </span>
              </div>
              <small class="osd-muted">
                {d.gpu.available ? d.gpu.name || "NVIDIA GPU" : plainCopy("osd.jobs.gpuMissing")}
              </small>
            </article>
          </div>
        )}
      </Section>

      {d && (
        <Section title={plainCopy("osd.jobs.kernelsSection")}>
          {!d.environments.length ? (
            <p class="osd-muted">{plainCopy("osd.jobs.noEnvironments")}</p>
          ) : (
            <ul class="osd-list">
              {d.environments.map((env) => (
                <li key={env.name} class="osd-row-between">
                  <div>
                    <strong>{env.name}</strong>{" "}
                    <span class="osd-badge">{env.language}</span>
                    {env.version && <span class="osd-muted"> {env.version}</span>}
                    {env.package_count != null && <span class="osd-muted"> · {plainCopy("osd.jobs.packages", env.package_count)}</span>}
                  </div>
                  <span class="osd-badge" data-tone={env.runnable ? "verified" : "candidate"}>
                    {env.runnable ? plainCopy("osd.jobs.usable") : plainCopy("osd.jobs.needsRepair")}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <div class="osd-actions">
            <button
              type="button"
              onClick={() => {
                close();
                void openCustomize("compute");
              }}
            >
              {plainCopy("osd.jobs.manageEnvs")}
            </button>
          </div>
        </Section>
      )}
    </>
  );
}

export function JobsDrawer({ close }: { close: () => void }) {
  const [tab, setTab] = useState<"local" | "remote">("local");
  return (
    <Dialog title={dashT("dash.nav.hosts")} close={close} drawer>
      <div class="osd-host-tabs" role="tablist" aria-label={plainCopy("osd.jobs.tabsAria")}>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "local"}
          aria-pressed={tab === "local"}
          onClick={() => setTab("local")}
        >
          {plainCopy("osd.jobs.tabLocal")}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "remote"}
          aria-pressed={tab === "remote"}
          onClick={() => setTab("remote")}
        >
          {plainCopy("osd.jobs.tabRemote")}
        </button>
      </div>
      {tab === "local" ? (
        <LocalHostPanel close={close} />
      ) : (
        <>
          <SshRunbook editable={false} />
          <Section title={plainCopy("osd.jobs.hostedSection")}>
            <p class="osd-muted">{plainCopy("osd.jobs.hostedDesc")}</p>
            <div class="osd-actions">
              <button
                type="button"
                onClick={() => {
                  close();
                  void openCustomize("compute");
                }}
              >
                {plainCopy("osd.jobs.openCompute")}
              </button>
            </div>
          </Section>
        </>
      )}
    </Dialog>
  );
}
