/**
 * @module in_flight
 *
 * Concurrent request / grant de-duplication.
 *
 * `InFlightDedup` coalesces concurrent async work keyed by a string (for example
 * the sandbox-grant POST that a dock pane and a fullscreen modal both issue when
 * they open the same artifact at the same time) and, optionally, caches the
 * resolved value for a TTL measured with an injectable clock.
 *
 * Contract:
 *  - Concurrent `run(key, …)` calls share ONE in-flight promise; the factory runs once.
 *  - A rejected factory is never cached: the key is dropped as soon as it settles,
 *    so the next `run` retries cleanly.
 *  - With `ttlMs > 0` the resolved value is served from cache while `now() < expiresAt`
 *    (`expiresAt = now()` at resolution + `ttlMs`). With `ttlMs = 0` (default) nothing
 *    is cached once the promise settles; only concurrent callers are coalesced.
 *  - `forceRefresh` bypasses both the cache and any in-flight promise and starts a new
 *    factory call that becomes the authoritative entry for the key. Callers already
 *    awaiting the superseded promise still receive its result, but that result can no
 *    longer populate the cache.
 *  - `invalidate(key)` / `clear()` detach entries the same way: a pending factory that
 *    settles after being invalidated does not repopulate the cache.
 */

/** @type {{ now(): number }} */
const DEFAULT_CLOCK = Object.freeze({ now: () => Date.now() });

/**
 * @param {unknown} key
 * @returns {asserts key is string}
 */
function assertKey(key) {
  if (typeof key !== 'string') {
    throw new TypeError(`InFlightDedup: key must be a string (got ${typeof key})`);
  }
}

/**
 * @param {unknown} ttlMs
 * @returns {number}
 */
function normalizeTtl(ttlMs) {
  if (ttlMs === undefined || ttlMs === null) return 0;
  if (typeof ttlMs !== 'number' || Number.isNaN(ttlMs) || ttlMs < 0) {
    throw new RangeError(`InFlightDedup: ttlMs must be a non-negative number (got ${String(ttlMs)})`);
  }
  return ttlMs;
}

/**
 * @template T
 * @typedef {object} Entry
 * @property {'pending' | 'resolved'} state
 * @property {Promise<T>} promise
 * @property {T | undefined} value
 * @property {number} expiresAt
 */

export class InFlightDedup {
  /** @type {Map<string, Entry<any>>} */
  #entries = new Map();
  /** @type {{ now(): number }} */
  #clock;
  #hits = 0;
  #coalesced = 0;
  #misses = 0;
  #errors = 0;

  /**
   * @param {{ clock?: { now(): number } }} [options]
   */
  constructor(options = {}) {
    const clock = options?.clock;
    if (clock != null && typeof clock.now !== 'function') {
      throw new TypeError('InFlightDedup: clock.now must be a function');
    }
    this.#clock = clock ?? DEFAULT_CLOCK;
  }

  /**
   * Run `factory` for `key`, coalescing with any in-flight call and serving a fresh
   * cached value when one exists.
   *
   * @template T
   * @param {string} key
   * @param {() => T | PromiseLike<T>} factory
   * @param {{ ttlMs?: number, forceRefresh?: boolean }} [options]
   * @returns {Promise<T>}
   */
  run(key, factory, options = {}) {
    assertKey(key);
    if (typeof factory !== 'function') {
      throw new TypeError('InFlightDedup: factory must be a function');
    }
    const ttlMs = normalizeTtl(options?.ttlMs);
    const forceRefresh = options?.forceRefresh === true;

    const existing = this.#entries.get(key);
    if (existing !== undefined && !forceRefresh) {
      if (existing.state === 'pending') {
        this.#coalesced += 1;
        return existing.promise;
      }
      if (this.#clock.now() < existing.expiresAt) {
        this.#hits += 1;
        return existing.promise;
      }
      this.#entries.delete(key);
    }

    this.#misses += 1;
    /** @type {(value: T) => void} */
    let resolve = () => {};
    /** @type {(reason: unknown) => void} */
    let reject = () => {};
    /** @type {Promise<T>} */
    const promise = new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    });
    /** @type {Entry<T>} */
    const entry = { state: 'pending', promise, value: undefined, expiresAt: 0 };
    // Register BEFORE invoking the factory so a factory that synchronously re-enters
    // `run(key)` coalesces onto this entry instead of recursing.
    this.#entries.set(key, entry);

    /** @type {PromiseLike<T> | T} */
    let result;
    try {
      result = factory();
    } catch (err) {
      result = Promise.reject(err);
    }

    Promise.resolve(result).then(
      (value) => {
        if (this.#entries.get(key) === entry) {
          if (ttlMs > 0) {
            entry.state = 'resolved';
            entry.value = value;
            entry.expiresAt = this.#clock.now() + ttlMs;
          } else {
            this.#entries.delete(key);
          }
        }
        resolve(value);
      },
      (err) => {
        this.#errors += 1;
        if (this.#entries.get(key) === entry) this.#entries.delete(key);
        reject(err);
      },
    );
    return promise;
  }

  /**
   * Inspect the entry for `key` without running anything or touching stats.
   * Expired cache entries are pruned and reported as absent.
   *
   * @param {string} key
   * @returns {{ status: 'pending', promise: Promise<unknown> } | { status: 'cached', value: unknown, expiresAt: number } | undefined}
   */
  peek(key) {
    assertKey(key);
    const entry = this.#entries.get(key);
    if (entry === undefined) return undefined;
    if (entry.state === 'pending') return { status: 'pending', promise: entry.promise };
    if (this.#clock.now() < entry.expiresAt) {
      return { status: 'cached', value: entry.value, expiresAt: entry.expiresAt };
    }
    this.#entries.delete(key);
    return undefined;
  }

  /**
   * Drop the entry for `key` (pending or cached). Returns whether something was removed.
   * @param {string} key
   * @returns {boolean}
   */
  invalidate(key) {
    assertKey(key);
    return this.#entries.delete(key);
  }

  /** Drop every entry. Counters are preserved. */
  clear() {
    this.#entries.clear();
  }

  /**
   * @returns {{ hits: number, coalesced: number, misses: number, errors: number, size: number, inflight: number }}
   */
  stats() {
    const now = this.#clock.now();
    let inflight = 0;
    for (const [key, entry] of this.#entries) {
      if (entry.state === 'pending') inflight += 1;
      else if (now >= entry.expiresAt) this.#entries.delete(key);
    }
    return {
      hits: this.#hits,
      coalesced: this.#coalesced,
      misses: this.#misses,
      errors: this.#errors,
      size: this.#entries.size,
      inflight,
    };
  }
}
