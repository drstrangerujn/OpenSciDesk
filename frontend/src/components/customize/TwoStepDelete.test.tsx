import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const hookState: unknown[] = [];
let hookCursor = 0;
const effects: Array<() => void> = [];

vi.mock("preact/hooks", () => ({
  useState: (initial: unknown) => {
    const index = hookCursor++;
    if (hookState.length === index) {
      hookState.push(typeof initial === "function" ? (initial as () => unknown)() : initial);
    }
    return [
      hookState[index],
      (value: unknown) => {
        hookState[index] =
          typeof value === "function" ? (value as (prev: unknown) => unknown)(hookState[index]) : value;
      },
    ];
  },
  useRef: (initial: unknown) => {
    const index = hookCursor++;
    if (hookState.length === index) hookState.push({ current: initial });
    return hookState[index];
  },
  useEffect: (fn: () => void, deps: unknown[]) => {
    const index = hookCursor++;
    const old = hookState[index] as unknown[] | undefined;
    if (old && deps.every((value, i) => value === old[i])) return;
    hookState[index] = deps;
    effects.push(() => void fn());
  },
}));

// The shared Icon table is not under test here.
vi.mock("./icons", () => ({ Icon: () => null }));

import { TwoStepDelete } from "./TwoStepDelete";

type Node = {
  type?: unknown;
  props?: Record<string, unknown> & {
    children?: unknown;
    onClick?: () => void;
    onKeyDown?: (e: { key: string; preventDefault: () => void }) => void;
  };
};

function walk(node: unknown, visit: (n: Node) => void): void {
  if (Array.isArray(node)) return node.forEach((child) => walk(child, visit));
  if (!node || typeof node !== "object") return;
  const current = node as Node;
  visit(current);
  walk(current.props?.children, visit);
}

function find(node: unknown, match: (n: Node) => boolean): Node | null {
  const hits: Node[] = [];
  walk(node, (n) => {
    if (match(n)) hits.push(n);
  });
  return hits[0] ?? null;
}

const base = {
  question: "Delete profile p1?",
  confirmLabel: "Delete",
  cancelLabel: "Cancel",
  title: "Delete",
};

type Overrides = Partial<typeof base> & { label?: string };

function renderIcon(overrides: Overrides = {}): Node {
  hookCursor = 0;
  return TwoStepDelete({ ...base, ...overrides, onConfirm: () => undefined }) as Node;
}

function renderControlled(onConfirm: () => void): Node {
  hookCursor = 0;
  return TwoStepDelete({ ...base, onConfirm }) as Node;
}

function runEffects(): void {
  effects.splice(0).forEach((effect) => effect());
}

beforeEach(() => {
  hookState.length = 0;
  hookCursor = 0;
  effects.length = 0;
});

afterEach(() => {
  vi.useRealTimers();
});

describe("TwoStepDelete", () => {
  it("starts as the trigger only; the question appears on the first press", () => {
    const idle = renderIcon();
    expect(find(idle, (n) => typeof n.props?.onClick === "function")).not.toBeNull();
    expect(find(idle, (n) => n.props?.role === "group")).toBeNull();

    const trigger = find(idle, (n) => typeof n.props?.onClick === "function")!;
    trigger.props!.onClick!();
    const armed = renderIcon();
    const group = find(armed, (n) => n.props?.role === "group");
    expect(group).not.toBeNull();
    expect(group!.props!["aria-label"]).toBe("Delete profile p1?");
  });

  it("deletes on the second press, exactly once, and disarms", () => {
    const onConfirm = vi.fn();
    const idle = renderControlled(onConfirm);
    find(idle, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    const armed = renderControlled(onConfirm);
    const confirm = find(
      armed,
      (n) => typeof n.props?.onClick === "function" && n.props?.class === "outline-btn small danger",
    )!;
    confirm.props!.onClick!();
    expect(onConfirm).toHaveBeenCalledTimes(1);
    const disarmed = renderControlled(onConfirm);
    expect(find(disarmed, (n) => n.props?.role === "group")).toBeNull();
  });

  it("cancel and Escape disarm without deleting", () => {
    const onConfirm = vi.fn();

    let tree = renderControlled(onConfirm);
    find(tree, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    tree = renderControlled(onConfirm);
    const cancel = find(
      tree,
      (n) => typeof n.props?.onClick === "function" && n.props?.class === "outline-btn small",
    )!;
    cancel.props!.onClick!();
    expect(onConfirm).not.toHaveBeenCalled();
    expect(find(renderControlled(onConfirm), (n) => n.props?.role === "group")).toBeNull();

    tree = renderControlled(onConfirm);
    find(tree, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    tree = renderControlled(onConfirm);
    const group = find(tree, (n) => n.props?.role === "group")!;
    group.props!.onKeyDown!({ key: "Escape", preventDefault: () => undefined });
    expect(onConfirm).not.toHaveBeenCalled();
    expect(find(renderControlled(onConfirm), (n) => n.props?.role === "group")).toBeNull();
  });

  it("disarms itself after the timeout without deleting", () => {
    vi.useFakeTimers();
    const onConfirm = vi.fn();
    let tree = renderControlled(onConfirm);
    find(tree, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    // Re-render while armed: the armed pass schedules the auto-disarm timer.
    tree = renderControlled(onConfirm);
    expect(find(tree, (n) => n.props?.role === "group")).not.toBeNull();
    runEffects();
    vi.advanceTimersByTime(6000);
    expect(onConfirm).not.toHaveBeenCalled();
    tree = renderControlled(onConfirm);
    expect(find(tree, (n) => n.props?.role === "group")).toBeNull();
  });

  it("keeps two rows independent: arming one arms only that row's question", () => {
    const first = vi.fn();
    const second = vi.fn();
    const rowA = { ...base, question: "Delete A?", onConfirm: first };
    const rowB = { ...base, question: "Delete B?", onConfirm: second };

    // Row A occupies hook slots 0-5 (state, three refs, two effects); row B
    // starts at 6: two mounted instances.
    hookCursor = 0;
    const a = TwoStepDelete(rowA) as Node;
    find(a, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    hookCursor = 0;
    expect(
      find(TwoStepDelete(rowA) as Node, (n) => n.props?.role === "group")!.props!["aria-label"],
    ).toBe("Delete A?");

    hookCursor = 6;
    const b = TwoStepDelete(rowB) as Node;
    // B is still idle with its own trigger while A is armed.
    expect(find(b, (n) => n.props?.role === "group")).toBeNull();
    find(b, (n) => typeof n.props?.onClick === "function")!.props!.onClick!();
    hookCursor = 6;
    const bArmed = TwoStepDelete(rowB) as Node;
    expect(
      find(bArmed, (n) => n.props?.role === "group")!.props!["aria-label"],
    ).toBe("Delete B?");

    // Confirming B deletes B, never A.
    find(
      bArmed,
      (n) => typeof n.props?.onClick === "function" && n.props?.class === "outline-btn small danger",
    )!.props!.onClick!();
    expect(second).toHaveBeenCalledTimes(1);
    expect(first).not.toHaveBeenCalled();
  });

  it("offers a text trigger when no icon is given", () => {
    const idle = renderIcon({ label: "Discard this draft" });
    const trigger = find(idle, (n) => typeof n.props?.onClick === "function")!;
    expect(trigger.props!.class).toBe("outline-btn small");
    expect(trigger.props!.children).toBe("Discard this draft");
  });
});
