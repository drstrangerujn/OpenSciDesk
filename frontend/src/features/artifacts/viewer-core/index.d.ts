export { InFlightDedup } from './in_flight.mjs';
export type { DedupClock, InFlightRunOptions, InFlightPeek, InFlightStats } from './in_flight.mjs';

export { ViewerHost, createMemoryDomAdapter, createBrowserDomAdapter } from './viewer_host.mjs';
export type {
  FollowMode,
  ViewerTarget,
  NormalizedViewerTarget,
  RenderContext,
  RendererInstance,
  DomAdapter,
  MemoryDomAdapter,
  MemoryStage,
  MemoryContainer,
  MemoryDomLogEntry,
  BrowserDomAdapterOptions,
  ViewerClock,
  ViewerHostOptions,
  ViewerSnapshot,
  ApplyResult,
  NotifyOutcome,
} from './viewer_host.mjs';

export { createDoubleBufferController } from './swap.mjs';
export type { DoubleBufferOptions, DoubleBufferController, SwapResult } from './swap.mjs';

export {
  parseLatexDocument,
  tokenizeInline,
  diffLatexBlocks,
  findBlockForLine,
  findLineForBlock,
  parseTexLog,
} from './latex_blocks.mjs';
export type {
  LatexBlockType,
  LatexBlockBase,
  LatexBlock,
  TitleBlock,
  HeadingBlock,
  MathBlock,
  MathRow,
  FigureBlock,
  TableBlock,
  ListBlock,
  CodeBlock,
  ParagraphBlock,
  LatexLabel,
  LatexRef,
  LatexCitation,
  LatexInclude,
  LatexDocument,
  ParseLatexOptions,
  InlineToken,
  InlineTokenType,
  BlockDiff,
  TexDiagnostic,
} from './latex_blocks.mjs';
