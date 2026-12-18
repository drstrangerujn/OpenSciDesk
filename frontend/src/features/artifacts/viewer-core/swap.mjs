/**
 * @module swap
 *
 * Double-buffered media / iframe swap controller.
 *
 * Coordinates off-screen preparation of a replacement handle (decoding an image blob,
 * waiting for a hidden iframe's `load` event, …) with generation-safe cancellation:
 *
 *  - `swap(prepareFn)` aborts any previous UNCOMMITTED preparation immediately; the
 *    currently committed handle stays live the whole time.
 *  - When `prepareFn(signal)` resolves and is still the latest generation:
 *    `onCommit(next, prev)` runs first, and only after it returns successfully is
 *    `onDispose(prev)` called — old object URLs / iframes are never revoked before the
 *    replacement is on screen.
 *  - A superseded preparation that resolves late has its handle passed to `onDispose`.
 *  - A non-abort rejection of the current preparation leaves the committed handle
 *    intact and is re-thrown to the caller of `swap`.
 *
 * `onCommit` must perform the swap synchronously (it is the atomic "flip"); a returned
 * promise is not awaited, but its rejection is routed to `onError`.
 */

/**
 * @param {string} message
 * @returns {Error}
 */
function createAbortError(message) {
  if (typeof DOMException === 'function') return new DOMException(message, 'AbortError');
  const err = new Error(message);
  err.name = 'AbortError';
  return err;
}

/**
 * @template H
 * @param {import('./swap.d.mts').DoubleBufferOptions<H>} [options]
 * @returns {import('./swap.d.mts').DoubleBufferController<H>}
 */
export function createDoubleBufferController(options = {}) {
  const { onCommit, onDispose, onError } = options ?? {};
  for (const [name, fn] of /** @type {const} */ ([
    ['onCommit', onCommit],
    ['onDispose', onDispose],
    ['onError', onError],
  ])) {
    if (fn !== undefined && fn !== null && typeof fn !== 'function') {
      throw new TypeError(`createDoubleBufferController: ${name} must be a function`);
    }
  }

  /** @type {H | null} */
  let committed = null;
  let generation = 0;
  /** @type {{ generation: number, controller: AbortController } | null} */
  let inflight = null;
  let disposed = false;

  /** @param {unknown} err */
  const report = (err) => {
    if (typeof onError !== 'function') return;
    try {
      onError(err);
    } catch {
      // never let a reporting failure escape
    }
  };

  /** @param {H | null | undefined} handle */
  const disposeHandle = (handle) => {
    if (handle === null || handle === undefined || typeof onDispose !== 'function') return;
    try {
      onDispose(handle);
    } catch (err) {
      report(err);
    }
  };

  /**
   * @param {(signal: AbortSignal) => H | PromiseLike<H>} prepareFn
   * @returns {Promise<import('./swap.d.mts').SwapResult<H>>}
   */
  async function swap(prepareFn) {
    if (disposed) throw new Error('DoubleBufferController: swap() after dispose()');
    if (typeof prepareFn !== 'function') {
      throw new TypeError('DoubleBufferController: prepareFn must be a function');
    }
    if (inflight !== null) inflight.controller.abort(createAbortError('Superseded by a newer swap'));
    generation += 1;
    const myGeneration = generation;
    const controller = new AbortController();
    inflight = { generation: myGeneration, controller };
    const isCurrent = () => !disposed && myGeneration === generation && !controller.signal.aborted;

    /** @type {H} */
    let next;
    try {
      next = await prepareFn(controller.signal);
    } catch (err) {
      if (inflight !== null && inflight.generation === myGeneration) inflight = null;
      if (!isCurrent()) return { status: 'superseded', generation: myGeneration, handle: null };
      throw err;
    }

    if (!isCurrent()) {
      disposeHandle(next);
      return { status: 'superseded', generation: myGeneration, handle: null };
    }
    inflight = null;

    const prev = committed;
    try {
      const ret = typeof onCommit === 'function' ? onCommit(next, prev) : undefined;
      if (ret !== null && typeof ret === 'object' && typeof (/** @type {any} */ (ret).then) === 'function') {
        /** @type {PromiseLike<unknown>} */ (ret).then(undefined, report);
      }
    } catch (err) {
      // The replacement never made it on screen: release it, keep `prev` live.
      if (next !== prev) disposeHandle(next);
      throw err;
    }
    committed = next;
    if (prev !== next) disposeHandle(prev);
    return { status: 'committed', generation: myGeneration, handle: next };
  }

  return {
    swap,
    current: () => committed,
    isPreparing: () => inflight !== null,
    generation: () => generation,
    dispose() {
      if (disposed) return;
      disposed = true;
      if (inflight !== null) {
        inflight.controller.abort(createAbortError('DoubleBufferController disposed'));
        inflight = null;
      }
      generation += 1;
      const handle = committed;
      committed = null;
      disposeHandle(handle);
    },
  };
}
