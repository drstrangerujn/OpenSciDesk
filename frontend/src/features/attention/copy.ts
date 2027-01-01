import { LANG, tOptional } from "../../i18n/runtime";

/**
 * M-02 / v2 Attention & Approvals copy. Feature-local so the generated
 * `i18n/en.ts` / `zh.ts` extract is not rewritten.
 */
const COPY: Record<"zh" | "en", Record<string, string>> = {
  zh: {
    "attention.title": "需要处理",
    "attention.empty": "没有需要处理的事项",
    "attention.untitled": "未命名会话",
    "attention.kind.running": "运行中",
    "attention.kind.queued": "排队中",
    "attention.kind.approval": "待批准",
    "attention.kind.recovery": "可恢复失败",
    "attention.kind.blocked": "只读",
    "attention.kind.compute": "远程计算",
    "attention.hint.watch": "查看进度",
    "attention.hint.approve": "去批准",
    "attention.hint.restore": "去恢复",
    "attention.hint.retry": "去重试",
    "attention.hint.inspect": "去查看",
    "attention.hint.queue": "排队第 {0} 位",
    "attention.meta.project": "{0}",
    "attention.severity.high": "高",
    "attention.severity.medium": "中",
    "attention.severity.low": "低",

    "attention.approval.approve": "批准",
    "attention.approval.deny": "拒绝",
    "attention.approval.scope": "授权范围",
    "attention.approval.scope.once": "仅本次",
    "attention.approval.scope.session": "本会话",
    "attention.approval.scope.project": "本课题",
    "attention.approval.answerPlaceholder": "可选回复或拒绝原因…",
    "attention.approval.actionChanged": "待审批操作内容已变更，已自动刷新最新内容，请核对后再决定。",
    "attention.approval.alreadyDecided": "该审批已被处理，列表已刷新。",
    "attention.approval.failed": "审批操作失败：{0}",
    "attention.grants.title": "常驻授权",
    "attention.grants.revoke": "撤销",
    "attention.grants.scope.session": "会话授权",
    "attention.grants.scope.project": "课题授权",
  },
  en: {
    "attention.title": "Needs attention",
    "attention.empty": "Nothing needs attention",
    "attention.untitled": "Untitled session",
    "attention.kind.running": "Running",
    "attention.kind.queued": "Queued",
    "attention.kind.approval": "Pending approval",
    "attention.kind.recovery": "Recoverable failure",
    "attention.kind.blocked": "View only",
    "attention.kind.compute": "Remote compute",
    "attention.hint.watch": "Watch",
    "attention.hint.approve": "Approve",
    "attention.hint.restore": "Restore",
    "attention.hint.retry": "Retry",
    "attention.hint.inspect": "Inspect",
    "attention.hint.queue": "Queue position {0}",
    "attention.meta.project": "{0}",
    "attention.severity.high": "High",
    "attention.severity.medium": "Medium",
    "attention.severity.low": "Low",

    "attention.approval.approve": "Approve",
    "attention.approval.deny": "Deny",
    "attention.approval.scope": "Scope",
    "attention.approval.scope.once": "Once",
    "attention.approval.scope.session": "Session",
    "attention.approval.scope.project": "Project",
    "attention.approval.answerPlaceholder": "Optional answer or reason…",
    "attention.approval.actionChanged": "The pending action changed since it was displayed. Refreshed — please review before deciding.",
    "attention.approval.alreadyDecided": "This approval was already decided. List refreshed.",
    "attention.approval.failed": "Approval failed: {0}",
    "attention.grants.title": "Standing grants",
    "attention.grants.revoke": "Revoke",
    "attention.grants.scope.session": "Session grant",
    "attention.grants.scope.project": "Project grant",
  },
};

export function attentionT(key: string, ...args: unknown[]): string {
  const fromDict = tOptional(key);
  const table = COPY[LANG] || COPY.en;
  let s = fromDict != null ? fromDict : table[key] || COPY.en[key] || key;
  if (args.length) {
    s = String(s).replace(/\{(\d+)\}/g, (m, i) =>
      args[+i] != null ? String(args[+i]) : m,
    );
  }
  return s;
}
