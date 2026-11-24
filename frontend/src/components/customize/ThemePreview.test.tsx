import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock("../../i18n", () => ({ t: mocks.t }));

import { ThemePreview } from "./ThemePreview";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & {
    children?: unknown;
    onChange?: () => void;
  };
};

function walk(node: unknown, visit: (n: Node) => void): void {
  if (Array.isArray(node)) return node.forEach((child) => walk(child, visit));
  if (!node || typeof node !== "object") return;
  const current = node as Node;
  visit(current);
  if (typeof current.type === "function") {
    // MiniWindow / MiniHalf are hook-free helpers; expand them the way the
    // renderer would so the class-carrying spans are visible.
    walk((current.type as (props: unknown) => unknown)(current.props), visit);
    return;
  }
  walk(current.props?.children, visit);
}

function find(node: unknown, match: (n: Node) => boolean): Node | null {
  const hits: Node[] = [];
  walk(node, (n) => {
    if (match(n)) hits.push(n);
  });
  return hits[0] ?? null;
}

function render(value: string): Node {
  return ThemePreview({ value: value as never, onPick: () => undefined }) as Node;
}

describe("ThemePreview", () => {
  it("is a radiogroup of three same-named radios bound to the current mode", () => {
    const tree = render("dark");
    expect(find(tree, (n) => n.props?.role === "radiogroup")).not.toBeNull();
    const radios: Node[] = [];
    walk(tree, (n) => {
      if (n.props?.type === "radio") radios.push(n);
    });
    expect(radios.map((r) => r.props!.value)).toEqual(["light", "dark", "system"]);
    // One shared name: native arrow-key navigation across the group.
    expect(new Set(radios.map((r) => r.props!.name))).toEqual(new Set(["osd-theme-choice"]));
    const checked = radios.filter((r) => r.props!.checked === true);
    expect(checked).toHaveLength(1);
    expect(checked[0]!.props!.value).toBe("dark");
  });

  it("moves the check and reports the pick through onPick", () => {
    const onPick = vi.fn();
    const tree = ThemePreview({ value: "light", onPick }) as Node;
    const inputs: Node[] = [];
    walk(tree, (n) => {
      if (n.props?.type === "radio") inputs.push(n);
    });
    const system = inputs.find((r) => r.props!.value === "system")!;
    expect(system.props!.checked).toBe(false);
    system.props!.onChange!();
    expect(onPick).toHaveBeenCalledWith("system");
  });

  it("previews each mode with a fixed-palette miniature carrying Chinese UI copy", () => {
    const tree = render("system");
    const minis: Node[] = [];
    walk(tree, (n) => {
      if (typeof n.props?.class === "string" && String(n.props.class).includes("theme-mini")) {
        minis.push(n);
      }
    });
    const classes = minis.map((m) => String(m.props!.class));
    expect(classes.some((c) => c.includes("theme-mini-light"))).toBe(true);
    expect(classes.some((c) => c.includes("theme-mini-dark"))).toBe(true);
    expect(classes.some((c) => c.includes("theme-mini-split"))).toBe(true);
    // The minis are decorative; the accessible name is the radio's label.
    // (Half/minor spans share the class prefix; only the top-level minis,
    // "theme-mini …", carry the aria-hidden themselves.)
    const tops = minis.filter((m) => String(m.props!.class).includes("theme-mini "));
    expect(tops).toHaveLength(3);
    expect(tops.every((m) => m.props!["aria-hidden"] === "true")).toBe(true);
    const text: string[] = [];
    walk(tree, (n) => {
      if (typeof n.props?.children === "string") text.push(n.props.children);
    });
    expect(text).toContain("研究工作台");
    expect(text).toContain("分析这组数据");
    expect(text).toContain("发送");
  });

  it("names each option with the existing theme labels", () => {
    const tree = render("light");
    const labels: Node[] = [];
    walk(tree, (n) => {
      if (n.props?.["aria-label"] !== undefined && n.props?.type === "radio") {
        labels.push(n);
      }
    });
    expect(labels.map((n) => n.props!["aria-label"])).toEqual([
      "theme.light",
      "theme.dark",
      "theme.system",
    ]);
  });
});
