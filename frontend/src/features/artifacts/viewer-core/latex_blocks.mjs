/**
 * @module latex_blocks
 *
 * Incremental, block-hashed LaTeX document parser and editor↔preview sync engine.
 *
 * Design notes
 * ------------
 *  - Single forward pass over a comment-stripped copy of the source whose LINE
 *    STRUCTURE IS IDENTICAL to the input, so every offset maps back to an exact
 *    1-based source line.
 *  - Blocks are frozen plain objects. `hash` is a 64-bit FNV-1a over everything the
 *    rendered output depends on: block type, whitespace-normalised source (raw for code),
 *    derived numbering (section / equation / figure / table numbers), the resolved
 *    numbers of every `\ref` / `\eqref` inside the block, and the definitions of the
 *    user macros the block uses. A block whose hash is unchanged can therefore be
 *    reused by the UI without re-rendering.
 *  - `key = "${type}:${hash}:${occurrence}"` where `occurrence` counts earlier blocks
 *    with the same hash, so duplicate blocks get distinct, stable keys.
 *  - No regular expression used on unbounded input can backtrack super-linearly.
 */

// ─────────────────────────────────────────────────────────────────────────────
// Constants
// ─────────────────────────────────────────────────────────────────────────────

const MATH_ENVS = new Set([
  'equation', 'equation*', 'align', 'align*', 'gather', 'gather*', 'multline', 'multline*',
  'eqnarray', 'eqnarray*', 'flalign', 'flalign*', 'displaymath',
]);
const MULTI_ROW_MATH = new Set([
  'align', 'align*', 'gather', 'gather*', 'eqnarray', 'eqnarray*', 'flalign', 'flalign*',
]);
const FIGURE_ENVS = new Set(['figure', 'figure*']);
const TABLE_ENVS = new Set(['table', 'table*']);
const LIST_ENVS = new Set(['itemize', 'enumerate', 'description']);
/** Environments whose content is raw text (no comment stripping, no parsing). */
const CODE_ENVS = new Set(['verbatim', 'verbatim*', 'Verbatim', 'lstlisting', 'minted']);
/** @type {Record<string, 1 | 2 | 3>} */
const HEADING_LEVELS = { section: 1, subsection: 2, subsubsection: 3 };
const DEF_COMMANDS = new Set([
  'newcommand', 'renewcommand', 'providecommand', 'DeclareMathOperator', 'def', 'gdef', 'edef', 'xdef',
]);
/**
 * Setup / layout commands that produce no block when they start a top-level chunk,
 * mapped to their number of required arguments.
 */
const SKIP_COMMANDS = new Map([
  ['documentclass', 1], ['usepackage', 1], ['RequirePackage', 1], ['title', 1], ['author', 1],
  ['date', 1], ['label', 1], ['bibliography', 1], ['bibliographystyle', 1], ['addbibresource', 1],
  ['setlength', 2], ['setcounter', 2], ['addtocounter', 2], ['newtheorem', 2], ['pagestyle', 1],
  ['thispagestyle', 1], ['vspace', 1], ['graphicspath', 1], ['hypersetup', 1], ['geometry', 1],
  ['newpage', 0], ['clearpage', 0], ['cleardoublepage', 0], ['tableofcontents', 0],
  ['listoffigures', 0], ['listoftables', 0], ['medskip', 0], ['bigskip', 0], ['smallskip', 0],
  ['printbibliography', 0],
]);

const BLOCK_TYPES = Object.freeze(['title', 'heading', 'math', 'figure', 'table', 'list', 'code', 'paragraph']);

// ─────────────────────────────────────────────────────────────────────────────
// FNV-1a 64-bit (16-bit limb arithmetic, no BigInt) over UTF-8 bytes
// ─────────────────────────────────────────────────────────────────────────────

const FNV_OFFSET = Object.freeze([0x2325, 0x8422, 0x9ce4, 0xcbf2]);

/**
 * Feed `str` (UTF-8 encoded) into the FNV-1a state `h` (four 16-bit limbs, least
 * significant first). With `collapse`, runs of whitespace are fed as a single space and
 * leading/trailing whitespace is dropped (`ws` carries the "pending space" across calls:
 * 0 = at start, 1 = inside text, 2 = pending space).
 * @param {number[]} h
 * @param {string} str
 * @param {boolean} collapse
 * @param {{ ws: number }} [st]
 */
function fnvUpdate(h, str, collapse, st) {
  let h0 = h[0];
  let h1 = h[1];
  let h2 = h[2];
  let h3 = h[3];
  let ws = st ? st.ws : 1;
  const len = str.length;
  for (let i = 0; i < len; i++) {
    let cp = str.charCodeAt(i);
    if (collapse) {
      if (cp === 32 || cp === 10 || cp === 9 || cp === 13 || cp === 12) {
        if (ws === 1) ws = 2;
        continue;
      }
      if (ws === 2) {
        // emit the single pending space (0x20) before this character
        h0 ^= 0x20;
        const t0 = h0 * 0x1b3;
        let t1 = h1 * 0x1b3;
        let t2 = h2 * 0x1b3 + (h0 << 8);
        let t3 = h3 * 0x1b3 + (h1 << 8);
        t1 += t0 >>> 16;
        h0 = t0 & 0xffff;
        t2 += t1 >>> 16;
        h1 = t1 & 0xffff;
        t3 += t2 >>> 16;
        h2 = t2 & 0xffff;
        h3 = t3 & 0xffff;
      }
      ws = 1;
    }
    if (cp >= 0xd800 && cp <= 0xdbff && i + 1 < len) {
      const lo = str.charCodeAt(i + 1);
      if (lo >= 0xdc00 && lo <= 0xdfff) {
        cp = 0x10000 + ((cp - 0xd800) << 10) + (lo - 0xdc00);
        i++;
      }
    }
    // UTF-8 encode into up to four bytes, then mix each byte.
    let nb;
    let b0;
    let b1 = 0;
    let b2 = 0;
    let b3 = 0;
    if (cp < 0x80) {
      nb = 1;
      b0 = cp;
    } else if (cp < 0x800) {
      nb = 2;
      b0 = 0xc0 | (cp >> 6);
      b1 = 0x80 | (cp & 0x3f);
    } else if (cp < 0x10000) {
      nb = 3;
      b0 = 0xe0 | (cp >> 12);
      b1 = 0x80 | ((cp >> 6) & 0x3f);
      b2 = 0x80 | (cp & 0x3f);
    } else {
      nb = 4;
      b0 = 0xf0 | (cp >> 18);
      b1 = 0x80 | ((cp >> 12) & 0x3f);
      b2 = 0x80 | ((cp >> 6) & 0x3f);
      b3 = 0x80 | (cp & 0x3f);
    }
    for (let k = 0; k < nb; k++) {
      h0 ^= k === 0 ? b0 : k === 1 ? b1 : k === 2 ? b2 : b3;
      // multiply by the 64-bit prime 0x100000001b3 = 2^40 + 0x1b3
      const t0 = h0 * 0x1b3;
      let t1 = h1 * 0x1b3;
      let t2 = h2 * 0x1b3 + (h0 << 8);
      let t3 = h3 * 0x1b3 + (h1 << 8);
      t1 += t0 >>> 16;
      h0 = t0 & 0xffff;
      t2 += t1 >>> 16;
      h1 = t1 & 0xffff;
      t3 += t2 >>> 16;
      h2 = t2 & 0xffff;
      h3 = t3 & 0xffff;
    }
  }
  h[0] = h0;
  h[1] = h1;
  h[2] = h2;
  h[3] = h3;
  if (st) st.ws = ws === 2 ? 1 : ws;
}

/** @param {number[]} h */
function fnvDigest(h) {
  const hex = (/** @type {number} */ n) => n.toString(16).padStart(4, '0');
  return hex(h[3]) + hex(h[2]) + hex(h[1]) + hex(h[0]);
}

/**
 * 64-bit FNV-1a hash of the UTF-8 encoding of `str`, as 16 lowercase hex digits.
 * (16-bit limb arithmetic; no BigInt.)
 * @param {string} str
 * @returns {string}
 */
export function fnv1a64(str) {
  const h = FNV_OFFSET.slice();
  fnvUpdate(h, String(str), false);
  return fnvDigest(h);
}

// ─────────────────────────────────────────────────────────────────────────────
// Low-level scanning helpers
// ─────────────────────────────────────────────────────────────────────────────

/** @param {number} c */
function isLetterCode(c) {
  return (c >= 65 && c <= 90) || (c >= 97 && c <= 122);
}

/**
 * True when the character at `idx` is escaped by an odd run of backslashes.
 * @param {string} text
 * @param {number} idx
 */
function isEscapedAt(text, idx) {
  let n = 0;
  for (let k = idx - 1; k >= 0 && text.charCodeAt(k) === 92; k--) n++;
  return (n & 1) === 1;
}

/**
 * @param {string} text
 * @param {string} needle
 * @param {number} from
 * @returns {number}
 */
function indexOfUnescaped(text, needle, from) {
  let i = text.indexOf(needle, from);
  while (i !== -1 && isEscapedAt(text, i)) i = text.indexOf(needle, i + 1);
  return i;
}

/**
 * Read the control sequence starting at `pos` (`text[pos] === '\\'`).
 * @param {string} text
 * @param {number} pos
 * @returns {{ name: string, end: number }}
 */
function readControlName(text, pos) {
  const j = pos + 1;
  if (j >= text.length) return { name: '', end: j };
  if (!isLetterCode(text.charCodeAt(j))) return { name: text[j], end: j + 1 };
  let k = j;
  while (k < text.length && isLetterCode(text.charCodeAt(k))) k++;
  return { name: text.slice(j, k), end: k };
}

/**
 * Find `\name` (not followed by a letter, not escaped) at or after `from`.
 * @param {string} text
 * @param {string} name
 * @param {number} [from]
 */
function findCommand(text, name, from = 0) {
  const needle = '\\' + name;
  let i = text.indexOf(needle, from);
  while (i !== -1) {
    if (!isLetterCode(text.charCodeAt(i + needle.length)) && !isEscapedAt(text, i)) return i;
    i = text.indexOf(needle, i + 1);
  }
  return -1;
}

/**
 * @typedef {object} TextIndex
 * @property {string} text
 * @property {Int32Array} starts
 * @property {Uint8Array} blank
 * @property {(offset: number) => number} lineOf      0-based line index of an offset
 * @property {(nlOffset: number) => boolean} blankAfterNewline
 * @property {Int32Array} commentPrefix  commentPrefix[i] = number of comment-only lines before line i
 */

