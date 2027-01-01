import { copyLookup, type CopyTable } from "../../i18n/copy";

const COPY: CopyTable = {
  en: {
    "review.title": "Scientific Review",
    "review.subtitle": "Fast deterministic gates and methodological review.",
    "review.empty": "No reviews yet for this session.",
    "review.loading": "Loading reviews…",
    "review.run": "Run review",
    "review.running": "Reviewing…",
    "review.refresh": "Refresh",
    "review.fix": "Fix issues",
    "review.fixing": "Starting fix…",
    "review.fixAttempts": "Fix attempts: {0}/2",
    "review.dismiss": "Dismiss",
    "review.reopen": "Reopen",
    "review.noFindings": "No findings reported.",

    "review.badge.checks_passed": "Checks passed",
    "review.badge.needs_attention": "Needs attention",
    "review.badge.not_checked": "Not checked",

    "review.severity.blocker": "Blocker",
    "review.severity.major_methodological": "Major",
    "review.severity.advisory": "Advisory",

    "review.status.open": "Open",
    "review.status.fixed": "Fixed",
    "review.status.dismissed": "Dismissed",

    "review.meta.gates": "Gates: {0}",
    "review.meta.llm": "Model check: {0}",
    "review.meta.model": "Model: {0}",
    "review.meta.latency": "{0} ms",
    "review.meta.openCount": "{0} open",
    "review.meta.quote": "Quote",
    "review.meta.problem": "Problem",
    "review.meta.fix": "Suggested fix",

    "review.error.fix_limit": "Automatic repair limit reached (maximum 2 attempts) or no open blocker/major findings remain.",
    "review.error.reviewer_unavailable": "The scientific reviewer is currently unavailable.",
    "review.error.read_only_chat": "This session is read-only and cannot start a repair turn.",
    "review.error.not_found": "Review or finding was not found.",
    "review.error.unknown": "Review request failed: {0}",
  },
  zh: {
    "review.title": "科学快审",
    "review.subtitle": "确定性硬门禁与方法学审校。",
    "review.empty": "当前会话尚无审校记录。",
    "review.loading": "正在读取审校记录…",
    "review.run": "运行审校",
    "review.running": "审校中…",
    "review.refresh": "刷新",
    "review.fix": "一键修复",
    "review.fixing": "正在发起修复…",
    "review.fixAttempts": "修复尝试：{0}/2",
    "review.dismiss": "忽略",
    "review.reopen": "重新打开",
    "review.noFindings": "未发现问题。",

    "review.badge.checks_passed": "检查通过",
    "review.badge.needs_attention": "需要关注",
    "review.badge.not_checked": "未检查",

    "review.severity.blocker": "阻断",
    "review.severity.major_methodological": "重要",
    "review.severity.advisory": "建议",

    "review.status.open": "待处理",
    "review.status.fixed": "已修复",
    "review.status.dismissed": "已忽略",

    "review.meta.gates": "门禁：{0}",
    "review.meta.llm": "模型审校：{0}",
    "review.meta.model": "模型：{0}",
    "review.meta.latency": "{0} ms",
    "review.meta.openCount": "{0} 项待处理",
    "review.meta.quote": "原文引用",
    "review.meta.problem": "问题",
    "review.meta.fix": "修改建议",

    "review.error.fix_limit": "已达到自动修复上限（最多 2 次），或已无待处理的阻断/重要问题。",
    "review.error.reviewer_unavailable": "科学审校服务当前不可用。",
    "review.error.read_only_chat": "当前会话为只读，无法发起修复回合。",
    "review.error.not_found": "未找到对应的审校记录或问题项。",
    "review.error.unknown": "审校请求失败：{0}",
  },
};

export const reviewT = copyLookup(COPY);

export function reviewCopyKeys(): { en: string[]; zh: string[] } {
  return { en: Object.keys(COPY.en).sort(), zh: Object.keys(COPY.zh).sort() };
}
