import { useEffect, useRef, useState } from "preact/hooks";
import { setCustomizeExpertMode } from "../customize/state";
import { osd, type LiteratureRecord, type McpExport, type McpPreset, type McpServer, type ConnectorPreference, type WebProviderInput } from "./api";
import { LabMcpTemplatesCard } from "./LabMcpTemplatesCard";
import { downloadText, Feedback, jsonObject, publicHref, Section, useAction, useRead } from "./ui";

export function ConnectorSettings({ expert = true }: { expert?: boolean } = {}) {
  const catalog = useRead(osd.connectors.catalog);
  const web = useRead(osd.connectors.webPool);
  const [database, setDatabase] = useState("");
  const [category, setCategory] = useState("");
  const [filter, setFilter] = useState("");
  const preference = useAction<unknown>();
  const [query, setQuery] = useState("");
  const [identifier, setIdentifier] = useState("");
  const search = useAction<{ count: number; results: LiteratureRecord[] }>();
  const citation = useAction<Record<string, unknown>>();
  const databases = catalog.data?.databases ?? [];
  const selected = database || databases.find((row) => row.enabled !== false)?.id || "";
  const visible = databases.filter((row) => (!category || row.category === category) && `${row.label} ${row.description ?? ""} ${row.id}`.toLowerCase().includes(filter.toLowerCase().trim()));
  const changePreference = async (value: ConnectorPreference) => {
    if (await preference.run(() => osd.connectors.setPreference(value))) catalog.reload();
  };
  const enabledCount = catalog.data?.enabled_count ?? databases.filter((row) => row.enabled !== false).length;
  return <>
    <Section id="osd-connector-grid" title="科研数据库">
      <Feedback busy={catalog.busy} error={catalog.error} retry={catalog.error ? catalog.reload : undefined} />
      <div class="osd-actions">
        <p class="osd-muted">已启用 {enabledCount} / {databases.length} 个科研数据库</p>
        <button type="button" disabled={preference.busy} onClick={() => void changePreference({ reset: true })}>恢复默认</button>
        {!expert && (
          <button type="button" class="outline-btn small" onClick={() => setCustomizeExpertMode(true)}>
            切换到专家模式管理全部数据库与 MCP
          </button>
        )}
      </div>
      <Feedback busy={preference.busy} error={preference.error} />
      {expert ? <>
        <div class="osd-actions" aria-label="连接器分类">
          <button type="button" aria-pressed={!category} onClick={() => setCategory("")}>全部</button>
          {catalog.data?.categories?.map((item) => <button type="button" key={item.id} aria-pressed={category === item.id} onClick={() => setCategory(item.id)}>{item.label_zh}</button>)}
        </div>
        <label>筛选连接器<input type="search" placeholder="按名称或用途筛选数据库…" value={filter} onInput={(event) => setFilter(event.currentTarget.value)} /></label>
        {category && <div class="osd-actions">
          <button type="button" disabled={preference.busy} onClick={() => void changePreference({ category, enabled: true })}>全部开启</button>
          <button type="button" disabled={preference.busy} onClick={() => void changePreference({ category, enabled: false })}>全部关闭</button>
        </div>}
        <div class="osd-grid">
          {visible.map((row) => <article class="osd-db" key={row.id}>
            <strong>{row.id === "crossref" ? "CrossRef 撤稿核查" : row.label ?? row.id}</strong>
            {row.description && <p class="osd-muted">{row.description}</p>}
            <span class="osd-badge">{row.category_label_zh}</span>
            <div class="osd-actions">
              <button type="button" disabled={row.enabled === false} onClick={() => setDatabase(row.id)}>测试</button>
              <button type="button" role="switch" aria-checked={row.enabled !== false} aria-label={`${row.label} 开关`} disabled={preference.busy} onClick={() => void changePreference({ id: row.id, enabled: row.enabled === false })}>{row.enabled === false ? "关闭" : "开启"}</button>
            </div>
          </article>)}
        </div>
        <form onSubmit={(event) => {
          event.preventDefault();
          void search.run(() => osd.connectors.search(selected, query.trim()));
        }}>
          <label>{databases.find((row) => row.id === selected)?.label ?? "连接器"} 检索测试
            <input type="search" required value={query} onInput={(event) => setQuery(event.currentTarget.value)} />
          </label>
          <button disabled={!selected || !query.trim() || search.busy}>检索</button>
        </form>
        <Feedback busy={search.busy} error={search.error} />
        {search.data && <p role="status">{search.data.count ?? search.data.results?.length ?? 0} 条结果</p>}
        <ul class="osd-list">{search.data?.results?.map((row, index) => {
          const href = publicHref(row.url);
          const name = row.title ?? row.id;
          return <li key={row.id ?? index}>{href ? <a href={href} target="_blank" rel="noreferrer">{name}</a> : name}</li>;
        })}</ul>
        <form onSubmit={(event) => {
          event.preventDefault();
          const value = identifier.trim();
          const pmid = /^(?:PMID:\s*)?(\d+)$/i.exec(value)?.[1];
          void citation.run(() => osd.connectors.verifyCitation(pmid ? { pmid } : { doi: value }));
        }}>
          <label>DOI 或 PMID
            <input required value={identifier} onInput={(event) => setIdentifier(event.currentTarget.value)} />
          </label>
          <button disabled={citation.busy || !identifier.trim()}>核对引文</button>
        </form>
        <Feedback busy={citation.busy} error={citation.error} />
        {citation.data && <pre class="osd-data">{JSON.stringify(citation.data, null, 2)}</pre>}
      </> : null}
      <WebPoolEditor data={web.data?.web_pool} busy={web.busy} error={web.error} reload={web.reload} defaultOpen={!expert} />
    </Section>
    <ToolUniverseCard />
    {expert ? <>
      <McpRegistry />
      <LabMcpTemplatesCard />
    </> : null}
  </>;
}

