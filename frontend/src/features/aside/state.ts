import type { DocumentInput } from "../osd/api";
import type { AsideAnchor } from "./api";

export const OPEN_ASIDE_EVENT = "osd:open-aside";

export function sourceAnchor(
  source: DocumentInput,
  kind: "docx_paragraph" | "pdf_page",
  index: number,
  excerpt: string,
): AsideAnchor {
  const { session_id, project_id, artifact_id, version_id, path } = source;
  const position = kind === "docx_paragraph" ? "段落 " + index : "第 " + index + " 页";
  return {
    session_id, project_id, artifact_id, version_id, kind, index, target: path,
    anchor_key: JSON.stringify([artifact_id ?? path, version_id ?? "", kind, index]),
    title: [path, position, version_id].filter(Boolean).join(" · "),
    excerpt: excerpt.trim().slice(0, 2400),
  };
}

export function openAside(anchor: AsideAnchor): void {
  window.dispatchEvent(new CustomEvent(OPEN_ASIDE_EVENT, { detail: anchor }));
}
