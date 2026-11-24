import type { AttentionCardModel } from "./types";

/**
 * Notification groups for the bell. Fifty "文件已生成 · x.html" rows from one
 * session read as noise; consecutive file results of the same session fold
 * into one row ("生成 4 个文件") whose click opens the newest file. Everything
 * else stays one row per card, in the server's order.
 */
export type NotificationGroup = {
  key: string;
  /** Newest card: its navigation, time and title stand for the group. */
  lead: AttentionCardModel;
  cards: AttentionCardModel[];
  /** File names of a folded file group, newest first. */
  files: string[];
};

const FILE_PREFIX = "result-artifact:";

export function isFileResult(card: AttentionCardModel): boolean {
  return card.id.startsWith(FILE_PREFIX);
}

/** "文件已生成 · crc.html" -> "crc.html"; a title without the separator is kept whole. */
export function fileNameOf(card: AttentionCardModel): string {
  const at = card.title.indexOf(" · ");
  return at >= 0 ? card.title.slice(at + 3) : card.title;
}

export function groupNotificationCards(cards: AttentionCardModel[]): NotificationGroup[] {
  const groups: NotificationGroup[] = [];
  for (const card of cards) {
    const prev = groups[groups.length - 1];
    if (
      prev &&
      isFileResult(card) &&
      isFileResult(prev.lead) &&
      card.frameId &&
      card.frameId === prev.lead.frameId
    ) {
      prev.cards.push(card);
      prev.files.push(fileNameOf(card));
      if (card.updatedAt > prev.lead.updatedAt) prev.lead = card;
      continue;
    }
    groups.push({
      key: isFileResult(card) && card.frameId ? `files:${card.frameId}:${card.id}` : card.id,
      lead: card,
      cards: [card],
      files: isFileResult(card) ? [fileNameOf(card)] : [],
    });
  }
  return groups;
}

export function groupIsUnread(group: NotificationGroup, unreadIds: ReadonlySet<string>): boolean {
  return group.cards.some((card) => unreadIds.has(card.id));
}