const TOOLUNIVERSE_DEFAULT_KEYS = [
  "NCBI_API_KEY",
  "SEMANTIC_SCHOLAR_API_KEY",
  "NVIDIA_API_KEY",
  "HF_TOKEN",
  "BIOGRID_API_KEY",
  "DISGENET_API_KEY",
  "OMIM_API_KEY",
  "ONCOKB_API_TOKEN",
];

function toolUniverseBadge(preset: McpPreset): string {
  const { runtime, install_status } = preset;
  if (!runtime.platform_supported) return "需 macOS 14+";
  if (install_status.phase === "installing") return "安装中…";
  if (runtime.status === "uvx") return "uvx 就绪 · Compact Mode";
  if (runtime.ready) return "已就绪 · Compact Mode";
  return `待一键安装（约 ${runtime.estimated_size_mb ?? preset.estimated_size_mb ?? 586} MB）`;
}

function ToolUniverseCard() {
  const [preset, setPreset] = useState<McpPreset | null>(null);
  const [envDraft, setEnvDraft] = useState<Record<string, string>>({});
  const [savedNote, setSavedNote] = useState("");
  const action = useAction<unknown>();
  const probe = useAction<Awaited<ReturnType<typeof osd.mcp.probe>>>();
  const timerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  const stopPolling = () => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
  };

  const refresh = async (signal?: AbortSignal) => {
    try {
      const payload = await osd.mcp.presets(signal);
      if (!mountedRef.current) return;
      const found = (payload?.presets ?? []).find((item) => item.id === "tooluniverse") ?? null;
      setPreset(found);
      if (found && found.install_status?.phase !== "installing") stopPolling();
    } catch {
      if (mountedRef.current) setPreset(null);
    }
  };

  const startPolling = () => {
    stopPolling();
    timerRef.current = window.setInterval(async () => {
      try {
        const res = await osd.mcp.presetStatus("tooluniverse");
        if (!mountedRef.current) return;
        if (res?.preset) setPreset(res.preset);
        if (res?.install_status?.phase !== "installing") stopPolling();
      } catch {
        stopPolling();
      }
    }, 2000);
  };

  useEffect(() => {
    mountedRef.current = true;
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => {
      mountedRef.current = false;
      controller.abort();
      stopPolling();
    };
  }, []);

  if (!preset) return null;
  const runtime = preset.runtime;
  const install = preset.install_status;
  const installing = install.phase === "installing";
  const serverId = preset.server_id || "tooluniverse";
  const envKeys = preset.optional_env_keys?.length ? preset.optional_env_keys : TOOLUNIVERSE_DEFAULT_KEYS;
  const existingEnv = preset.server?.env ?? {};

  const ensureEnabledServer = async (enabled: boolean) => {
    if (preset.installed) {
      await osd.mcp.updateServer(serverId, { enabled });
    } else {
      await osd.mcp.addServer({ preset: "tooluniverse", id: "tooluniverse", enabled });
    }
  };

  return <Section id="osd-tooluniverse-card" title="ToolUniverse 科研工具集 (MCP)">
    <div class="osd-actions">
      <span class="osd-badge">{toolUniverseBadge(preset)}</span>
      {runtime.ready && <button
        type="button"
        role="switch"
        aria-checked={preset.enabled}
        aria-label="ToolUniverse 开关"
        disabled={action.busy || installing}
        onClick={async () => {
          setSavedNote("");
          if (await action.run(() => ensureEnabledServer(!preset.enabled))) await refresh();
        }}
      >{preset.enabled ? "开启" : "关闭"}</button>}
      {!runtime.ready && runtime.platform_supported && <button
        type="button"
        class="osd-primary"
        disabled={action.busy || installing}
        onClick={async () => {
          setSavedNote("");
          const res = await action.run(() => osd.mcp.installPreset("tooluniverse"));
          if (res) {
            await refresh();
            startPolling();
          }
        }}
      >{installing ? "安装中…" : "一键安装并启用"}</button>}
      {runtime.ready && <button
        type="button"
        class="outline-btn small"
        disabled={probe.busy || action.busy || installing}
        onClick={async () => {
          setSavedNote("");
          const ok = await probe.run(async () => {
            if (!preset.installed) {
              await osd.mcp.addServer({ preset: "tooluniverse", id: "tooluniverse", enabled: true });
            }
            return osd.mcp.probe(serverId);
          });
          if (ok) await refresh();
        }}
      >测试连接</button>}
      {runtime.managed_installed && <button
        type="button"
        class="outline-btn small"
        disabled={action.busy || installing}
        onClick={async () => {
          if (!window.confirm("卸载 ToolUniverse 独立环境？不会影响 OpenSciDesk 本体。")) return;
          setSavedNote("");
          if (await action.run(() => osd.mcp.uninstallPresetRuntime("tooluniverse"))) await refresh();
        }}
      >卸载独立环境</button>}
    </div>
    <p class="osd-muted">{preset.description ?? "通过 Compact Mode 仅暴露 4–5 个核心元工具即可检索并调用 2,700+ 生信、药化、临床与文献工具，不增大桌面安装包体积。"}</p>
    {!runtime.platform_supported && runtime.unsupported_reason && <p role="alert" class="osd-muted">{runtime.unsupported_reason}</p>}
    {(installing || install.message) && <p role="status" class="osd-muted">{install.message}</p>}
    <Feedback busy={action.busy || probe.busy} error={action.error || probe.error || probe.data?.error || (install.phase === "error" ? install.error : undefined)} />
    {probe.data?.ok && <p role="status" class="osd-muted">连接正常：已发现 {probe.data.tools?.length ?? 0} 个 Compact Mode 元工具{probe.data.tools?.length ? `（${probe.data.tools.map((t) => t.name).join("、")}）` : ""}</p>}
    {savedNote && <p role="status" class="osd-muted">{savedNote}</p>}
    {!!install.log_tail?.length && (installing || install.phase === "error") && <details open={install.phase === "error"}><summary>安装日志</summary><pre class="osd-data">{install.log_tail.join("\n")}</pre></details>}
    <details><summary>可选数据库 API 密钥</summary>
      <form onSubmit={async (event) => {
        event.preventDefault();
        setSavedNote("");
        const patchEnv: Record<string, string> = {};
        for (const key of envKeys) {
          const val = (envDraft[key] ?? "").trim();
          if (val) patchEnv[key] = val;
        }
        if (!Object.keys(patchEnv).length) return;
        const ok = await action.run(async () => {
          if (!preset.installed) {
            await osd.mcp.addServer({ preset: "tooluniverse", id: "tooluniverse", enabled: runtime.ready });
          }
          return osd.mcp.updateServer(serverId, { env: patchEnv });
        });
        if (ok) {
          setEnvDraft({});
          setSavedNote("API 密钥已保存");
          await refresh();
        }
      }}>
        <p class="osd-muted">留空将保留已保存密钥；未填写也可直接调用免密数据库工具。</p>
        <div class="osd-columns">{envKeys.map((key) => <label key={key}>
          {key}{existingEnv[key] ? "（已配置）" : ""}
          <input
            type="password"
            aria-label={`ToolUniverse ${key}`}
            autoComplete="off"
            placeholder="留空保留原有配置"
            value={envDraft[key] ?? ""}
            onInput={(event) => setEnvDraft({ ...envDraft, [key]: event.currentTarget.value })}
          />
        </label>)}</div>
        <div class="osd-actions">
          <button type="submit" disabled={action.busy || !Object.values(envDraft).some((v) => v.trim())}>保存密钥</button>
        </div>
      </form>
    </details>
  </Section>;
}

