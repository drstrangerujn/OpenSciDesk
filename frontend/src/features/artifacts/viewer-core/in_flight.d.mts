/** Minimal clock used for TTL bookkeeping. */
export interface DedupClock {
  now(): number;
}

export interface InFlightRunOptions {
  /** Cache the resolved value for this many ms (default 0: only coalesce concurrent calls). */
  ttlMs?: number;
  /** Ignore cached / in-flight entries and start a new factory call. */
  forceRefresh?: boolean;
}

export type InFlightPeek =
  | { status: 'pending'; promise: Promise<unknown> }
  | { status: 'cached'; value: unknown; expiresAt: number };

export interface InFlightStats {
  /** Calls served from a fresh cached value. */
  hits: number;
  /** Calls that joined an already in-flight promise. */
  coalesced: number;
  /** Calls that invoked the factory. */
  misses: number;
  /** Factory calls that rejected (or threw). */
  errors: number;
  /** Live entries (pending + fresh cached). */
  size: number;
  /** Pending entries. */
  inflight: number;
}

/**
 * Coalesces concurrent async work for identical string keys, with optional TTL caching.
 * Rejections are never cached.
 */
export declare class InFlightDedup {
  constructor(options?: { clock?: DedupClock });
  run<T>(key: string, factory: () => T | PromiseLike<T>, options?: InFlightRunOptions): Promise<T>;
  peek(key: string): InFlightPeek | undefined;
  invalidate(key: string): boolean;
  clear(): void;
  stats(): InFlightStats;
}
