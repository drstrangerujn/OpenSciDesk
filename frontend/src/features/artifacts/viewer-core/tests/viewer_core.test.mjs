// Deterministic test-suite for osd_viewer_core.
// No real timers or sleeps: time is driven by a fake clock, async work by deferreds
// and explicit microtask flushing.
import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';

import {
  InFlightDedup,
  ViewerHost,
  createMemoryDomAdapter,
  createBrowserDomAdapter,
  createDoubleBufferController,
  parseLatexDocument,
  tokenizeInline,
  diffLatexBlocks,
  findBlockForLine,
  findLineForBlock,
  parseTexLog,
} from '../index.mjs';
import { fnv1a64, isSafeAssetPath } from '../latex_blocks.mjs';
import { isSameVersion } from '../viewer_host.mjs';

// ─────────────────────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────────────────────

function createFakeClock(start = 0) {
  let now = start;
  let seq = 0;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout(fn, ms) {
      const id = ++seq;
      timers.set(id, { at: now + Math.max(0, ms), fn, seq: id });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    /** Advance time, firing due timers in order. */
    advance(ms) {
      const target = now + ms;
      for (;;) {
        let next = null;
        for (const [id, t] of timers) {
          if (t.at <= target && (next === null || t.at < next.t.at || (t.at === next.t.at && t.seq < next.t.seq))) {
            next = { id, t };
          }
        }
        if (next === null) break;
        timers.delete(next.id);
        now = next.t.at;
        next.t.fn();
      }
      now = target;
    },
    set(ms) {
      now = ms;
    },
    pendingTimers: () => timers.size,
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Drain the microtask queue (no macrotasks, no timers). */
async function flush(rounds = 25) {
  for (let i = 0; i < rounds; i++) await Promise.resolve();
}

const target = (version, extra = {}) => ({
  artifactId: 'art-1',
  rendererId: 'pdf',
  versionId: `v${version}`,
  ...extra,
});

/**
 * Test renderer factory. Records lifecycle events in `events`.
 * opts.update: renderer implements update()
 * opts.mount: optional (stage, target, ctx, instance) => void | Promise
 */
function makeRenderers(events, opts = {}) {
  let n = 0;
  const instances = [];
  const resolveRenderer = (rendererId) => {
    const idx = ++n;
    const inst = {
      id: `${rendererId}#${idx}`,
      state: null,
      shown: null,
      destroyed: false,
      async mount(stage, t, ctx) {
        events.push(`mount:${this.id}:${t.versionId}`);
        this.ctx = ctx;
        ctx.registerCleanup(() => events.push(`cleanup:${this.id}:${t.versionId}`));
        if (opts.mount) await opts.mount(stage, t, ctx, this);
        stage.append?.(`content:${t.versionId}`);
        this.shown = t.versionId;
      },
      getState() {
        events.push(`getState:${this.id}`);
        return this.state;
      },
      setState(s) {
        events.push(`setState:${this.id}:${JSON.stringify(s)}`);
        this.state = s;
      },
      destroy() {
        events.push(`destroy:${this.id}`);
        this.destroyed = true;
      },
    };
    if (opts.update) {
      inst.update = async function update(t, ctx) {
        events.push(`update:${this.id}:${t.versionId}`);
        if (opts.update !== true) await opts.update(t, ctx, this);
        this.shown = t.versionId;
      };
    }
    instances.push(inst);
    return inst;
  };
  return { resolveRenderer, instances };
}

/** Wrap a memory adapter so DOM operations land in the shared event log. */
function trackedDom(events) {
  const dom = createMemoryDomAdapter();
  return {
    ...dom,
    createStage(c) {
      const s = dom.createStage(c);
      events.push(`createStage:${s.id}`);
      return s;
    },
    commitStage(c, s) {
      dom.commitStage(c, s);
      events.push(`commitStage:${s.id}`);
    },
    disposeStage(s) {
      if (!s.disposed) events.push(`disposeStage:${s.id}`);
      dom.disposeStage(s);
    },
    clear(c) {
      dom.clear(c);
      events.push('clear');
    },
    getCommitted: dom.getCommitted,
  };
}

function makeHost({ events = [], rendererOpts = {}, clock = createFakeClock(), paneId = 'dock', ...rest } = {}) {
  const dom = rest.dom ?? trackedDom(events);
  const container = dom.createContainer ? dom.createContainer(paneId) : { kind: 'container', children: [] };
  const renderers = makeRenderers(events, rendererOpts);
  const errors = [];
  const host = new ViewerHost({
    paneId,
    container,
    resolveRenderer: rest.resolveRenderer ?? renderers.resolveRenderer,
    dom,
    clock,
    throttleMs: rest.throttleMs,
    onError: (err, t) => errors.push({ err, t }),
  });
  return { host, dom, container, clock, events, errors, renderers };
}

// ─────────────────────────────────────────────────────────────────────────────
// InFlightDedup
// ─────────────────────────────────────────────────────────────────────────────

describe('InFlightDedup', () => {
  test('coalesces 10 concurrent callers into one factory call', async () => {
    const dedup = new InFlightDedup();
    const gate = deferred();
    let calls = 0;
    const factory = () => {
      calls++;
      return gate.promise;
    };
    const promises = Array.from({ length: 10 }, () => dedup.run('grant:art-1', factory));
    assert.equal(calls, 1);
    assert.ok(promises.every((p) => p === promises[0]), 'all callers share the same promise');
    assert.deepEqual(dedup.stats(), { hits: 0, coalesced: 9, misses: 1, errors: 0, size: 1, inflight: 1 });
    assert.equal(dedup.peek('grant:art-1').status, 'pending');
    gate.resolve({ token: 'abc' });
    const values = await Promise.all(promises);
    assert.ok(values.every((v) => v.token === 'abc'));
    // ttlMs defaults to 0: nothing cached after settlement
    assert.equal(dedup.peek('grant:art-1'), undefined);
    assert.equal(dedup.stats().size, 0);
  });

  test('distinct keys do not coalesce', async () => {
    const dedup = new InFlightDedup();
    let calls = 0;
    await Promise.all([dedup.run('a', async () => ++calls), dedup.run('b', async () => ++calls)]);
    assert.equal(calls, 2);
  });

  test('rejections are never cached and the next call retries', async () => {
    const clock = createFakeClock();
    const dedup = new InFlightDedup({ clock });
    let calls = 0;
    const failing = () => {
      calls++;
      return Promise.reject(new Error('503'));
    };
    const p1 = dedup.run('k', failing, { ttlMs: 10_000 });
    const p2 = dedup.run('k', failing, { ttlMs: 10_000 });
    assert.equal(p1, p2);
    await assert.rejects(p1, /503/);
    assert.equal(dedup.peek('k'), undefined);
    const value = await dedup.run('k', async () => {
      calls++;
      return 'ok';
    }, { ttlMs: 10_000 });
    assert.equal(value, 'ok');
    assert.equal(calls, 2);
    const s = dedup.stats();
    assert.equal(s.errors, 1);
    assert.equal(s.misses, 2);
    assert.equal(s.coalesced, 1);
  });

  test('synchronously throwing factory rejects and is not cached', async () => {
    const dedup = new InFlightDedup();
    await assert.rejects(
      dedup.run('k', () => {
        throw new TypeError('boom');
      }),
      TypeError,
    );
    assert.equal(dedup.stats().size, 0);
    assert.equal(dedup.stats().errors, 1);
  });

  test('TTL caching expires exactly at now() >= expiresAt with an injected clock', async () => {
    const clock = createFakeClock(1_000);
    const dedup = new InFlightDedup({ clock });
    let calls = 0;
    const factory = async () => ++calls;
    assert.equal(await dedup.run('k', factory, { ttlMs: 500 }), 1);
    assert.deepEqual(dedup.peek('k'), { status: 'cached', value: 1, expiresAt: 1_500 });
    clock.set(1_499);
    assert.equal(await dedup.run('k', factory, { ttlMs: 500 }), 1);
    assert.equal(dedup.stats().hits, 1);
    clock.set(1_500);
    assert.equal(dedup.peek('k'), undefined, 'expired at now >= expiresAt');
    assert.equal(await dedup.run('k', factory, { ttlMs: 500 }), 2);
    assert.equal(calls, 2);
  });

  test('forceRefresh bypasses the cache; stale settlement cannot clobber the new entry', async () => {
    const clock = createFakeClock();
    const dedup = new InFlightDedup({ clock });
    const first = deferred();
    const second = deferred();
    const p1 = dedup.run('k', () => first.promise, { ttlMs: 1000 });
    const p2 = dedup.run('k', () => second.promise, { ttlMs: 1000, forceRefresh: true });
    assert.notEqual(p1, p2);
    second.resolve('new');
    await p2;
    first.resolve('old');
    assert.equal(await p1, 'old');
    assert.equal(dedup.peek('k').value, 'new');
  });

  test('invalidate and clear detach entries; late settlement does not repopulate', async () => {
    const dedup = new InFlightDedup();
    const gate = deferred();
    const p = dedup.run('k', () => gate.promise, { ttlMs: 1000 });
    assert.equal(dedup.invalidate('k'), true);
    assert.equal(dedup.invalidate('k'), false);
    gate.resolve(42);
    assert.equal(await p, 42);
    assert.equal(dedup.peek('k'), undefined);

    await dedup.run('a', async () => 1, { ttlMs: 1000 });
    await dedup.run('b', async () => 2, { ttlMs: 1000 });
    assert.equal(dedup.stats().size, 2);
    dedup.clear();
    assert.equal(dedup.stats().size, 0);
  });

  test('validates arguments', () => {
    const dedup = new InFlightDedup();
    assert.throws(() => dedup.run(1, async () => 1), TypeError);
    assert.throws(() => dedup.run('k', null), TypeError);
    assert.throws(() => dedup.run('k', async () => 1, { ttlMs: -1 }), RangeError);
    assert.throws(() => dedup.run('k', async () => 1, { ttlMs: Number.NaN }), RangeError);
    assert.throws(() => new InFlightDedup({ clock: {} }), TypeError);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// ViewerHost
// ─────────────────────────────────────────────────────────────────────────────

describe('ViewerHost', () => {
  test('two independent panes run concurrently with zero cross-talk', async () => {
    const events = [];
    const dom = trackedDom(events);
    const clock = createFakeClock();
    const a = makeHost({ events, dom, clock, paneId: 'dock' });
    const b = makeHost({ events, dom, clock, paneId: 'modal' });
    const seenA = [];
    const seenB = [];
    a.host.subscribe((s) => seenA.push(s));
    b.host.subscribe((s) => seenB.push(s));

    await Promise.all([a.host.open(target(1)), b.host.open(target(1, { tabKey: 'modal-tab' }))]);
    assert.equal(a.host.getSnapshot().paneId, 'dock');
    assert.equal(b.host.getSnapshot().paneId, 'modal');
    assert.equal(b.host.getSnapshot().tabKey, 'modal-tab');
    assert.equal(a.renderers.instances[0].ctx.paneId, 'dock');
    assert.equal(b.renderers.instances[0].ctx.paneId, 'modal');
    assert.notEqual(dom.getCommitted(a.container), dom.getCommitted(b.container));

    // Pin pane B; push a live version to both.
    b.host.setFollowMode('pinned');
    const countA = seenA.length;
    assert.equal(a.host.notifyVersion(target(2)), 'applied');
    assert.equal(b.host.notifyVersion(target(2)), 'pending');
    await a.host.whenIdle();
    assert.equal(a.host.getSnapshot().committedTarget.versionId, 'v2');
    assert.equal(b.host.getSnapshot().committedTarget.versionId, 'v1');
    assert.equal(a.host.getSnapshot().pendingTarget, null);
    assert.equal(b.host.getSnapshot().pendingTarget.versionId, 'v2');
    assert.ok(seenA.length > countA);
    assert.equal(a.host.getSnapshot().followMode, 'follow');

    // Destroying A leaves B fully intact.
    a.host.destroy();
    assert.equal(dom.getCommitted(a.container), null);
    assert.ok(dom.getCommitted(b.container));
    assert.equal(b.renderers.instances[0].destroyed, false);
    await b.host.applyPending();
    assert.equal(b.host.getSnapshot().committedTarget.versionId, 'v2');
    assert.equal(a.host.notifyVersion(target(3)), 'ignored');
    assert.throws(() => a.host.open(target(3)), /after destroy/);
  });

  test('same artifact + renderer with update(): in place, no DOM replacement', async () => {
    const { host, dom, container, events, renderers } = makeHost({ rendererOpts: { update: true } });
    await host.open(target(1));
    const stage = dom.getCommitted(container);
    const domOps = () => events.filter((e) => /Stage|clear/.test(e)).length;
    const before = domOps();
    assert.equal(host.notifyVersion(target(2)), 'applied');
    const result = await host.whenIdle().then(() => host.getSnapshot());
    assert.equal(result.committedTarget.versionId, 'v2');
    assert.equal(domOps(), before, 'no createStage / commitStage / clear during update');
    assert.equal(dom.getCommitted(container), stage, 'same stage still on screen');
    assert.equal(renderers.instances.length, 1, 'no new renderer resolved');
    assert.ok(events.includes('update:pdf#1:v2'));
    assert.ok(!events.includes('destroy:pdf#1'));
  });

  test('off-screen swap preserves getState/setState; previous cleanup runs strictly after commitStage', async () => {
    const { host, dom, container, events, renderers } = makeHost();
    await host.open(target(1));
    renderers.instances[0].state = { page: 7, zoom: 1.5 };
    events.length = 0;
    const res = host.notifyVersion(target(2));
    assert.equal(res, 'applied');
    await host.whenIdle();

    assert.deepEqual(events, [
      'createStage:2',
      'mount:pdf#2:v2',
      'getState:pdf#1',
      'commitStage:2',
      'setState:pdf#2:{"page":7,"zoom":1.5}',
      'destroy:pdf#1',
      'cleanup:pdf#1:v1',
      'disposeStage:1',
    ]);
    const commitAt = events.indexOf('commitStage:2');
    assert.ok(events.indexOf('cleanup:pdf#1:v1') > commitAt);
    assert.ok(events.indexOf('destroy:pdf#1') > commitAt);
    assert.equal(dom.getCommitted(container).id, 2);
    assert.deepEqual(renderers.instances[1].state, { page: 7, zoom: 1.5 });
  });

  test('state is not carried across different artifacts or renderers', async () => {
    const { host, events } = makeHost();
    await host.open(target(1));
    events.length = 0;
    await host.open({ artifactId: 'art-2', rendererId: 'pdf', versionId: 'v1' });
    assert.ok(!events.some((e) => e.startsWith('getState') || e.startsWith('setState')));
    events.length = 0;
    await host.open({ artifactId: 'art-2', rendererId: 'image', versionId: 'v1' });
    assert.ok(!events.some((e) => e.startsWith('getState') || e.startsWith('setState')));
  });

  test('rapid burst: 10 updates in 200 ms → leading apply + exactly 1 trailing apply', async () => {
    const clock = createFakeClock(0);
    const { host, events } = makeHost({ clock, rendererOpts: { update: true } });
    await host.open(target(1));
    const outcomes = [];
    for (let i = 0; i < 10; i++) {
      clock.set(i * 20); // t = 0 … 180 ms
      outcomes.push(host.notifyVersion(target(i + 2)));
    }
    assert.deepEqual(outcomes, ['applied', 'scheduled', ...Array(8).fill('coalesced')]);
    await host.whenIdle();
    const updates = () => events.filter((e) => e.startsWith('update:'));
    assert.deepEqual(updates(), ['update:pdf#1:v2']);
    assert.equal(clock.pendingTimers(), 1);

    clock.advance(1199 - 180); // t = 1199: window not yet elapsed
    await flush();
    assert.equal(updates().length, 1);
    clock.advance(1); // t = 1200: trailing fires with the LATEST target
    await host.whenIdle();
    assert.deepEqual(updates(), ['update:pdf#1:v2', 'update:pdf#1:v11']);
    assert.equal(host.getSnapshot().committedTarget.versionId, 'v11');
    assert.equal(clock.pendingTimers(), 0);

    // After the window, the next live update is applied immediately again.
    clock.set(2400);
    assert.equal(host.notifyVersion(target(12)), 'applied');
  });

  test('follow vs pinned: pending pill, applyPending() and dismissPending()', async () => {
    const { host, events } = makeHost();
    await host.open(target(1));
    const snaps = [];
    host.subscribe((s) => snaps.push(s));
    host.setFollowMode('pinned');
    events.length = 0;
    assert.equal(host.notifyVersion(target(2)), 'pending');
    assert.equal(host.notifyVersion(target(3)), 'pending');
    assert.equal(host.notifyVersion(target(3)), 'noop', 'same pending version is not double counted');
    await flush();
    assert.deepEqual(events, [], 'pinned: no repaint at all');
    let s = host.getSnapshot();
    assert.equal(s.pendingTarget.versionId, 'v3');
    assert.equal(s.pendingCount, 2);
    assert.equal(s.committedTarget.versionId, 'v1');
    assert.equal(snaps.at(-1).pendingCount, 2, 'subscribers were notified for the "v3 available" pill');

    const res = await host.applyPending();
    assert.equal(res.status, 'mounted');
    s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v3');
    assert.equal(s.pendingTarget, null);
    assert.equal(s.pendingCount, 0);
    assert.equal(s.followMode, 'pinned', 'applyPending does not unpin');

    host.notifyVersion(target(4));
    assert.equal(host.getSnapshot().pendingCount, 1);
    host.dismissPending();
    s = host.getSnapshot();
    assert.equal(s.pendingTarget, null);
    assert.equal(s.pendingCount, 0);
    assert.equal(s.committedTarget.versionId, 'v3');
    assert.equal((await host.applyPending()).status, 'noop');
  });

  test('switching back to follow catches up on the pending version', async () => {
    const { host } = makeHost();
    await host.open(target(1));
    host.setFollowMode('pinned');
    host.notifyVersion(target(2));
    host.setFollowMode('follow');
    await host.whenIdle();
    const s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v2');
    assert.equal(s.pendingTarget, null);
  });

  test('dirty draft blocks auto-repaint and converts a scheduled trailing apply into a pending pill', async () => {
    const clock = createFakeClock(0);
    const { host, events } = makeHost({ clock, rendererOpts: { update: true } });
    await host.open(target(1));
    assert.equal(host.notifyVersion(target(2)), 'applied');
    await host.whenIdle();
    clock.set(100);
    assert.equal(host.notifyVersion(target(3)), 'scheduled');
    assert.equal(host.notifyVersion(target(4)), 'coalesced');
    assert.equal(clock.pendingTimers(), 1);

    host.setDirty(true); // user opens an annotation draft before the timer fires
    assert.equal(clock.pendingTimers(), 0, 'auto-apply timer cancelled');
    let s = host.getSnapshot();
    assert.equal(s.dirty, true);
    assert.equal(s.pendingTarget.versionId, 'v4');
    assert.equal(s.pendingCount, 2);

    clock.advance(5000);
    assert.equal(host.notifyVersion(target(5)), 'pending');
    await flush();
    assert.ok(!events.includes('update:pdf#1:v4') && !events.includes('update:pdf#1:v5'));
    s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v2');
    assert.equal(s.pendingTarget.versionId, 'v5');
    assert.equal(s.pendingCount, 3);

    host.setDirty(false); // draft saved → follow mode catches up (throttle window elapsed)
    await host.whenIdle();
    s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v5');
    assert.equal(s.pendingTarget, null);
    assert.equal(s.pendingCount, 0);
  });

  test('pinned before the trailing timer fires also converts to pending', async () => {
    const clock = createFakeClock(0);
    const { host } = makeHost({ clock });
    await host.open(target(1));
    host.notifyVersion(target(2));
    await host.whenIdle();
    clock.set(10);
    assert.equal(host.notifyVersion(target(3)), 'scheduled');
    host.setFollowMode('pinned');
    clock.advance(5000);
    await flush();
    const s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v2');
    assert.equal(s.pendingTarget.versionId, 'v3');
  });

  test('stale async generation (slow mount) is aborted and cleaned up without touching the container', async () => {
    const gates = new Map();
    const events = [];
    const { host, dom, container, renderers } = makeHost({
      events,
      rendererOpts: {
        mount: (stage, t, ctx) => {
          const g = deferred();
          gates.set(t.versionId, { g, ctx });
          return g.promise;
        },
      },
    });
    const p1 = host.open(target(1));
    await flush();
    const first = gates.get('v1');
    const p2 = host.open({ ...target(1), artifactId: 'art-2', versionId: 'w1' });
    assert.equal(first.ctx.signal.aborted, true, 'superseded generation signal aborted immediately');
    await flush();
    gates.get('w1').g.resolve();
    assert.equal((await p2).status, 'mounted');
    const committed = dom.getCommitted(container);

    // The stale mount completes late: it must be destroyed + cleaned up, never committed.
    first.g.resolve();
    const r1 = await p1;
    assert.equal(r1.status, 'superseded');
    assert.equal(dom.getCommitted(container), committed);
    assert.equal(renderers.instances[0].destroyed, true);
    assert.ok(events.includes('cleanup:pdf#1:v1'));
    assert.ok(events.includes('disposeStage:1'));
    assert.ok(!events.includes('commitStage:1'));
    assert.equal(host.getSnapshot().committedTarget.artifactId, 'art-2');
    assert.equal(host.getSnapshot().loading, false);
  });

  test('superseded during async resolveRenderer: renderer destroyed without mount', async () => {
    const events = [];
    const slow = deferred();
    const base = makeRenderers(events);
    let calls = 0;
    const { host, dom, container } = makeHost({
      events,
      resolveRenderer: (id) => (++calls === 1 ? slow.promise.then(() => base.resolveRenderer(id)) : base.resolveRenderer(id)),
    });
    const p1 = host.open(target(1));
    await flush(); // p1 is now awaiting the slow resolveRenderer
    assert.equal(calls, 1);
    const p2 = host.open(target(2));
    await p2;
    slow.resolve();
    assert.equal((await p1).status, 'superseded');
    const lateInstance = base.instances[1];
    assert.equal(lateInstance.destroyed, true);
    assert.ok(!events.some((e) => e.startsWith(`mount:${lateInstance.id}`)));
    assert.equal(dom.getCommitted(container).nodes[0], 'content:v2');
  });

  test('transient mount error keeps the previous committed view visible', async () => {
    let fail = false;
    const events = [];
    const { host, dom, container, errors, renderers } = makeHost({
      events,
      rendererOpts: {
        mount: () => {
          if (fail) throw new Error('decode failed');
        },
      },
    });
    await host.open(target(1));
    const stage = dom.getCommitted(container);
    fail = true;
    host.notifyVersion(target(2));
    await host.whenIdle();
    const s = host.getSnapshot();
    assert.equal(s.committedTarget.versionId, 'v1');
    assert.match(s.lastError.message, /decode failed/);
    assert.equal(s.loading, false);
    assert.equal(dom.getCommitted(container), stage, 'previous view still on screen');
    assert.deepEqual(stage.nodes, ['content:v1']);
    assert.equal(renderers.instances[0].destroyed, false);
    assert.equal(renderers.instances[1].destroyed, true, 'failed renderer torn down');
    assert.ok(events.includes('cleanup:pdf#2:v2'));
    assert.ok(events.includes('disposeStage:2'));
    assert.equal(errors.length, 1);
    assert.equal(errors[0].t.versionId, 'v2');

    // Recovery clears lastError.
    fail = false;
    await host.open(target(3));
    assert.equal(host.getSnapshot().lastError, null);
  });

  test('update() error keeps the previous view and reports onError', async () => {
    const { host, dom, container, errors } = makeHost({
      rendererOpts: {
        update: async (t) => {
          if (t.versionId === 'v2') throw new Error('bad delta');
        },
      },
    });
    await host.open(target(1));
    const stage = dom.getCommitted(container);
    host.notifyVersion(target(2));
    await host.whenIdle();
    assert.equal(host.getSnapshot().committedTarget.versionId, 'v1');
    assert.equal(dom.getCommitted(container), stage);
    assert.equal(errors.length, 1);
    assert.match(host.getSnapshot().lastError.message, /bad delta/);
  });

  test('no-op on identical (versionId, checksum); checksum-only identity; different artifact ignored', async () => {
    const { host, events } = makeHost();
    await host.open(target(1, { checksum: 'aaa' }));
    let calls = 0;
    host.subscribe(() => calls++);
    events.length = 0;
    assert.equal(host.notifyVersion(target(1, { checksum: 'aaa' })), 'noop');
    assert.equal(host.notifyVersion(target(1)), 'noop', 'checksum absent on one side → versionId decides');
    assert.equal(host.notifyVersion({ artifactId: 'other', rendererId: 'pdf', versionId: 'v9' }), 'ignored');
    await flush();
    assert.equal(calls, 0, 'no repaint and no pending pill');
    assert.deepEqual(events, []);
    assert.equal(host.getSnapshot().pendingTarget, null);

    assert.equal(host.notifyVersion(target(1, { checksum: 'bbb' })), 'applied', 'same id, new checksum → changed');
    await host.whenIdle();

    const h2 = makeHost();
    await h2.host.open({ artifactId: 'x', rendererId: 'img', checksum: 'c1' });
    assert.equal(h2.host.notifyVersion({ artifactId: 'x', rendererId: 'img', checksum: 'c1' }), 'noop');
    assert.equal(h2.host.notifyVersion({ artifactId: 'x', rendererId: 'img', checksum: 'c2' }), 'applied');

    assert.equal(isSameVersion({ versionId: null, checksum: null }, { versionId: null, checksum: null }), false);
  });

  test('getSnapshot is referentially stable between changes (useSyncExternalStore-safe)', async () => {
    const { host } = makeHost();
    const s0 = host.getSnapshot();
    assert.equal(host.getSnapshot(), s0);
    assert.ok(Object.isFrozen(s0));
    await host.open(target(1));
    const s1 = host.getSnapshot();
    assert.notEqual(s1, s0);
    assert.equal(host.getSnapshot(), s1);
    assert.deepEqual(Object.keys(s1).sort(), [
      'committedTarget', 'dirty', 'followMode', 'generation', 'lastError', 'loading', 'paneId',
      'pendingCount', 'pendingTarget', 'tabKey',
    ]);
  });

  test('destroy() aborts in-flight work, destroys the renderer and runs every cleanup', async () => {
    const events = [];
    const gate = deferred();
    let n = 0;
    const { host, dom, container, renderers } = makeHost({
      events,
      rendererOpts: {
        mount: (stage, t, ctx, inst) => {
          ctx.registerCleanup(() => events.push(`extra-cleanup:${inst.id}`));
          if (++n === 2) return gate.promise;
        },
      },
    });
    await host.open(target(1));
    const p2 = host.open(target(2));
    await flush();
    const ctx2 = renderers.instances[1].ctx;
    host.destroy();
    assert.equal(ctx2.signal.aborted, true);
    assert.ok(events.includes('destroy:pdf#1'));
    assert.ok(events.includes('cleanup:pdf#1:v1'));
    assert.ok(events.includes('extra-cleanup:pdf#1'));
    assert.equal(dom.getCommitted(container), null);
    gate.resolve();
    assert.equal((await p2).status, 'superseded');
    assert.ok(events.includes('destroy:pdf#2'));
    assert.ok(events.includes('cleanup:pdf#2:v2'));
    // Cleanups registered after release run immediately.
    let late = false;
    ctx2.registerCleanup(() => (late = true));
    assert.equal(late, true);
    host.destroy(); // idempotent
  });

  test('constructor validation', () => {
    const base = { paneId: 'p', container: {}, resolveRenderer: () => ({ id: 'x', mount() {} }), dom: createMemoryDomAdapter() };
    assert.throws(() => new ViewerHost({ ...base, paneId: '' }), TypeError);
    assert.throws(() => new ViewerHost({ ...base, container: null }), TypeError);
    assert.throws(() => new ViewerHost({ ...base, resolveRenderer: 1 }), TypeError);
    assert.throws(() => new ViewerHost({ ...base, throttleMs: -5 }), RangeError);
    assert.throws(() => new ViewerHost({ ...base, dom: {} }), TypeError);
    const host = new ViewerHost(base);
    assert.throws(() => host.open({ artifactId: '', rendererId: 'x' }), TypeError);
    assert.throws(() => host.setFollowMode('auto'), TypeError);
  });

  test('createBrowserDomAdapter commits stages atomically into a container', () => {
    const makeEl = () => {
      const el = {
        children: [],
        style: {},
        attrs: {},
        parentNode: null,
        className: '',
        setAttribute(k, v) {
          this.attrs[k] = v;
        },
        appendChild(c) {
          // like the real DOM, appending moves the node out of its previous parent
          if (c.parentNode) c.parentNode.children = c.parentNode.children.filter((x) => x !== c);
          c.parentNode = this;
          this.children.push(c);
        },
        replaceChildren(...cs) {
          for (const c of this.children) c.parentNode = null;
          this.children = [];
          for (const c of cs) this.appendChild(c);
        },
        remove() {
          if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
          this.parentNode = null;
        },
      };
      return el;
    };
    const doc = { createElement: () => makeEl() };
    const offscreen = makeEl();
    const dom = createBrowserDomAdapter(doc, { offscreenParent: offscreen });
    const container = makeEl();
    container.clientWidth = 640;
    const s1 = dom.createStage(container);
    assert.equal(s1.style.visibility, 'hidden');
    assert.equal(s1.style.width, '640px');
    assert.equal(offscreen.children.length, 1);
    dom.commitStage(container, s1);
    assert.deepEqual(container.children, [s1]);
    assert.equal(s1.style.visibility, '');
    assert.equal(s1.attrs['data-osd-stage'], 'committed');
    const s2 = dom.createStage(container);
    dom.disposeStage(s2);
    assert.equal(offscreen.children.length, 0);
    dom.clear(container);
    assert.equal(container.children.length, 0);
    assert.throws(() => createBrowserDomAdapter(null), TypeError);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// Double-buffered swap
// ─────────────────────────────────────────────────────────────────────────────

describe('createDoubleBufferController', () => {
  test('prepare off-screen → commit → dispose old, in that order', async () => {
    const events = [];
    const ctl = createDoubleBufferController({
      onCommit: (next, prev) => events.push(`commit:${next}<-${prev}`),
      onDispose: (h) => events.push(`dispose:${h}`),
    });
    const r1 = await ctl.swap(async () => {
      events.push('prepare:a');
      return 'blob:a';
    });
    assert.equal(r1.status, 'committed');
    const r2 = await ctl.swap(async (signal) => {
      events.push(`prepare:b aborted=${signal.aborted}`);
      assert.equal(ctl.current(), 'blob:a', 'old handle stays live while preparing');
      return 'blob:b';
    });
    assert.equal(r2.handle, 'blob:b');
    assert.deepEqual(events, [
      'prepare:a',
      'commit:blob:a<-null',
      'prepare:b aborted=false',
      'commit:blob:b<-blob:a',
      'dispose:blob:a',
    ]);
    assert.equal(ctl.current(), 'blob:b');
  });

  test('rapid superseded swaps dispose stale late-resolving handles', async () => {
    const events = [];
    const ctl = createDoubleBufferController({
      onCommit: (next) => events.push(`commit:${next}`),
      onDispose: (h) => events.push(`dispose:${h}`),
    });
    const da = deferred();
    const db = deferred();
    const dc = deferred();
    let sigA;
    let sigB;
    const pa = ctl.swap((s) => ((sigA = s), da.promise));
    const pb = ctl.swap((s) => ((sigB = s), db.promise));
    assert.equal(sigA.aborted, true);
    const pc = ctl.swap(() => dc.promise);
    assert.equal(sigB.aborted, true);
    assert.equal(ctl.isPreparing(), true);
    dc.resolve('iframe:c');
    assert.equal((await pc).status, 'committed');
    da.resolve('iframe:a'); // late
    db.reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
    assert.equal((await pa).status, 'superseded');
    assert.equal((await pb).status, 'superseded');
    assert.deepEqual(events, ['commit:iframe:c', 'dispose:iframe:a']);
    assert.equal(ctl.current(), 'iframe:c');
    assert.equal(ctl.isPreparing(), false);
  });

  test('prepare rejection keeps the committed handle and rethrows', async () => {
    const disposed = [];
    const ctl = createDoubleBufferController({ onDispose: (h) => disposed.push(h) });
    await ctl.swap(async () => 'img:1');
    await assert.rejects(ctl.swap(async () => {
      throw new Error('decode error');
    }), /decode error/);
    assert.equal(ctl.current(), 'img:1');
    assert.deepEqual(disposed, []);
  });

  test('onCommit failure disposes the new handle and keeps the old one', async () => {
    const disposed = [];
    let fail = false;
    const ctl = createDoubleBufferController({
      onCommit: () => {
        if (fail) throw new Error('flip failed');
      },
      onDispose: (h) => disposed.push(h),
    });
    await ctl.swap(async () => 'a');
    fail = true;
    await assert.rejects(ctl.swap(async () => 'b'), /flip failed/);
    assert.equal(ctl.current(), 'a');
    assert.deepEqual(disposed, ['b']);
  });

  test('dispose() aborts in-flight work and releases the committed handle', async () => {
    const disposed = [];
    const ctl = createDoubleBufferController({ onDispose: (h) => disposed.push(h) });
    await ctl.swap(async () => 'a');
    const d = deferred();
    let sig;
    const p = ctl.swap((s) => ((sig = s), d.promise));
    ctl.dispose();
    assert.equal(sig.aborted, true);
    assert.deepEqual(disposed, ['a']);
    d.resolve('late');
    assert.equal((await p).status, 'superseded');
    assert.deepEqual(disposed, ['a', 'late']);
    assert.equal(ctl.current(), null);
    await assert.rejects(ctl.swap(async () => 'x'), /dispose/);
    ctl.dispose();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// LaTeX blocks
// ─────────────────────────────────────────────────────────────────────────────

describe('latex_blocks', () => {
  test('fnv1a64 matches the reference vectors', () => {
    assert.equal(fnv1a64(''), 'cbf29ce484222325');
    assert.equal(fnv1a64('a'), 'af63dc4c8601ec8c');
    assert.equal(fnv1a64('foobar'), '85944171f73967e8');
    assert.match(fnv1a64('∑ 𝔼[X] — ünïcode'), /^[0-9a-f]{16}$/);
  });

  test('preamble macros, argument counts, providecommand/renewcommand and cycle guard', () => {
    const doc = parseLatexDocument(String.raw`
\newcommand{\R}{\mathbb{R}}
\newcommand{\norm}[1]{\left\| #1 \right\|}
\newcommand*\inner[2][x]{\langle #1, #2 \rangle}
\renewcommand{\vec}[1]{\mathbf{#1}}
\providecommand{\R}{\mathbb{Q}}
\newcommand{\R}{\mathbb{C}}
\def\E#1{\mathbb{E}\left[#1\right]}
\DeclareMathOperator*{\argmax}{arg\,max}
\newcommand{\foo}{\foo}
\def\bar{x \bar y}
\newcommand{\pa}{\pb}
\newcommand{\pb}{\pa}
\newcommand{\usespa}{1+\pa}
\newcommand{\broken}{unterminated
\newcommand{notacs}{x}
\begin{document}
Body $\R$.
\end{document}`);
    assert.deepEqual(doc.macros, {
      '\\R': '\\mathbb{R}',
      '\\norm': '\\left\\| #1 \\right\\|',
      '\\inner': '\\langle #1, #2 \\rangle',
      '\\vec': '\\mathbf{#1}',
      '\\E': '\\mathbb{E}\\left[#1\\right]',
      '\\argmax': '\\operatorname*{arg\\,max}',
    });
    // maxMacros bound
    const many = Array.from({ length: 10 }, (_, i) => `\\newcommand{\\m${'abcdefghij'[i]}}{${i}}`).join('\n');
    assert.equal(Object.keys(parseLatexDocument(many, { maxMacros: 3 }).macros).length, 3);
  });

  test('balanced-brace title/author/date and \\maketitle block', () => {
    const doc = parseLatexDocument(String.raw`\documentclass{article}
\title{Analysis of $L^{2}$ Spaces {\em and} \textbf{Operators}}
\author{Ada \and Grace\thanks{Funded by {NSF}}}
\date{\today}
\begin{document}
\maketitle
Hello.
\end{document}`);
    assert.equal(doc.title, 'Analysis of $L^{2}$ Spaces {\\em and} \\textbf{Operators}');
    assert.equal(doc.author, 'Ada \\and Grace\\thanks{Funded by {NSF}}');
    assert.equal(doc.date, '\\today');
    assert.equal(doc.blocks[0].type, 'title');
    assert.equal(doc.blocks[0].title, doc.title);
    assert.equal(doc.blocks[0].startLine, 6);
  });

  test('comment stripping keeps \\%, verbatim comments and line numbers', () => {
    const src = [
      '\\begin{document}', // 1
      'Growth was 50\\% this year. % remove me', // 2
      '% a full-line comment does not break the paragraph', // 3
      'Second line \\verb|100%| literal.', // 4
      '', // 5
      '\\begin{verbatim}', // 6
      'x = 1  % kept inside verbatim', // 7
      '\\end{verbatim}', // 8
      '\\begin{lstlisting}[language=Python]', // 9
      'print("%d" % 3)  # also kept', // 10
      '\\end{lstlisting}', // 11
      'Escaped backslash then comment \\\\% gone', // 12
      '\\end{document}',
    ].join('\n');
    const doc = parseLatexDocument(src);
    const [para, verb, lst, tail] = doc.blocks;
    assert.equal(para.type, 'paragraph');
    assert.equal(para.startLine, 2);
    assert.equal(para.endLine, 4);
    assert.ok(para.content.includes('50\\%'));
    assert.ok(!para.content.includes('remove me'));
    assert.ok(!para.content.includes('full-line'));
    assert.ok(para.content.includes('\\verb|100%|'));
    assert.equal(verb.type, 'code');
    assert.deepEqual(verb.lines, ['x = 1  % kept inside verbatim']);
    assert.equal(verb.startLine, 6);
    assert.equal(verb.endLine, 8);
    assert.equal(lst.language, 'Python');
    assert.deepEqual(lst.lines, ['print("%d" % 3)  # also kept']);
    assert.equal(tail.content, 'Escaped backslash then comment \\\\');
    assert.equal(tail.startLine, 12);
  });

  test('accurate 1-based startLine/endLine with a long multi-line preamble (CRLF input)', () => {
    const preamble = [
      '\\documentclass[11pt]{article}',
      '\\usepackage{amsmath,amssymb}',
      '\\usepackage[margin=1in]{geometry}',
      '\\newcommand{\\R}{\\mathbb{R}}',
      '\\title{A',
      '  multi-line title}',
      '% comment',
      '',
    ];
    const body = [
      '\\begin{document}', // 9
      '\\section{Introduction}', // 10
      '\\label{sec:intro}', // 11
      'First paragraph', // 12
      'continues here.', // 13
      '', // 14
      '\\begin{equation}', // 15
      '  E = mc^2 \\label{eq:e}', // 16
      '\\end{equation}', // 17
      '\\end{document}',
    ];
    const doc = parseLatexDocument([...preamble, ...body].join('\r\n'));
    assert.equal(doc.title, 'A multi-line title');
    const [h, p, m] = doc.blocks;
    assert.deepEqual([h.type, h.startLine, h.endLine, h.label, h.number], ['heading', 10, 11, 'sec:intro', '1']);
    assert.deepEqual([p.type, p.startLine, p.endLine], ['paragraph', 12, 13]);
    assert.deepEqual([m.type, m.startLine, m.endLine, m.number], ['math', 15, 17, '1']);
    assert.deepEqual(doc.labels['sec:intro'], { kind: 'section', number: '1', blockId: h.id, line: 11 });
    assert.deepEqual(doc.labels['eq:e'], { kind: 'equation', number: '1', blockId: m.id, line: 16 });
  });

  test('hierarchical heading numbering, starred headings and \\appendix', () => {
    const doc = parseLatexDocument(String.raw`
\section{One}
\subsection{One.One}
\subsubsection{Deep\label{sec:deep}}
\subsection*{Unnumbered}
\subsection{One.Two}
\section{Two}
\subsubsection{Two.0.1}
\appendix
\section{Proofs}
\subsection{Lemma}`);
    const hs = doc.blocks.filter((b) => b.type === 'heading').map((b) => [b.title, b.number, b.level]);
    assert.deepEqual(hs, [
      ['One', '1', 1],
      ['One.One', '1.1', 2],
      ['Deep', '1.1.1', 3],
      ['Unnumbered', null, 2],
      ['One.Two', '1.2', 2],
      ['Two', '2', 1],
      ['Two.0.1', '2.0.1', 3],
      ['Proofs', 'A', 1],
      ['Lemma', 'A.1', 2],
    ]);
    assert.equal(doc.labels['sec:deep'].number, '1.1.1');
  });

  test('align numbering with \\nonumber/\\notag/\\tag, labels and \\eqref resolution', () => {
    const doc = parseLatexDocument(String.raw`\begin{document}
\begin{equation}
  a = b \label{eq:first}
\end{equation}
\begin{align}
  x &= 1 \label{eq:x} \\
  y &= 2 \nonumber \\
  z &= \begin{cases} 1 \\ 0 \end{cases} \label{eq:z} \\
  w &= 4 \notag \\
  v &= 5 \tag{$\star$} \label{eq:star} \\
\end{align}
\begin{align*}
  p &= q \\ r &= s
\end{align*}
$$ \int f $$
\[ g \]
\begin{gather}
  m \label{eq:m}
\end{gather}
See \eqref{eq:x}, \eqref{eq:z}, \ref{eq:star}, \eqref{eq:m} and \ref{eq:missing}.
\end{document}`);
    const maths = doc.blocks.filter((b) => b.type === 'math');
    assert.deepEqual(maths.map((m) => [m.env, m.numbers]), [
      ['equation', ['1']],
      ['align', ['2', '3', '$\\star$']],
      ['align*', []],
      ['$$', []],
      ['\\[', []],
      ['gather', ['4']],
    ]);
    const align = maths[1];
    assert.deepEqual(align.rows, [
      { number: '2', label: 'eq:x' },
      { number: null, label: null },
      { number: '3', label: 'eq:z' },
      { number: null, label: null },
      { number: '$\\star$', label: 'eq:star' },
    ]);
    assert.equal(align.number, '2');
    assert.equal(maths[2].numbered, false);
    assert.equal(doc.labels['eq:x'].number, '2');
    assert.equal(doc.labels['eq:z'].number, '3');
    assert.equal(doc.labels['eq:star'].number, '$\\star$');
    assert.deepEqual(
      doc.refs.map((r) => [r.kind, r.key, r.resolvedNumber]),
      [
        ['eqref', 'eq:x', '2'],
        ['eqref', 'eq:z', '3'],
        ['ref', 'eq:star', '$\\star$'],
        ['eqref', 'eq:m', '4'],
        ['ref', 'eq:missing', null],
      ],
    );
  });

  test('figures, tables and lists', () => {
    const doc = parseLatexDocument(String.raw`\begin{document}
\begin{figure}[htbp]
  \centering
  \includegraphics[width=0.8\linewidth, trim={0 0 1cm 0}]{figures/loss_curve.pdf}
  \caption[Short]{Training loss of $f_{\theta}$ over {\em epochs}.}
  \label{fig:loss}
\end{figure}
\begin{figure}
  \includegraphics{no_caption.png}
\end{figure}
\begin{table}
  \centering
  \caption{Results}\label{tab:res}
  \begin{tabular}{lr}
    a & 1 \\
  \end{tabular}
\end{table}
\begin{enumerate}
  \item First $x^2$
  \item Second with nested
    \begin{itemize}\item inner a \item inner b\end{itemize}
  \item[c)] Third
\end{enumerate}
Figure~\ref{fig:loss} and Table~\ref{tab:res}.
\end{document}`);
    const [fig, fig2, tab, list] = doc.blocks;
    assert.equal(fig.type, 'figure');
    assert.equal(fig.includePath, 'figures/loss_curve.pdf');
    assert.equal(fig.includeOpts, 'width=0.8\\linewidth, trim={0 0 1cm 0}');
    assert.equal(fig.caption, 'Training loss of $f_{\\theta}$ over {\\em epochs}.');
    assert.equal(fig.label, 'fig:loss');
    assert.equal(fig.number, '1');
    assert.equal(fig2.number, null, 'uncaptioned figure does not step the counter');
    assert.equal(fig2.includePath, 'no_caption.png');
    assert.equal(tab.type, 'table');
    assert.equal(tab.caption, 'Results');
    assert.equal(tab.label, 'tab:res');
    assert.equal(tab.number, '1');
    assert.match(tab.content, /^\\begin\{tabular\}\{lr\}[\s\S]*\\end\{tabular\}$/);
    assert.equal(list.type, 'list');
    assert.equal(list.ordered, true);
    assert.equal(list.items.length, 3);
    assert.equal(list.items[0], 'First $x^2$');
    assert.match(list.items[1], /^Second with nested\s+\\begin\{itemize\}\\item inner a \\item inner b\\end\{itemize\}$/);
    assert.equal(list.items[2], '[c)] Third');
    assert.deepEqual(doc.refs.map((r) => r.resolvedNumber), ['1', '1']);
    assert.equal(doc.labels['fig:loss'].kind, 'figure');
    assert.equal(doc.labels['tab:res'].kind, 'table');
  });

  test('minted code keeps raw lines and language', () => {
    const doc = parseLatexDocument('\\begin{minted}{rust}\nfn main() { // %no strip\n    println!("{}", 1);\n}\n\\end{minted}');
    const [code] = doc.blocks;
    assert.equal(code.language, 'rust');
    assert.deepEqual(code.lines, ['fn main() { // %no strip', '    println!("{}", 1);', '}']);
  });

  test('citations with options and trimmed keys; includegraphics path safety', () => {
    const doc = parseLatexDocument(String.raw`\begin{document}
As shown \cite{knuth1984, lamport1994 } and \citep[see][p.~4]{ hairer2006 }.
\citet*{a,,b}.
\includegraphics{figs/ok.png}
\includegraphics[scale=2]{./figs/../figs/ok2.png}
\includegraphics{../outside.png}
\includegraphics{figs/../../etc/passwd}
\includegraphics{/etc/passwd}
\includegraphics{C:/Windows/x.png}
\includegraphics{https://evil.example/x.png}
\includegraphics{file:///tmp/x.png}
\includegraphics{~/x.png}
\includegraphics{\\server\share\x.png}
\end{document}`);
    assert.deepEqual(
      doc.citations.map((c) => [c.command, c.keys, c.option]),
      [
        ['cite', ['knuth1984', 'lamport1994'], null],
        ['citep', ['hairer2006'], 'p.~4'],
        ['citet', ['a', 'b'], null],
      ],
    );
    assert.deepEqual(doc.citations[1].options, ['see', 'p.~4']);
    assert.equal(doc.citations[0].line, 2);
    assert.deepEqual(
      doc.includes.map((i) => [i.path, i.safe]),
      [
        ['figs/ok.png', true],
        ['./figs/../figs/ok2.png', true],
        ['../outside.png', false],
        ['figs/../../etc/passwd', false],
        ['/etc/passwd', false],
        ['C:/Windows/x.png', false],
        ['https://evil.example/x.png', false],
        ['file:///tmp/x.png', false],
        ['~/x.png', false],
        ['\\\\server\\share\\x.png', false],
      ],
    );
    assert.equal(doc.includes[1].options, 'scale=2');
    assert.equal(isSafeAssetPath(''), false);
  });

  test('duplicate identical blocks get distinct stable keys', () => {
    const doc = parseLatexDocument('Same text.\n\nSame text.\n\nOther.\n\nSame   text.');
    const keys = doc.blocks.map((b) => b.key);
    assert.equal(new Set(keys).size, 4);
    assert.equal(doc.blocks[0].hash, doc.blocks[1].hash);
    assert.equal(doc.blocks[0].hash, doc.blocks[3].hash, 'whitespace-insensitive hash for prose');
    assert.deepEqual(doc.blocks.map((b) => b.occurrence), [0, 1, 0, 2]);
    assert.ok(doc.blocks[0].key.endsWith(':0') && doc.blocks[1].key.endsWith(':1'));
    assert.ok(Object.isFrozen(doc.blocks[0]));
  });

  test('hash tracks derived numbering, resolved refs and used macro definitions', () => {
    const a = parseLatexDocument('\\section{A}\n\n\\section{B}\n\nSee \\ref{s}.\n\\label{s}');
    const b = parseLatexDocument('\\section{New}\n\n\\section{A}\n\n\\section{B}\n\nSee \\ref{s}.');
    const hb1 = a.blocks.find((x) => x.title === 'B');
    const hb2 = b.blocks.find((x) => x.title === 'B');
    assert.notEqual(hb1.hash, hb2.hash, 'section B renumbered 2 → 3 must re-render');

    const m1 = parseLatexDocument('\\newcommand{\\R}{\\mathbb{R}}\n$\\R$ here.\n\nNo macros.');
    const m2 = parseLatexDocument('\\newcommand{\\R}{\\mathbf{R}}\n$\\R$ here.\n\nNo macros.');
    assert.notEqual(m1.blocks[0].hash, m2.blocks[0].hash, 'macro body change invalidates users');
    assert.equal(m1.blocks[1].hash, m2.blocks[1].hash, 'blocks not using the macro are untouched');

    const r1 = parseLatexDocument('\\begin{equation}a\\label{e}\\end{equation}\n\nSee \\eqref{e}.');
    const r2 = parseLatexDocument('\\begin{equation}z\\end{equation}\n\n\\begin{equation}a\\label{e}\\end{equation}\n\nSee \\eqref{e}.');
    assert.notEqual(r1.blocks.at(-1).hash, r2.blocks.at(-1).hash, 'paragraph re-renders when (2) replaces (1)');
  });

  test('tokenizeInline: nested braces, math, escapes, refs and cites', () => {
    const toks = tokenizeInline(String.raw`\textbf{norm $\|x\|_{2}$} costs \$5 (50\%) \{set\} \emph{see \eqref{eq:1}} \texttt{a\_b} \(y\) \ref{fig:a} \cite[p.~2]{a, b} \verb|x%y| \[z\]`);
    assert.deepEqual(toks, [
      {
        type: 'strong',
        value: 'norm $\\|x\\|_{2}$',
        children: [
          { type: 'text', value: 'norm ' },
          { type: 'math', value: '\\|x\\|_{2}', display: false },
        ],
      },
      { type: 'text', value: ' costs $5 (50%) {set} ' },
      {
        type: 'em',
        value: 'see \\eqref{eq:1}',
        children: [
          { type: 'text', value: 'see ' },
          { type: 'eqref', value: 'eq:1' },
        ],
      },
      { type: 'text', value: ' ' },
      { type: 'code', value: 'a_b' },
      { type: 'text', value: ' ' },
      { type: 'math', value: 'y', display: false },
      { type: 'text', value: ' ' },
      { type: 'ref', value: 'fig:a' },
      { type: 'text', value: ' ' },
      { type: 'cite', value: 'a,b', keys: ['a', 'b'], option: 'p.~2' },
      { type: 'text', value: ' ' },
      { type: 'code', value: 'x%y' },
      { type: 'text', value: ' ' },
      { type: 'math', value: 'z', display: true },
    ]);
    assert.deepEqual(tokenizeInline('$$ a $$ and $b$'), [
      { type: 'math', value: ' a ', display: true },
      { type: 'text', value: ' and ' },
      { type: 'math', value: 'b', display: false },
    ]);
  });

  test('tokenizeInline never throws and stays linear on unmatched delimiters', () => {
    assert.deepEqual(tokenizeInline('price $5 only'), [{ type: 'text', value: 'price $5 only' }]);
    assert.deepEqual(tokenizeInline('\\textbf{unclosed bold'), [
      { type: 'strong', value: 'unclosed bold', children: [{ type: 'text', value: 'unclosed bold' }] },
    ]);
    assert.deepEqual(tokenizeInline('a \\( b'), [{ type: 'text', value: 'a \\( b' }]);
    assert.deepEqual(tokenizeInline('trailing \\'), [{ type: 'text', value: 'trailing \\' }]);
    assert.deepEqual(tokenizeInline(null), []);
    assert.deepEqual(tokenizeInline(''), []);

    const N = 20_000;
    const adversarial = [
      '$'.repeat(1) + 'x '.repeat(N),
      '\\('.repeat(N),
      '\\['.repeat(N),
      '{'.repeat(N),
      '\\textbf{'.repeat(N),
      '\\cite['.repeat(N),
      '\\verb|'.repeat(N),
      '$$x'.repeat(N),
    ];
    const t0 = performance.now();
    for (const s of adversarial) {
      const out = tokenizeInline(s);
      assert.ok(Array.isArray(out));
    }
    const elapsed = performance.now() - t0;
    assert.ok(elapsed < 1000, `adversarial inputs took ${elapsed.toFixed(1)} ms`);
  });

  test('diffLatexBlocks reuses 99/100 blocks when one paragraph changes', () => {
    const paras = Array.from({ length: 100 }, (_, i) => `Paragraph ${i} about $x_{${i}}$ and \\textbf{bold ${i}}.`);
    const prev = parseLatexDocument(paras.join('\n\n'));
    assert.equal(prev.blocks.length, 100);
    const edited = paras.slice();
    edited[42] = 'Paragraph 42 has been EDITED.';
    const next = parseLatexDocument(edited.join('\n\n'));
    const diff = diffLatexBlocks(prev.blocks, next.blocks);
    assert.equal(diff.reusedCount, 99);
    assert.equal(diff.changedCount, 1);
    assert.deepEqual(diff.changedKeys, [next.blocks[42].key]);
    assert.deepEqual(diff.removedKeys, [prev.blocks[42].key]);
    assert.equal(diff.movedCount, 0);
    for (let i = 0; i < 100; i++) {
      if (i === 42) assert.equal(diff.blocks[i], next.blocks[42]);
      else assert.equal(diff.blocks[i], prev.blocks[i], `block ${i} keeps its exact object identity`);
    }
  });

  test('diffLatexBlocks: shifted blocks are frozen clones with preserved key, counted as reused', () => {
    const prev = parseLatexDocument('A.\n\nB.\n\nC.');
    const next = parseLatexDocument('A.\n\nInserted.\n\nB.\n\nC.');
    const diff = diffLatexBlocks(prev.blocks, next.blocks);
    assert.equal(diff.reusedCount, 3);
    assert.equal(diff.changedCount, 1);
    assert.equal(diff.movedCount, 2);
    assert.equal(diff.blocks[0], prev.blocks[0], 'unmoved block: identical object');
    const b = diff.blocks[2];
    assert.notEqual(b, prev.blocks[1]);
    assert.equal(b.key, prev.blocks[1].key);
    assert.equal(b.hash, prev.blocks[1].hash);
    assert.equal(b.startLine, 5);
    assert.equal(prev.blocks[1].startLine, 3, 'previous block objects are never mutated');
    assert.ok(Object.isFrozen(b));
    assert.deepEqual(diffLatexBlocks(null, next.blocks).changedCount, 4);
  });

  test('findBlockForLine is O(log N); findLineForBlock round-trips', () => {
    const N = 100_000;
    const raw = Array.from({ length: N }, (_, i) => ({ startLine: i * 3 + 1, endLine: i * 3 + 2, id: `b${i}`, key: `k${i}` }));
    let reads = 0;
    const counted = new Proxy(raw, {
      get(t, p, r) {
        if (typeof p === 'string' && /^\d+$/.test(p)) reads++;
        return Reflect.get(t, p, r);
      },
    });
    assert.equal(findBlockForLine(counted, 3 * 50_000 + 2), raw[50_000]);
    assert.ok(reads <= Math.ceil(Math.log2(N)) + 2, `binary search touched ${reads} elements`);
    assert.equal(findBlockForLine(raw, 3 * 777 + 3), raw[777], 'gap line → nearest preceding block');
    assert.equal(findBlockForLine(raw, 0), raw[0], 'before first block → first block');
    assert.equal(findBlockForLine(raw, 10 ** 9), raw[N - 1]);
    assert.equal(findBlockForLine([], 5), null);
    assert.equal(findBlockForLine(raw, Number.NaN), null);

    const doc = parseLatexDocument('\\section{S}\n\nLine a\nline b\n\n$$x$$');
    assert.equal(findBlockForLine(doc.blocks, 4).type, 'paragraph');
    for (const b of doc.blocks) {
      assert.equal(findLineForBlock(doc.blocks, b.id), b.startLine);
      assert.equal(findLineForBlock(doc.blocks, b.key), b.startLine);
      assert.equal(findLineForBlock(doc.blocks, b), b.startLine);
    }
    assert.equal(findLineForBlock(doc.blocks, 'nope'), null);
  });

  test('parseTexLog: pdflatex log', () => {
    const log = String.raw`This is pdfTeX, Version 3.141592653-2.6-1.40.25 (TeX Live 2023) (preloaded format=pdflatex)
(./main.tex
LaTeX2e <2023-11-01>
(/usr/share/texlive/texmf-dist/tex/latex/base/article.cls
Document Class: article 2023/05/17 v1.4n Standard LaTeX document class
(/usr/share/texlive/texmf-dist/tex/latex/base/size10.clo))
(./sections/intro.tex
! Undefined control sequence.
l.42 \badcmd
            {x}
)
LaTeX Warning: Reference ` + "`eq:foo'" + String.raw` on page 1 undefined on input line 18.

Package hyperref Warning: Token not allowed in a PDF string (Unicode):
(hyperref)                removing ` + "`math shift'" + String.raw` on input line 25.

Overfull \hbox (12.3pt too wide) in paragraph at lines 30--31
[1] (./main.aux)
! LaTeX Error: File ` + "`missing.sty'" + String.raw` not found.

Type X to quit or <RETURN> to proceed,
l.5 \usepackage
               {missing}^^M
! Emergency stop.
LaTeX Warning: There were undefined references.
)`;
    const diags = parseTexLog(log);
    assert.deepEqual(diags, [
      { file: 'sections/intro.tex', line: 42, severity: 'error', message: 'Undefined control sequence.' },
      { file: 'main.tex', line: 5, severity: 'error', message: "LaTeX Error: File `missing.sty' not found." },
      { file: 'main.tex', line: 18, severity: 'warning', message: "Reference `eq:foo' on page 1 undefined on input line 18." },
      {
        file: 'main.tex',
        line: 25,
        severity: 'warning',
        message: "Token not allowed in a PDF string (Unicode): removing `math shift' on input line 25.",
      },
      { file: 'main.tex', line: 30, severity: 'warning', message: 'Overfull \\hbox (12.3pt too wide) in paragraph at lines 30--31' },
      { file: null, line: null, severity: 'warning', message: 'There were undefined references.' },
    ]);
    assert.equal(parseTexLog(log, { maxDiagnostics: 2 }).length, 2);
    assert.ok(parseTexLog(log, { maxDiagnostics: 2 }).every((d) => d.severity === 'error'));
  });

  test('parseTexLog: tectonic and file-line-error logs', () => {
    const log = [
      'note: Running TeX ...',
      'error: main.tex:12: Undefined control sequence',
      'warning: main.tex:7: Overfull \\hbox (badness 10000) in paragraph',
      './chapters/ch1.tex:88: Missing $ inserted.',
      'C:/proj/doc.tex:3: Paragraph ended before \\frac was complete.',
      'error: halted on potentially-recoverable error as specified',
      'error: main.tex:12: Undefined control sequence',
    ].join('\n');
    assert.deepEqual(parseTexLog(log), [
      { file: 'main.tex', line: 12, severity: 'error', message: 'Undefined control sequence' },
      { file: 'chapters/ch1.tex', line: 88, severity: 'error', message: 'Missing $ inserted.' },
      { file: 'C:/proj/doc.tex', line: 3, severity: 'error', message: 'Paragraph ended before \\frac was complete.' },
      { file: null, line: null, severity: 'error', message: 'halted on potentially-recoverable error as specified' },
      { file: 'main.tex', line: 7, severity: 'warning', message: 'Overfull \\hbox (badness 10000) in paragraph' },
    ]);
    assert.deepEqual(parseTexLog(''), []);
    assert.deepEqual(parseTexLog(undefined), []);
  });

  test('maxBlocks truncation and unterminated environments degrade gracefully', () => {
    const doc = parseLatexDocument('a\n\nb\n\nc\n\nd', { maxBlocks: 2 });
    assert.equal(doc.blocks.length, 2);
    assert.equal(doc.truncated, true);
    const typing = parseLatexDocument('Before.\n\n\\begin{equation}\nx = \n\nAfter.\n\n\\section{Next}');
    assert.deepEqual(typing.blocks.map((b) => b.type), ['paragraph', 'paragraph', 'paragraph', 'heading']);
    assert.equal(typing.blocks.at(-1).number, '1');
    assert.throws(() => parseLatexDocument(42), TypeError);
    assert.deepEqual(parseLatexDocument('').blocks, []);
  });

  test('performance: parse + diff a 2,000-line document well under 100 ms', () => {
    const lines = ['\\documentclass{article}', '\\newcommand{\\R}{\\mathbb{R}}', '\\begin{document}', '\\maketitle'];
    let i = 0;
    while (lines.length < 2000) {
      const k = i++;
      if (k % 10 === 0) lines.push(`\\section{Section ${k}}\\label{sec:${k}}`, '');
      else if (k % 10 === 3) {
        lines.push('\\begin{align}', `  a_${k} &= \\int_\\R f(x)\\,dx \\label{eq:${k}} \\\\`, `  b_${k} &= 2 \\nonumber`, '\\end{align}', '');
      } else if (k % 10 === 6) {
        lines.push('\\begin{itemize}', `  \\item item ${k} \\cite{ref${k}}`, '  \\item other', '\\end{itemize}', '');
      } else {
        lines.push(`Paragraph ${k} with $x^{${k}}$ and \\eqref{eq:${k - (k % 10) + 3}} plus % comment`, `a second line \\textbf{bold}.`, '');
      }
    }
    lines.push('\\end{document}');
    const src = lines.join('\n');
    const edited = src.replace('Paragraph 501 ', 'Paragraph 501 EDITED ');
    assert.ok(lines.length >= 2000);
    // warm-up (JIT) so the measurement reflects steady-state editor keystrokes
    diffLatexBlocks(parseLatexDocument(src).blocks, parseLatexDocument(edited).blocks);

    const t0 = performance.now();
    const a = parseLatexDocument(src);
    const b = parseLatexDocument(edited);
    const diff = diffLatexBlocks(a.blocks, b.blocks);
    const elapsed = performance.now() - t0;
    assert.ok(a.blocks.length > 500);
    assert.equal(diff.changedCount, 1);
    assert.equal(diff.reusedCount, a.blocks.length - 1);
    assert.ok(elapsed < 100, `parse×2 + diff took ${elapsed.toFixed(2)} ms`);
  });
});
