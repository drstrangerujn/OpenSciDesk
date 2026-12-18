export type FollowMode = 'follow' | 'pinned';

/** What a caller hands to `open()` / `notifyVersion()`. */
export interface ViewerTarget {
  artifactId: string;
  /** Defaults to `artifactId`. */
  tabKey?: string;
  versionId?: string | null;
  checksum?: string | null;
  rendererId: string;
  locator?: unknown;
  meta?: Record<string, unknown>;
}

/** Frozen, normalised copy of a target as stored by the host. */
export interface NormalizedViewerTarget {
  readonly artifactId: string;
  readonly tabKey: string;
  readonly versionId: string | null;
  readonly checksum: string | null;
  readonly rendererId: string;
  readonly locator: unknown;
  readonly meta: Record<string, unknown>;
}

export interface RenderContext {
  /** Aborted when this render generation is superseded or the host is destroyed. */
  readonly signal: AbortSignal;
  readonly paneId: string;
  readonly tabKey: string;
  /**
   * Register a release callback (revoke blob URLs, free GL buffers…). Callbacks run
   * (LIFO) when this generation is replaced — strictly after its successor is
   * committed — or immediately if the generation was aborted / already released.
   */
  registerCleanup(fn: () => void): void;
}

export interface RendererInstance<Stage = any> {
  id: string;
  mount(stage: Stage, target: NormalizedViewerTarget, ctx: RenderContext): void | Promise<void>;
  update?(target: NormalizedViewerTarget, ctx: RenderContext): void | Promise<void>;
  getState?(): unknown;
  setState?(state: unknown): void;
  destroy?(): void;
}

export interface DomAdapter<Container = any, Stage = any> {
  /** Create an off-screen stage. The pane container is passed as a sizing hint. */
  createStage(container?: Container): Stage;
  /** Atomically replace the container's content with `stage`. */
  commitStage(container: Container, stage: Stage): void;
  clear(container: Container): void;
  disposeStage(stage: Stage): void;
}

export interface MemoryStage {
  readonly kind: 'stage';
  readonly id: number;
  nodes: unknown[];
  attached: boolean;
  disposed: boolean;
  append(...nodes: unknown[]): void;
  [extra: string]: unknown;
}

export interface MemoryContainer {
  kind: 'container';
  name: string;
  children: MemoryStage[];
}

export type MemoryDomLogEntry =
  | { op: 'createStage'; stageId: number }
  | { op: 'commitStage'; stageId: number; container: unknown }
  | { op: 'disposeStage'; stageId: number }
  | { op: 'clear'; container: unknown };

export interface MemoryDomAdapter extends DomAdapter<object, MemoryStage> {
  readonly log: MemoryDomLogEntry[];
  createContainer(name?: string): MemoryContainer;
  getCommitted(container: object): MemoryStage | null;
  stats(): { created: number; committed: number; cleared: number; disposed: number };
}

export interface BrowserDomAdapterOptions {
  stageClassName?: string;
  /** Attach stages here (hidden, container-sized) while mounting, for layout-dependent renderers. */
  offscreenParent?: Element | null;
}

export interface ViewerClock {
  now(): number;
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

export interface ViewerHostOptions {
  paneId: string;
  container: unknown;
  resolveRenderer(rendererId: string): RendererInstance | Promise<RendererInstance>;
  dom?: DomAdapter;
  clock?: Partial<ViewerClock>;
  /** Trailing throttle window for live follow updates (default 1200 ms). */
  throttleMs?: number;
  onError?(err: unknown, target: NormalizedViewerTarget | null): void;
}

export interface ViewerSnapshot {
  readonly paneId: string;
  readonly tabKey: string | null;
  readonly committedTarget: NormalizedViewerTarget | null;
  readonly followMode: FollowMode;
  readonly dirty: boolean;
  readonly pendingTarget: NormalizedViewerTarget | null;
  readonly pendingCount: number;
  readonly loading: boolean;
  readonly lastError: unknown;
  readonly generation: number;
}

export type ApplyResult =
  | { status: 'mounted' | 'updated' | 'superseded'; generation: number; target: NormalizedViewerTarget }
  | { status: 'error'; generation: number; target: NormalizedViewerTarget; error: unknown }
  | { status: 'noop'; generation: number; target: null };

/**
 * - `ignored`: different artifact, nothing open, or host destroyed
 * - `noop`: same version as shown / pending / scheduled
 * - `pending`: pinned or dirty → recorded as pending
 * - `applied`: applied immediately (throttle window elapsed)
 * - `scheduled`: trailing apply scheduled
 * - `coalesced`: merged into the already scheduled trailing apply
 */
export type NotifyOutcome = 'ignored' | 'noop' | 'pending' | 'applied' | 'scheduled' | 'coalesced';

export declare class ViewerHost {
  constructor(options: ViewerHostOptions);
  readonly paneId: string;
  readonly destroyed: boolean;
  open(target: ViewerTarget): Promise<ApplyResult>;
  notifyVersion(target: ViewerTarget): NotifyOutcome;
  setFollowMode(mode: FollowMode): void;
  setDirty(dirty: boolean): void;
  applyPending(): Promise<ApplyResult>;
  dismissPending(): void;
  getSnapshot(): ViewerSnapshot;
  subscribe(listener: (snapshot: ViewerSnapshot) => void): () => void;
  /** Resolves when no render is in flight (does not wait for throttle timers). */
  whenIdle(): Promise<void>;
  destroy(): void;
}

export declare function createMemoryDomAdapter(): MemoryDomAdapter;
export declare function createBrowserDomAdapter(
  doc?: Document,
  options?: BrowserDomAdapterOptions,
): DomAdapter<HTMLElement, HTMLElement>;
export declare function isSameVersion(
  a: Pick<NormalizedViewerTarget, 'versionId' | 'checksum'>,
  b: Pick<NormalizedViewerTarget, 'versionId' | 'checksum'>,
): boolean;
