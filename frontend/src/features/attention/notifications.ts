import { signal } from "@preact/signals";
import {
  approvalToAttentionItem,
  hasAttentionSnapshot,
  isAttentionPollingActive,
  listApprovals,
  registerAttentionListener,
} from "./api";
import { cardsFromItems } from "./parse";
import { readPollFlags, shouldFetchAttention } from "./poll";
import { attentionCards, attentionHasMore } from "./state";
import type { AttentionCardModel } from "./types";

export const notificationCards = signal<AttentionCardModel[]>([]);
export const notificationRead = signal<Record<string, number>>({});
export const notificationError = signal(false);
export const notificationMore = signal(false);
let owner = "";
let users = 0;
let pending = false;
let generation = 0;
let timer: ReturnType<typeof setInterval> | undefined;

const LOCAL_OWNER = "single-owner";

export function unreadCards(
  cards: AttentionCardModel[],
  read: Record<string, number>,
): AttentionCardModel[] {
  return cards.filter(
    (card) => !(card.id in read) || (read[card.id] ?? 0) < card.updatedAt,
  );
}

function loadRead(): Record<string, number> {
  try {
    const saved = JSON.parse(
      localStorage.getItem("osd.notifications.read:" + owner) || "{}",
    );
    if (!saved || typeof saved !== "object" || Array.isArray(saved)) return {};
    const read: Record<string, number> = {};
    for (const [id, at] of Object.entries(saved)) {
      if (typeof at === "number" && Number.isFinite(at)) read[id] = at;
    }
    return read;
  } catch {
    return {};
  }
}

export function markNotificationRead(card: AttentionCardModel): void {
  if (!owner) return;
  const read = { ...notificationRead.value, [card.id]: card.updatedAt };
  // Store only fact IDs and read revisions. Titles never persist here.
  const bounded = Object.fromEntries(Object.entries(read).slice(-1000));
  notificationRead.value = bounded;
  try {
    localStorage.setItem(
      "osd.notifications.read:" + owner,
      JSON.stringify(bounded),
    );
  } catch {
    /* in-memory state still works */
  }
}

export async function refreshNotifications(): Promise<void> {
  if (pending || (typeof document !== "undefined" && document.hidden)) return;
  pending = true;
  const mine = generation;
  try {
    if (owner !== LOCAL_OWNER) {
      owner = LOCAL_OWNER;
      notificationCards.value = [];
      notificationRead.value = loadRead();
    }
    const page = await listApprovals({ status: "pending" });
    if (mine !== generation) return;
    const items = page.items.map(approvalToAttentionItem);
    notificationCards.value = cardsFromItems(items);
    notificationMore.value = page.next != null;
    notificationError.value = false;
  } catch {
    if (mine === generation) {
      notificationCards.value = [];
      notificationMore.value = false;
      notificationError.value = true;
    }
  } finally {
    pending = false;
  }
}

function syncFromAttentionSnapshot(cards: AttentionCardModel[], hasMore: boolean): void {
  if (users <= 0) return;
  if (owner !== LOCAL_OWNER) {
    owner = LOCAL_OWNER;
    notificationRead.value = loadRead();
  }
  notificationCards.value = cards;
  notificationMore.value = hasMore;
  notificationError.value = false;
}

function syncFromAttentionError(): void {
  if (users <= 0) return;
  notificationCards.value = [];
  notificationMore.value = false;
  notificationError.value = true;
}

const isDashboardPolling = (): boolean =>
  isAttentionPollingActive() && shouldFetchAttention(readPollFlags());

const onVisible = () => {
  if (typeof document !== "undefined" && !document.hidden) {
    if (isDashboardPolling()) return;
    void refreshNotifications();
  }
};

export function subscribeNotifications(): () => void {
  users += 1;
  if (users === 1) {
    registerAttentionListener({
      onSnapshot: syncFromAttentionSnapshot,
      onError: syncFromAttentionError,
    });
    if (isDashboardPolling()) {
      if (hasAttentionSnapshot()) {
        syncFromAttentionSnapshot(attentionCards.value, attentionHasMore.value);
      }
    } else {
      void refreshNotifications();
    }
    timer = setInterval(() => {
      if (isDashboardPolling()) return;
      void refreshNotifications();
    }, 15000);
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
  }
  return () => {
    users -= 1;
    if (!users) {
      generation += 1;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", onVisible);
      registerAttentionListener(null);
      notificationCards.value = [];
      owner = "";
    }
  };
}
