/** Newest-first message paging. app.js:6914-6962, 7282-7316. */

import { t } from "../../i18n";
import {
  _msgEarlierLoading,
  _openGen,
  historyContent,
  noteHistoryMutation,
  currentId,
  msgCursor,
  msgHasEarlier,
} from "../../stores/session";
import { apiErrorText } from "./api";
import { hint } from "./chrome";
import { $, el } from "./dom";
import { syncMessagesReadingNav } from "../md/reading-nav";
import {
  fetchOlderMessages,
  fetchStepsWindow,
  messageIdentity,
  OLDER_MESSAGE_PAGE_SIZE,
  OLDER_STEP_PAGE_SIZE,
  uniqueMessages,
} from "../messages/fetch";
import {
  interleaveHistory,
  renderHistoryItem,
  type StoredMessage,
} from "../messages/list";
import {
  getLoadedStepWindowStart,
  oldestMessageTimestampMs,
  setLoadedStepWindowStart,
} from "../messages/open";
import { isRichDomHost } from "../messages/skeleton";
import { insertMessageByTime, renderStored } from "./transcript";

export type ChatMessage = {
  role?: string;
  content?: unknown;
  created_at?: string;
  seq?: number;
  message_id?: string;
  fork_checkpoint_id?: string | null;
  failure?: { request_id?: string } | null;
  cancelled?: { request_id?: string; execution_id?: string; reason?: string } | null;
  review_status?: unknown;
  metadata?: Record<string, unknown>;
  artifact_refs?: unknown[];
};

// One validator serves initial history, load-earlier and transcript export.
export { fetchRecentMessages, fetchOlderMessages, fetchAllMessages } from "../messages/fetch";
export type { MessagePage } from "../messages/fetch";

export function paintEarlierControl(): void {
  const host = $("#messages");
  if (!host) return;
  let bar = document.getElementById("msgs-earlier");
  if (!msgHasEarlier.value) {
    if (bar) bar.remove();
    return;
  }
  if (!bar) {
    bar = el("div", "msgs-earlier");
    bar.id = "msgs-earlier";
    bar.style.textAlign = "center";
    bar.style.padding = "8px 0";
    const btn = el("button", "outline-btn small", t("conv.loadEarlier"));
    btn.type = "button";
    btn.onclick = () => {
      void loadEarlierMessages();
    };
    bar.appendChild(btn);
  }
  const btn = bar.querySelector("button");
  if (btn) {
    (btn as HTMLButtonElement).disabled = !!_msgEarlierLoading.value;
    btn.textContent = _msgEarlierLoading.value ? t("common.loading") : t("conv.loadEarlier");
  }
  if (host.firstChild !== bar) host.insertBefore(bar, host.firstChild);
}

export async function loadEarlierMessages(): Promise<void> {
  if (!currentId.value || !msgHasEarlier.value || msgCursor.value == null || _msgEarlierLoading.value) {
    return;
  }
  const host = $("#messages");
  if (!host) return;
  const fid = currentId.value;
  const gen = _openGen.value;
  _msgEarlierLoading.value = true;
  paintEarlierControl();
  try {
    const data = await fetchOlderMessages(fid, msgCursor.value, OLDER_MESSAGE_PAGE_SIZE);
    if (gen !== _openGen.value || currentId.value !== fid) return;
    const held = historyContent.value?.fid === fid ? historyContent.value : null;
    const known = new Set((held?.messages || []).map(messageIdentity).filter(Boolean));
    const incoming = uniqueMessages(data.messages).filter((row) => {
      const key = messageIdentity(row);
      return !key || !known.has(key);
    });
    const prevWindowStart = getLoadedStepWindowStart(fid);
    const newOldestTs = oldestMessageTimestampMs(incoming as Array<{ created_at?: unknown }>);
    const nextWindowStart =
      data.has_earlier && newOldestTs != null ? newOldestTs - 60_000 : null;
    let incomingSteps: Array<Record<string, unknown>> = [];
    if (prevWindowStart != null) {
      try {
        const fetchedSteps = await fetchStepsWindow(fid, {
          sinceTs: data.has_earlier ? nextWindowStart : null,
          beforeTs: prevWindowStart,
          limit: OLDER_STEP_PAGE_SIZE,
        });
        if (gen !== _openGen.value || currentId.value !== fid) return;
        const knownSteps = new Set(
          (held?.steps || [])
            .map((s) => (typeof s.step_id === "string" ? s.step_id : ""))
            .filter(Boolean),
        );
        incomingSteps = fetchedSteps.filter((s) => {
          const sid = typeof s.step_id === "string" ? s.step_id : "";
          return !sid || !knownSteps.has(sid);
        });
      } catch {
        incomingSteps = [];
      }
    }
    const beforeHeight = host.scrollHeight;
    const beforeTop = host.scrollTop;
    const holder = document.createDocumentFragment();
    if (isRichDomHost(host)) {
      const items = interleaveHistory(incoming as StoredMessage[], incomingSteps);
      const bar = document.getElementById("msgs-earlier");
      const firstExisting = Array.from(host.children).find(
        (child) => child !== bar && (child as HTMLElement).id !== "msgs-earlier",
      ) as HTMLElement | undefined;
      const firstTs = Number(firstExisting?.dataset?.ts || Infinity);
      const boundaryNodes: HTMLElement[] = [];
      for (const item of items) {
        const node =
          item.kind === "msg"
            ? renderStored(item.v as StoredMessage, holder)
            : (renderHistoryItem(item, holder) as HTMLElement | null);
        if (node && Number.isFinite(firstTs) && item.t > firstTs) {
          node.remove?.();
          boundaryNodes.push(node);
        }
      }
      if (holder.childNodes.length) {
        host.insertBefore(holder, firstExisting ?? null);
      }
      for (const extra of boundaryNodes) {
        insertMessageByTime(extra, host);
      }
      syncMessagesReadingNav(host);
    } else {
      incoming.forEach((mm) => insertMessageByTime(renderStored(mm, holder)));
    }
    setLoadedStepWindowStart(fid, nextWindowStart);
    if (held) {
      historyContent.value = {
        ...held,
        messages: [...incoming, ...held.messages],
        steps: [...incomingSteps, ...(held.steps || [])],
      };
    }
    noteHistoryMutation();
    host.scrollTop = beforeTop + (host.scrollHeight - beforeHeight);
    msgCursor.value = data.next_before_seq != null ? data.next_before_seq : null;
    msgHasEarlier.value = !!data.has_earlier;
  } catch (e) {
    if (gen !== _openGen.value || currentId.value !== fid) return;
    hint(t("conv.loadEarlierFailed", apiErrorText(e)), true);
  } finally {
    if (gen === _openGen.value && currentId.value === fid) {
      _msgEarlierLoading.value = false;
      paintEarlierControl();
    }
  }
}