function McpRegistry() {
  const servers = useRead(osd.mcp.servers);
  const add = useAction<unknown>();
  const download = useAction<McpExport>();
  const [config, setConfig] = useState("");
  const rows = servers.data?.servers ?? [];
  return <Section id="osd-mcp-registry" title="MCP 工具服务">
    <Feedback busy={servers.busy || add.busy || download.busy}
      error={add.error || download.error || servers.error}
      retry={servers.error ? servers.reload : undefined} />
    <McpAddForm reload={servers.reload} />
    <ul class="osd-list">{rows.map((row) => <McpServerRow key={row.id} server={row} reload={servers.reload} />)}</ul>
    <form onSubmit={async (event) => {
      event.preventDefault();
      if (await add.run(async () => {
        const value = jsonObject(config);
        if (!value.mcpServers || typeof value.mcpServers !== "object" || Array.isArray(value.mcpServers)) {
          throw new Error("配置需要包含 mcpServers 对象");
        }
        return osd.mcp.importJson(value as McpExport);
      })) {
        setConfig("");
        servers.reload();
      }
    }}>
      <label>.mcp.json 文件
        <input type="file" accept=".json,application/json" onChange={(event) => {
          const file = event.currentTarget.files?.[0];
          if (file) void add.run(async () => setConfig(await file.text()));
        }} />
      </label>
      <label>MCP 配置 JSON
        <textarea rows={3} value={config} onInput={(event) => setConfig(event.currentTarget.value)} />
      </label>
      <div class="osd-actions">
        <button disabled={add.busy || !config.trim()}>导入 .mcp.json</button>
        <button type="button" disabled={download.busy} onClick={async () => {
          const result = await download.run(osd.mcp.exportJson);
          if (result) downloadText(".mcp.json", JSON.stringify(result, null, 2), "application/json");
        }}>导出 .mcp.json</button>
      </div>
    </form>
  </Section>;
}

