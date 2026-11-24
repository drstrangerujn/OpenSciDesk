import { useEffect, useRef, useState } from "preact/hooks";
import { showToast } from "../../features/chrome/toast";
import { prefersReducedMotion } from "../../features/motion/sliding";
import { openArtifactRef, setActiveTab } from "../../features/artifacts/ui";
import { LANG } from "../../i18n/runtime";
import { applyNavigation } from "../../features/attention/navigate";
import {
  markNotificationRead, notificationCards, notificationError, notificationMore,
  notificationRead, refreshNotifications, subscribeNotifications, unreadCards,
} from "../../features/attention/notifications";
import { groupIsUnread, groupNotificationCards } from "../../features/attention/groups";
import "./notifications.css";

export function NotificationBell() {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const prevUnread = useRef(0);
  const zh = LANG === "zh";
  const cards = notificationCards.value;
  const unread = unreadCards(cards, notificationRead.value);
  const unreadIds = new Set(unread.map((row) => row.id));
  const groups = groupNotificationCards(cards);
  const unreadGroups = groups.filter((group) => groupIsUnread(group, unreadIds)).length;
  useEffect(subscribeNotifications, []);
  useEffect(() => {
    const svg = button.current?.querySelector("svg");
    if (unreadGroups > prevUnread.current && svg && typeof svg.animate === "function" && !prefersReducedMotion()) {
      svg.animate(
        [
          { transform: "rotate(0deg)" },
          { transform: "rotate(16deg)" },
          { transform: "rotate(-13deg)" },
          { transform: "rotate(9deg)" },
          { transform: "rotate(-5deg)" },
          { transform: "rotate(0deg)" },
        ],
        { duration: 640, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
      );
    }
    prevUnread.current = unreadGroups;
  }, [unreadGroups]);
  useEffect(() => {
    if (!open) return;
    root.current?.querySelector<HTMLButtonElement>(".notification-popover button")?.focus();
    const dismiss = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [open]);
  return <div class="notification-bell" data-has-unread={unreadGroups > 0 ? "true" : "false"} ref={root} onKeyDown={(e) => {
    if (e.key === "Escape") { setOpen(false); button.current?.focus(); }
  }}>
    <button ref={button} type="button" class="icon-ghost" aria-expanded={open}
      aria-label={zh ? `待关注，${unreadGroups} 项未读` : `Attention, ${unreadGroups} unread`}
      onClick={() => { setOpen(!open); if (!open) void refreshNotifications(); }}>
      <svg class="osd-bell-pendulum" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" /></svg>
      {unreadGroups > 0 && <span key={unreadGroups} class="notification-count">{unreadGroups}{notificationMore.value ? "+" : ""}</span>}
    </button>
    {open && <section class="notification-popover" aria-label={zh ? "待关注事项" : "Items needing attention"}>
      <div class="notification-heading">
        <strong>{zh ? "待关注" : "Attention"}</strong>
        <div class="notification-heading-actions">
          {cards.length > 0 && (
            <button type="button" class="notification-read-all" disabled={!unread.length} onClick={() => cards.forEach(markNotificationRead)}>
              {zh ? "全部标为已读" : "Mark all read"}
            </button>
          )}
          <button type="button" class="notification-close" onClick={() => { setOpen(false); button.current?.focus(); }} aria-label={zh ? "关闭通知" : "Close notifications"}>×</button>
        </div>
      </div>
      {notificationError.value ? <p class="notification-state"><button type="button" onClick={() => void refreshNotifications()}>{zh ? "暂时无法读取，点击重试" : "Unable to load. Retry"}</button></p>
        : !cards.length ? <p class="notification-state">{zh ? "目前没有待关注事项" : "Nothing needs attention"}</p> : <>
          <ul>{groups.map(group => {
            const card = group.lead;
            const isUnread = groupIsUnread(group, unreadIds);
            const folded = group.files.length > 1;
            const title = folded
              ? (zh ? `生成 ${group.files.length} 个文件` : `${group.files.length} files generated`)
              : card.title;
            const kind = card.id.startsWith("result-") ? (zh ? "任务与结果" : "Tasks and results") : card.kindLabel;
            return <li key={group.key}>
              <button type="button" class={isUnread ? "unread" : ""} data-group-size={group.cards.length} onClick={async () => {
                try { await applyNavigation(card.navigation);
                  if (card.id.startsWith("result-artifact:")) await openArtifactRef(card.sourceId);
                  if (card.id.startsWith("result-review:")) setActiveTab("osd-review");
                  group.cards.forEach(markNotificationRead); setOpen(false); }
                catch { showToast(zh ? "暂时无法打开，请重试" : "Unable to open. Try again.", true, {
                  label: zh ? "重试" : "Retry", run: () => { void applyNavigation(card.navigation); },
                }); }
              }}>
                <span class="notification-row-title">
                  <span class="notification-dot" aria-hidden="true" />
                  <span>{title}</span>
                </span>
                {folded && <span class="notification-files" title={group.files.join("\n")}>{group.files.join(zh ? "、" : ", ")}</span>}
                <small>{card.projectName ? `${card.projectName} · ` : ""}{kind} · {card.updatedLabel}</small>
              </button>
            </li>;
          })}</ul>
          {notificationMore.value && <p class="notification-more">{zh ? "显示最近 50 项，可进入课题查看全部任务。" : "Showing the latest 50 items. Open a project for all tasks."}</p>}
        </>}
    </section>}
  </div>;
}
