import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ LANG: "en" }));
vi.mock("../../i18n/runtime", () => ({
  // Live getter: copy.ts reads LANG on every lookup, so the zh test can
  // switch the language between renders.
  get LANG() {
    return mocks.LANG;
  },
  tOptional: () => null,
}));

import { HelpFaq, type FaqTopic } from "./HelpFaq";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & { children?: unknown };
};

function walk(node: unknown, visit: (n: Node) => void): void {
  if (Array.isArray(node)) return node.forEach((child) => walk(child, visit));
  if (!node || typeof node !== "object") return;
  const current = node as Node;
  visit(current);
  walk(current.props?.children, visit);
}

function text(node: unknown): string {
  if (Array.isArray(node)) return node.map(text).join(" ");
  if (typeof node === "string" || typeof node === "number") return String(node);
  return node && typeof node === "object" ? text((node as Node).props?.children) : "";
}

function render(topics: FaqTopic[]): Node {
  return HelpFaq({ topics }) as Node;
}

type V060Topic = Extract<
  FaqTopic,
  "install" | "usage" | "env" | "ssh" | "privacy" | "writing"
>;

const V060_TOPICS: V060Topic[] = [
  "install",
  "usage",
  "env",
  "ssh",
  "privacy",
  "writing",
];

const V060_EXPECTED: Record<V060Topic, { en: string[]; zh: string[] }> = {
  install: {
    en: [
      ".exe",
      ".dmg",
      "SmartScreen",
      "More info",
      "Run anyway",
      "WSL2",
      "Ubuntu",
      "Gatekeeper",
      "right-click",
      "Open Anyway",
    ],
    zh: [
      ".exe",
      ".dmg",
      "SmartScreen",
      "更多信息",
      "仍要运行",
      "WSL2",
      "Ubuntu",
      "Gatekeeper",
      "右键",
      "仍要打开",
    ],
  },
  usage: {
    en: [
      "ChatGPT",
      "API key",
      "Usage & Cost",
      "estimated cost",
      "Plan / Local",
      "USD",
    ],
    zh: ["ChatGPT", "API Key", "用量与费用", "Plan / Local", "订阅/本地", "USD", "$0"],
  },
  env: {
    en: [
      "Tsinghua",
      "USTC",
      "Official",
      "PyPI",
      "Conda",
      "CRAN",
      "Model",
      "Runtime",
      "Scholarly",
      "Storage",
    ],
    zh: [
      "清华",
      "USTC",
      "官方",
      "PyPI",
      "Conda",
      "CRAN",
      "Model",
      "Runtime",
      "Scholarly",
      "Storage",
    ],
  },
  ssh: {
    en: [
      "no institution or hospital",
      "203.0.113.10",
      "one-time server password",
      "never written to disk",
      "Deploy SSH key",
      "passwordless login",
    ],
    zh: [
      "不预置任何机构或医院",
      "203.0.113.10",
      "一次性服务器密码",
      "不会写入磁盘",
      "部署 SSH 公钥",
      "免密登录",
    ],
  },
  privacy: {
    en: [
      "Data health and privacy pre-check",
      "zero-token",
      "Anonymize locally before continuing",
      "never returns raw PII values",
      "PAT_0001",
      "pii-mappings",
      "share bundles",
    ],
    zh: [
      "数据健康与隐私预检",
      "零 Token",
      "一键本地匿名化",
      "不返回原始隐私值",
      "PAT_0001",
      "pii-mappings",
      "分享包",
    ],
  },
  writing: {
    en: [
      "cn-academic-writing",
      ".osd-profile",
      "API keys",
      "SSH hosts",
      "IP addresses",
      "One-click deliverable export",
      "three-line",
      ".docx",
    ],
    zh: [
      "cn-academic-writing",
      ".osd-profile",
      "API Key",
      "SSH 主机",
      "IP 地址",
      "一键交付导出",
      "三线表",
      ".docx",
    ],
  },
};

function faqItems(tree: Node): Node[] {
  const items: Node[] = [];
  walk(tree, (n) => {
    if (n.props?.["data-faq-topic"] !== undefined) items.push(n);
  });
  return items;
}

