/**
 * send() behaviour outside refusals (refused-send.test.ts) and the first
 * message of a fresh session (first-send.test.ts).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const wsMock = vi.hoisted(() => ({ sub: vi.fn(), unsub: vi.fn() }));
const loadMock = vi.hoisted(() => ({ loadSessions: vi.fn(async () => {}) }));
vi.mock("../ws/connect", () => wsMock);
vi.mock("../sessions/load", () => loadMock);

import { setLang, t } from "../../i18n/runtime";
import { currentId, project } from "../../stores/session";
import { defaultModel, models } from "../../stores/customize";
import { resetStoreFields } from "../../stores/signal-field";
import {
  resetSessionModelState,
  sessionEffort,
  sessionModelPin,
} from "../customize/models";
import { UPLOAD_STATE } from "../chrome/upload";
import { send } from "./send";
import { closeTurnTicket } from "./ticket";

type FakeEl = Record<string, unknown> & { value: string; children: unknown[] };

function fakeEl(): FakeEl {
  const node: FakeEl = {
    classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
    value: "",
    children: [],
    dataset: {},
    style: {},
    innerHTML: "",
    replaceChildren(...nodes: unknown[]) {
      node.children = [...nodes];
    },
    textContent: "",
    appendChild(child: unknown) {
      node.children.push(child);
      return child;
    },
    remove() {},
    focus() {},
    setAttribute() {},
    removeAttribute() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    scrollTo() {},
  };
  return node;
}

describe("send()", () => {
  const nodes: Record<string, FakeEl> = {};
  let requests: Array<{ path: string; body: Record<string, unknown> }> = [];
  let catalogUp = true;

  function posted(): Array<Record<string, unknown>> {
    return requests.filter((r) => r.path === "/frames/frame_1/message").map((r) => r.body);
  }

  beforeEach(async () => {
    await setLang("en");
    resetStoreFields();
    resetSessionModelState();
    closeTurnTicket();
    UPLOAD_STATE.pending.clear();
    UPLOAD_STATE.failures.clear();
    UPLOAD_STATE.creations.clear();
    for (const id of ["composer", "messages", "composer-hint", "cancel-btn", "send-btn", "workspace"]) {
      nodes[id] = fakeEl();
    }
    vi.stubGlobal("document", {
      querySelector: (sel: string) => nodes[sel.replace(/^#/, "")] ?? null,
      querySelectorAll: () => [],
      getElementById: (id: string) => nodes[id] ?? null,
      createElement: () => fakeEl(),
      createElementNS: () => fakeEl(),
      createTextNode: (text: string) => ({ text }),
      documentElement: fakeEl(),
      body: fakeEl(),
    });
    vi.stubGlobal("window", {});
    requests = [];
    catalogUp = true;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      const path = String(url).replace("/api/v1", "");
      requests.push({ path, body: JSON.parse(String(init?.body || "{}")) });
      if (path === "/skills/catalog" && !catalogUp) {
        return Promise.resolve({ ok: false, status: 503, text: () => Promise.resolve('{"error":"down"}') });
      }
      const body =
        path === "/skills/catalog"
          ? { skills: [{ name: "plot" }] }
          : path === "/frames/frame_1/message"
            ? { request_id: "req-" + requests.length, execution_id: "exec-" + requests.length }
            : {};
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(body)) });
    });
    currentId.value = "frame_1";
    project.value = "proj_1";
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("a programmatic send leaves the user's unrelated draft in the composer", async () => {
    // A permission card's Continue and a plan approval call send() with their
    // own text while the user may be half-way through the next message.
    nodes.composer!.value = "half a thought about the next step";
    await send("Continue with the approved tool call.");
    expect(posted()).toHaveLength(1);
    expect((posted()[0]?.input_data as { request?: string }).request).toBe("Continue with the approved tool call.");
    expect(nodes.composer!.value).toBe("half a thought about the next step");
  });

  it("the composer's own text is cleared once it is sent", async () => {
    nodes.composer!.value = "  plot the growth curve \n";
    await send(nodes.composer!.value);
    expect(posted()).toHaveLength(1);
    expect(nodes.composer!.value).toBe("");
  });

  it("an explicit reasoning level rides the real message transport", async () => {
    models.value = [
      {
        id: "gpt",
        name: "GPT",
        description: "",
        model: "gpt-5.1",
        revision: 1,
        provider: "chatgpt",
        baseUrl: "https://api.openai.com/v1",
        available: true,
        effort: {
          supported: true,
          levels: ["quick", "standard", "deep"],
          default: "standard",
          vendor_effort: { quick: "low", standard: "medium", deep: "high" },
        },
      },
    ];
    defaultModel.value = "gpt";
    sessionModelPin.value = { frameId: "frame_1", profileId: "gpt", revision: 1 };
    sessionEffort.value = "deep";

    await send("plot it");
    expect(posted()).toHaveLength(1);
    expect(posted()[0]?.reasoning_effort).toBe("deep");
  });

  it("an untouched effort control leaves the field off the request", async () => {
    models.value = [
      {
        id: "gpt",
        name: "GPT",
        description: "",
        model: "gpt-5.1",
        revision: 1,
        provider: "chatgpt",
        baseUrl: "",
        available: true,
        effort: {
          supported: true,
          levels: ["quick", "standard", "deep"],
          default: "standard",
          vendor_effort: { quick: "low", standard: "medium", deep: "high" },
        },
      },
    ];
    defaultModel.value = "gpt";
    sessionModelPin.value = { frameId: "frame_1", profileId: "gpt", revision: 1 };
    sessionEffort.value = null;

    await send("plot it");
    expect(posted()).toHaveLength(1);
    expect(posted()[0]).not.toHaveProperty("reasoning_effort");
  });

  it("a /skill send after a failed catalog read still gets its directive next time", async () => {
    const directive = t("skill.invokeDirective", "plot");
    catalogUp = false;
    await send("/plot the growth curve");
    expect(String((posted()[0]?.input_data as { request?: string }).request)).not.toContain(directive);

    catalogUp = true;
    closeTurnTicket();
    await send("/plot it again");
    expect(String((posted()[1]?.input_data as { request?: string }).request)).toContain(directive);
    expect(requests.filter((r) => r.path === "/skills/catalog")).toHaveLength(2);
  });

  it("attaches structured artifact_refs on send, omits when empty, and clears chips afterwards", async () => {
    const {
      addComposerStructuredRef,
      clearComposerStructuredRefs,
      composerStructuredRefs,
    } = await import("./composer-context");
    const { renderComposerRefChips } = await import("../sessions/transcript");
    const refsHost = fakeEl();
    nodes["composer-refs"] = refsHost;
    clearComposerStructuredRefs();

    // Omitted when no structured refs are attached.
    await send("plain message");
    expect(posted()[0]).not.toHaveProperty("artifact_refs");

    addComposerStructuredRef({
      key: "cell-a1",
      artifact_id: "tbl-1",
      version_id: "v2",
      filename: "results.csv",
      locator: { kind: "csv_cell", row: 4, column: "p_adj" },
    });
    renderComposerRefChips();
    expect(refsHost.children).toHaveLength(1);

    closeTurnTicket();
    await send("check p_adj in row 4");
    expect(posted()).toHaveLength(2);
    expect(posted()[1]?.artifact_refs).toEqual([
      {
        artifact_id: "tbl-1",
        version_id: "v2",
        filename: "results.csv",
        locator: { kind: "csv_cell", row: 4, column: "p_adj" },
      },
    ]);
    expect(composerStructuredRefs.value).toEqual([]);
  });
});
