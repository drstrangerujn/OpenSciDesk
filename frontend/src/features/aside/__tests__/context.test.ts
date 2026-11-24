// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { insertAsideContextBlock, insertContextReference } from "../../send/composer-context";
import { sourceAnchor } from "../state";

afterEach(() => { document.body.innerHTML = ""; });

describe("inserting contextual references", () => {
  it("updates the selected thread block without replacing the rest of the draft", () => {
    document.body.innerHTML = '<textarea id="composer">My existing draft</textarea>';
    const composer = document.querySelector("textarea")!;
    const input = vi.fn();
    composer.addEventListener("input", input);
    insertAsideContextBlock("Results", "First summary", "results-v1");
    composer.value += "\n\nUser additions";
    insertAsideContextBlock("Results", "Refined summary", "results-v1");
    insertAsideContextBlock("Results", "Refined summary", "results-v1");
    expect(composer.value).toBe("My existing draft\n\n[From side chat · Results]\nRefined summary\n\nUser additions");
    expect(document.activeElement).toBe(composer);
    expect(input).toHaveBeenCalledTimes(2);
  });

  it("distinguishes source anchors across document versions", () => {
    const doc = { path: "结果.docx", artifact_id: "a1", version_id: "v1", session_id: "s1" };
    const first = sourceAnchor(doc, "docx_paragraph", 0, "结果");
    const second = sourceAnchor({ ...doc, version_id: "v2" }, "docx_paragraph", 0, "结果");
    expect(first.anchor_key).not.toBe(second.anchor_key);
    expect(first).toMatchObject({ kind: "docx_paragraph", index: 0, excerpt: "结果", version_id: "v1" });
    document.body.innerHTML = '<textarea id="composer"></textarea>';
    insertContextReference(first.title, first.excerpt, first.anchor_key);
    insertContextReference(first.title, first.excerpt, first.anchor_key);
    expect(document.querySelector("textarea")?.value.match(/结果\.docx/g)).toHaveLength(1);
  });
});