beforeEach(() => {
  mocks.LANG = "en";
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("HelpFaq", () => {
  it("renders exactly the requested topics as disclosures", () => {
    const tree = render(["plan", "models"]);
    const items: Node[] = [];
    walk(tree, (n) => {
      if (n.props?.["data-faq-topic"] !== undefined) items.push(n);
    });
    expect(items.map((n) => n.props!["data-faq-topic"])).toEqual(["plan", "models"]);
    // Native disclosure elements: keyboard/touch come from <details> itself.
    expect(items.every((n) => n.type === "details")).toBe(true);
    const summaries: Node[] = [];
    walk(tree, (n) => {
      if (n.type === "summary") summaries.push(n);
    });
    expect(summaries).toHaveLength(2);
    expect(summaries.every((n) => typeof n.props!.children === "string")).toBe(true);
  });

  it("answers the plan question with the real self-host flow, no remote sign-in", () => {
    const body = text(render(["plan"]));
    expect(body).toContain("openscidesk chatgpt-plan login");
    expect(body).toContain("API key");
    expect(body.toLowerCase()).toContain("no remote sign-in");
  });

  it("answers an empty model list with manual entry, not a retry promise", () => {
    const body = text(render(["models"]));
    expect(body.toLowerCase()).toContain("enter the model id manually");
    expect(body).toContain("not probed");
  });

  it("answers updates with the local source and administrator handling", () => {
    const body = text(render(["updates"]));
    expect(body.toLowerCase()).toContain("configured on this machine");
    expect(body.toLowerCase()).toContain("self-hosted");
  });

  it("serves the Chinese table in zh and stays silent with no topics", () => {
    mocks.LANG = "zh";
    const body = text(render(["plan", "updates"]));
    expect(body).toContain("ChatGPT 订阅");
    expect(body).toContain("本机");
    expect(text(render([]))).toBe("");
  });

  it("renders the six Lab Turnkey topics as native details/summary disclosures", () => {
    const tree = render(V060_TOPICS);
    const items = faqItems(tree);
    expect(items.map((n) => n.props!["data-faq-topic"])).toEqual(V060_TOPICS);
    expect(items.every((n) => n.type === "details")).toBe(true);

    for (const item of items) {
      expect(item.props!.class).toBe("osd-faq-item");
      const children = item.props!.children;
      expect(Array.isArray(children)).toBe(true);
      const [summary, body] = children as Node[];
      expect(summary?.type).toBe("summary");
      expect(typeof summary?.props?.children).toBe("string");
      expect((summary?.props?.children as string).trim().length).toBeGreaterThan(0);
      expect(body?.type).toBe("div");
      expect(body?.props?.class).toBe("osd-faq-body");
      expect(typeof body?.props?.children).toBe("string");
      expect((body?.props?.children as string).trim().length).toBeGreaterThan(0);
    }

    const summaries: Node[] = [];
    walk(tree, (n) => {
      if (n.type === "summary") summaries.push(n);
    });
    expect(summaries).toHaveLength(V060_TOPICS.length);
    expect(summaries.every((n) => typeof n.props!.children === "string")).toBe(true);
  });

  it.each(V060_TOPICS)("covers %s in both en and zh", (topic) => {
    for (const lang of ["en", "zh"] as const) {
      mocks.LANG = lang;
      const body = text(render([topic]));
      const missing = V060_EXPECTED[topic][lang].filter((needle) => !body.includes(needle));
      expect(missing).toEqual([]);
      expect(body).not.toMatch(/python3\s+-m\s+openai4s/i);
    }
  });

  it("renders every topic in both languages with no raw CLI leaks", () => {
    const allTopics: FaqTopic[] = ["plan", "models", "updates", ...V060_TOPICS];
    for (const lang of ["en", "zh"] as const) {
      mocks.LANG = lang;
      const tree = render(allTopics);
      expect(faqItems(tree)).toHaveLength(allTopics.length);
      const body = text(tree);
      expect(body).not.toMatch(/python3\s+-m\s+openai4s/i);
      const ips = [...body.matchAll(/\b(?:\d{1,3}\.){3}\d{1,3}\b/g)].map((m) => m[0]);
      expect([...new Set(ips)]).toEqual(["203.0.113.10"]);
    }
  });
});
