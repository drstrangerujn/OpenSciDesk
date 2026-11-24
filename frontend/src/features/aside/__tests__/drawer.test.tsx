// @vitest-environment jsdom
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AsideDrawer } from "../AsideDrawer";
import { openAside } from "../state";

const root = document.createElement("div");
afterEach(async () => {
  await act(() => render(null, root));
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe("AsideDrawer", () => {
  it("saves and reopens an anchor-scoped exchange, then explicitly copies the reply", async () => {
    const asideId = "a".repeat(32);
    const anchor = { session_id: "s1", anchor_key: "result-v1", title: "Results", excerpt: "Sample count 25." };
    const thread = { ...anchor, aside_id: asideId };
    const messages = [
      { message_id: 1, role: "user", content: "How many?" },
      { message_id: 2, role: "assistant", content: "There are 25 samples." },
    ];
    let persisted = false;
    const fetch = vi.fn(async (url: string, init: RequestInit) => {
      if (url.endsWith("/messages") && init.method === "POST") {
        expect(JSON.parse(String(init.body))).toMatchObject({ content: "How many?" });
        persisted = true;
        return Response.json({ thread, messages });
      }
      if (url.endsWith(asideId)) return Response.json({ thread, messages });
      if (init.method === "POST") return Response.json({ thread, messages: [] });
      return Response.json({ threads: persisted ? [thread] : [] });
    });
    vi.stubGlobal("fetch", fetch);
    const composer = document.createElement("textarea");
    composer.id = "composer";
    composer.value = "Main draft";
    document.body.append(root, composer);
    await act(() => render(<AsideDrawer scope={{ session_id: "s1" }} visible />, root));
    await act(() => openAside(anchor));

    const form = root.querySelector("form")!;
    const question = form.querySelector("textarea")!;
    await act(() => {
      question.value = "How many?";
      question.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const send = form.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    await vi.waitFor(() => expect(send.disabled).toBe(false));
    await act(() => send.click());
    await vi.waitFor(() => expect(root.textContent).toContain("There are 25 samples."));
    expect(composer.value).toBe("Main draft");
    expect(fetch.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(2);

    await act(() => root.querySelector<HTMLButtonElement>('[aria-label="关闭侧栏追问"]')!.click());
    await act(() => openAside(anchor));
    await vi.waitFor(() => expect(root.textContent).toContain("There are 25 samples."));
    await act(() => [...root.querySelectorAll("button")].find((button) => button.textContent === "带回主对话")!.click());
    expect(composer.value).toBe("Main draft\n\n[From side chat · Results]\nThere are 25 samples.");
    expect(document.activeElement).toBe(composer);
  });
});
