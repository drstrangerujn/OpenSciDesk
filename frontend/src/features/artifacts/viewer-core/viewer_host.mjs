/**
 * @module viewer_host
 *
 * Non-singleton, multi-pane live-preview session controller.
 *
 * Every `ViewerHost` owns exactly one pane (dock pane, split pane, fullscreen modal…)
 * and talks to the DOM only through its injected `dom` adapter and its own
 * `container`, so any number of hosts can run side by side with zero cross-talk.
 *
 * Zero-flash rendering contract (see README for the full state machine):
 *  - Same artifact + same renderer + `renderer.update` available → update in place.
 *  - Otherwise mount the new renderer into an OFF-SCREEN stage, then atomically
 *    `dom.commitStage(container, stage)`, restore view state, and only THEN destroy
 *    the previous renderer and run the previous generation's cleanups.
 *  - Superseded / aborted work is torn down without ever touching the container.
 *  - A failing mount/update keeps the previously committed view on screen.
 */

const FOLLOW = 'follow';
const PINNED = 'pinned';
const DEFAULT_THROTTLE_MS = 1200;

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

/** @returns {{ now(): number, setTimeout(fn: () => void, ms: number): unknown, clearTimeout(handle: unknown): void }} */
function defaultClock() {
  return {
    now: () => Date.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (handle) => globalThis.clearTimeout(/** @type {any} */ (handle)),
  };
}

/**
 * @param {unknown} value
 * @returns {string | null}
 */
function optionalId(value) {
  if (typeof value === 'string') return value.length > 0 ? value : null;
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return null;
}

/**
 * Validate and normalise a target into a frozen copy.
 * @param {any} target
 * @returns {import('./viewer_host.d.mts').NormalizedViewerTarget}
 */
function normalizeTarget(target) {
  if (target === null || typeof target !== 'object') {
    throw new TypeError('ViewerHost: target must be an object');
  }
  const { artifactId, rendererId } = target;
  if (typeof artifactId !== 'string' || artifactId.length === 0) {
    throw new TypeError('ViewerHost: target.artifactId must be a non-empty string');
  }
  if (typeof rendererId !== 'string' || rendererId.length === 0) {
    throw new TypeError('ViewerHost: target.rendererId must be a non-empty string');
  }
  const tabKey =
    typeof target.tabKey === 'string' && target.tabKey.length > 0 ? target.tabKey : artifactId;
  const meta = target.meta !== null && typeof target.meta === 'object' ? target.meta : {};
  return Object.freeze({
    artifactId,
    tabKey,
    versionId: optionalId(target.versionId),
    checksum: optionalId(target.checksum),
    rendererId,
    locator: target.locator,
    meta,
  });
}

/**
 * Two targets denote the same content version when:
 *  - both carry a `versionId`: the ids are equal and, if BOTH carry a checksum, the
 *    checksums are equal too;
 *  - otherwise, both carry a `checksum` and the checksums are equal.
 * Targets without any version information are never considered identical.
 *
 * @param {{ versionId: string | null, checksum: string | null }} a
 * @param {{ versionId: string | null, checksum: string | null }} b
 * @returns {boolean}
 */
export function isSameVersion(a, b) {
  if (a.versionId !== null && b.versionId !== null) {
    if (a.versionId !== b.versionId) return false;
    return a.checksum === null || b.checksum === null || a.checksum === b.checksum;
  }
  if (a.checksum !== null && b.checksum !== null) return a.checksum === b.checksum;
  return false;
}

/**
 * LIFO cleanup stack bound to one render generation. Once `run()` has been called the
 * bucket is closed: late registrations execute immediately. A bucket can be merged
 * into another one (`adoptInto`), after which registrations forward to the target.
 */
class CleanupBucket {
  /** @type {Array<() => void>} */
  #fns = [];
  #closed = false;
  /** @type {CleanupBucket | null} */
  #forward = null;
  /** @type {(err: unknown) => void} */
  #report;

  /** @param {(err: unknown) => void} report */
  constructor(report) {
    this.#report = report;
  }

  /** @param {() => void} fn */
  add(fn) {
    if (typeof fn !== 'function') throw new TypeError('registerCleanup: cleanup must be a function');
    if (this.#forward !== null) {
      this.#forward.add(fn);
      return;
    }
    if (this.#closed) {
      this.#invoke(fn);
      return;
    }
    this.#fns.push(fn);
  }

