/** Conditional text edits with v2 strong If-Match & 412 conflict resolution (NEVER auto-retries 412). */
import { project } from "../../stores/session";
import {
  api,
  ApiError,
  artifactsFetch,
  asVersionList,
  readProjectFile,
  restoreArtifactVersion,
  writeProjectFile,
} from "./api";
import type { ArtifactRow } from "./types";

export const EDITOR_MAX_DRAFTS = 10;
export const EDITOR_MAX_BYTES = 8 * 1024 * 1024;
const utf8 = (text: string): number => new TextEncoder().encode(text).byteLength;
export type EditorPhase = "loading" | "ready" | "saving" | "error";
export type EditorProblem = "load" | "capacity" | "conflict" | "unknown" | "rejected" | null;
type Baseline = Readonly<{
  sessionId: string;
  artifactId: string;
  versionId: string;
  original: string;
}>;
type Head = { versionId: string; sizeBytes: number; checksum: string };
type Saved = { ok: true; artifact_id: string; version_id: string; size_bytes: number; unchanged: boolean; path?: string };
export interface EditorIO {
  head(id: string, versionId?: string): Promise<Head>;
  text(versionId: string, limit: number, checksum: string): Promise<string>;
  save(id: string, versionId: string, content: string, context?: { artifact?: Readonly<ArtifactRow>; etag?: string }): Promise<unknown>;
  saveCopy?(artifact: Readonly<ArtifactRow>, copyPath: string, content: string): Promise<Saved>;
  overwrite?(artifact: Readonly<ArtifactRow>, content: string): Promise<Saved>;
  restore?(artifactId: string, versionNo: number): Promise<unknown>;
}

const SHA256_RE = /^[a-f0-9]{64}$/i;

export function deriveCopyPath(rawPath: string): string {
  const trimmed = rawPath.trim() || "untitled.txt";
  const slash = trimmed.lastIndexOf("/");
  const dir = slash >= 0 ? trimmed.slice(0, slash + 1) : "";
  const base = slash >= 0 ? trimmed.slice(slash + 1) : trimmed;
  const dot = base.lastIndexOf(".");
  if (dot > 0) {
    return `${dir}${base.slice(0, dot)}.copy${base.slice(dot)}`;
  }
  return `${dir}${base}.copy`;
}

function projectContextFor(artifact?: Readonly<ArtifactRow>): { pid: string; path: string } | null {
  if (!artifact) return null;
  const pid = String(artifact.project_id || project.value || "").trim();
  const path = String(
    (typeof artifact.path === "string" && artifact.path) ||
      (typeof artifact.filename === "string" && artifact.filename) ||
      "",
  ).trim();
  if (!pid || !path) return null;
  return { pid, path };
}

export async function readEditorHead(id: string, versionId?: string): Promise<Head> {
  const result = await api(`/v2/artifacts/${encodeURIComponent(id)}/versions`);
  const rawObj = result as { items?: unknown; versions?: unknown } | null;
  const isV2Items = Array.isArray(rawObj?.items);
  if (!isV2Items) {
    const legacyRows = rawObj?.versions;
    if (
      !Array.isArray(legacyRows) ||
      !legacyRows.length ||
      legacyRows.some(
        (row) =>
          !row ||
          typeof row.version_id !== "string" ||
          !row.version_id.trim() ||
          typeof row.is_latest !== "boolean",
      )
    ) {
      throw new Error("invalid artifact versions");
    }
  }
  const rows = asVersionList(result);
  if (!rows.length) throw new Error("invalid artifact versions");
  const heads = rows.filter((row) =>
    versionId ? row.version_id === versionId || row.checksum === versionId : row.is_latest === true,
  );
  if (heads.length !== 1) throw new Error("unconfirmed artifact head");
  const selected = heads[0]!;
  const checksum = typeof selected.checksum === "string" ? selected.checksum : "";
  if (!SHA256_RE.test(checksum)) throw new Error("unverified artifact version");
  const sizeBytes =
    selected.size_bytes == null
      ? 0
      : Number.isSafeInteger(selected.size_bytes) && selected.size_bytes >= 0
        ? selected.size_bytes
        : -1;
  if (sizeBytes < 0) throw new Error("unverified artifact version");
  return { versionId: selected.version_id, sizeBytes, checksum };
}