function McpServerRow({ server, reload }: { server: McpServer; reload: () => void }) {
  const action = useAction<unknown>();
  const probe = useAction<Awaited<ReturnType<typeof osd.mcp.probe>>>();
  return <li>
    <div class="osd-actions">
      <strong>{server.name ?? server.label ?? server.id}</strong>
      <span class="osd-badge">{server.transport ?? server.type}</span>
      <button type="button" role="switch" aria-checked={server.enabled !== false} aria-label={`${server.name ?? server.id} 开关`} disabled={action.busy} onClick={async () => { if (await action.run(() => osd.mcp.updateServer(server.id, { enabled: server.enabled === false }))) reload(); }}>{server.enabled === false ? "关闭" : "开启"}</button>
      <button type="button" disabled={probe.busy} onClick={async () => { if (await probe.run(() => osd.mcp.probe(server.id))) reload(); }}>测试连接</button>
      <button type="button" disabled={action.busy} onClick={async () => { if (window.confirm(`删除 ${server.name ?? server.id}？`) && await action.run(() => osd.mcp.deleteServer(server.id))) reload(); }}>删除</button>
    </div>
    <Feedback busy={probe.busy || action.busy} error={probe.error || probe.data?.error || action.error} />
    {probe.data?.ok && <p role="status" class="osd-muted">连接正常</p>}
    {!!server.tools?.length && <details><summary>工具 ({server.tools.length})</summary><div class="osd-actions">{server.tools.map((tool) => <button type="button" key={tool.name} aria-pressed={tool.enabled !== false} disabled={action.busy} onClick={async () => { if (await action.run(() => osd.mcp.toggleTool(server, tool.name, tool.enabled === false))) reload(); }}>{tool.name} · {tool.enabled === false ? "关闭" : "开启"}</button>)}</div></details>}
  </li>;
}