  /** @param {CleanupBucket} target */
  adoptInto(target) {
    const fns = this.#fns;
    this.#fns = [];
    this.#forward = target;
    for (const fn of fns) target.add(fn);
  }

  run() {
    if (this.#closed) return;
    this.#closed = true;
    const fns = this.#fns;
    this.#fns = [];
    for (let i = fns.length - 1; i >= 0; i--) this.#invoke(fns[i]);
  }

  /** @param {() => void} fn */
  #invoke(fn) {
    try {
      fn();
    } catch (err) {
      this.#report(err);
    }
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// DOM adapters
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Headless DOM adapter for Node / tests. Stages are plain objects; containers can be
 * any object (use `createContainer` for convenience). Every operation is appended to
 * `log` so tests can assert ordering.
 *
 * @returns {import('./viewer_host.d.mts').MemoryDomAdapter}
 */
export function createMemoryDomAdapter() {
  let seq = 0;
  /** @type {WeakMap<object, import('./viewer_host.d.mts').MemoryStage>} */
  const committed = new WeakMap();
  /** @type {import('./viewer_host.d.mts').MemoryDomLogEntry[]} */
  const log = [];
  const counts = { created: 0, committed: 0, cleared: 0, disposed: 0 };

  /** @param {unknown} container */
  const assertContainer = (container) => {
    if (container === null || (typeof container !== 'object' && typeof container !== 'function')) {
      throw new TypeError('MemoryDomAdapter: container must be an object');
    }
  };

  return {
    log,
    createContainer(name = 'container') {
      return { kind: 'container', name: String(name), children: [] };
    },
    createStage() {
      seq += 1;
      counts.created += 1;
      /** @type {import('./viewer_host.d.mts').MemoryStage} */
      const stage = {
        kind: 'stage',
        id: seq,
        nodes: [],
        attached: false,
        disposed: false,
        append(...nodes) {
          this.nodes.push(...nodes);
        },
      };
      log.push({ op: 'createStage', stageId: stage.id });
      return stage;
    },
    commitStage(container, stage) {
      assertContainer(container);
      if (!stage || stage.kind !== 'stage') throw new TypeError('MemoryDomAdapter: not a stage');
      if (stage.disposed) throw new Error(`MemoryDomAdapter: stage ${stage.id} was disposed`);
      const prev = committed.get(/** @type {object} */ (container));
      if (prev !== undefined && prev !== stage) prev.attached = false;
      committed.set(/** @type {object} */ (container), stage);
      stage.attached = true;
      if (Array.isArray(/** @type {any} */ (container).children)) {
        /** @type {any} */ (container).children = [stage];
      }
      counts.committed += 1;
      log.push({ op: 'commitStage', stageId: stage.id, container });
    },
    clear(container) {
      assertContainer(container);
      const prev = committed.get(/** @type {object} */ (container));
      if (prev !== undefined) prev.attached = false;
      committed.delete(/** @type {object} */ (container));
      if (Array.isArray(/** @type {any} */ (container).children)) {
        /** @type {any} */ (container).children = [];
      }
      counts.cleared += 1;
      log.push({ op: 'clear', container });
    },
    disposeStage(stage) {
      if (!stage || stage.kind !== 'stage' || stage.disposed) return;
      stage.disposed = true;
      stage.attached = false;
      stage.nodes.length = 0;
      counts.disposed += 1;
      log.push({ op: 'disposeStage', stageId: stage.id });
    },
    getCommitted(container) {
      return committed.get(/** @type {object} */ (container)) ?? null;
    },
    stats() {
      return { ...counts };
    },
  };
}

const OFFSCREEN_STYLE = Object.freeze({
  position: 'absolute',
  left: '-100000px',
  top: '0px',
  visibility: 'hidden',
  pointerEvents: 'none',
});

/**
 * Browser DOM adapter. Stages are `<div>` elements. When `offscreenParent` is given the
 * stage is attached there (hidden, sized like the target container) while mounting so
 * layout-dependent renderers (canvas, WebGL, iframes) can measure themselves; otherwise
 * the stage stays detached until committed.
 *
 * @param {Document} [doc]
 * @param {{ stageClassName?: string, offscreenParent?: Element | null }} [options]
 * @returns {import('./viewer_host.d.mts').DomAdapter<HTMLElement, HTMLElement>}
 */
export function createBrowserDomAdapter(doc = globalThis.document, options = {}) {
  if (!doc || typeof doc.createElement !== 'function') {
    throw new TypeError('createBrowserDomAdapter: a Document is required');
  }
  const stageClassName = options?.stageClassName ?? 'osd-viewer-stage';
  const offscreenParent = options?.offscreenParent ?? null;

  /** @param {Element} el */
  const removeAllChildren = (el) => {
    if (typeof (/** @type {any} */ (el).replaceChildren) === 'function') {
      /** @type {any} */ (el).replaceChildren();
      return;
    }
    while (el.firstChild) el.removeChild(el.firstChild);
  };

  return {
    createStage(container) {
      const stage = doc.createElement('div');
      stage.className = stageClassName;
      stage.setAttribute('data-osd-stage', 'pending');
      if (offscreenParent) {
        Object.assign(stage.style, OFFSCREEN_STYLE);
        const width = /** @type {any} */ (container)?.clientWidth;
        const height = /** @type {any} */ (container)?.clientHeight;
        if (typeof width === 'number' && width > 0) stage.style.width = `${width}px`;
        if (typeof height === 'number' && height > 0) stage.style.height = `${height}px`;
        offscreenParent.appendChild(stage);
      }
      return stage;
    },
    commitStage(container, stage) {
      if (offscreenParent) {
        for (const prop of Object.keys(OFFSCREEN_STYLE)) /** @type {any} */ (stage.style)[prop] = '';
        stage.style.width = '';
        stage.style.height = '';
      }
      stage.setAttribute('data-osd-stage', 'committed');
      if (typeof (/** @type {any} */ (container).replaceChildren) === 'function') {
        /** @type {any} */ (container).replaceChildren(stage);
      } else {
        removeAllChildren(container);
        container.appendChild(stage);
      }
    },
    clear(container) {
      removeAllChildren(container);
    },
    disposeStage(stage) {
      if (typeof stage.remove === 'function') stage.remove();
      else if (stage.parentNode) stage.parentNode.removeChild(stage);
      removeAllChildren(stage);
    },
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// ViewerHost
// ─────────────────────────────────────────────────────────────────────────────

/**
 * @typedef {import('./viewer_host.d.mts').NormalizedViewerTarget} Target
 * @typedef {import('./viewer_host.d.mts').RendererInstance} Renderer
 * @typedef {import('./viewer_host.d.mts').ApplyResult} ApplyResult
 */

export class ViewerHost {
  /** @type {string} */ #paneId;
  /** @type {unknown} */ #container;
  /** @type {(rendererId: string) => Renderer | Promise<Renderer>} */ #resolveRenderer;
  /** @type {import('./viewer_host.d.mts').DomAdapter<any, any>} */ #dom;
  /** @type {import('./viewer_host.d.mts').ViewerClock} */ #clock;
  /** @type {number} */ #throttleMs;
  /** @type {((err: unknown, target: Target | null) => void) | null} */ #onError;

  /** @type {'follow' | 'pinned'} */ #followMode = FOLLOW;
  #dirty = false;
  /** @type {Target | null} */ #pendingTarget = null;
  #pendingCount = 0;

  /** Latest target handed to the render pipeline (in flight or committed). */
  /** @type {Target | null} */ #requestedTarget = null;
  /** @type {Target | null} */ #committedTarget = null;
  /** @type {Renderer | null} */ #activeRenderer = null;
  /** @type {CleanupBucket | null} */ #activeBucket = null;
  /** @type {unknown} */ #activeStage = null;

  #loading = false;
  /** @type {unknown} */ #lastError = null;
  #generation = 0;
  /** @type {{ generation: number, controller: AbortController, promise: Promise<ApplyResult> | null } | null} */
  #work = null;

  /** @type {unknown} */ #timer = null;
  /** @type {Target | null} */ #trailingTarget = null;
  #trailingCount = 0;
  #lastLiveApplyAt = Number.NEGATIVE_INFINITY;

  /** @type {Set<(snapshot: import('./viewer_host.d.mts').ViewerSnapshot) => void>} */
  #listeners = new Set();
  /** @type {import('./viewer_host.d.mts').ViewerSnapshot | null} */
  #snapshot = null;
  #destroyed = false;

  /**
   * @param {import('./viewer_host.d.mts').ViewerHostOptions} options
   */
  constructor(options) {
    if (options === null || typeof options !== 'object') {
      throw new TypeError('ViewerHost: options object is required');
    }
    const { paneId, container, resolveRenderer, dom, clock, throttleMs, onError } = options;
    if (typeof paneId !== 'string' || paneId.length === 0) {
      throw new TypeError('ViewerHost: paneId must be a non-empty string');
    }
    if (container === null || container === undefined) {
      throw new TypeError('ViewerHost: container is required');
    }
    if (typeof resolveRenderer !== 'function') {
      throw new TypeError('ViewerHost: resolveRenderer must be a function');
    }
    if (onError !== undefined && onError !== null && typeof onError !== 'function') {
      throw new TypeError('ViewerHost: onError must be a function');
    }
    const throttle = throttleMs === undefined ? DEFAULT_THROTTLE_MS : throttleMs;
    if (typeof throttle !== 'number' || !(throttle >= 0) || !Number.isFinite(throttle)) {
      throw new RangeError('ViewerHost: throttleMs must be a finite number >= 0');
    }

    let adapter = dom;
    if (adapter === undefined || adapter === null) {
      adapter =
        typeof globalThis.document !== 'undefined' && globalThis.document !== null
          ? createBrowserDomAdapter(globalThis.document)
          : createMemoryDomAdapter();
    }
    for (const method of ['createStage', 'commitStage', 'clear', 'disposeStage']) {
      if (typeof (/** @type {any} */ (adapter)[method]) !== 'function') {
        throw new TypeError(`ViewerHost: dom adapter is missing ${method}()`);
      }
    }

    const baseClock = defaultClock();
    this.#clock = {
      now: typeof clock?.now === 'function' ? () => clock.now() : baseClock.now,
      setTimeout:
        typeof clock?.setTimeout === 'function'
          ? (fn, ms) => clock.setTimeout(fn, ms)
          : baseClock.setTimeout,
      clearTimeout:
        typeof clock?.clearTimeout === 'function'
          ? (handle) => clock.clearTimeout(handle)
          : baseClock.clearTimeout,
    };

    this.#paneId = paneId;
    this.#container = container;
    this.#resolveRenderer = resolveRenderer;
    this.#dom = adapter;
    this.#throttleMs = throttle;
    this.#onError = onError ?? null;
  }

  /** @returns {string} */
  get paneId() {
    return this.#paneId;
  }

  /** @returns {boolean} */
  get destroyed() {
    return this.#destroyed;
  }

  // ── public API ────────────────────────────────────────────────────────────

  /**
   * Switch the pane to `target` immediately (bypasses throttling, cancels any pending
   * trailing update and supersedes any in-flight render).
   *
   * @param {import('./viewer_host.d.mts').ViewerTarget} target
   * @returns {Promise<ApplyResult>}
   */
  open(target) {
    this.#assertAlive('open');
    const next = normalizeTarget(target);
    this.#cancelTrailing();
    const pending = this.#pendingTarget;
    if (pending !== null && (pending.artifactId !== next.artifactId || isSameVersion(pending, next))) {
      this.#pendingTarget = null;
      this.#pendingCount = 0;
    }
    this.#lastLiveApplyAt = Number.NEGATIVE_INFINITY;
    return this.#startApply(next);
  }

  /**
   * Feed a live version notification for the artifact shown in this pane.
   *
   * @param {import('./viewer_host.d.mts').ViewerTarget} target
   * @returns {import('./viewer_host.d.mts').NotifyOutcome}
   */
  notifyVersion(target) {
    if (this.#destroyed) return 'ignored';
    const next = normalizeTarget(target);
    const reference = this.#requestedTarget;
    if (reference === null || reference.artifactId !== next.artifactId) return 'ignored';
    if (
      isSameVersion(next, reference) ||
      (this.#pendingTarget !== null && isSameVersion(next, this.#pendingTarget)) ||
      (this.#trailingTarget !== null && isSameVersion(next, this.#trailingTarget))
    ) {
      return 'noop';
    }
    if (this.#isBlocked()) {
      this.#pendingTarget = next;
      this.#pendingCount += 1;
      this.#emit();
      return 'pending';
    }
    return this.#scheduleLive(next, 1);
  }

  /** @param {'follow' | 'pinned'} mode */
  setFollowMode(mode) {
    if (mode !== FOLLOW && mode !== PINNED) {
      throw new TypeError(`ViewerHost: followMode must be "follow" or "pinned" (got ${String(mode)})`);
    }
    if (this.#destroyed || this.#followMode === mode) return;
    this.#followMode = mode;
    if (mode === PINNED) this.#convertTrailingToPending();
    else this.#catchUp();
    this.#emit();
  }

  /** @param {boolean} dirty */
  setDirty(dirty) {
    const value = Boolean(dirty);
    if (this.#destroyed || this.#dirty === value) return;
    this.#dirty = value;
    if (value) this.#convertTrailingToPending();
    else this.#catchUp();
    this.#emit();
  }

  /**
   * Apply the pending version now, even when pinned or dirty.
   * @returns {Promise<ApplyResult>}
   */
  applyPending() {
    const target = this.#pendingTarget;
    if (this.#destroyed || target === null) {
      return Promise.resolve({ status: 'noop', generation: this.#generation, target: null });
    }
    this.#pendingTarget = null;
    this.#pendingCount = 0;
    return this.#startApply(target);
  }

  /** Forget the pending version (hides the "vN available" indicator). */
  dismissPending() {
    if (this.#pendingTarget === null && this.#pendingCount === 0) return;
    this.#pendingTarget = null;
    this.#pendingCount = 0;
    this.#emit();
  }

  /**
   * Immutable snapshot; the same object is returned until state changes (safe for
   * React's `useSyncExternalStore`).
   * @returns {import('./viewer_host.d.mts').ViewerSnapshot}
   */
  getSnapshot() {
    if (this.#snapshot === null) {
      const requested = this.#requestedTarget;
      this.#snapshot = Object.freeze({
        paneId: this.#paneId,
        tabKey: requested ? requested.tabKey : null,
        committedTarget: this.#committedTarget,
        followMode: this.#followMode,
        dirty: this.#dirty,
        pendingTarget: this.#pendingTarget,
        pendingCount: this.#pendingCount,
        loading: this.#loading,
        lastError: this.#lastError,
        generation: this.#generation,
      });
    }
    return this.#snapshot;
  }

  /**
   * @param {(snapshot: import('./viewer_host.d.mts').ViewerSnapshot) => void} listener
   * @returns {() => void}
   */
  subscribe(listener) {
    if (typeof listener !== 'function') throw new TypeError('ViewerHost: listener must be a function');
    if (this.#destroyed) return () => {};
    // Wrap so the same function can be subscribed twice and unsubscribed independently.
    const entry = (/** @type {any} */ snapshot) => listener(snapshot);
    this.#listeners.add(entry);
    return () => {
      this.#listeners.delete(entry);
    };
  }

  /**
   * Resolves once no render work is in flight (follows superseding work).
   * Does not wait for throttled trailing timers.
   * @returns {Promise<void>}
   */
  async whenIdle() {
    while (this.#work !== null && this.#work.promise !== null) {
      const work = this.#work;
      await work.promise;
      if (this.#work === work) break;
    }
  }

  /** Tear the pane down: cancel timers, abort work, destroy renderer, run cleanups. */
  destroy() {
    if (this.#destroyed) return;
    this.#destroyed = true;
    this.#cancelTrailing();
    if (this.#work !== null) {
      this.#work.controller.abort(createAbortError('ViewerHost destroyed'));
      this.#work = null;
    }
    this.#generation += 1;
    const renderer = this.#activeRenderer;
    const bucket = this.#activeBucket;
    const stage = this.#activeStage;
    const target = this.#committedTarget;
    this.#activeRenderer = null;
    this.#activeBucket = null;
    this.#activeStage = null;
    this.#safely(() => renderer?.destroy?.(), target);
    bucket?.run();
    this.#safely(() => this.#dom.clear(this.#container), target);
    if (stage !== null) this.#safely(() => this.#dom.disposeStage(stage), target);
    this.#committedTarget = null;
    this.#requestedTarget = null;
    this.#pendingTarget = null;
    this.#pendingCount = 0;
    this.#loading = false;
    this.#emit();
    this.#listeners.clear();
  }

  // ── scheduling ───────────────────────────────────────────────────────────

  #isBlocked() {
    return this.#followMode === PINNED || this.#dirty;
  }

  /**
   * Trailing throttle: apply immediately when the window has elapsed, otherwise
   * coalesce into a single trailing apply with the latest target.
   * @param {Target} target
   * @param {number} count
   * @returns {'applied' | 'scheduled' | 'coalesced'}
   */
  #scheduleLive(target, count) {
    if (this.#timer !== null) {
      this.#trailingTarget = target;
      this.#trailingCount += count;
      return 'coalesced';
    }
    const now = this.#clock.now();
    const elapsed = now - this.#lastLiveApplyAt;
    if (elapsed >= this.#throttleMs) {
      this.#lastLiveApplyAt = now;
      void this.#startApply(target);
      return 'applied';
    }
    const delay = Math.min(this.#throttleMs, Math.max(0, this.#throttleMs - elapsed));
    this.#trailingTarget = target;
    this.#trailingCount = count;
    this.#timer = this.#clock.setTimeout(() => this.#fireTrailing(), delay);
    return 'scheduled';
  }

  #fireTrailing() {
    this.#timer = null;
    const target = this.#trailingTarget;
    const count = this.#trailingCount;
    this.#trailingTarget = null;
    this.#trailingCount = 0;
    if (target === null || this.#destroyed) return;
    if (this.#isBlocked()) {
      this.#pendingTarget = target;
      this.#pendingCount += count;
      this.#emit();
      return;
    }
    this.#lastLiveApplyAt = this.#clock.now();
    void this.#startApply(target);
  }

  #cancelTrailing() {
    if (this.#timer !== null) {
      this.#clock.clearTimeout(this.#timer);
      this.#timer = null;
    }
    this.#trailingTarget = null;
    this.#trailingCount = 0;
  }

  #convertTrailingToPending() {
    const target = this.#trailingTarget;
    const count = this.#trailingCount;
    this.#cancelTrailing();
    if (target !== null) {
      this.#pendingTarget = target;
      this.#pendingCount += count;
    }
  }

  /** Back in follow mode with no draft: route the pending version through the throttle. */
  #catchUp() {
    if (this.#isBlocked() || this.#pendingTarget === null) return;
    const target = this.#pendingTarget;
    const count = this.#pendingCount;
    this.#pendingTarget = null;
    this.#pendingCount = 0;
    this.#scheduleLive(target, count);
  }

  // ── render pipeline ──────────────────────────────────────────────────────

  /**
   * @param {Target} target
   * @returns {Promise<ApplyResult>}
   */
  #startApply(target) {
    if (this.#work !== null) {
      this.#work.controller.abort(createAbortError('Superseded by a newer target'));
    }
    this.#generation += 1;
    const generation = this.#generation;
    const controller = new AbortController();
    const work = { generation, controller, promise: /** @type {Promise<ApplyResult> | null} */ (null) };
    this.#work = work;
    this.#requestedTarget = target;
    this.#loading = true;
    work.promise = this.#execute(target, generation, controller);
    this.#emit();
    return work.promise;
  }

  /**
   * @param {Target} target
   * @param {number} generation
   * @param {AbortController} controller
   * @returns {Promise<ApplyResult>}
   */
  async #execute(target, generation, controller) {
    // Yield once so synchronous back-to-back open() calls never start stale work.
    await null;
    const signal = controller.signal;
    const isCurrent = () =>
      !this.#destroyed && generation === this.#generation && !signal.aborted;
    /** @returns {ApplyResult} */
    const superseded = () => ({ status: 'superseded', generation, target });
    if (!isCurrent()) return superseded();

    const bucket = new CleanupBucket((err) => this.#report(err, target));
    const ctx = Object.freeze({
      signal,
      paneId: this.#paneId,
      tabKey: target.tabKey,
      registerCleanup: (/** @type {() => void} */ fn) => bucket.add(fn),
    });

    const active = this.#activeRenderer;
    const committed = this.#committedTarget;
    const sameView =
      active !== null &&
      committed !== null &&
      committed.artifactId === target.artifactId &&
      committed.rendererId === target.rendererId;

    // ── in-place update ────────────────────────────────────────────────────
    if (sameView && active !== null && typeof active.update === 'function') {
      try {
        await active.update(target, ctx);
      } catch (err) {
        bucket.run();
        if (!isCurrent()) return superseded();
        return this.#fail(err, target, generation);
      }
      if (!isCurrent()) {
        // The update already landed on the live DOM: its resources are on screen, so
        // they belong to the active renderer rather than being revoked now.
        if (this.#activeRenderer === active && this.#activeBucket !== null) bucket.adoptInto(this.#activeBucket);
        else bucket.run();
        return superseded();
      }
      if (this.#activeBucket !== null) bucket.adoptInto(this.#activeBucket);
      else this.#activeBucket = bucket;
      this.#committedTarget = target;
      this.#succeed(generation);
      return { status: 'updated', generation, target };
    }

    // ── off-screen double-buffered swap ────────────────────────────────────
    const stage = this.#dom.createStage(this.#container);
    /** @type {Renderer | null} */
    let renderer = null;
    const teardownAttempt = () => {
      const r = renderer;
      this.#safely(() => r?.destroy?.(), target);
      bucket.run();
      this.#safely(() => this.#dom.disposeStage(stage), target);
    };

    try {
      renderer = await this.#resolveRenderer(target.rendererId);
      if (!isCurrent()) {
        teardownAttempt();
        return superseded();
      }
      if (renderer === null || typeof renderer !== 'object' || typeof renderer.mount !== 'function') {
        renderer = null;
        throw new TypeError(
          `ViewerHost: resolveRenderer("${target.rendererId}") did not return a renderer with mount()`,
        );
      }
      await renderer.mount(stage, target, ctx);
    } catch (err) {
      teardownAttempt();
      if (!isCurrent()) return superseded();
      return this.#fail(err, target, generation);
    }
    if (!isCurrent()) {
      teardownAttempt();
      return superseded();
    }

    const prevRenderer = this.#activeRenderer;
    const prevBucket = this.#activeBucket;
    const prevStage = this.#activeStage;
    const prevTarget = this.#committedTarget;
    const preserve =
      prevRenderer !== null &&
      prevTarget !== null &&
      prevTarget.artifactId === target.artifactId &&
      prevTarget.rendererId === target.rendererId;

    // View state is captured at commit time (not before mounting) so user
    // interaction that happened while the new version was mounting is not lost.
    let hasState = false;
    /** @type {unknown} */
    let savedState;
    if (preserve && prevRenderer !== null && typeof prevRenderer.getState === 'function') {
      try {
        savedState = prevRenderer.getState();
        hasState = true;
      } catch (err) {
        this.#report(err, target);
      }
    }

    try {
      this.#dom.commitStage(this.#container, stage);
    } catch (err) {
      teardownAttempt();
      return this.#fail(err, target, generation);
    }

    this.#activeRenderer = renderer;
    this.#activeBucket = bucket;
    this.#activeStage = stage;
    this.#committedTarget = target;

    if (hasState && typeof renderer.setState === 'function') {
      const r = renderer;
      this.#safely(() => r.setState?.(savedState), target);
    }

    // Strictly AFTER the new view is committed: release the previous generation.
    this.#safely(() => prevRenderer?.destroy?.(), prevTarget);
    prevBucket?.run();
    if (prevStage !== null && prevStage !== stage) {
      this.#safely(() => this.#dom.disposeStage(prevStage), prevTarget);
    }

    this.#succeed(generation);
    return { status: 'mounted', generation, target };
  }

  /** @param {number} generation */
  #succeed(generation) {
    if (this.#work !== null && this.#work.generation === generation) this.#work = null;
    this.#loading = false;
    this.#lastError = null;
    this.#emit();
  }

  /**
   * @param {unknown} err
   * @param {Target} target
   * @param {number} generation
   * @returns {ApplyResult}
   */
  #fail(err, target, generation) {
    if (this.#work !== null && this.#work.generation === generation) this.#work = null;
    this.#loading = false;
    this.#lastError = err;
    this.#emit();
    this.#report(err, target);
    return { status: 'error', generation, target, error: err };
  }

  // ── helpers ──────────────────────────────────────────────────────────────

  /** @param {string} op */
  #assertAlive(op) {
    if (this.#destroyed) throw new Error(`ViewerHost(${this.#paneId}): cannot ${op}() after destroy()`);
  }

  /**
   * @param {() => void} fn
   * @param {Target | null} target
   */
  #safely(fn, target) {
    try {
      fn();
    } catch (err) {
      this.#report(err, target);
    }
  }

  /**
   * @param {unknown} err
   * @param {Target | null} target
   */
  #report(err, target) {
    if (this.#onError === null) return;
    try {
      this.#onError(err, target);
    } catch {
      // A throwing error handler must never break the render pipeline.
    }
  }

  #emit() {
    this.#snapshot = null;
    if (this.#listeners.size === 0) return;
    const snapshot = this.getSnapshot();
    for (const listener of [...this.#listeners]) {
      try {
        listener(snapshot);
      } catch (err) {
        this.#report(err, this.#requestedTarget);
      }
    }
  }
}