async function readEditorText(_versionId: string, limit: number, checksum: string): Promise<string> {
  const sha = checksum.toLowerCase();
  const response = await artifactsFetch(`/v2/blobs/${encodeURIComponent(sha)}`, {
    credentials: "same-origin",
  });
  if (!response.ok) throw new ApiError(null, response.status);
  if (!response.body) throw new Error("missing artifact body");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  let total = 0;
  const chunks: string[] = [];
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > limit) throw new EditorCapacityError();
      chunks.push(decoder.decode(value, { stream: true }));
    }
    chunks.push(decoder.decode());
    const text = chunks.join("");
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    const actual = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    if (actual !== sha) throw new Error("artifact version checksum mismatch");
    return text;
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

const defaultIO: EditorIO = {
  head: readEditorHead,
  text: readEditorText,
  save: async (id, versionId, content, context) => {
    const fileCtx = projectContextFor(context?.artifact);
    if (fileCtx) {
      const ifMatch = context?.etag || versionId;
      // Strong If-Match CAS write; NEVER auto-retries 412.
      const res = await writeProjectFile(fileCtx.pid, fileCtx.path, content, ifMatch);
      const isUnchanged = Boolean(res.sha256 && context?.etag && res.sha256 === context.etag);
      return {
        ok: true,
        artifact_id: id,
        version_id: isUnchanged ? versionId : (res.sha256 || res.etag || versionId),
        size_bytes: res.size,
        unchanged: isUnchanged,
        path: res.path,
      } satisfies Saved;
    }
    // Artifact-only fallback: create new version on v2 project artifacts if project_id exists.
    const pid = String(project.value || "").trim();
    if (pid) {
      const created = (await api(`/v2/projects/${encodeURIComponent(pid)}/artifacts`, {
        method: "POST",
        body: JSON.stringify({
          path: String(context?.artifact?.filename || id),
          content_text: content,
          mime: String(context?.artifact?.content_type || "text/plain"),
        }),
      })) as { id?: string; version?: { id?: string; sha256?: string } };
      return {
        ok: true,
        artifact_id: created?.id || id,
        version_id: created?.version?.id || created?.version?.sha256 || versionId,
        size_bytes: utf8(content),
        unchanged: false,
      } satisfies Saved;
    }
    throw new ApiError({ error: { code: "missing_project", message: "Project context required to save file." } }, 400);
  },
  saveCopy: async (artifact, copyPath, content) => {
    const fileCtx = projectContextFor(artifact);
    if (!fileCtx) {
      throw new ApiError({ error: { code: "missing_project", message: "Project context required to save copy." } }, 400);
    }
    const res = await writeProjectFile(fileCtx.pid, copyPath, content);
    return {
      ok: true,
      artifact_id: artifact.id,
      version_id: res.sha256 || res.etag || "copy",
      size_bytes: res.size,
      unchanged: false,
      path: res.path,
    };
  },
  overwrite: async (artifact, content) => {
    const fileCtx = projectContextFor(artifact);
    if (!fileCtx) {
      throw new ApiError({ error: { code: "missing_project", message: "Project context required to overwrite file." } }, 400);
    }
    // Explicit user-confirmed overwrite uses strong wildcard If-Match: *.
    const res = await writeProjectFile(fileCtx.pid, fileCtx.path, content, "*");
    return {
      ok: true,
      artifact_id: artifact.id,
      version_id: res.sha256 || res.etag || "overwrite",
      size_bytes: res.size,
      unchanged: false,
      path: res.path,
    };
  },
  restore: (artifactId, versionNo) => restoreArtifactVersion(artifactId, versionNo),
};

class EditorCapacityError extends Error {}

export class ArtifactEditorStore {
  readonly drafts = new Map<string, ArtifactEditor>();
  onChange: (() => void) | null = null;
  constructor(readonly io: EditorIO = defaultIO) {}
  get bytes(): number {
    let sum = 0;
    for (const draft of this.drafts.values()) sum += draft.bytes;
    return sum;
  }
  get readLimit(): number {
    return Math.max(0, EDITOR_MAX_BYTES - this.bytes) / 2;
  }
  get needsLeaveConfirmation(): boolean {
    return [...this.drafts.values()].some((draft) => draft.dirty || draft.phase === "saving" || draft.problem === "unknown");
  }
  open(sessionId: string, artifact: ArtifactRow): ArtifactEditor {
    const existing = [...this.drafts.values()].find((draft) =>
      draft.sessionId === sessionId && draft.artifact.id === artifact.id);
    if (existing) return existing;
    const editor = new ArtifactEditor(this, sessionId, Object.freeze({ ...artifact }));
    if (!sessionId || artifact._exactVersion || this.drafts.size >= EDITOR_MAX_DRAFTS) {
      editor.phase = "error";
      editor.problem = artifact._exactVersion || !sessionId ? "load" : "capacity";
      return editor;
    }
    this.drafts.set(editor.key, editor);
    void editor.load();
    return editor;
  }
  discard(editor: ArtifactEditor): boolean {
    if (editor.phase === "saving") return false;
    if (this.drafts.get(editor.key) === editor) this.drafts.delete(editor.key);
    editor.onChange = null;
    this.onChange?.();
    return true;
  }
}

