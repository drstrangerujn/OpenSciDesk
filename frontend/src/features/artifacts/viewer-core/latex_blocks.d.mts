export type LatexBlockType = 'title' | 'heading' | 'math' | 'figure' | 'table' | 'list' | 'code' | 'paragraph';

export interface LatexBlockBase {
  /** Stable DOM/CSS-safe id: `blk-${hash}-${occurrence}`. */
  readonly id: string;
  /** Stable reconciliation key: `${type}:${hash}:${occurrence}`. */
  readonly key: string;
  readonly type: LatexBlockType;
  /** FNV-1a 64-bit hex over source + everything the rendering depends on. */
  readonly hash: string;
  /** Number of earlier blocks with the same hash. */
  readonly occurrence: number;
  /** 1-based, relative to the full input source. */
  readonly startLine: number;
  readonly endLine: number;
  /** Comment-stripped source of the block (raw for code blocks). */
  readonly source: string;
}

export interface TitleBlock extends LatexBlockBase {
  readonly type: 'title';
  readonly title: string | null;
  readonly author: string | null;
  readonly date: string | null;
}

export interface HeadingBlock extends LatexBlockBase {
  readonly type: 'heading';
  readonly level: 1 | 2 | 3;
  readonly command: 'section' | 'subsection' | 'subsubsection';
  readonly starred: boolean;
  readonly title: string;
  /** "1", "1.2", "A.1" (after \appendix); null when starred. */
  readonly number: string | null;
  readonly label: string | null;
}

export interface MathRow {
  readonly number: string | null;
  readonly label: string | null;
}

export interface MathBlock extends LatexBlockBase {
  readonly type: 'math';
  /** Environment name, or `$$` / `\[` for delimiter-based display math. */
  readonly env: string;
  readonly display: true;
  readonly content: string;
  readonly numbered: boolean;
  /** First equation number of the block (null when unnumbered). */
  readonly number: string | null;
  readonly numbers: readonly string[];
  readonly labels: readonly string[];
  /** One entry per row (`\\`-separated for align/gather/eqnarray/flalign). */
  readonly rows: readonly MathRow[];
}

export interface FigureBlock extends LatexBlockBase {
  readonly type: 'figure';
  readonly env: string;
  readonly includePath: string | null;
  readonly includeOpts: string | null;
  readonly caption: string | null;
  readonly label: string | null;
  /** Incremented only for captioned figures (LaTeX semantics). */
  readonly number: string | null;
}

export interface TableBlock extends LatexBlockBase {
  readonly type: 'table';
  readonly env: string;
  readonly caption: string | null;
  readonly label: string | null;
  /** The tabular environment source when present, else the body without caption/label. */
  readonly content: string;
  readonly number: string | null;
}

export interface ListBlock extends LatexBlockBase {
  readonly type: 'list';
  readonly env: 'itemize' | 'enumerate' | 'description';
  readonly ordered: boolean;
  readonly items: readonly string[];
}

export interface CodeBlock extends LatexBlockBase {
  readonly type: 'code';
  readonly env: string;
  readonly language: string | null;
  /** Raw source lines, byte-for-byte (comments included). */
  readonly lines: readonly string[];
  readonly content: string;
}

export interface ParagraphBlock extends LatexBlockBase {
  readonly type: 'paragraph';
  readonly content: string;
}

export type LatexBlock =
  | TitleBlock
  | HeadingBlock
  | MathBlock
  | FigureBlock
  | TableBlock
  | ListBlock
  | CodeBlock
  | ParagraphBlock;

export interface LatexLabel {
  readonly kind: 'section' | 'equation' | 'figure' | 'table';
  readonly number: string;
  readonly blockId: string;
  readonly line: number;
}

export interface LatexRef {
  readonly kind: 'ref' | 'eqref';
  readonly key: string;
  readonly resolvedNumber: string | null;
  readonly line: number;
  readonly blockId: string;
}

export interface LatexCitation {
  readonly command: string;
  readonly keys: readonly string[];
  /** Last optional argument (natbib post-note) or null. */
  readonly option: string | null;
  readonly options: readonly string[];
  readonly line: number;
  readonly blockId: string;
}

export interface LatexInclude {
  readonly path: string;
  readonly options: string | null;
  /** false for absolute paths, URI schemes, drive letters, `~`, or `..` escaping the root. */
  readonly safe: boolean;
  readonly line: number;
  readonly blockId: string;
}

export interface LatexDocument {
  title: string | null;
  author: string | null;
  date: string | null;
  /** KaTeX-compatible `macros` (fresh, mutable object). */
  macros: Record<string, string>;
  blocks: readonly LatexBlock[];
  labels: Readonly<Record<string, LatexLabel>>;
  refs: readonly LatexRef[];
  citations: readonly LatexCitation[];
  includes: readonly LatexInclude[];
  /** True when `maxBlocks` stopped the scan early. */
  truncated: boolean;
}

export interface ParseLatexOptions {
  maxMacros?: number;
  maxBlocks?: number;
}

export type InlineTokenType = 'text' | 'math' | 'strong' | 'em' | 'code' | 'ref' | 'eqref' | 'cite';

export interface InlineToken {
  type: InlineTokenType;
  value: string;
  /** cite: trimmed keys. */
  keys?: string[];
  /** cite: last optional argument. */
  option?: string;
  /** math: true for `$$…$$` / `\[…\]`. */
  display?: boolean;
  /** strong / em: tokens of the argument. */
  children?: InlineToken[];
}

export interface BlockDiff {
  blocks: LatexBlock[];
  /** Matched blocks (identical object or moved clone). */
  reusedCount: number;
  changedCount: number;
  changedKeys: string[];
  /** Reused blocks returned as clones because their line range shifted. */
  movedCount: number;
  removedKeys: string[];
}

export interface TexDiagnostic {
  readonly file: string | null;
  readonly line: number | null;
  readonly severity: 'error' | 'warning';
  readonly message: string;
}

export declare function parseLatexDocument(source: string, options?: ParseLatexOptions): LatexDocument;
export declare function tokenizeInline(text: string): InlineToken[];
export declare function diffLatexBlocks(
  prevBlocks: readonly LatexBlock[] | null | undefined,
  nextBlocks: readonly LatexBlock[],
): BlockDiff;
export declare function findBlockForLine<B extends { startLine: number; endLine: number }>(
  blocks: readonly B[],
  line: number,
): B | null;
export declare function findLineForBlock(
  blocks: readonly { id: string; key: string; startLine: number }[],
  blockIdOrKey: string | { id?: string; key?: string },
): number | null;
export declare function parseTexLog(logText: string, options?: { maxDiagnostics?: number }): TexDiagnostic[];
export declare function fnv1a64(str: string): string;
export declare function isSafeAssetPath(path: string): boolean;
export declare const BLOCK_TYPES: readonly LatexBlockType[];