/**
 * Balanced `{…}` group starting at `pos`. When `ctx` is given the scan stops (fails)
 * at a paragraph break, mirroring TeX's refusal to read `\par` into a short argument.
 * @param {string} text
 * @param {number} pos
 * @param {number} [limit]
 * @param {TextIndex | null} [ctx]
 * @returns {{ inner: string, start: number, end: number } | null}
 */
function readBraceGroup(text, pos, limit = text.length, ctx = null) {
  if (text.charCodeAt(pos) !== 123) return null;
  let depth = 0;
  for (let i = pos; i < limit; i++) {
    const c = text.charCodeAt(i);
    if (c === 92) {
      i++;
      continue;
    }
    if (c === 123) depth++;
    else if (c === 125) {
      depth--;
      if (depth === 0) return { inner: text.slice(pos + 1, i), start: pos, end: i + 1 };
    } else if (c === 10 && ctx !== null && ctx.blankAfterNewline(i)) {
      return null;
    }
  }
  return null;
}

/**
 * `[…]` optional argument at `pos` (brackets inside braces are ignored).
 * @param {string} text
 * @param {number} pos
 * @param {number} [limit]
 * @returns {{ inner: string, start: number, end: number } | null}
 */
function readBracketGroup(text, pos, limit = text.length) {
  if (text.charCodeAt(pos) !== 91) return null;
  let depth = 0;
  for (let i = pos + 1; i < limit; i++) {
    const c = text.charCodeAt(i);
    if (c === 92) {
      i++;
      continue;
    }
    if (c === 123) depth++;
    else if (c === 125) {
      if (depth > 0) depth--;
    } else if (c === 93 && depth === 0) {
      return { inner: text.slice(pos + 1, i), start: pos, end: i + 1 };
    }
  }
  return null;
}

/**
 * Skip spaces, tabs and newlines.
 * @param {string} text
 * @param {number} p
 * @param {number} [limit]
 */
function skipWs(text, p, limit = text.length) {
  while (p < limit) {
    const c = text.charCodeAt(p);
    if (c === 32 || c === 9 || c === 10 || c === 13) p++;
    else break;
  }
  return p;
}

/**
 * Skip spaces/tabs only (stay on the same line).
 * @param {string} text
 * @param {number} p
 * @param {number} [limit]
 */
function skipInlineWs(text, p, limit = text.length) {
  while (p < limit) {
    const c = text.charCodeAt(p);
    if (c === 32 || c === 9 || c === 13) p++;
    else break;
  }
  return p;
}

/**
 * Skip whitespace between macro arguments: newlines are allowed but a paragraph
 * break (blank line) is not crossed.
 * @param {TextIndex} ctx
 * @param {number} p
 * @param {number} limit
 */
function skipArgSpace(ctx, p, limit) {
  const text = ctx.text;
  while (p < limit) {
    const c = text.charCodeAt(p);
    if (c === 32 || c === 9 || c === 13) p++;
    else if (c === 10) {
      if (ctx.blankAfterNewline(p)) return p;
      p++;
    } else break;
  }
  return p;
}

/**
 * Parse `[*][opt]…{req}…` after a command name.
 * @param {string} text
 * @param {number} pos   index right after the command name
 * @param {{ required?: number, maxOptional?: number, star?: boolean }} [spec]
 * @param {number} [limit]
 * @returns {{ starred: boolean, optionals: string[], args: string[], end: number } | null}
 */
function readCommandArgs(text, pos, spec = {}, limit = text.length) {
  const required = spec.required ?? 1;
  const maxOptional = spec.maxOptional ?? 1;
  let p = pos;
  let starred = false;
  if (spec.star !== false && text.charCodeAt(p) === 42) {
    starred = true;
    p++;
  }
  /** @type {string[]} */
  const optionals = [];
  /** @type {string[]} */
  const args = [];
  while (args.length < required) {
    p = skipWs(text, p, limit);
    const c = text.charCodeAt(p);
    if (c === 91 && args.length === 0 && optionals.length < maxOptional) {
      const b = readBracketGroup(text, p, limit);
      if (b === null) return null;
      optionals.push(b.inner);
      p = b.end;
      continue;
    }
    if (c === 123) {
      const g = readBraceGroup(text, p, limit);
      if (g === null) return null;
      args.push(g.inner);
      p = g.end;
      continue;
    }
    return null;
  }
  return { starred, optionals, args, end: p };
}

/** @param {string} s */
function collapseWs(s) {
  return s.replace(/\s+/g, ' ').trim();
}

/**
 * First `\label{key}` in `text`.
 * @param {string} text
 * @param {number} [from]
 * @returns {{ key: string, index: number, end: number } | null}
 */
function findLabel(text, from = 0) {
  let i = findCommand(text, 'label', from);
  while (i !== -1) {
    const p = skipWs(text, i + 6);
    const g = readBraceGroup(text, p);
    if (g !== null) {
      const key = g.inner.trim();
      if (key.length > 0) return { key, index: i, end: g.end };
    }
    i = findCommand(text, 'label', i + 6);
  }
  return null;
}

/**
 * Every `\label{key}` in `text`.
 * @param {string} text
 * @returns {Array<{ key: string, index: number, end: number }>}
 */
function findAllLabels(text) {
  const out = [];
  let from = 0;
  for (;;) {
    const l = findLabel(text, from);
    if (l === null) break;
    out.push(l);
    from = l.end;
  }
  return out;
}

// ─────────────────────────────────────────────────────────────────────────────
// Comment stripping (line-structure preserving)
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Remove unescaped `%…` comments. The output has exactly the same number of lines.
 * `\%`, `\verb|%|` and the bodies of verbatim-like environments are left intact.
 *
 * @param {string[]} rawLines
 * @returns {{ lines: string[], commentOnly: Uint8Array, inVerbatim: Uint8Array }}
 */
function stripComments(rawLines) {
  const n = rawLines.length;
  const lines = new Array(n);
  const commentOnly = new Uint8Array(n);
  const inVerbatim = new Uint8Array(n);
  /** @type {string | null} */
  let verbEnv = null;
  for (let li = 0; li < n; li++) {
    const line = rawLines[li];
    const len = line.length;
    if (verbEnv !== null) inVerbatim[li] = 1;
    else if (line.indexOf('%') === -1 && line.indexOf('\\begin{') === -1) {
      // fast path: nothing to strip and no verbatim environment can start here
      lines[li] = line;
      continue;
    }
    let i = 0;
    let cut = -1;
    while (i < len) {
      if (verbEnv !== null) {
        const endTag = '\\end{' + verbEnv + '}';
        const idx = line.indexOf(endTag, i);
        if (idx === -1) {
          i = len;
          break;
        }
        i = idx + endTag.length;
        verbEnv = null;
        continue;
      }
      const c = line.charCodeAt(i);
      if (c === 92) {
        if (line.startsWith('\\begin{', i)) {
          const close = line.indexOf('}', i + 7);
          if (close !== -1) {
            const env = line.slice(i + 7, close);
            if (CODE_ENVS.has(env)) verbEnv = env;
            i = close + 1;
            continue;
          }
        }
        if (line.startsWith('\\verb', i) && !isLetterCode(line.charCodeAt(i + 5))) {
          let j = i + 5;
          if (line.charCodeAt(j) === 42) j++;
          const d = line.charCodeAt(j);
          if (j < len && d !== 32 && d !== 9 && !isLetterCode(d)) {
            const endIdx = line.indexOf(line[j], j + 1);
            i = endIdx === -1 ? len : endIdx + 1;
            continue;
          }
        }
        i += 2;
        continue;
      }
      if (c === 37) {
        cut = i;
        break;
      }
      i++;
    }
    if (cut === -1) {
      lines[li] = line;
    } else {
      const kept = line.slice(0, cut);
      lines[li] = kept;
      if (kept.trim() === '') commentOnly[li] = 1;
    }
  }
  return { lines, commentOnly, inVerbatim };
}

/**
 * @param {string[]} lines
 * @param {Uint8Array} commentOnly
 * @returns {TextIndex}
 */