const WEB_ENGINES = ["tavily", "exa", "parallel", "brave"];
function WebPoolEditor({ data, busy, error, reload, defaultOpen = false }: { data?: Awaited<ReturnType<typeof osd.connectors.webPool>>["web_pool"]; busy: boolean; error: string | null | undefined; reload: () => void; defaultOpen?: boolean }) {
  const [enabled, setEnabled] = useState<Record<string, boolean>>({});
  const [keys, setKeys] = useState<Record<string, string>>({});
  const [fallback, setFallback] = useState(true);
  const [query, setQuery] = useState("");
  const save = useAction<unknown>();
  const test = useAction<Awaited<ReturnType<typeof osd.connectors.testWebPool>>>();
  const providers = Array.isArray(data) ? data : data?.providers ?? [];
  useEffect(() => {
    if (!data) return;
    const rows = Array.isArray(data) ? data : data.providers ?? [];
    setEnabled(Object.fromEntries(rows.map((row) => [row.name, row.enabled])));
    setFallback(Array.isArray(data) ? true : data.keyless_fallback !== false);
  }, [data]);
  const names = Array.from(new Set([...WEB_ENGINES, ...providers.map((row) => row.name)]));
  return <details open={defaultOpen}><summary>网页搜索引擎</summary>
    <Feedback busy={busy || save.busy} error={error || save.error} retry={error ? reload : undefined} />
    <p class="osd-muted">密钥不会显示在页面上；留空将保留已配置的密钥，填写新密钥时会覆盖原有配置。</p>
    <div class="osd-columns">{names.map((name) => {
      const row = providers.find((item) => item.name === name);
      return <div key={name}>
        <label><input type="checkbox" checked={enabled[name] ?? false} onChange={(event) => setEnabled({ ...enabled, [name]: event.currentTarget.checked })} /> {name === "exa" ? "Exa" : name === "tavily" ? "Tavily" : name === "parallel" ? "Parallel" : name === "brave" ? "Brave" : name} {row?.key_count ? `（已配置 ${row.key_count} 个密钥）` : ""}</label>
        <textarea aria-label={`${name} API 密钥`} disabled={busy || save.busy} rows={2} style={{ width: "100%", marginTop: "4px" }} placeholder="API 密钥，多个用逗号或换行分隔" value={keys[name] ?? ""} onInput={(event) => setKeys({ ...keys, [name]: event.currentTarget.value })} />
      </div>;
    })}</div>
    <label class="osd-check">
      <input type="checkbox" checked={fallback} onChange={(event) => setFallback(event.currentTarget.checked)} />
      <span>
        自动使用公开检索
        <span class="osd-field-hint">当未填写上方引擎密钥或接口不可用时，自动改用免密钥的公开学术与网页来源。</span>
      </span>
    </label>
    <button type="button" disabled={busy || save.busy || !data} onClick={async () => {
      const entries: WebProviderInput[] = names
        .filter((name) => enabled[name] || providers.some((row) => row.name === name) || (keys[name] ?? "").trim())
        .map((name) => {
          const existing = providers.find((row) => row.name === name);
          const typed = (keys[name] ?? "").split(/[,\n]/).map((value) => value.trim()).filter(Boolean);
          return {
            name,
            enabled: enabled[name] ?? false,
            keys: typed,
            ...(typed.length === 0 && (existing?.key_count ?? 0) > 0 ? { preserve_keys: true } : {}),
            ...(existing?.priority !== undefined ? { priority: existing.priority } : {}),
          };
        });
      const submittedKeys = { ...keys };
      if (await save.run(() => osd.connectors.setWebPool({ providers: entries, keyless_fallback: fallback }))) {
        // Clear only the values this request saved. A later data read must
        // never erase a new credential the user has begun entering.
        setKeys(current => Object.fromEntries(Object.entries(current).filter(([name, value]) => value !== submittedKeys[name])));
        reload();
      }
    }}>保存搜索引擎</button>
    <form onSubmit={(event) => { event.preventDefault(); void test.run(() => osd.connectors.testWebPool(query.trim())); }}>
      <label>测试搜索<input required type="search" value={query} onInput={(event) => setQuery(event.currentTarget.value)} /></label>
      <button disabled={test.busy || !query.trim()}>测试搜索引擎</button>
    </form>
    <Feedback busy={test.busy} error={test.error} />
    {test.data && <ul class="osd-list">{test.data.results?.map((row, index) => { const href = publicHref(row.url); return <li key={row.id ?? index}>{href ? <a href={href} target="_blank" rel="noreferrer">{row.title ?? row.url}</a> : row.title}</li>; })}</ul>}
  </details>;
}

