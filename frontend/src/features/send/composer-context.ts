function findBlock(draft: string, block: string): number {
  let at = draft.indexOf(block);
  while (at !== -1) {
    const end = at + block.length;
    if ((!at || draft[at - 1] === "\n") && (end === draft.length || draft[end] === "\n")) return at;
    at = draft.indexOf(block, at + 1);
  }
  return -1;
}

const inserted = new WeakMap<HTMLTextAreaElement, Map<string, string>>();

function insertBlock(label: string, title: string, body: string, key: string): boolean {
  const composer = document.querySelector<HTMLTextAreaElement>("textarea#composer");
  if (!composer) return false;
  const header = "[" + label + " · " + title.replace(/[\r\n\]]/g, " ").trim() + "]";
  const block = body.trim() ? header + "\n" + body.trim() : header;
  const blocks = inserted.get(composer) ?? new Map<string, string>();
  inserted.set(composer, blocks);
  const id = label + "\n" + key;
  const previous = blocks.get(id);
  const value = composer.value;
  const at = previous ? findBlock(value, previous) : -1;
  const sameBlock = findBlock(value, block) !== -1;
  // Preserve deliberate edits to a previously inserted block.
  const next = at !== -1 && previous ? value.slice(0, at) + block + value.slice(at + previous.length)
    : sameBlock || (previous && value.split("\n").includes(header)) ? value
    : value + (value ? (value.endsWith("\n") ? "\n" : "\n\n") : "") + block;
  if (next !== value || sameBlock) blocks.set(id, block);
  composer.focus();
  if (next !== value) {
    composer.value = next;
    const cursor = at < 0 ? next.length : at + block.length;
    composer.setSelectionRange(cursor, cursor);
    composer.dispatchEvent(new Event("input", { bubbles: true }));
  }
  return true;
}

export function insertAsideContextBlock(anchorTitle: string, summary: string, anchorKey = anchorTitle): boolean {
  return insertBlock("From side chat", anchorTitle, summary, anchorKey);
}

export function insertContextReference(title: string, excerpt: string, anchorKey = title): boolean {
  return insertBlock("引用", title, excerpt, anchorKey);
}
