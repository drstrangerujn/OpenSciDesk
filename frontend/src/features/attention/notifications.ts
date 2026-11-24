import { signal } from "@preact/signals";
import { api } from "../sessions/api";
import { cardsFromItems, parseAttentionPage } from "./parse";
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

export function unreadCards(cards: AttentionCardModel[], read: Record<string, number>): AttentionCardModel[] {
  return cards.filter((card) => !(card.id in read) || (read[card.id] ?? 0) < card.updatedAt);
}

function loadRead(): Record<string, number> {
  try {
    const saved = JSON.parse(localStorage.getItem("osd.notifications.read:" + owner) || "{}");
    if (!saved || typeof saved !== "object" || Array.isArray(saved)) return {};
    const read: Record<string, number> = {};
    for (const [id, at] of Object.entries(saved)) {
      if (typeof at === "number" && Number.isFinite(at)) read[id] = at;
    }
    return read;
  } catch { return {}; }
}

export function markNotificationRead(card: AttentionCardModel): void {
  if (!owner) return;
  const read = { ...notificationRead.value, [card.id]: card.updatedAt };
  // Store only fact IDs and read revisions. Titles and other users' content never persist here.
  const bounded = Object.fromEntries(Object.entries(read).slice(-1000));
  notificationRead.value = bounded;
  try { localStorage.setItem("osd.notifications.read:" + owner, JSON.stringify(bounded)); } catch { /* in-memory state still works */ }
}

export async function refreshNotifications(): Promise<void> {
  if (pending || document.hidden) return;
  pending = true;
  const mine = generation;
  try {
    const me = await api("/auth/me") as { team_mode?: boolean; user?: { id?: string } };
    if (mine !== generation) return;
    const account = me.team_mode ? me.user?.id : "single-owner";
    if (!account) throw new Error("no account");
    if (owner !== account) {
      owner = account;
      notificationCards.value = [];
      notificationRead.value = loadRead();
    }
    const page = parseAttentionPage(await api("/attention?limit=50&include_results=1"));
    if (mine !== generation) return;
    notificationCards.value = cardsFromItems(page.items);
    notificationMore.value = page.has_more;
    notificationError.value = false;
  } catch {
    if (mine === generation) {
      notificationCards.value = [];
      notificationMore.value = false;
      notificationError.value = true;
    }
  } finally { pending = false; }
}

const onVisible = () => { if (!document.hidden) void refreshNotifications(); };
export function subscribeNotifications(): () => void {
  users += 1;
  if (users === 1) {
    void refreshNotifications();
    timer = setInterval(() => { void refreshNotifications(); }, 15000);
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
      notificationCards.value = [];
      owner = "";
    }
  };
}