function parsePairs(text: string, delimiter: "=" | ":"): Record<string, string> {
  const entries: [string, string][] = [];
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    const position = line.indexOf(delimiter);
    if (position < 1 || !line.slice(0, position).trim()) throw new Error(`每行需要包含名称和 ${delimiter}`);
    entries.push([line.slice(0, position).trim(), line.slice(position + 1).trim()]);
  }
  return Object.fromEntries(entries);
}

function McpAddForm({ reload }: { reload: () => void }) {
  const [name, setName] = useState("");
  const [transport, setTransport] = useState<"stdio" | "streamable_http">("stdio");
  const [address, setAddress] = useState("");
  const [extra, setExtra] = useState("");
  const add = useAction<unknown>();
  return <details><summary>添加第三方 MCP 服务器</summary>
    <form onSubmit={async (event) => {
      event.preventDefault();
      if (await add.run(() => {
        const command = address.trim().match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g)?.map((part) => part.replace(/^(["'])(.*)\1$/, "$2")) ?? [];
        const config: McpServer = transport === "stdio"
          ? { id: name.trim(), name: name.trim(), transport, command, env: parsePairs(extra, "=") }
          : { id: name.trim(), name: name.trim(), transport, url: address.trim(), headers: parsePairs(extra, ":") };
        return osd.mcp.addServer(config);
      })) { setName(""); setAddress(""); setExtra(""); reload(); }
    }}>
      <label>传输方式<select value={transport} onChange={(event) => { setTransport(event.currentTarget.value as typeof transport); setAddress(""); setExtra(""); }}><option value="stdio">stdio 命令行</option><option value="streamable_http">Streamable HTTP / SSE URL</option></select></label>
      <label>名称<input required value={name} onInput={(event) => setName(event.currentTarget.value)} /></label>
      <label>{transport === "stdio" ? "命令和参数" : "URL"}<input required type={transport === "stdio" ? "text" : "url"} placeholder={transport === "stdio" ? "npx -y … 或 uvx …" : "例：mcp.example/sse"} value={address} onInput={(event) => setAddress(event.currentTarget.value)} /></label>
      <label>{transport === "stdio" ? "环境变量（每行 KEY=VALUE）" : "请求头（每行名称: 值）"}<textarea rows={3} value={extra} onInput={(event) => setExtra(event.currentTarget.value)} /></label>
      <button disabled={add.busy || !name.trim() || !address.trim()}>添加服务器</button>
    </form>
    <Feedback busy={add.busy} error={add.error} />
  </details>;
}
