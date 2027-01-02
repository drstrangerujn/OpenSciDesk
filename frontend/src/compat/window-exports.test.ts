import { beforeEach, describe, expect, it } from "vitest";
import { currentId, sSignals } from "../stores";
import { resetStoreFields } from "../stores/signal-field";
import {
  CONTRACT_GLOBAL_NAMES,
  installWindowExports,
  type WindowExportsTarget,
} from "./window-exports";

type SBag = Record<string, unknown>;

function freshTarget(): WindowExportsTarget {
  return {};
}

describe("window.S Proxy", () => {
  let target: WindowExportsTarget;
  let S: SBag;

  beforeEach(() => {
    resetStoreFields();
    target = freshTarget();
    installWindowExports(target);
    S = target.S as SBag;
  });

  it("get returns signal.value and set writes it back", () => {
    expect(S.currentId).toBeNull();
    S.currentId = "frame-1";
    expect(S.currentId).toBe("frame-1");
    expect(currentId.value).toBe("frame-1");
    expect(sSignals.currentId!.value).toBe("frame-1");
  });

  it("covers retained write-path fields (top-level set)", () => {
    const writes: Array<[string, unknown]> = [
      ["annotations", [{ id: "a1" }]],
      ["artifacts", [{ id: "art1" }]],
      ["project", "proj-1"],
      ["activeTab", "files"],
    ];
    for (const [name, value] of writes) {
      S[name] = value;
      expect(S[name], name).toBe(value);
      expect(sSignals[name]!.value, name).toBe(value);
    }
  });

  it("nested dock.open write keeps dock identity", () => {
    const dock = S.dock as { open: boolean; tab: string };
    dock.open = true;
    expect(S.dock).toBe(dock);
    expect((sSignals.dock!.value as { open: boolean }).open).toBe(true);
  });

  it("nested _seqSeen writes keep the cursor object", () => {
    const cursors = S._seqSeen as Record<string, number>;
    cursors.fid = 12;
    expect(S._seqSeen).toBe(cursors);
    expect((sSignals._seqSeen!.value as Record<string, number>).fid).toBe(12);
  });

  it("exposes declared fields as own keys", () => {
    expect("currentId" in S).toBe(true);
    expect("_seqSeen" in S).toBe(true);
    expect(Object.keys(S)).toContain("artifacts");
  });

  it("accepts a dynamic field write that is not in the frozen map", () => {
    S._futureLaneField = { ok: true };
    expect(S._futureLaneField).toEqual({ ok: true });
  });
});

describe("window export layer", () => {
  it("installs every retained contract global as a defined own property", () => {
    expect(CONTRACT_GLOBAL_NAMES.length).toBeGreaterThan(0);
    const target = freshTarget();
    installWindowExports(target);
    for (const name of CONTRACT_GLOBAL_NAMES) {
      expect(Object.prototype.hasOwnProperty.call(target, name), name).toBe(true);
      expect(target[name], name).not.toBeUndefined();
    }
  });

  it("does not overwrite a function a later lane already assigned", () => {
    const target = freshTarget();
    const real = () => "md";
    target.renderMd = real;
    installWindowExports(target);
    expect(target.renderMd).toBe(real);
  });

  it("stubs throw until a later lane assigns the real implementation", () => {
    const target = freshTarget();
    installWindowExports(target);
    expect(() => (target.openViewer as () => void)()).toThrow(/F-05 stub/);
  });
});
