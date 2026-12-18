export interface DoubleBufferOptions<H> {
  /** Synchronously flip `next` on screen. `prev` is still live while this runs. */
  onCommit?(next: H, prev: H | null): void;
  /** Release a handle (revoke object URL, remove iframe…). Called only after it is off screen. */
  onDispose?(handle: H): void;
  /** Receives errors thrown by `onDispose` or rejections of an async `onCommit`. */
  onError?(err: unknown): void;
}

export type SwapResult<H> =
  | { status: 'committed'; generation: number; handle: H }
  | { status: 'superseded'; generation: number; handle: null };

export interface DoubleBufferController<H> {
  /**
   * Prepare a replacement off screen. Aborts any previous uncommitted preparation.
   * Rejects (keeping the committed handle) if the current `prepareFn` fails.
   */
  swap(prepareFn: (signal: AbortSignal) => H | PromiseLike<H>): Promise<SwapResult<H>>;
  current(): H | null;
  isPreparing(): boolean;
  generation(): number;
  /** Abort in-flight work and dispose the committed handle. Idempotent. */
  dispose(): void;
}

export declare function createDoubleBufferController<H = unknown>(
  options?: DoubleBufferOptions<H>,
): DoubleBufferController<H>;
