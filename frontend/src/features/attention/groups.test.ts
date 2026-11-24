import { describe, expect, it } from "vitest";
import { fileNameOf, groupIsUnread, groupNotificationCards } from "./groups";
import type { AttentionCardModel } from "./types";

function card(id: string, frameId: string, title: string, updatedAt: number): AttentionCardModel {
  return {
    id, sourceKind: "result" as never, sourceId: id, state: "", severity: "info" as never,
    frameId, projectId: "p1", projectName: "课题", title, updatedAt, updatedLabel: "2d",
    actionHint: "", actionLabel: "", kindLabel: "", navigation: { kind: "session" } as never,
  };
}

describe("groupNotificationCards", () => {
  it("folds consecutive file results of one session into one group led by the newest", () => {
    const groups = groupNotificationCards([
      card("result-artifact:a", "s1", "文件已生成 · crc.html", 30),
      card("result-artifact:b", "s1", "文件已生成 · iit.html", 40),
      card("result-artifact:c", "s1", "文件已生成 · make.py", 10),
      card("result-artifact:d", "s2", "文件已生成 · v6.docx", 5),
      card("approval:x", "s2", "需要批准", 50),
    ]);
    expect(groups).toHaveLength(3);
    expect(groups[0]!.cards).toHaveLength(3);
    expect(groups[0]!.files).toEqual(["crc.html", "iit.html", "make.py"]);
    expect(groups[0]!.lead.id).toBe("result-artifact:b");
    expect(groups[1]!.files).toEqual(["v6.docx"]);
    expect(groups[2]!.files).toEqual([]);
  });

  it("never folds non-file cards or cards from different sessions", () => {
    const groups = groupNotificationCards([
      card("approval:1", "s1", "a", 1),
      card("approval:2", "s1", "b", 2),
      card("result-artifact:x", "s1", "文件已生成 · x", 3),
      card("result-artifact:y", "s2", "文件已生成 · y", 4),
    ]);
    expect(groups.map((g) => g.cards.length)).toEqual([1, 1, 1, 1]);
  });

  it("reads file names and unread state", () => {
    expect(fileNameOf(card("result-artifact:a", "s", "plain", 1))).toBe("plain");
    const [group] = groupNotificationCards([
      card("result-artifact:a", "s", "文件已生成 · a", 1),
      card("result-artifact:b", "s", "文件已生成 · b", 2),
    ]);
    expect(groupIsUnread(group!, new Set(["result-artifact:b"]))).toBe(true);
    expect(groupIsUnread(group!, new Set())).toBe(false);
  });
});