export class ArtifactEditor {
  phase: EditorPhase = "loading";
  problem: EditorProblem = null;
  baseline: Baseline | null = null;
  private baselineEtag = "";
  inputAtCapacity = false;
  lastSavedCopyPath: string | null = null;
  private draft = "";
  private draftBytes = 0;
  private originalBytes = 0;
  onChange: (() => void) | null = null;
  observed: { versionId: string; matchesDraft: boolean } | null = null;
  checking = false;
  checkFailed = false;
  constructor(readonly store: ArtifactEditorStore, readonly sessionId: string, readonly artifact: Readonly<ArtifactRow>) {}
  get key(): string { return JSON.stringify([this.sessionId, this.artifact.id, this.baseline?.versionId ?? ""]); }
  get text(): string { return this.draft; }
  get bytes(): number { return this.baseline ? this.originalBytes + this.draftBytes : 0; }
  get dirty(): boolean { return this.baseline !== null && this.text !== this.baseline.original; }
  get canSave(): boolean { return this.phase === "ready" && this.baseline !== null && this.store.drafts.get(this.key) === this; }
  private emit(): void { this.store.onChange?.(); this.onChange?.(); }

  async load(): Promise<void> {
    if (this.baseline || (this.phase !== "loading" && this.problem !== "load")) return;
    this.phase = "loading"; this.problem = null; this.emit();
    try {
      const version = this.artifact.version_id || this.artifact.latest_version_id;
      let versionId: string;
      let etag: string;
      let text: string;
      try {
        const head = await this.store.io.head(this.artifact.id, version || undefined);
        if (head.sizeBytes * 2 > EDITOR_MAX_BYTES) throw new EditorCapacityError();
        text = await this.store.io.text(head.versionId, this.store.readLimit, head.checksum);
        versionId = head.versionId;
        etag = head.checksum;
      } catch (err) {
        if (err instanceof EditorCapacityError) throw err;
        // Fallback for workspace files opened directly by path without artifact version rows.
        const fileCtx = projectContextFor(this.artifact);
        if (!fileCtx || this.store.io !== defaultIO) throw err;
        const loaded = await readProjectFile(fileCtx.pid, fileCtx.path);
        if (!loaded.etag) throw err;
        text = loaded.text;
        versionId = loaded.etag;
        etag = loaded.etag;
      }
      if (this.store.drafts.get(this.key) !== this) return;
      const size = utf8(text);
      if (this.store.bytes + 2 * size > EDITOR_MAX_BYTES) throw new EditorCapacityError();
      this.store.drafts.delete(this.key);
      this.baseline = Object.freeze({
        sessionId: this.sessionId,
        artifactId: this.artifact.id,
        versionId,
        original: text,
      });
      this.baselineEtag = etag;
      this.draft = text;
      this.originalBytes = this.draftBytes = size;
      this.store.drafts.set(this.key, this);
      this.phase = "ready";
    } catch (error) {
      this.phase = "error";
      this.problem = error instanceof EditorCapacityError ? "capacity" : "load";
      if (this.problem === "capacity" && !this.baseline && this.store.drafts.get(this.key) === this) {
        this.store.drafts.delete(this.key);
      }
    }
    this.emit();
  }

  change(text: string): boolean {
    if (!this.canSave) return false;
    const size = utf8(text);
    if (this.store.bytes - this.draftBytes + size > EDITOR_MAX_BYTES) {
      this.inputAtCapacity = true; this.emit(); return false;
    }
    this.draft = text; this.draftBytes = size; this.inputAtCapacity = false; this.emit(); return true;
  }

