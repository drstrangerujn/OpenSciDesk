import { el } from "./dom";
import { plainCopy } from "../osd/plain-copy";

function preBlock(label: string, text: string): HTMLElement {
  const wrap = el("div", "review-revision-block");
  wrap.appendChild(el("div", "review-revision-label", label));
  const pre = el("pre", "review-revision-text");
  pre.textContent = text;
  wrap.appendChild(pre);
  return wrap;
}

/**
 * Concise banner + collapsible `<details>` with the preserved v1 draft beside
 * the updated v2. Built with textContent only — both sides are model text.
 */
export function mountRevisionNotice(
  target: HTMLElement,
  revisionRound: number,
  v1: string,
  v2: string,
): HTMLElement {
  let notice = target.querySelector(":scope > .review-revision-notice") as HTMLElement | null;
  if (!notice) {
    notice = el("div", "review-revision-notice");
  }
  notice.replaceChildren();
  const banner = el("p", "review-revision-banner", plainCopy("osd.asyncReview.revisedNotice"));
  if (revisionRound > 0) {
    const round = el("span", "review-revision-round", plainCopy("osd.asyncReview.round", revisionRound));
    banner.appendChild(round);
  }
  notice.appendChild(banner);
  const details = el("details", "review-revision-details");
  const summary = el("summary", null, plainCopy("osd.asyncReview.v1Compare"));
  details.appendChild(summary);
  details.appendChild(preBlock(plainCopy("osd.asyncReview.v1Label"), v1));
  details.appendChild(preBlock(plainCopy("osd.asyncReview.v2Label"), v2));
  notice.appendChild(details);
  const md = target.querySelector(":scope > .md");
  if (md) target.insertBefore(notice, md);
  else target.insertBefore(notice, target.firstChild);
  return notice;
}
