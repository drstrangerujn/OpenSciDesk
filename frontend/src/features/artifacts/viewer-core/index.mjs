/**
 * osd_viewer_core — live-preview viewer session controller and incremental LaTeX
 * block parser. Zero dependencies, pure ESM (Node >= 18.19, modern browsers).
 */
export { InFlightDedup } from './in_flight.mjs';
export { ViewerHost, createMemoryDomAdapter, createBrowserDomAdapter } from './viewer_host.mjs';
export { createDoubleBufferController } from './swap.mjs';
export {
  parseLatexDocument,
  tokenizeInline,
  diffLatexBlocks,
  findBlockForLine,
  findLineForBlock,
  parseTexLog,
} from './latex_blocks.mjs';