  async save(): Promise<Saved | null> {
    if (!this.canSave || !this.baseline) return null;
    const { artifactId, versionId } = this.baseline;
    const etag = this.baselineEtag;
    const content = this.text;
    const size = this.draftBytes;
    this.phase = "saving"; this.problem = null; this.lastSavedCopyPath = null; this.emit();
    try {
      // NEVER auto-retry 412 or any other save failure.
      const result = (
        this.store.io === defaultIO
          ? await this.store.io.save(artifactId, versionId, content, {
              artifact: this.artifact,
              etag,
            })
          : await this.store.io.save(artifactId, versionId, content)
      ) as Partial<Saved> | null;
      if (
        !result ||
        result.ok !== true ||
        result.artifact_id !== artifactId ||
        typeof result.version_id !== "string" ||
        !result.version_id.trim() ||
        result.size_bytes !== size ||
        typeof result.unchanged !== "boolean" ||
        (result.unchanged ? result.version_id !== versionId : result.version_id === versionId)
      ) {
        throw new Error("unconfirmed edit result");
      }
      this.phase = "ready";
      this.store.discard(this);
      return result as Saved;
    } catch (error) {
      this.phase = "error";
      const status = error instanceof ApiError ? error.status : (error as { status?: unknown } | null)?.status;
      const code = error instanceof ApiError ? error.code : (error as { code?: unknown } | null)?.code;
      const isConflict =
        status === 412 ||
        code === "precondition_failed" ||
        code === "artifact_version_conflict";
      this.problem = isConflict
        ? "conflict"
        : typeof status === "number" && status >= 400 && status < 500
          ? "rejected"
          : "unknown";
      this.emit();
      if (this.problem === "unknown" || this.problem === "conflict") await this.check();
      return null;
    }
  }

  /** Explicit user action from 412 dialog: discard local conflict and reload latest server file. */
  async reloadFromServer(): Promise<boolean> {
    if (this.phase === "saving") return false;
    this.phase = "loading";
    this.problem = null;
    this.observed = null;
    this.checkFailed = false;
    this.lastSavedCopyPath = null;
    this.emit();
    try {
      let versionId: string;
      let etag: string;
      let text: string;
      const fileCtx = projectContextFor(this.artifact);
      if (fileCtx && this.store.io === defaultIO) {
        const loaded = await readProjectFile(fileCtx.pid, fileCtx.path);
        text = loaded.text;
        versionId = loaded.etag || "latest";
        etag = loaded.etag || versionId;
      } else {
        const head = await this.store.io.head(this.artifact.id);
        const limit = Math.min(EDITOR_MAX_BYTES, head.sizeBytes || EDITOR_MAX_BYTES);
        text = await this.store.io.text(head.versionId, limit, head.checksum);
        versionId = head.versionId;
        etag = head.checksum;
      }
      const size = utf8(text);
      const oldKey = this.key;
      if (this.store.drafts.get(oldKey) === this) this.store.drafts.delete(oldKey);
      this.baseline = Object.freeze({
        sessionId: this.sessionId,
        artifactId: this.artifact.id,
        versionId,
        original: text,
      });
      this.baselineEtag = etag;
      this.draft = text;
      this.originalBytes = this.draftBytes = size;
      this.store.drafts.set(this.key, this);
      this.phase = "ready";
      this.emit();
      return true;
    } catch {
      this.phase = "error";
      this.problem = "load";
      this.emit();
      return false;
    }
  }

  /** Explicit user action from 412 dialog: save retained draft to a new copy path. */
  async saveAsCopy(copyPath?: string): Promise<Saved | null> {
    if (this.phase === "saving" || !this.baseline) return null;
    const targetPath = (copyPath || deriveCopyPath(String(this.artifact.filename || this.artifact.id))).trim();
    if (!targetPath) return null;
    this.phase = "saving";
    this.emit();
    try {
      const fn = this.store.io.saveCopy ?? defaultIO.saveCopy!;
      const saved = await fn(this.artifact, targetPath, this.text);
      this.lastSavedCopyPath = saved.path || targetPath;
      this.phase = "ready";
      this.problem = null;
      this.store.discard(this);
      return saved;
    } catch {
      this.phase = "error";
      this.problem = "conflict";
      this.emit();
      return null;
    }
  }

  /** Explicit user action from 412 dialog: intentionally overwrite server file. */
  async overwriteServer(): Promise<Saved | null> {
    if (this.phase === "saving" || !this.baseline) return null;
    this.phase = "saving";
    this.emit();
    try {
      const fn = this.store.io.overwrite ?? defaultIO.overwrite!;
      const saved = await fn(this.artifact, this.text);
      this.phase = "ready";
      this.problem = null;
      this.store.discard(this);
      return saved;
    } catch {
      this.phase = "error";
      this.problem = "conflict";
      this.emit();
      return null;
    }
  }

  async check(): Promise<void> {
    if (this.checking || !this.baseline || this.phase === "saving") return;
    this.checking = true; this.checkFailed = false; this.emit();
    try {
      const head = await this.store.io.head(this.artifact.id);
      const limit = Math.min(EDITOR_MAX_BYTES, head.sizeBytes || EDITOR_MAX_BYTES);
      const text = await this.store.io.text(head.versionId, limit, head.checksum);
      this.observed = { versionId: head.versionId, matchesDraft: text === this.text };
    } catch {
      this.observed = null; this.checkFailed = true;
    } finally { this.checking = false; this.emit(); }
  }
}
