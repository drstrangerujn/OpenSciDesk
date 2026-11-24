// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderMd } from "../md/render";
import { bindCodeCopy, resetCodeCopyBinding } from "../md/copy";
import { addLiveStep, buildStepCard, renderStoredStep, updateLiveStep } from "../send/step";
import { stepEls } from "../../stores/stream";

const mocks = vi.hoisted(() => ({
  openViewer: vi.fn(),
  dockOpen: vi.fn(),
  openArtifactRef: vi.fn(),
  send: vi.fn(),
  messages: [] as unknown[],
}));

vi.mock("../artifacts/ui", () => ({
  dockOpen: mocks.dockOpen,
  openViewer: mocks.openViewer,
  openArtifactRef: mocks.openArtifactRef,
}));

vi.mock("../messages/scroll", () => ({ down: vi.fn() }));
vi.mock("../messages/stream", () => ({
  ensure: () => {
    let wrap = document.getElementById("live-wrap");
    if (!wrap) {
      wrap = document.createElement("div");
      wrap.id = "live-wrap";
      document.body.appendChild(wrap);
    }
    return { wrap, md: document.createElement("div"), text: "" };
  },
  sealText: vi.fn(),
}));

describe("interactive ask_user cards, artifact chips, and auto-open figures", () => {
  beforeEach(() => {
    document.body.innerHTML = '<div id="messages"></div><textarea id="composer"></textarea>';
    stepEls.value = Object.create(null);
    mocks.openViewer.mockClear();
    mocks.dockOpen.mockClear();
    mocks.openArtifactRef.mockClear();
    mocks.send.mockClear();
    resetCodeCopyBinding();
    (globalThis as Record<string, unknown>).send = mocks.send;
    (globalThis as Record<string, unknown>).openArtifactRef = mocks.openArtifactRef;
  });

  afterEach(() => {
    delete (globalThis as Record<string, unknown>).send;
    delete (globalThis as Record<string, unknown>).openArtifactRef;
    document.body.innerHTML = "";
    resetCodeCopyBinding();
  });

  it("renders interactive single-select and multi-select ask_user cards with double-click guard", () => {
    const single = buildStepCard({
      step_id: "ask-1",
      kind: "ask_user",
      title: "Select differential expression test",
      status: "done",
      input: {
        question: "Choose DE framework",
        reason: "Sample size n=6 donors",
        options: ["(Recommended) Pseudobulk DESeq2", "Wilcoxon cell-level"],
        allow_multiple: false,
      },
    });
    expect(single.card.classList.contains("open")).toBe(true);
    expect(single.card.textContent).toContain("推荐");
    const buttons = single.card.querySelectorAll<HTMLButtonElement>(".osd-ask-opt");
    expect(buttons).toHaveLength(2);
    buttons[0]!.click();
    buttons[1]!.click();
    expect(mocks.send).toHaveBeenCalledTimes(1);
    expect(mocks.send).toHaveBeenCalledWith("(Recommended) Pseudobulk DESeq2");

    mocks.send.mockClear();
    const multi = buildStepCard({
      step_id: "ask-2",
      kind: "ask_user",
      title: "Pick plots",
      status: "done",
      input: {
        question: "Select outputs to generate",
        options: ["UMAP", "Volcano", "Heatmap"],
        allow_multiple: true,
      },
    });
    const checks = multi.card.querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
    expect(checks).toHaveLength(3);
    checks[0]!.checked = true;
    checks[2]!.checked = true;
    multi.card.querySelector<HTMLButtonElement>(".osd-ask-submit")!.click();
    expect(mocks.send).toHaveBeenCalledWith("UMAP；Heatmap");
  });

  it("renders clickable {{artifact:ID}} chips outside inline code and dispatches openArtifactRef", () => {
    const html = renderMd("See figure {{artifact:art_42}} and literal `{{artifact:raw}}`.");
    const container = document.getElementById("messages")!;
    container.innerHTML = html;
    const chips = container.querySelectorAll<HTMLButtonElement>(".osd-art-ref");
    expect(chips).toHaveLength(1);
    expect(chips[0]!.dataset.artifactRef).toBe("art_42");
    expect(container.textContent).toContain("{{artifact:raw}}");

    bindCodeCopy(document);
    chips[0]!.click();
    expect(mocks.openArtifactRef).toHaveBeenCalledWith("art_42");

    expect(renderMd("Ref {{artifact:art_9}}", { resources: "none" })).not.toContain("<button");
  });

  it("auto-opens newly completed visual artifacts on live updates without triggering on history replay", () => {
    const artPayload = {
      artifacts: [
        {
          artifact_id: "art-img-1",
          filename: "volcano.png",
          content_type: "image/png",
          version_id: "v1",
        },
      ],
    };

    renderStoredStep({
      step_id: "hist-1",
      kind: "artifact",
      title: "Saved volcano.png",
      status: "done",
      output: artPayload,
    });
    expect(mocks.openViewer).not.toHaveBeenCalled();

    addLiveStep({
      step_id: "live-1",
      kind: "artifact",
      title: "Saving volcano.png",
      status: "running",
      input: { files: ["volcano.png"] },
    });
    expect(mocks.openViewer).not.toHaveBeenCalled();

    updateLiveStep({
      step_id: "live-1",
      status: "done",
      output: artPayload,
    });
    expect(mocks.dockOpen).toHaveBeenCalledTimes(1);
    expect(mocks.openViewer).toHaveBeenCalledTimes(1);
    expect(mocks.openViewer.mock.calls[0]?.[0]).toMatchObject({
      artifact_id: "art-img-1",
      filename: "volcano.png",
    });
  });
});
