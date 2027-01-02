import { ApiError as V2ApiError, osd as osdFetch } from "../../api/v2Client";
import { showToast } from "../../features/chrome/toast";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n";
import { ApiError } from "../../features/customize/api";
import { CustRow } from "./ui";

import {
  clearProductUpdateBadge,
  productUpdateStatus,
  syncProductUpdateBadge,
  type ProductUpdateStatus as UpdateStatus,
} from "../../features/customize/product-update";
import { HelpFaq } from "../onboarding/HelpFaq";

const WAITING = new Set(["updating", "applying", "pending", "restarting", "queued"]);
const CHECK_MS = 300000;

export function ProductUpdate() {
  const [status, setStatus] = useState<UpdateStatus | undefined>(productUpdateStatus.value);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [recovering, setRecovering] = useState(false);
  const [changed, setChanged] = useState(false);
  const [check, setCheck] = useState(0);
  const applying = useRef(false);
  const alive = useRef(true);
  const originalVersion = useRef<string>();
  const zh = LANG === "zh";
  useEffect(() => () => {
    alive.current = false;
    clearProductUpdateBadge();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempts = 0;
    let lastChecked = 0;
    const schedule = () => {
      if (timer !== undefined) clearTimeout(timer);
      timer = setTimeout(() => {
        if (!recovering && document.hidden) return;
        void read();
      }, recovering ? 2000 : CHECK_MS);
    };
    const read = async () => {
      lastChecked = Date.now();
      try {
        const { data } = await osdFetch<UpdateStatus>("/osd/updates/status", { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (!data || typeof data.running_version !== "string" || typeof data.status !== "string") {
          throw new Error("invalid_update_status");
        }
        originalVersion.current ??= data.running_version;
        productUpdateStatus.value = data;
        syncProductUpdateBadge(data);
        setStatus(data);
        setError(data.status === "failed"
          ? (zh ? "更新失败，当前运行版本如上。可检查更新后重试。" : "Update failed. The running version is shown above. Check and retry.")
          : "");
        if (recovering && !WAITING.has(data.status)) {
          setRecovering(false);
          setBusy(false);
          applying.current = false;
          setChanged(data.running_version !== originalVersion.current);
          return;
        }
      } catch (cause) {
        if (controller.signal.aborted) return;
        const denied = (cause instanceof ApiError || cause instanceof V2ApiError) && cause.status === 403;
        setError(denied
          ? (zh ? "更新由管理员管理。" : "Updates are managed by an administrator.")
          : recovering
            ? (zh ? "正在等待服务重新连接…" : "Waiting for the service to reconnect…")
            : (zh ? "暂时无法读取更新状态，可稍后重试。" : "Update status is unavailable. Try again later."));
        if (denied) return;
      }
      if (recovering && ++attempts >= 30) {
        setRecovering(false);
        setBusy(false);
        applying.current = false;
        setError(zh ? "尚未连接到更新后的服务，请稍后重新检查。" : "The service has not reconnected. Check again shortly.");
        return;
      }
      schedule();
    };
    const onVisible = () => {
      if (!recovering && !document.hidden && Date.now() - lastChecked >= CHECK_MS) {
        void read();
      }
    };
    if (!recovering) document.addEventListener("visibilitychange", onVisible);
    void read();
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
      if (!recovering) document.removeEventListener("visibilitychange", onVisible);
    };
  }, [check, recovering, zh]);

  const apply = async () => {
    if (applying.current) return;
    applying.current = true;
    setBusy(true);
    setError("");
    try {
      await osdFetch("/osd/updates/apply", { method: "POST", body: {} });
      if (alive.current) {
        setRecovering(true);
        showToast(zh ? "更新请求已受理，正在等待服务确认" : "Update accepted. Waiting for the service.");
      }
    } catch (cause) {
      if (!alive.current) return;
      setBusy(false);
      applying.current = false;
      showToast(zh ? "更新未能启动" : "Update could not start", true, {
        label: zh ? "查看更新状态" : "View update status",
        run: () => { document.getElementById("osd-product-update")?.scrollIntoView({ block: "center" }); setCheck(value => value + 1); },
      });
      setError((cause instanceof ApiError || cause instanceof V2ApiError) && cause.status === 409
        ? (zh ? "当前有任务或本地改动，请完成后重试。" : "Finish active tasks or local changes, then retry.")
        : (zh ? "更新未能启动，请重新检查后重试。" : "The update could not start. Check and retry."));
    }
  };
  const label = error && status?.status !== "failed" ? (zh ? "更新状态暂不可用" : "Update status unavailable")
    : status?.status === "failed" ? (zh ? "更新未完成" : "Update did not complete")
    : status?.status === "updated" ? (zh ? "更新完成" : "Update complete")
    : status?.status === "up_to_date" ? (zh ? "已是最新版本" : "Up to date")
    : status?.status === "update_available" ? (zh ? "有可用更新" : "Update available")
    : status?.status === "unconfigured" ? (zh ? "尚未设置本机更新源" : "Local update source is not configured")
    : WAITING.has(status?.status ?? "") ? (zh ? "正在更新…" : "Updating…")
    : (zh ? "自动检查本机发布版本" : "Checks local releases automatically");
  return <>
    <section id="osd-product-update" aria-label={zh ? "版本与更新" : "Version and updates"}>
      <CustRow name={zh ? "版本与更新" : "Version and updates"} desc={status?.running_version ? `OpenSciDesk ${status.running_version}` : "OpenSciDesk"} />
      <p class="cust-sub" role="status">{label}{status?.latest_version && status.latest_version !== status.running_version ? ` · ${status.latest_version}` : ""}</p>
      {error && <p class="timeline-error" role="alert">{error}</p>}
      <div class="osd-actions">
        <button type="button" class="outline-btn small" disabled={busy} onClick={() => setCheck((value) => value + 1)}>{zh ? "检查更新" : "Check for updates"}</button>
        {status?.can_apply === true && <button type="button" class="osd-primary" disabled={busy || (Boolean(error) && status.status !== "failed")} onClick={() => void apply()}>{busy ? (zh ? "正在更新…" : "Updating…") : (zh ? "更新并重启" : "Update and restart")}</button>}
        {changed && <button type="button" class="outline-btn small" onClick={() => window.location.reload()}>{zh ? "刷新页面" : "Reload page"}</button>}
      </div>
    </section>
    {status?.status !== "unconfigured" && <HelpFaq topics={["updates"]} />}
  </>;
}
