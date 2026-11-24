import { useState } from "preact/hooks";
import { t } from "../../i18n";
import { api } from "../../features/customize/api";
import { asList, asString, hint } from "../../features/customize/host";
import { useOptimisticToggle, useTabRead } from "./hooks";
import { markCustomizeLoaded } from "../../features/customize/load";
import { Hdr, Pill, Toggle } from "./ui";
import { SearchEngines } from "./SearchEngines";

export function NetworkTab() {
  const [err, setErr] = useState<string | null>(null);
  const [allow, setAllow] = useState<{
    enabled: boolean | null;
    groups: Array<Record<string, unknown>>;
  }>({ enabled: null, groups: [] });
  const [search, setSearch] = useState<Record<string, unknown>>({});
  const network = useOptimisticToggle(
    allow.enabled,
    (on) =>
      api("/network/status", {
        method: "PUT",
        body: JSON.stringify({ enabled: on }),
      }),
    {
      done: (_on, r) => {
        hint(
          (r as Record<string, unknown>).enabled
            ? t("toast.network.enabled")
            : t("toast.network.disabled"),
        );
      },
    },
  );

  useTabRead(
    "network",
    async (current) => {
      const d = await api("/preferences/builtin-allowlist");
      if (!current()) return;
      setAllow({
        enabled: !!d.enabled,
        groups: asList(d.groups) as Array<Record<string, unknown>>,
      });
      markCustomizeLoaded();
      try {
        const sc = await api("/search/config");
        if (current()) setSearch(sc);
      } catch {
        /* original swallowed */
      }
    },
    setErr,
  );

  if (err) return <div>{err}</div>;

  return (
    <div>
      <Hdr title={t("cust.network.title")} sub={t("cust.network.desc")} />
      <div class="cust-row">
        <div class="info">
          <div class="nm">{t("cust.network.allowName")}</div>
          <div class="ds">
            {network.on ? t("cust.network.enabledDesc") : t("cust.network.disabledDesc")}
          </div>
        </div>
        <Toggle on={network.on} disabled={!network.ready} onClick={network.toggle} />
      </div>
      <SearchEngines raw={search} onSaved={setSearch} />
      {allow.groups.map((g, i) => (
        <div class="cust-row" key={i}>
          <div class="info">
            <div class="nm">
              <span>{asString(g.name || g.label)}</span>
            </div>
            <div class="ds">
              {asList(g.domains)
                .slice(0, 12)
                .map((dm) => (
                  <Pill key={String(dm)}>{String(dm)}</Pill>
                ))}
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}