function createTextIndex(lines, commentOnly) {
  const n = lines.length;
  const starts = new Int32Array(n);
  const blank = new Uint8Array(n);
  let off = 0;
  for (let i = 0; i < n; i++) {
    starts[i] = off;
    off += lines[i].length + 1;
    if (commentOnly[i] === 0 && lines[i].trim() === '') blank[i] = 1;
  }
  const commentPrefix = new Int32Array(n + 1);
  for (let i = 0; i < n; i++) commentPrefix[i + 1] = commentPrefix[i] + commentOnly[i];
  const text = lines.join('\n');
  // breakAfter[p] === 1 when the newline at offset p is followed by a blank line
  const breakAfter = new Uint8Array(text.length + 1);
  for (let i = 1; i < n; i++) if (blank[i] === 1) breakAfter[starts[i] - 1] = 1;
  /** @param {number} offset */
  const lineOf = (offset) => {
    let lo = 0;
    let hi = n - 1;
    let ans = 0;
    while (lo <= hi) {
      const mid = (lo + hi) >>> 1;
      if (starts[mid] <= offset) {
        ans = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    return ans;
  };
  return {
    text,
    starts,
    blank,
    lineOf,
    blankAfterNewline: (nlOffset) => breakAfter[nlOffset] === 1,
    commentPrefix,
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// Macros & preamble metadata
// ─────────────────────────────────────────────────────────────────────────────

const CONTROL_SEQ_RE = /^\\(?:[A-Za-z]+|[^A-Za-z\s])$/;

/**
 * Parse one macro definition starting at `pos` (`text[pos] === '\\'`).
 * @param {string} text
 * @param {number} pos
 * @param {number} limit
 * @returns {{ command: string, name: string, argc: number, body: string, end: number } | null}
 */
function parseDefinitionAt(text, pos, limit) {
  const { name: cmd, end } = readControlName(text, pos);
  let p = end;
  /** @returns {{ name: string, end: number } | null} */
  const readName = () => {
    p = skipWs(text, p, limit);
    if (text.charCodeAt(p) === 123) {
      const g = readBraceGroup(text, p, limit);
      if (g === null) return null;
      const inner = g.inner.trim();
      if (!CONTROL_SEQ_RE.test(inner)) return null;
      return { name: inner, end: g.end };
    }
    if (text.charCodeAt(p) === 92) {
      const cn = readControlName(text, p);
      if (cn.name === '') return null;
      return { name: '\\' + cn.name, end: cn.end };
    }
    return null;
  };

  if (cmd === 'newcommand' || cmd === 'renewcommand' || cmd === 'providecommand') {
    if (text.charCodeAt(p) === 42) p++;
    const nm = readName();
    if (nm === null) return null;
    p = skipWs(text, nm.end, limit);
    let argc = 0;
    if (text.charCodeAt(p) === 91) {
      const b = readBracketGroup(text, p, limit);
      if (b === null) return null;
      const s = b.inner.trim();
      if (!/^\d$/.test(s)) return null;
      argc = Number(s);
      p = skipWs(text, b.end, limit);
      if (text.charCodeAt(p) === 91) {
        const d = readBracketGroup(text, p, limit);
        if (d === null) return null;
        p = skipWs(text, d.end, limit);
      }
    }
    const body = readBraceGroup(text, p, limit);
    if (body === null) return null;
    return { command: cmd, name: nm.name, argc, body: body.inner, end: body.end };
  }

  if (cmd === 'DeclareMathOperator') {
    let star = false;
    if (text.charCodeAt(p) === 42) {
      star = true;
      p++;
    }
    const nm = readName();
    if (nm === null) return null;
    p = skipWs(text, nm.end, limit);
    const body = readBraceGroup(text, p, limit);
    if (body === null) return null;
    return {
      command: cmd,
      name: nm.name,
      argc: 0,
      body: `\\operatorname${star ? '*' : ''}{${body.inner}}`,
      end: body.end,
    };
  }

  if (cmd === 'def' || cmd === 'gdef' || cmd === 'edef' || cmd === 'xdef') {
    p = skipWs(text, p, limit);
    if (text.charCodeAt(p) !== 92) return null;
    const cn = readControlName(text, p);
    if (cn.name === '') return null;
    const brace = text.indexOf('{', cn.end);
    if (brace === -1 || brace >= limit || brace - cn.end > 64) return null;
    const params = text.slice(cn.end, brace);
    if (!/^(?:\s*#[1-9])*\s*$/.test(params)) return null;
    const body = readBraceGroup(text, brace, limit);
    if (body === null) return null;
    const argc = (params.match(/#/g) || []).length;
    return { command: cmd, name: '\\' + cn.name, argc, body: body.inner, end: body.end };
  }
  return null;
}

/**
 * Does `body` reference the control sequence `name` (e.g. `\foo`, not `\foobar`)?
 * @param {string} body
 * @param {string} name
 */
function referencesControl(body, name) {
  const isWord = isLetterCode(name.charCodeAt(1));
  let idx = body.indexOf(name);
  while (idx !== -1) {
    if (!isEscapedAt(body, idx)) {
      if (!isWord || !isLetterCode(body.charCodeAt(idx + name.length))) return true;
    }
    idx = body.indexOf(name, idx + 1);
  }
  return false;
}

/**
 * Names of defined macros referenced (as control words) by `body`.
 * @param {string} body
 * @param {Map<string, string>} defs
 * @returns {string[]}
 */
function macroRefs(body, defs) {
  /** @type {Set<string>} */
  const out = new Set();
  const re = /\\([A-Za-z]+)/g;
  let m;
  while ((m = re.exec(body)) !== null) {
    if (isEscapedAt(body, m.index)) continue;
    const ref = '\\' + m[1];
    if (defs.has(ref)) out.add(ref);
  }
  return [...out];
}

/**
 * Remove definitions that can expand forever: members of a cycle (`\a → \b → \a`)
 * and anything that reaches one. Iterative (Kahn) so arbitrarily large macro sets
 * cannot overflow the stack.
 * @param {Map<string, string>} defs
 */
function removeCyclicMacros(defs) {
  /** @type {Map<string, string[]>} */
  const dependents = new Map();
  /** @type {Map<string, number>} */
  const outDegree = new Map();
  for (const name of defs.keys()) dependents.set(name, []);
  for (const [name, body] of defs) {
    const refs = macroRefs(body, defs).filter((r) => r !== name);
    outDegree.set(name, refs.length);
    for (const r of refs) /** @type {string[]} */ (dependents.get(r)).push(name);
  }
  const queue = [];
  for (const [name, deg] of outDegree) if (deg === 0) queue.push(name);
  /** @type {Set<string>} */
  const safe = new Set();
  while (queue.length > 0) {
    const name = /** @type {string} */ (queue.pop());
    safe.add(name);
    for (const dep of /** @type {string[]} */ (dependents.get(name))) {
      const d = /** @type {number} */ (outDegree.get(dep)) - 1;
      outDegree.set(dep, d);
      if (d === 0) queue.push(dep);
    }
  }
  for (const name of [...defs.keys()]) if (!safe.has(name)) defs.delete(name);
}

/**
 * @param {string} masked
 * @param {number} maxMacros
 * @returns {Map<string, string>}
 */
function extractMacros(masked, maxMacros) {
  /** @type {Map<string, string>} */
  const defs = new Map();
  const re = /\\(?:newcommand|renewcommand|providecommand|DeclareMathOperator|[gex]?def)(?![A-Za-z])/g;
  let m;
  while ((m = re.exec(masked)) !== null) {
    if (isEscapedAt(masked, m.index)) continue;
    const d = parseDefinitionAt(masked, m.index, masked.length);
    if (d === null) continue;
    re.lastIndex = d.end;
    if (referencesControl(d.body, d.name)) continue; // direct self-recursion
    const exists = defs.has(d.name);
    if (exists && (d.command === 'newcommand' || d.command === 'providecommand')) continue;
    if (!exists && defs.size >= maxMacros) continue;
    defs.set(d.name, d.body);
  }
  removeCyclicMacros(defs);
  return defs;
}

/**
 * Argument of the LAST `\name[opt]{…}` in `text` (LaTeX semantics: last one wins).
 * @param {string} text
 * @param {string} name
 * @returns {string | null}
 */
function extractLastCommandArg(text, name) {
  let result = null;
  let from = 0;
  for (;;) {
    const i = findCommand(text, name, from);
    if (i === -1) break;
    const args = readCommandArgs(text, i + 1 + name.length, { required: 1, maxOptional: 1 });
    if (args !== null) {
      result = collapseWs(args.args[0]);
      from = args.end;
    } else from = i + 1 + name.length;
  }
  return result;
}

// ─────────────────────────────────────────────────────────────────────────────
// Top-level block scanning
// ─────────────────────────────────────────────────────────────────────────────

/**
 * @typedef {object} RawBlock
 * @property {string} type
 * @property {number} start
 * @property {number} end
 * @property {string} [env]
 * @property {number} [innerStart]
 * @property {number} [innerEnd]
 * @property {string} [command]
 * @property {1|2|3} [level]
 * @property {boolean} [starred]
 * @property {string} [title]
 * @property {string | null} [label]
 * @property {number} [labelPos]
 */

/**
 * `{envname}` right after `\begin`.
 * @param {string} text
 * @param {number} pos
 * @param {number} limit
 * @returns {{ name: string, end: number } | null}
 */
function readEnvName(text, pos, limit) {
  if (text.charCodeAt(pos) !== 123) return null;
  const close = text.indexOf('}', pos);
  if (close === -1 || close >= limit || close - pos > 64) return null;
  const name = text.slice(pos + 1, close);
  if (!/^[A-Za-z]+\*?$/.test(name)) return null;
  return { name, end: close + 1 };
}

/**
 * Offset of the `\end{env}` matching an already-opened `\begin{env}`, or -1.
 * @param {string} text
 * @param {number} from
 * @param {number} limit
 * @param {string} env
 * @param {boolean} verbatim  no nesting inside verbatim-like environments
 */
function findEnvEnd(text, from, limit, env, verbatim) {
  const open = '\\begin{' + env + '}';
  const close = '\\end{' + env + '}';
  let depth = 1;
  let p = from;
  for (;;) {
    const ci = verbatim ? text.indexOf(close, p) : indexOfUnescaped(text, close, p);
    if (ci === -1 || ci + close.length > limit) return -1;
    if (!verbatim) {
      const oi = indexOfUnescaped(text, open, p);
      if (oi !== -1 && oi < ci) {
        depth++;
        p = oi + open.length;
        continue;
      }
    }
    depth--;
    if (depth === 0) return ci;
    p = ci + close.length;
  }
}

/**
 * Closing `\]` or `$$` for display math; gives up at a paragraph break.
 * @param {TextIndex} ctx
 * @param {number} from
 * @param {number} limit
 * @param {'\\]' | '$$'} closer
 */
function findDisplayClose(ctx, from, limit, closer) {
  const text = ctx.text;
  for (let i = from; i < limit; i++) {
    const c = text.charCodeAt(i);
    if (c === 92) {
      if (closer === '\\]' && text.charCodeAt(i + 1) === 93) return i;
      i++;
      continue;
    }
    if (c === 36 && closer === '$$' && text.charCodeAt(i + 1) === 36) return i;
    if (c === 10 && ctx.blankAfterNewline(i)) return -1;
  }
  return -1;
}

/**
 * Closing `$` or `\)` for inline math; gives up at a paragraph break.
 * @param {TextIndex} ctx
 * @param {number} from
 * @param {number} limit
 * @param {'$' | '\\)'} closer
 */
function findInlineClose(ctx, from, limit, closer) {
  const text = ctx.text;
  for (let i = from; i < limit; i++) {
    const c = text.charCodeAt(i);
    if (c === 92) {
      if (closer === '\\)' && text.charCodeAt(i + 1) === 41) return i;
      i++;
      continue;
    }
    if (c === 36 && closer === '$') return i;
    if (c === 10 && ctx.blankAfterNewline(i)) return -1;
  }
  return -1;
}

/**
 * End offset of `\verb<d>…<d>` (pos = index just after "verb").
 * @param {string} text
 * @param {number} pos
 * @param {number} limit
 */
function skipVerb(text, pos, limit) {
  let p = pos;
  if (text.charCodeAt(p) === 42) p++;
  const d = text.charCodeAt(p);
  if (p >= limit || d === 32 || d === 9 || d === 10 || isLetterCode(d)) return pos;
  for (let i = p + 1; i < limit; i++) {
    const c = text.charCodeAt(i);
    if (c === d) return i + 1;
    if (c === 10) break;
  }
  return p + 1;
}

/**
 * @param {TextIndex} ctx
 * @param {number} pos
 * @param {{ name: string, end: number }} cn
 * @param {number} limit
 * @returns {RawBlock | null}
 */
function parseHeadingAt(ctx, pos, cn, limit) {
  const text = ctx.text;
  let p = cn.end;
  let starred = false;
  if (text.charCodeAt(p) === 42) {
    starred = true;
    p++;
  }
  p = skipArgSpace(ctx, p, limit);
  if (text.charCodeAt(p) === 91) {
    const b = readBracketGroup(text, p, limit);
    if (b === null) return null;
    p = skipArgSpace(ctx, b.end, limit);
  }
  const g = readBraceGroup(text, p, limit, ctx);
  if (g === null) return null;
  let title = g.inner;
  /** @type {string | null} */
  let label = null;
  let labelPos = -1;
  const inner = findLabel(title);
  if (inner !== null) {
    label = inner.key;
    labelPos = g.start + 1 + inner.index;
    title = title.slice(0, inner.index) + title.slice(inner.end);
  }
  let end = g.end;
  const q = skipArgSpace(ctx, end, limit);
  if (text.startsWith('\\label', q) && !isLetterCode(text.charCodeAt(q + 6))) {
    const lg = readBraceGroup(text, skipInlineWs(text, q + 6, limit), limit, ctx);
    if (lg !== null) {
      const key = lg.inner.trim();
      if (label === null && key.length > 0) {
        label = key;
        labelPos = q;
      }
      end = lg.end;
    }
  }
  return {
    type: 'heading',
    start: pos,
    end,
    command: cn.name,
    level: HEADING_LEVELS[cn.name],
    starred,
    title: collapseWs(title),
    label,
    labelPos,
  };
}

/**
 * If the command at `pos` is a setup command, return the offset after it; else -1.
 * @param {TextIndex} ctx
 * @param {number} pos
 * @param {{ name: string, end: number }} cn
 * @param {number} limit
 */
function skipSetupCommand(ctx, pos, cn, limit) {
  const text = ctx.text;
  if (DEF_COMMANDS.has(cn.name)) {
    const d = parseDefinitionAt(text, pos, limit);
    return d !== null ? d.end : cn.end;
  }
  const required = SKIP_COMMANDS.get(cn.name);
  if (required === undefined) return -1;
  let q = cn.end;
  if (text.charCodeAt(q) === 42) q++;
  if (required === 0) return q;
  let got = 0;
  for (;;) {
    const r = got < required ? skipArgSpace(ctx, q, limit) : skipInlineWs(text, q, limit);
    const c = text.charCodeAt(r);
    if (c === 91) {
      const b = readBracketGroup(text, r, limit);
      if (b === null) break;
      q = b.end;
      continue;
    }
    if (c === 123 && got < required) {
      const g = readBraceGroup(text, r, limit, ctx);
      if (g === null) break;
      q = g.end;
      got++;
      continue;
    }
    break;
  }
  return q;
}

/**
 * @param {TextIndex} ctx
 * @param {number} bodyStart
 * @param {number} bodyEnd
 * @param {number} maxBlocks
 * @returns {{ raws: RawBlock[], truncated: boolean }}
 */
function scanBlocks(ctx, bodyStart, bodyEnd, maxBlocks) {
  const text = ctx.text;
  /** @type {RawBlock[]} */
  const raws = [];
  let count = 0;
  let truncated = false;
  let paraStart = -1;
  let paraEnd = -1;

  const flush = () => {
    if (paraStart < 0) return;
    if (count < maxBlocks) {
      raws.push({ type: 'paragraph', start: paraStart, end: paraEnd });
      count++;
    } else truncated = true;
    paraStart = -1;
  };
  /** @param {number} from @param {number} to */
  const mark = (from, to) => {
    if (paraStart < 0) paraStart = from;
    paraEnd = to;
  };
  /** @param {RawBlock} raw */
  const pushBlock = (raw) => {
    flush();
    if (count >= maxBlocks) {
      truncated = true;
      return;
    }
    raws.push(raw);
    count++;
  };

  let p = bodyStart;
  while (p < bodyEnd) {
    if (count >= maxBlocks) {
      truncated = true;
      break;
    }
    const c = text.charCodeAt(p);
    if (c === 10) {
      if (ctx.blankAfterNewline(p)) flush();
      p++;
      continue;
    }
    if (c === 32 || c === 9 || c === 13 || c === 12) {
      p++;
      continue;
    }
    if (c === 92) {
      const cn = readControlName(text, p);
      const name = cn.name;
      if (name === 'begin') {
        const env = readEnvName(text, cn.end, bodyEnd);
        if (env !== null) {
          const raw = parseEnvironment(ctx, p, env, bodyEnd);
          if (raw !== null) {
            pushBlock(raw);
            p = raw.end;
            continue;
          }
          mark(p, env.end);
          p = env.end;
          continue;
        }
        mark(p, cn.end);
        p = cn.end;
        continue;
      }
      if (name === '[') {
        const close = findDisplayClose(ctx, cn.end, bodyEnd, '\\]');
        if (close !== -1) {
          pushBlock({ type: 'math', env: '\\[', start: p, end: close + 2, innerStart: cn.end, innerEnd: close });
          p = close + 2;
          continue;
        }
        mark(p, cn.end);
        p = cn.end;
        continue;
      }
      if (name === '(') {
        const close = findInlineClose(ctx, cn.end, bodyEnd, '\\)');
        const e = close !== -1 ? close + 2 : cn.end;
        mark(p, e);
        p = e;
        continue;
      }
      if (Object.prototype.hasOwnProperty.call(HEADING_LEVELS, name)) {
        const h = parseHeadingAt(ctx, p, cn, bodyEnd);
        if (h !== null) {
          pushBlock(h);
          p = h.end;
          continue;
        }
      }
      if (name === 'maketitle') {
        pushBlock({ type: 'title', start: p, end: cn.end });
        p = cn.end;
        continue;
      }
      if (name === 'appendix') {
        flush();
        raws.push({ type: '@appendix', start: p, end: cn.end });
        p = cn.end;
        continue;
      }
      if (paraStart < 0) {
        const skipTo = skipSetupCommand(ctx, p, cn, bodyEnd);
        if (skipTo !== -1) {
          p = skipTo;
          continue;
        }
      }
      if (name === 'verb') {
        const e = skipVerb(text, cn.end, bodyEnd);
        mark(p, e);
        p = e;
        continue;
      }
      mark(p, cn.end);
      p = cn.end;
      continue;
    }
    if (c === 36) {
      if (text.charCodeAt(p + 1) === 36) {
        const close = findDisplayClose(ctx, p + 2, bodyEnd, '$$');
        if (close !== -1) {
          pushBlock({ type: 'math', env: '$$', start: p, end: close + 2, innerStart: p + 2, innerEnd: close });
          p = close + 2;
          continue;
        }
        mark(p, p + 2);
        p += 2;
        continue;
      }
      const close = findInlineClose(ctx, p + 1, bodyEnd, '$');
      const e = close !== -1 ? close + 1 : p + 1;
      mark(p, e);
      p = e;
      continue;
    }
    // run of ordinary characters up to the next newline / control sequence / math shift
    let j = p + 1;
    while (j < bodyEnd) {
      const cj = text.charCodeAt(j);
      if (cj === 10 || cj === 92 || cj === 36) break;
      j++;
    }
    let e = j;
    while (e > p + 1) {
      const ce = text.charCodeAt(e - 1);
      if (ce === 32 || ce === 9 || ce === 13 || ce === 12) e--;
      else break;
    }
    mark(p, e);
    p = j;
  }
  flush();
  return { raws, truncated };
}

/**
 * @param {TextIndex} ctx
 * @param {number} beginPos
 * @param {{ name: string, end: number }} env
 * @param {number} limit
 * @returns {RawBlock | null}
 */
function parseEnvironment(ctx, beginPos, env, limit) {
  const name = env.name;
  let type;
  if (MATH_ENVS.has(name)) type = 'math';
  else if (FIGURE_ENVS.has(name)) type = 'figure';
  else if (TABLE_ENVS.has(name)) type = 'table';
  else if (LIST_ENVS.has(name)) type = 'list';
  else if (CODE_ENVS.has(name)) type = 'code';
  else return null;
  const endIdx = findEnvEnd(ctx.text, env.end, limit, name, type === 'code');
  if (endIdx === -1) return null; // unterminated: treat as prose while the user types
  return {
    type,
    env: name,
    start: beginPos,
    end: endIdx + 6 + name.length,
    innerStart: env.end,
    innerEnd: endIdx,
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// Per-block analysis
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Split an align-like body at top-level `\\` (ignoring nested braces/environments).
 * @param {string} inner
 * @returns {Array<{ start: number, end: number }>}
 */
function splitMathRows(inner) {
  const segs = [];
  let depth = 0;
  let envDepth = 0;
  let start = 0;
  for (let i = 0; i < inner.length; i++) {
    const c = inner.charCodeAt(i);
    if (c === 92) {
      const nx = inner.charCodeAt(i + 1);
      if (nx === 92) {
        if (depth === 0 && envDepth === 0) {
          segs.push({ start, end: i });
          start = i + 2;
        }
        i++;
        continue;
      }
      if (inner.startsWith('begin{', i + 1) || inner.startsWith('end{', i + 1)) {
        const isBegin = inner.charCodeAt(i + 1) === 98;
        const close = inner.indexOf('}', i);
        if (close === -1) break;
        if (isBegin) envDepth++;
        else if (envDepth > 0) envDepth--;
        i = close;
        continue;
      }
      i++;
      continue;
    }
    if (c === 123) depth++;
    else if (c === 125 && depth > 0) depth--;
  }
  segs.push({ start, end: inner.length });
  return segs;
}

const NOTAG_RE = /\\(?:notag|nonumber)(?![A-Za-z])/;

/**
 * @param {string} row
 * @returns {string | null}
 */
function findTag(row) {
  const i = findCommand(row, 'tag');
  if (i === -1) return null;
  const args = readCommandArgs(row, i + 4, { required: 1, maxOptional: 0 });
  return args === null ? null : collapseWs(args.args[0]);
}

/**
 * Split a list body at top-level `\item`.
 * @param {string} inner
 * @returns {string[]}
 */
function splitListItems(inner) {
  /** @type {number[]} */
  const marks = [];
  let depth = 0;
  let envDepth = 0;
  for (let i = 0; i < inner.length; i++) {
    const c = inner.charCodeAt(i);
    if (c === 92) {
      if (inner.startsWith('begin{', i + 1) || inner.startsWith('end{', i + 1)) {
        const isBegin = inner.charCodeAt(i + 1) === 98;
        const close = inner.indexOf('}', i);
        if (close === -1) break;
        if (isBegin) envDepth++;
        else if (envDepth > 0) envDepth--;
        i = close;
        continue;
      }
      if (
        depth === 0 &&
        envDepth === 0 &&
        inner.startsWith('item', i + 1) &&
        !isLetterCode(inner.charCodeAt(i + 5))
      ) {
        marks.push(i);
        i += 4;
        continue;
      }
      i++;
      continue;
    }
    if (c === 123) depth++;
    else if (c === 125 && depth > 0) depth--;
  }
  const items = [];
  for (let k = 0; k < marks.length; k++) {
    const from = marks[k] + 5;
    const to = k + 1 < marks.length ? marks[k + 1] : inner.length;
    items.push(inner.slice(from, to).trim());
  }
  return items;
}

/**
 * Source text of a block with comment-only lines removed (keeps prose readable).
 * @param {TextIndex} ctx
 * @param {Uint8Array} commentOnly
 * @param {number} start
 * @param {number} end
 */
function cleanSlice(ctx, commentOnly, start, end) {
  const slice = ctx.text.slice(start, end);
  const first = ctx.lineOf(start);
  const last = ctx.lineOf(Math.max(start, end - 1));
  if (ctx.commentPrefix[last + 1] === ctx.commentPrefix[first]) return slice.trim();
  const parts = slice.split('\n');
  const kept = [];
  for (let k = 0; k < parts.length; k++) {
    if (commentOnly[first + k] === 1 && parts[k].trim() === '') continue;
    kept.push(parts[k]);
  }
  return kept.join('\n').trim();
}

/**
 * Is an `\includegraphics` path safe to resolve inside the project root?
 * Rejects absolute paths, URI schemes / drive letters, home-relative paths, NUL bytes
 * and any `..` traversal that climbs above the root.
 * @param {string} path
 */
function isSafeAssetPath(path) {
  const p = path.trim();
  if (p.length === 0 || p.includes('\0')) return false;
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(p)) return false;
  if (p.startsWith('/') || p.startsWith('\\') || p.startsWith('~')) return false;
  let depth = 0;
  for (const seg of p.split(/[\\/]+/)) {
    if (seg === '..') {
      depth--;
      if (depth < 0) return false;
    } else if (seg !== '' && seg !== '.') depth++;
  }
  return true;
}

/** @param {readonly unknown[]} arr */
function freezeArray(arr) {
  return Object.freeze(arr.slice());
}

// ─────────────────────────────────────────────────────────────────────────────
// parseLatexDocument
// ─────────────────────────────────────────────────────────────────────────────

/**
 * @param {unknown} value
 * @param {number} fallback
 */
function clampCount(value, fallback) {
  if (value === undefined || value === null) return fallback;
  if (typeof value !== 'number' || Number.isNaN(value) || value < 0) {
    throw new RangeError(`parseLatexDocument: limits must be non-negative numbers (got ${String(value)})`);
  }
  return Math.floor(value);
}

/**
 * Parse a LaTeX document (or fragment) into hashed top-level blocks plus indexes.
 *
 * @param {string} source
 * @param {{ maxMacros?: number, maxBlocks?: number }} [options]
 * @returns {import('./latex_blocks.d.mts').LatexDocument}
 */
export function parseLatexDocument(source, options = {}) {
  if (source === null || source === undefined) source = '';
  if (typeof source !== 'string') throw new TypeError('parseLatexDocument: source must be a string');
  const maxMacros = clampCount(options?.maxMacros, 128);
  const maxBlocks = clampCount(options?.maxBlocks, 10000);
  if (source.charCodeAt(0) === 0xfeff) source = source.slice(1);

  const rawLines = source.split(/\r\n|\r|\n/);
  const { lines, commentOnly, inVerbatim } = stripComments(rawLines);
  const ctx = createTextIndex(lines, commentOnly);
  const text = ctx.text;
  // Same offsets as `text`, with verbatim bodies blanked so they can't define macros etc.
  const masked = lines.map((l, i) => (inVerbatim[i] === 1 ? ' '.repeat(l.length) : l)).join('\n');

  const macroDefs = extractMacros(masked, maxMacros);
  const title = extractLastCommandArg(masked, 'title');
  const author = extractLastCommandArg(masked, 'author');
  const date = extractLastCommandArg(masked, 'date');

  let bodyStart = 0;
  let bodyEnd = text.length;
  const begin = indexOfUnescaped(masked, '\\begin{document}', 0);
  if (begin !== -1) {
    bodyStart = begin + '\\begin{document}'.length;
    const end = indexOfUnescaped(masked, '\\end{document}', bodyStart);
    if (end !== -1) bodyEnd = end;
  }

  const { raws, truncated } = scanBlocks(ctx, bodyStart, bodyEnd, maxBlocks);

  // ── pass 1: numbering, type-specific fields, labels ──────────────────────
  /** @type {Array<{ raw: RawBlock, fields: Record<string, unknown>, deps: string[] }>} */
  const infos = [];
  /** @type {Map<string, { kind: 'section'|'equation'|'figure'|'table', number: string, blockIndex: number, line: number }>} */
  const labelMap = new Map();
  const sec = [0, 0, 0];
  let appendix = false;
  let eqNo = 0;
  let figNo = 0;
  let tabNo = 0;
  /**
   * @param {string | null | undefined} key
   * @param {'section'|'equation'|'figure'|'table'} kind
   * @param {string | null} number
   * @param {number} blockIndex
   * @param {number} pos
   */
  const registerLabel = (key, kind, number, blockIndex, pos) => {
    if (!key || number === null || labelMap.has(key)) return;
    labelMap.set(key, { kind, number, blockIndex, line: ctx.lineOf(pos) + 1 });
  };

  for (const raw of raws) {
    if (raw.type === '@appendix') {
      appendix = true;
      sec[0] = sec[1] = sec[2] = 0;
      continue;
    }
    const bi = infos.length;
    /** @type {Record<string, unknown>} */
    let fields;
    /** @type {string[]} */
    const deps = [];
    switch (raw.type) {
      case 'title': {
        fields = { title, author, date };
        deps.push(`title=${title}`, `author=${author}`, `date=${date}`);
        break;
      }
      case 'heading': {
        const level = /** @type {1|2|3} */ (raw.level);
        /** @type {string | null} */
        let number = null;
        if (!raw.starred) {
          sec[level - 1] += 1;
          for (let k = level; k < 3; k++) sec[k] = 0;
          const top = appendix ? toAlpha(sec[0]) : String(sec[0]);
          number = [top, ...sec.slice(1, level).map(String)].join('.');
        }
        fields = {
          level,
          command: raw.command,
          starred: Boolean(raw.starred),
          title: raw.title,
          number,
          label: raw.label ?? null,
        };
        deps.push(`n=${number}`);
        registerLabel(raw.label, 'section', number, bi, /** @type {number} */ (raw.labelPos));
        break;
      }
      case 'math': {
        const env = /** @type {string} */ (raw.env);
        const innerStart = /** @type {number} */ (raw.innerStart);
        const inner = text.slice(innerStart, raw.innerEnd);
        const numberedEnv = !(env.endsWith('*') || env === '$$' || env === '\\[' || env === 'displaymath');
        const segs = MULTI_ROW_MATH.has(env) ? splitMathRows(inner) : [{ start: 0, end: inner.length }];
        if (segs.length > 1) {
          const last = segs[segs.length - 1];
          if (inner.slice(last.start, last.end).trim() === '') segs.pop();
        }
        /** @type {Array<{ number: string | null, label: string | null }>} */
        const rows = [];
        /** @type {string[]} */
        const numbers = [];
        /** @type {string[]} */
        const labels = [];
        for (const seg of segs) {
          const rowText = inner.slice(seg.start, seg.end);
          const tag = findTag(rowText);
          /** @type {string | null} */
          let number = null;
          if (tag !== null) number = tag;
          else if (numberedEnv && !NOTAG_RE.test(rowText)) number = String(++eqNo);
          const rowLabels = findAllLabels(rowText);
          rows.push(Object.freeze({ number, label: rowLabels.length > 0 ? rowLabels[0].key : null }));
          if (number !== null) numbers.push(number);
          for (const l of rowLabels) {
            labels.push(l.key);
            registerLabel(l.key, 'equation', number, bi, innerStart + seg.start + l.index);
          }
        }
        fields = {
          env,
          display: true,
          content: inner.trim(),
          numbered: numbers.length > 0,
          number: numbers.length > 0 ? numbers[0] : null,
          numbers: freezeArray(numbers),
          labels: freezeArray(labels),
          rows: freezeArray(rows),
        };
        deps.push(`n=${numbers.join(',')}`);
        break;
      }
      case 'figure':
      case 'table': {
        const innerStart = /** @type {number} */ (raw.innerStart);
        const inner = text.slice(innerStart, raw.innerEnd);
        const capIdx = findCommand(inner, 'caption');
        const cap = capIdx === -1 ? null : readCommandArgs(inner, capIdx + 8, { required: 1, maxOptional: 1 });
        const caption = cap === null ? null : collapseWs(cap.args[0]);
        const lab = findLabel(inner);
        const label = lab === null ? null : lab.key;
        /** @type {string | null} */
        let number = null;
        if (caption !== null) number = String(raw.type === 'figure' ? ++figNo : ++tabNo);
        if (lab !== null) {
          registerLabel(lab.key, raw.type, number, bi, innerStart + lab.index);
        }
        if (raw.type === 'figure') {
          const incIdx = findCommand(inner, 'includegraphics');
          const inc =
            incIdx === -1 ? null : readCommandArgs(inner, incIdx + 16, { required: 1, maxOptional: 2 });
          fields = {
            env: raw.env,
            includePath: inc === null ? null : inc.args[0].trim(),
            includeOpts: inc === null || inc.optionals.length === 0 ? null : inc.optionals[inc.optionals.length - 1].trim(),
            caption,
            label,
            number,
          };
        } else {
          fields = { env: raw.env, caption, label, content: tableContent(inner, cap, capIdx), number };
        }
        deps.push(`n=${number}`);
        break;
      }
      case 'list': {
        const inner = text.slice(raw.innerStart, raw.innerEnd);
        fields = { env: raw.env, ordered: raw.env === 'enumerate', items: freezeArray(splitListItems(inner)) };
        break;
      }
      case 'code': {
        fields = analyzeCode(/** @type {string} */ (raw.env), text.slice(raw.innerStart, raw.innerEnd));
        break;
      }
      default: {
        fields = { content: cleanSlice(ctx, commentOnly, raw.start, raw.end) };
        break;
      }
    }
    infos.push({ raw, fields, deps });
  }

  // ── pass 2: cross references, hashing, keys ──────────────────────────────
  /** @type {Map<string, string>} */
  const macroSigCache = new Map();
  /**
   * Transitive signature of a macro (its body + bodies of macros it uses).
   * Terminates because cyclic definitions were removed.
   * @param {string} name
   * @param {Set<string>} seen
   * @returns {string}
   */
  const macroSig = (name, seen = new Set()) => {
    const cached = macroSigCache.get(name);
    if (cached !== undefined) return cached;
    if (seen.has(name)) return name;
    seen.add(name);
    const body = /** @type {string} */ (macroDefs.get(name));
    const sub = macroRefs(body, macroDefs).filter((r) => r !== name).sort();
    const sig = `${name}=${body}` + (sub.length > 0 ? `{${sub.map((s) => macroSig(s, seen)).join(';')}}` : '');
    macroSigCache.set(name, sig);
    return sig;
  };

  /** @type {Array<{ kind: 'ref'|'eqref', key: string, resolvedNumber: string|null, line: number, bi: number }>} */
  const refsRaw = [];
  /** @type {Array<{ command: string, keys: string[], option: string|null, options: string[], line: number, bi: number }>} */
  const citesRaw = [];
  /** @type {Array<{ path: string, options: string|null, safe: boolean, line: number, bi: number }>} */
  const includesRaw = [];

  const refRe = /\\(eqref|ref)(?![A-Za-z])\*?\s*\{([^{}]*)\}/g;
  const citeRe = /\\((?:[Cc]ite[A-Za-z]*)|[Pp]arencite|[Tt]extcite|[Aa]utocite|[Ff]ootcite|nocite)(?![A-Za-z])/g;
  const incRe = /\\includegraphics(?![A-Za-z])/g;

  const macroNames = [...macroDefs.keys()].sort();
  /** @type {Map<string, number>} */
  const occurrences = new Map();
  /** @type {string[]} */
  const ids = [];
  /** @type {string[]} */
  const hashes = [];
  /** @type {string[]} */
  const keys = [];
  /** @type {number[]} */
  const occs = [];
  /** @type {string[]} */
  const sources = [];

  for (let bi = 0; bi < infos.length; bi++) {
    const { raw, deps } = infos[bi];
    const isCode = raw.type === 'code';
    const slice = text.slice(raw.start, raw.end);
    const source = isCode
      ? slice
      : raw.type === 'paragraph'
        ? /** @type {string} */ (infos[bi].fields.content)
        : cleanSlice(ctx, commentOnly, raw.start, raw.end);
    sources.push(source);
    if (!isCode) {
      let m;
      refRe.lastIndex = slice.includes('ref') ? 0 : slice.length;
      while ((m = refRe.exec(slice)) !== null) {
        if (isEscapedAt(slice, m.index)) continue;
        const key = m[2].trim();
        if (key.length === 0) continue;
        const resolved = labelMap.get(key)?.number ?? null;
        refsRaw.push({
          kind: /** @type {'ref'|'eqref'} */ (m[1]),
          key,
          resolvedNumber: resolved,
          line: ctx.lineOf(raw.start + m.index) + 1,
          bi,
        });
        deps.push(`${m[1]}:${key}=${resolved}`);
      }
      citeRe.lastIndex = /cite/i.test(slice) ? 0 : slice.length;
      while ((m = citeRe.exec(slice)) !== null) {
        if (isEscapedAt(slice, m.index) || m[1] === 'citestyle') continue;
        const args = readCommandArgs(slice, m.index + m[0].length, { required: 1, maxOptional: 2 });
        if (args === null) continue;
        citeRe.lastIndex = args.end;
        const ks = args.args[0].split(',').map((k) => k.trim()).filter((k) => k.length > 0);
        if (ks.length === 0) continue;
        const opts = args.optionals.map((o) => o.trim());
        citesRaw.push({
          command: m[1],
          keys: ks,
          option: opts.length > 0 ? opts[opts.length - 1] : null,
          options: opts,
          line: ctx.lineOf(raw.start + m.index) + 1,
          bi,
        });
      }
      incRe.lastIndex = slice.includes('includegraphics') ? 0 : slice.length;
      while ((m = incRe.exec(slice)) !== null) {
        if (isEscapedAt(slice, m.index)) continue;
        const args = readCommandArgs(slice, m.index + m[0].length, { required: 1, maxOptional: 2 });
        if (args === null) continue;
        incRe.lastIndex = args.end;
        const path = args.args[0].trim();
        includesRaw.push({
          path,
          options: args.optionals.length > 0 ? args.optionals[args.optionals.length - 1].trim() : null,
          safe: isSafeAssetPath(path),
          line: ctx.lineOf(raw.start + m.index) + 1,
          bi,
        });
      }
      if (macroDefs.size > 0 && slice.includes('\\')) {
        const used =
          macroNames.length <= 64
            ? macroNames.filter((nm) => slice.includes(nm) && referencesControl(slice, nm))
            : macroRefs(slice, macroDefs).sort();
        if (used.length > 0) deps.push(`macros:${used.map((u) => macroSig(u)).join(';')}`);
      }
    }
    const h = FNV_OFFSET.slice();
    fnvUpdate(h, raw.type + '\u001f', false);
    if (isCode) fnvUpdate(h, slice, false);
    else fnvUpdate(h, source, true, { ws: 0 });
    fnvUpdate(h, '\u001f' + deps.join('\u001e'), false);
    const hash = fnvDigest(h);
    const occ = occurrences.get(hash) ?? 0;
    occurrences.set(hash, occ + 1);
    hashes.push(hash);
    occs.push(occ);
    keys.push(`${raw.type}:${hash}:${occ}`);
    ids.push(`blk-${hash}-${occ}`);
  }

  /** @type {import('./latex_blocks.d.mts').LatexBlock[]} */
  const blocks = infos.map(({ raw, fields }, bi) =>
    Object.freeze({
      id: ids[bi],
      key: keys[bi],
      type: /** @type {any} */ (raw.type),
      hash: hashes[bi],
      occurrence: occs[bi],
      startLine: ctx.lineOf(raw.start) + 1,
      endLine: ctx.lineOf(Math.max(raw.start, raw.end - 1)) + 1,
      source: sources[bi],
      ...fields,
    }),
  );

  const labels = Object.freeze(
    Object.fromEntries(
      [...labelMap].map(([key, l]) => [
        key,
        Object.freeze({ kind: l.kind, number: l.number, blockId: ids[l.blockIndex], line: l.line }),
      ]),
    ),
  );
  const refs = Object.freeze(
    refsRaw.map((r) =>
      Object.freeze({ kind: r.kind, key: r.key, resolvedNumber: r.resolvedNumber, line: r.line, blockId: ids[r.bi] }),
    ),
  );
  const citations = Object.freeze(
    citesRaw.map((c) =>
      Object.freeze({
        command: c.command,
        keys: freezeArray(c.keys),
        option: c.option,
        options: freezeArray(c.options),
        line: c.line,
        blockId: ids[c.bi],
      }),
    ),
  );
  const includes = Object.freeze(
    includesRaw.map((i) =>
      Object.freeze({ path: i.path, options: i.options, safe: i.safe, line: i.line, blockId: ids[i.bi] }),
    ),
  );

  return {
    title,
    author,
    date,
    // Deliberately NOT frozen: KaTeX mutates its `macros` option on \gdef.
    macros: Object.fromEntries(macroDefs),
    blocks: Object.freeze(blocks),
    labels,
    refs,
    citations,
    includes,
    truncated,
  };
}

/** @param {number} n */
function toAlpha(n) {
  if (n <= 0) return '0';
  let s = '';
  let v = n;
  while (v > 0) {
    const r = (v - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    v = Math.floor((v - 1) / 26);
  }
  return s;
}

/**
 * @param {string} inner
 * @param {{ end: number } | null} cap
 * @param {number} capIdx
 */
function tableContent(inner, cap, capIdx) {
  const m = /\\begin\{(tabular[x*]?|tabulary|longtable|array|tblr)\}/.exec(inner);
  if (m !== null && !isEscapedAt(inner, m.index)) {
    const end = findEnvEnd(inner, m.index + m[0].length, inner.length, m[1], false);
    if (end !== -1) return inner.slice(m.index, end + 6 + m[1].length).trim();
  }
  let rest = inner;
  if (cap !== null && capIdx !== -1) rest = rest.slice(0, capIdx) + rest.slice(cap.end);
  let lab = findLabel(rest);
  while (lab !== null) {
    rest = rest.slice(0, lab.index) + rest.slice(lab.end);
    lab = findLabel(rest);
  }
  let ci = findCommand(rest, 'centering');
  while (ci !== -1) {
    rest = rest.slice(0, ci) + rest.slice(ci + 10);
    ci = findCommand(rest, 'centering');
  }
  return rest.trim();
}

/**
 * @param {string} env
 * @param {string} inner
 */
function analyzeCode(env, inner) {
  let p = 0;
  /** @type {string | null} */
  let language = null;
  if (env === 'minted') {
    p = skipInlineWs(inner, 0);
    const opt = readBracketGroup(inner, p);
    if (opt !== null) p = skipInlineWs(inner, opt.end);
    const lang = readBraceGroup(inner, p);
    if (lang !== null) {
      language = lang.inner.trim() || null;
      p = lang.end;
    }
  } else if (env === 'lstlisting' || env === 'Verbatim') {
    const q = skipInlineWs(inner, 0);
    const opt = readBracketGroup(inner, q);
    if (opt !== null) {
      p = opt.end;
      const lm = /(?:^|,)\s*language\s*=\s*\{?\s*([^,}\]]+?)\s*\}?\s*(?:,|$)/.exec(opt.inner);
      if (lm !== null && env === 'lstlisting') language = lm[1];
    }
  }
  let body = inner.slice(p);
  const nl = body.indexOf('\n');
  if (nl !== -1 && body.slice(0, nl).trim() === '') body = body.slice(nl + 1);
  else if (nl === -1 && body.trim() === '') body = '';
  const lastNl = body.lastIndexOf('\n');
  if (lastNl !== -1 && body.slice(lastNl + 1).trim() === '') body = body.slice(0, lastNl);
  else if (lastNl === -1 && body.trim() === '') body = '';
  const lines = body === '' ? [] : body.split('\n');
  return { env, language, lines: freezeArray(lines), content: lines.join('\n') };
}

// ─────────────────────────────────────────────────────────────────────────────
// Diffing & editor ↔ preview sync
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Reconcile a freshly parsed block list against the previous one.
 *
 * Identity / reuse contract:
 *  - Blocks are matched by `key` (= type + hash + occurrence index).
 *  - A matched block whose `startLine`/`endLine` are unchanged is returned as the
 *    EXACT object from `prevBlocks` (`===`).
 *  - A matched block that merely moved (lines shifted by an edit above it) is returned
 *    as a frozen shallow clone of the previous block with updated `startLine`/`endLine`
 *    and the same `key`/`id`/`hash`; it counts as reused (and in `movedCount`), never
 *    as changed. UI layers should memoise on `key` + `hash`.
 *  - Unmatched blocks are returned as the new objects and listed in `changedKeys`.
 *  - Previous blocks that found no partner are listed in `removedKeys`.
 *
 * @param {readonly import('./latex_blocks.d.mts').LatexBlock[] | null | undefined} prevBlocks
 * @param {readonly import('./latex_blocks.d.mts').LatexBlock[]} nextBlocks
 * @returns {import('./latex_blocks.d.mts').BlockDiff}
 */
export function diffLatexBlocks(prevBlocks, nextBlocks) {
  const next = Array.isArray(nextBlocks) ? nextBlocks : [];
  /** @type {Map<string, import('./latex_blocks.d.mts').LatexBlock>} */
  const prevByKey = new Map();
  if (Array.isArray(prevBlocks)) {
    for (const b of prevBlocks) {
      if (b && typeof b.key === 'string' && !prevByKey.has(b.key)) prevByKey.set(b.key, b);
    }
  }
  const blocks = new Array(next.length);
  let reusedCount = 0;
  let movedCount = 0;
  /** @type {string[]} */
  const changedKeys = [];
  for (let i = 0; i < next.length; i++) {
    const nb = next[i];
    const pb = prevByKey.get(nb.key);
    if (pb !== undefined && pb.type === nb.type && pb.hash === nb.hash) {
      prevByKey.delete(nb.key);
      reusedCount++;
      if (pb.startLine === nb.startLine && pb.endLine === nb.endLine) {
        blocks[i] = pb;
      } else {
        movedCount++;
        blocks[i] = Object.freeze({ ...pb, startLine: nb.startLine, endLine: nb.endLine });
      }
    } else {
      blocks[i] = nb;
      changedKeys.push(nb.key);
    }
  }
  return {
    blocks,
    reusedCount,
    changedCount: changedKeys.length,
    changedKeys,
    movedCount,
    removedKeys: [...prevByKey.keys()],
  };
}

/**
 * Block containing `line` (1-based), or the nearest block starting before it.
 * Lines before the first block map to the first block. O(log N).
 *
 * @param {readonly { startLine: number, endLine: number }[]} blocks  in document order
 * @param {number} line
 */
export function findBlockForLine(blocks, line) {
  if (!Array.isArray(blocks) && !(blocks && typeof blocks.length === 'number')) return null;
  const n = blocks.length;
  if (n === 0 || typeof line !== 'number' || Number.isNaN(line)) return null;
  let lo = 0;
  let hi = n - 1;
  let ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (blocks[mid].startLine <= line) {
      ans = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return ans === -1 ? blocks[0] : blocks[ans];
}

/**
 * 1-based start line of the block whose `id` or `key` matches (or of the given block).
 * @param {readonly { id: string, key: string, startLine: number }[]} blocks
 * @param {string | { id?: string, key?: string }} blockIdOrKey
 * @returns {number | null}
 */
export function findLineForBlock(blocks, blockIdOrKey) {
  if (!Array.isArray(blocks)) return null;
  /** @type {string | undefined} */
  let id;
  /** @type {string | undefined} */
  let key;
  if (typeof blockIdOrKey === 'string') id = key = blockIdOrKey;
  else if (blockIdOrKey && typeof blockIdOrKey === 'object') {
    id = blockIdOrKey.id;
    key = blockIdOrKey.key;
  }
  if (id === undefined && key === undefined) return null;
  for (const b of blocks) {
    if ((id !== undefined && b.id === id) || (key !== undefined && b.key === key)) return b.startLine;
  }
  return null;
}

// ─────────────────────────────────────────────────────────────────────────────
// Inline tokenizer
// ─────────────────────────────────────────────────────────────────────────────

const MAX_INLINE_DEPTH = 16;
const MAX_OPTIONAL_ARG = 256;
const STRONG_CMDS = new Set(['textbf', 'mathbf']);
const EM_CMDS = new Set(['emph', 'textit', 'textsl']);
const CODE_CMDS = new Set(['texttt', 'path', 'url']);
const UNWRAP_CMDS = new Set([
  'textrm', 'textsf', 'textup', 'textnormal', 'textsc', 'textmd', 'mbox', 'text', 'underline', 'uline', 'hbox',
]);
const DROP_CMDS = new Set(['label', 'index', 'hspace', 'vspace', 'phantom', 'hphantom', 'vphantom']);
const CITE_NAME_RE = /^(?:[Cc]ite[A-Za-z]*|[Pp]arencite|[Tt]extcite|[Aa]utocite|[Ff]ootcite)$/;
/** @type {Record<string, string>} */
const TEXT_SYMBOLS = {
  LaTeX: 'LaTeX', TeX: 'TeX', LaTeXe: 'LaTeX2ε', ldots: '…', dots: '…', textbackslash: '\\',
  textasciitilde: '~', textasciicircum: '^', textbar: '|', textless: '<', textgreater: '>',
  textendash: '–', textemdash: '—', S: '§', P: '¶', copyright: '©', textregistered: '®',
  texttrademark: '™', quad: '\u2003', qquad: '\u2003\u2003', newline: '\n', par: '\n\n',
  noindent: '', centering: '', ss: 'ß', i: 'ı', o: 'ø', O: 'Ø', ae: 'æ', AE: 'Æ',
};
const ESCAPABLE = new Set(['$', '%', '{', '}', '&', '#', '_']);

/** @param {string} s */
function unescapeSimple(s) {
  return s.replace(/\\([$%{}&#_])/g, '$1');
}

/**
 * Tokenise inline LaTeX into typed runs. Never throws; linear time on adversarial input
 * (unmatched delimiters fall back to literal text, and "no closer exists" results are
 * memoised so repeated openers do not rescan).
 *
 * @param {string} text
 * @returns {import('./latex_blocks.d.mts').InlineToken[]}
 */
export function tokenizeInline(text) {
  if (text === null || text === undefined) return [];
  return tokenizeRange(String(text), 0);
}

/**
 * @param {string} src
 * @param {number} depth
 * @returns {import('./latex_blocks.d.mts').InlineToken[]}
 */
function tokenizeRange(src, depth) {
  /** @type {import('./latex_blocks.d.mts').InlineToken[]} */
  const out = [];
  const n = src.length;
  let buf = '';
  let noDollar = false;
  let noDouble = false;
  let noParen = false;
  let noBracket = false;
  /** @type {Map<number, number>} verb delimiter → offset from which it is known absent */
  const verbMissing = new Map();

  /** @param {import('./latex_blocks.d.mts').InlineToken} tok */
  const emit = (tok) => {
    if (buf.length > 0) {
      out.push({ type: 'text', value: buf });
      buf = '';
    }
    out.push(tok);
  };
  /** @param {string} inner */
  const children = (inner) =>
    depth + 1 >= MAX_INLINE_DEPTH ? [{ type: /** @type {const} */ ('text'), value: inner }] : tokenizeRange(inner, depth + 1);

  /**
   * Read one macro argument at `pos`: `{…}` (unclosed → rest of input), a control
   * sequence, or a single character.
   * @param {number} pos
   * @returns {{ inner: string, end: number } | null}
   */
  const readArg = (pos) => {
    let p = pos;
    while (p < n && (src.charCodeAt(p) === 32 || src.charCodeAt(p) === 9 || src.charCodeAt(p) === 10)) p++;
    if (p >= n) return null;
    const c = src.charCodeAt(p);
    if (c === 123) {
      let d = 0;
      for (let i = p; i < n; i++) {
        const ch = src.charCodeAt(i);
        if (ch === 92) {
          i++;
          continue;
        }
        if (ch === 123) d++;
        else if (ch === 125) {
          d--;
          if (d === 0) return { inner: src.slice(p + 1, i), end: i + 1 };
        }
      }
      return { inner: src.slice(p + 1), end: n };
    }
    if (c === 125) return null;
    if (c === 92) {
      const cn = readControlName(src, p);
      return { inner: src.slice(p, cn.end), end: cn.end };
    }
    const cp = src.codePointAt(p) ?? c;
    const w = cp > 0xffff ? 2 : 1;
    return { inner: src.slice(p, p + w), end: p + w };
  };

  /**
   * Bounded optional argument `[…]` at `pos` (after optional whitespace).
   * @param {number} pos
   * @returns {{ inner: string, end: number } | null}
   */
  const readOptional = (pos) => {
    const p = skipInlineWs(src, pos);
    if (src.charCodeAt(p) !== 91) return null;
    const b = readBracketGroup(src, p, Math.min(n, p + MAX_OPTIONAL_ARG));
    return b === null ? null : { inner: b.inner, end: b.end };
  };

  /**
   * @param {number} from
   * @param {boolean} display
   */
  const findDollar = (from, display) => {
    for (let k = from; k < n; k++) {
      const ch = src.charCodeAt(k);
      if (ch === 92) {
        k++;
        continue;
      }
      if (ch === 36) {
        if (!display) return k;
        if (src.charCodeAt(k + 1) === 36) return k;
      }
    }
    return -1;
  };

  let i = 0;
  let run = 0;
  while (i < n) {
    const c = src.charCodeAt(i);
    if (c !== 92 && c !== 36 && c !== 123 && c !== 125 && c !== 126 && c !== 37) {
      i++;
      continue;
    }
    if (i > run) buf += src.slice(run, i);

    if (c === 37) {
      // comment: drop to end of line, plus leading indentation of the next line
      const nl = src.indexOf('\n', i);
      i = nl === -1 ? n : skipInlineWs(src, nl + 1);
    } else if (c === 126) {
      buf += '\u00a0';
      i++;
    } else if (c === 123 || c === 125) {
      i++; // grouping braces carry no inline semantics
    } else if (c === 36) {
      const display = src.charCodeAt(i + 1) === 36;
      const w = display ? 2 : 1;
      let close = -1;
      if (display ? !noDouble : !noDollar) {
        close = findDollar(i + w, display);
        if (close === -1) {
          if (display) noDouble = true;
          else noDollar = true;
        }
      }
      if (close !== -1) {
        emit({ type: 'math', value: src.slice(i + w, close), display });
        i = close + w;
      } else {
        buf += display ? '$$' : '$';
        i += w;
      }
    } else {
      // backslash
      const nc = src.charCodeAt(i + 1);
      if (i + 1 >= n) {
        buf += '\\';
        i++;
      } else if (!isLetterCode(nc)) {
        const ch = src[i + 1];
        if (ch === '(' || ch === '[') {
          const closer = ch === '(' ? '\\)' : '\\]';
          let close = -1;
          if (ch === '(' ? !noParen : !noBracket) {
            close = indexOfUnescaped(src, closer, i + 2);
            if (close === -1) {
              if (ch === '(') noParen = true;
              else noBracket = true;
            }
          }
          if (close !== -1) {
            emit({ type: 'math', value: src.slice(i + 2, close), display: ch === '[' });
            i = close + 2;
          } else {
            buf += '\\' + ch;
            i += 2;
          }
        } else if (ch === '\\') {
          buf += '\n';
          i += 2;
          if (src.charCodeAt(i) === 42) i++;
          const opt = src.charCodeAt(i) === 91 ? readBracketGroup(src, i, Math.min(n, i + 32)) : null;
          if (opt !== null) i = opt.end;
        } else if (ESCAPABLE.has(ch)) {
          buf += ch;
          i += 2;
        } else if (ch === ' ' || ch === '\n' || ch === '\t') {
          buf += ' ';
          i += 2;
        } else if (ch === ',') {
          buf += '\u2009';
          i += 2;
        } else if (ch === '-' || ch === '/' || ch === '@') {
          i += 2;
        } else {
          buf += ch;
          i += 2;
        }
      } else {
        let j = i + 1;
        while (j < n && isLetterCode(src.charCodeAt(j))) j++;
        const name = src.slice(i + 1, j);
        let handled = false;
        if (STRONG_CMDS.has(name) || EM_CMDS.has(name) || UNWRAP_CMDS.has(name)) {
          const arg = readArg(j);
          if (arg !== null) {
            const kids = children(arg.inner);
            if (UNWRAP_CMDS.has(name)) {
              for (const t of kids) {
                if (t.type === 'text') buf += t.value;
                else emit(t);
              }
            } else {
              emit({ type: STRONG_CMDS.has(name) ? 'strong' : 'em', value: arg.inner, children: kids });
            }
            i = arg.end;
            handled = true;
          }
        } else if (CODE_CMDS.has(name)) {
          const arg = readArg(j);
          if (arg !== null) {
            emit({ type: 'code', value: name === 'texttt' ? unescapeSimple(arg.inner) : arg.inner });
            i = arg.end;
            handled = true;
          }
        } else if (name === 'verb') {
          let p = j;
          if (src.charCodeAt(p) === 42) p++;
          const d = src.charCodeAt(p);
          if (p < n && d !== 32 && d !== 9 && d !== 10 && !isLetterCode(d)) {
            const missingFrom = verbMissing.get(d);
            let close = -1;
            if (missingFrom === undefined || p + 1 < missingFrom) {
              close = src.indexOf(src[p], p + 1);
              if (close === -1) verbMissing.set(d, p + 1);
            }
            const end = close === -1 ? n : close;
            emit({ type: 'code', value: src.slice(p + 1, end) });
            i = close === -1 ? n : close + 1;
            handled = true;
          }
        } else if (name === 'ref' || name === 'eqref') {
          let p = j;
          if (src.charCodeAt(p) === 42) p++;
          const arg = readArg(p);
          if (arg !== null) {
            emit({ type: name, value: arg.inner.trim() });
            i = arg.end;
            handled = true;
          }
        } else if (CITE_NAME_RE.test(name)) {
          let p = j;
          if (src.charCodeAt(p) === 42) p++;
          /** @type {string[]} */
          const opts = [];
          for (let k = 0; k < 2; k++) {
            const o = readOptional(p);
            if (o === null) break;
            opts.push(o.inner.trim());
            p = o.end;
          }
          const arg = readArg(p);
          if (arg !== null) {
            const keys = arg.inner.split(',').map((s) => s.trim()).filter((s) => s.length > 0);
            /** @type {import('./latex_blocks.d.mts').InlineToken} */
            const tok = { type: 'cite', value: keys.join(','), keys };
            if (opts.length > 0) tok.option = opts[opts.length - 1];
            emit(tok);
            i = arg.end;
            handled = true;
          }
        } else if (DROP_CMDS.has(name)) {
          let p = j;
          if (src.charCodeAt(p) === 42) p++;
          const arg = readArg(p);
          i = arg !== null ? arg.end : p;
          handled = true;
        } else if (Object.prototype.hasOwnProperty.call(TEXT_SYMBOLS, name)) {
          buf += TEXT_SYMBOLS[name];
          i = src.startsWith('{}', j) ? j + 2 : j;
          handled = true;
        }
        if (!handled) {
          buf += src.slice(i, j);
          i = j;
        }
      }
    }
    run = i;
  }
  if (run < n) buf += src.slice(run);
  if (buf.length > 0) out.push({ type: 'text', value: buf });
  return out;
}

// ─────────────────────────────────────────────────────────────────────────────
// TeX / Tectonic log parsing
// ─────────────────────────────────────────────────────────────────────────────

const LOG_FILE_LINE_RE =
  /^(?:(error|warning):\s*)?((?:[A-Za-z]:)?[^:\s][^:]*?\.(?:tex|ltx|sty|cls|bib|bbl|dtx|ins|aux|toc|def|cfg|clo|fd)):(\d+):\s*(.*)$/;
const LOG_WARNING_RE = /^(?:LaTeX(?: Font)?|Package [^\s:]+|Class [^\s:]+|pdfTeX) [Ww]arning:\s*(.*)$/;
const LOG_BADBOX_RE = /^(?:Overfull|Underfull) \\[hv]box\b/;
const LOG_GENERIC_RE = /^(error|warning):\s+(.*)$/;
const MAX_LOG_LINE = 4096;

/** @param {string} f */
function normalizeLogFile(f) {
  return f.startsWith('./') ? f.slice(2) : f;
}

/**
 * Maintain TeX's "(file … )" nesting to know which file is being read.
 * @param {string} line
 * @param {Array<string | null>} stack
 */
function updateFileStack(line, stack) {
  for (let k = 0; k < line.length; k++) {
    const c = line.charCodeAt(k);
    if (c === 40) {
      let e = k + 1;
      while (e < line.length) {
        const ch = line.charCodeAt(e);
        if (ch === 32 || ch === 40 || ch === 41 || ch === 9) break;
        e++;
      }
      const name = line.slice(k + 1, e);
      const looksLikeFile = /\.[A-Za-z0-9]{1,8}$/.test(name) && /[A-Za-z]/.test(name) && !/^\d+\.\d+$/.test(name);
      stack.push(looksLikeFile ? normalizeLogFile(name) : null);
      k = e - 1;
    } else if (c === 41) {
      if (stack.length > 0) stack.pop();
    }
    if (stack.length > 256) stack.splice(0, stack.length - 256);
  }
}

/** @param {Array<string | null>} stack */
function currentFile(stack) {
  for (let k = stack.length - 1; k >= 0; k--) if (stack[k] !== null) return stack[k];
  return null;
}

/**
 * Extract structured diagnostics from pdfTeX / XeTeX / LuaTeX / Tectonic logs.
 * Errors are listed before warnings (log order is kept within each severity), exact
 * duplicates are dropped and the result is capped at `maxDiagnostics`.
 *
 * @param {string} logText
 * @param {{ maxDiagnostics?: number }} [options]
 * @returns {import('./latex_blocks.d.mts').TexDiagnostic[]}
 */
export function parseTexLog(logText, options = {}) {
  const max = clampCount(options?.maxDiagnostics, 100);
  if (max === 0 || logText === null || logText === undefined) return [];
  const lines = String(logText).split(/\r\n|\r|\n/);
  /** @type {import('./latex_blocks.d.mts').TexDiagnostic[]} */
  const errors = [];
  /** @type {import('./latex_blocks.d.mts').TexDiagnostic[]} */
  const warnings = [];
  /** @type {Set<string>} */
  const seen = new Set();
  /** @type {Array<string | null>} */
  const stack = [];

  /**
   * @param {string | null} file
   * @param {number | null} line
   * @param {'error' | 'warning'} severity
   * @param {string} message
   */
  const add = (file, line, severity, message) => {
    const msg = collapseWs(message);
    if (msg.length === 0) return;
    const sig = `${severity}\u0000${file}\u0000${line}\u0000${msg}`;
    if (seen.has(sig)) return;
    seen.add(sig);
    (severity === 'error' ? errors : warnings).push(Object.freeze({ file, line, severity, message: msg }));
  };

  for (let i = 0; i < lines.length; i++) {
    if (errors.length >= max) break;
    const line = lines[i].length > MAX_LOG_LINE ? lines[i].slice(0, MAX_LOG_LINE) : lines[i];
    let m;

    if ((m = LOG_FILE_LINE_RE.exec(line)) !== null) {
      add(normalizeLogFile(m[2]), Number(m[3]), m[1] === 'warning' ? 'warning' : 'error', m[4] || 'Error');
      continue;
    }

    if (line.startsWith('! ')) {
      const message = line.slice(2).trim();
      const isConsequence = /^(?:Emergency stop|==> Fatal error occurred)/.test(message);
      if (!(isConsequence && errors.length > 0)) {
        /** @type {number | null} */
        let lineNo = null;
        for (let j = i + 1; j < Math.min(lines.length, i + 30); j++) {
          const l = lines[j];
          if (l.startsWith('! ') || LOG_FILE_LINE_RE.test(l)) break;
          const lm = /^l\.(\d+)/.exec(l);
          if (lm !== null) {
            lineNo = Number(lm[1]);
            break;
          }
        }
        add(currentFile(stack), lineNo, 'error', message);
      }
      continue;
    }

    if ((m = LOG_WARNING_RE.exec(line)) !== null) {
      let message = m[1];
      let j = i + 1;
      while (j < lines.length && j <= i + 6) {
        const l = lines[j];
        if (
          l.trim() === '' ||
          l.startsWith('! ') ||
          LOG_WARNING_RE.test(l) ||
          LOG_BADBOX_RE.test(l) ||
          LOG_FILE_LINE_RE.test(l) ||
          /^l\.\d+/.test(l) ||
          // file close / page markers / file opens are log structure, not message text
          /^[)[]/.test(l) ||
          /^\((?:\.{0,2}[\\/]|[A-Za-z]:[\\/])/.test(l)
        ) {
          break;
        }
        message += ' ' + l.replace(/^\([^)\s]*\)\s*/, '');
        j++;
      }
      for (let k = i; k < j; k++) updateFileStack(lines[k], stack);
      i = j - 1;
      const lm = /on input line (\d+)/.exec(message);
      const lineNo = lm === null ? null : Number(lm[1]);
      add(lineNo === null ? null : currentFile(stack), lineNo, 'warning', message);
      continue;
    }

    if (LOG_BADBOX_RE.test(line)) {
      const lm = /lines? (\d+)/.exec(line);
      add(currentFile(stack), lm === null ? null : Number(lm[1]), 'warning', line);
      updateFileStack(line, stack);
      continue;
    }

    if ((m = LOG_GENERIC_RE.exec(line)) !== null) {
      add(null, null, m[1] === 'warning' ? 'warning' : 'error', m[2]);
      continue;
    }

    updateFileStack(line, stack);
  }
  return [...errors, ...warnings].slice(0, max);
}

export { BLOCK_TYPES, isSafeAssetPath };
