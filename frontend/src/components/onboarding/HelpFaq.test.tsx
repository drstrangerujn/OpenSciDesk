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
});
