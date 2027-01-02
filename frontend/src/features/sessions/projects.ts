/** Projects: menu, modal, research view. app.js:6767-6913, 6840-6861. */

import { publicText } from "../scrub/scrub";
import { t } from "../../i18n";
import {
  _openGen,
  _sessionScope,
  _titleName,
  currentId,
  editingProject,
  project,
  projects,
  projectsQuery,
} from "../../stores/session";
import { _modalMode } from "../../stores/ui";
import { localProjectFolders } from "../../stores/capabilities";
import { v2 } from "../../api/v2Client";
import type { MemoryRow, PagedList, ProjectRow } from "../../api/v2Types";
import { apiErrorText } from "./api";
import { binds } from "./binds";
import { hint, reportFailure } from "./chrome";
import { showDashboard, showWorkspace } from "./dashboard";
import { $, closeModalEl, el, openModalEl, setTitle } from "./dom";
import { iconEl } from "./icon";
import { callLane } from "./lane";
import {
  loadProjects,
  syncProjectSearchFromDirectory,
  loadSessions,
  loadSessionsForScope,
  normalizeProjectQuery,
  sessionListScope,
} from "./load";
import { beginNavigation, resetSessionDirectory } from "./navigation";
import { chooseSessionPackage, downloadArtifactBundle } from "./actions";
import { recoverConversation } from "../messages/open";
import { clearHistoryHostForPendingOpen } from "../messages/skeleton";
import { projectFilesCopy } from "./copy";
import { openProjectFiles, resetProjectFolderPicker } from "./project-files";

type ProjectLike = {
  project_id?: string;
  id?: string;
  name?: string;
  root_path?: string;
  data_class?: "normal" | "restricted";
  description?: string;
  context?: string;
  context_omitted?: boolean;
  agent_context?: string;
  folder_path?: string | null;
  latest_frame_id?: string | null;
  latest_frame_name?: string | null;
};

/** Memory CRUD wrappers for project context. */
export async function listProjectMemories(projectId: string): Promise<MemoryRow[]> {
  const res = await v2<PagedList<MemoryRow>>(
    `/v2/projects/${encodeURIComponent(projectId)}/memories`,
  );
  return Array.isArray(res.data?.items) ? res.data.items : [];
}

export async function createProjectMemory(
  projectId: string,
  text: string,
  source: "user" | "assistant" | "v063" = "user",
): Promise<MemoryRow> {
  const res = await v2<MemoryRow>(`/v2/projects/${encodeURIComponent(projectId)}/memories`, {
    method: "POST",
    body: { text, source },
  });
  return res.data;
}

export async function updateMemory(
  memoryId: string,
  patch: { text?: string; source?: "user" | "assistant" | "v063" },
): Promise<MemoryRow> {
  const res = await v2<MemoryRow>(`/v2/memories/${encodeURIComponent(memoryId)}`, {
    method: "PATCH",
    body: patch,
  });
  return res.data;
}

export async function deleteMemory(memoryId: string): Promise<void> {
  await v2(`/v2/memories/${encodeURIComponent(memoryId)}`, { method: "DELETE" });
}

export function projName(id: string | null | undefined): string {
  const p = (projects.value as ProjectLike[]).find((x) => (x.project_id || x.id) === id);
  return p ? p.name || t("proj.fallbackName") : t("proj.fallbackName");
}

export function sanitizeProjectLineage(payload: unknown): {
  project_id: string;
  nodes: Array<Record<string, unknown>>;
  edges: Array<{ from: string; to: string; kind: string }>;
  artifact_count: number;
  version_count: number;
  truncated: boolean;
} {
  const source = payload && typeof payload === "object" ? (payload as Record<string, unknown>) : {};
  const nodes = (Array.isArray(source.nodes) ? source.nodes : [])
    .slice(0, 5000)
    .map((item) => {
      const rec = item && typeof item === "object" ? (item as Record<string, unknown>) : {};
      return {
        id: publicText(rec.id, 160),
        kind: publicText(rec.kind, 48),
        artifact_id: publicText(rec.artifact_id, 120),
        version_id: publicText(rec.version_id, 120),
        filename: publicText(rec.filename, 240),
        root_frame_id: publicText(rec.root_frame_id, 120),
        cell_id: publicText(rec.cell_id || rec.producing_cell_id, 120),
        created_at: rec.created_at,
        latest: !!rec.latest,
      };
    })
    .filter((item) => item.id);
  const ids = new Set(nodes.map((item) => item.id));
  const edges = (Array.isArray(source.edges) ? source.edges : [])
    .slice(0, 10000)
    .map((item) => {
      const rec = item && typeof item === "object" ? (item as Record<string, unknown>) : {};
      return {
        from: publicText(rec.from, 160),
        to: publicText(rec.to, 160),
        kind: publicText(rec.kind, 48),
      };
    })
    .filter((item) => ids.has(item.from) && ids.has(item.to));
  return {
    project_id: publicText(source.project_id, 120),
    nodes,
    edges,
    artifact_count: Number.isFinite(+source.artifact_count!) ? Math.max(0, +source.artifact_count!) : 0,
    version_count: Number.isFinite(+source.version_count!) ? Math.max(0, +source.version_count!) : 0,
    truncated: !!source.truncated,
  };
}

export function renderProjMenu(): void {
  const selected = (projects.value as ProjectLike[]).find((p) => (p.project_id || p.id) === project.value);
  const folder = $("#proj-folder-path");
  if (folder) {
    folder.textContent = selected?.folder_path || "";
    folder.title = selected?.folder_path || "";
    folder.classList.toggle("hidden", !selected?.folder_path);
  }
  const current = $("#proj-current");
  if (current) {
    // Code owns this label now (see setTitle): a static repaint must not put
    // the markup's "Project" back over the current project's name.
    current.removeAttribute("data-i18n");
    current.textContent = project.value ? projName(project.value) : t("proj.current.allSessions");
  }
  const m = $("#proj-menu");
  if (!m) return;
  m.replaceChildren();
  const item = (label: string, iconName: string, onClick: () => void) => {
    const it = el("div", "proj-item");
    it.setAttribute("role", "menuitem");
    const group = el("span");
    group.style.cssText = "display:flex;align-items:center;gap:6px";
    group.appendChild(iconEl(iconName, 16));
    group.appendChild(el("span", null, label));
    it.appendChild(group);
    it.onclick = () => {
      $("#proj-menu")?.classList.add("hidden");
      onClick();
    };
    m.appendChild(it);
    return it;
  };
  if (project.value) {
    const cur = (projects.value as ProjectLike[]).find(
      (p) => (p.project_id || p.id) === project.value,
    );
    if (cur) item(t("proj.menu.settings"), "settings", () => openProjectModal(cur));
    if (cur?.folder_path && localProjectFolders.value) item(projectFilesCopy("files"), "files", () => {
      void openProjectFiles(cur.project_id || cur.id || "", cur.name || t("proj.fallbackName"));
    });
    item(t("sessionPackage.import"), "cloud-upload", () => {
      try {
        chooseSessionPackage();
      } catch (error) {
        reportFailure(error);
      }
    });
    item(t("proj.menu.downloadArtifacts"), "download", () => {
      const pid = String(project.value || "");
      if (!pid) return;
      void (async () => {
        try {
          const pre = await v2<{ preflight_sha256?: string }>("/v2/exports/preflight", {
            method: "POST",
            body: { project_id: pid, formats: ["zip"] },
          });
          const exp = await v2<{ id: string }>("/v2/exports", {
            method: "POST",
            body: {
              spec: { project_id: pid, formats: ["zip"] },
              preflight_sha256: pre.data?.preflight_sha256 ?? "",
              keep: [],
            },
          });
          if (exp.data?.id) {
            downloadArtifactBundle(
              `/v2/exports/${encodeURIComponent(exp.data.id)}/file`,
              `${projName(pid)}-artifacts.zip`,
            );
          }
        } catch (error) {
          reportFailure(error);
        }
      })();
    });
    m.appendChild(el("div", "ctx-sep"));
  }
  item(t("proj.menu.allProjects"), "arrow-left", showDashboard);
  (projects.value as ProjectLike[]).forEach((p) => {
    if ((p.project_id || p.id) !== project.value) {
      item((p.name || t("proj.fallbackName")).slice(0, 26), "box", () => {
        void openProject(p.project_id || p.id || "").catch(reportFailure);
      });
    }
  });
  m.appendChild(el("div", "ctx-sep"));
  item(t("proj.menu.newProject"), "plus", () => openProjectModal());
  m.setAttribute("role", "menu");
}

// The conversation whose project a pending chain of project opens started from;
// a failed open restores it instead of an intermediate choice.
let pendingProjectOrigin: { frameId: string | null; projectId: string | null } | null = null;

/** `replaceUrl`: routing resolves a project address, see `routeInitialView`. */
export async function openProject(id: string, options?: { replaceUrl?: boolean }): Promise<void> {
  // A project trip is navigation: bump the generation so any continuation still
  // parked on an await (an upload-created session about to open its
  // conversation, a resume watchdog) sees a stale token and stands down instead
  // of yanking the view back to where it started.
  // Several quick project choices can supersede each other before any has
  // opened a conversation. Keep the original conversation's project in that
  // chain, rather than treating an intermediate sidebar scope as its owner.
  const previousProject = currentId.value && pendingProjectOrigin?.frameId === currentId.value
    ? pendingProjectOrigin.projectId : project.value;
  const cachedProj = (projects.value as ProjectLike[]).find(
    (p) => (p.project_id || p.id) === id,
  );
  const alreadyKnown = !!cachedProj;
  const dashHint =
    typeof binds.latestDashboardFrameForProject === "function"
      ? binds.latestDashboardFrameForProject(id)
      : null;
  const targetFid = dashHint?.id || cachedProj?.latest_frame_id || null;
  const targetTitle =
    dashHint?.name || dashHint?.task_summary || cachedProj?.latest_frame_name || null;

  if (alreadyKnown && targetFid) {
    const scopeChanged = project.value !== id || _sessionScope.value !== id;
    project.value = id;
    if (scopeChanged) resetSessionDirectory();
    renderProjMenu();
    const convPromise = Promise.resolve(
      binds.openConversation(targetFid, id, {
        ...(options?.replaceUrl ? { replaceUrl: true } : {}),
        initialTitle: targetTitle || projName(id),
        parallelDirectory: "external",
      }),
    );
    const childGen = _openGen.value;
    const sessionsPromise = loadSessionsForScope(sessionListScope());
    void loadProjects().then(() => {
      if (_openGen.value === childGen && project.value === id) renderProjMenu();
    });
    const [result, convResult] = await Promise.all([sessionsPromise, convPromise]);
    if (_openGen.value !== childGen || project.value !== id) return;
    pendingProjectOrigin = null;
    if (result.status !== "loaded") return;
    renderProjMenu();
    const rows = result.rows.filter((row) => row.project_id === id);
    const first = rows[0];
    if (!first?.id) {
      await binds.newSession(id);
    } else if (
      (!rows.some((row) => row.id === targetFid) ||
        (convResult && typeof convResult === "object" && "messagesLoaded" in convResult && !convResult.messagesLoaded)) &&
      first.id !== targetFid
    ) {
      await binds.openConversation(
        first.id,
        id,
        options?.replaceUrl ? { replaceUrl: true } : undefined,
      );
    }
    return;
  }

  const gen = beginNavigation();
  pendingProjectOrigin = { frameId: currentId.value, projectId: previousProject };
  if (alreadyKnown) {
    if (previousProject !== id) {
      const placeholderTitle = projName(id);
      _titleName.value = placeholderTitle;
      setTitle(placeholderTitle);
      clearHistoryHostForPendingOpen($("#messages"));
    }
    project.value = id;
    showWorkspace();
    renderProjMenu();
    void loadProjects().then(() => {
      if (_openGen.value === gen && project.value === id) renderProjMenu();
    });
  } else {
    await loadProjects();
    if (_openGen.value !== gen) return;
    project.value = id;
    showWorkspace();
  }
  // Follow a newer read for this same project rather than racing it, and treat
  // a failed or superseded read as "not known yet" instead of "no sessions":
  // creating a conversation on a read that never landed is how an existing
  // project got a stray empty session.
  const result = await loadSessionsForScope(sessionListScope());
  if (_openGen.value !== gen || project.value !== id) return;
  if (result.status !== "loaded") {
    // This navigation already retired the visible frame's history and
    // watchdog reads. A failed directory cannot leave that frame ownerless,
    // and reopening it would rewrite its address with the sidebar's project.
    const retained = currentId.value;
    if (retained) {
      if (_openGen.value !== gen || currentId.value !== retained) return;
      project.value = previousProject;
      pendingProjectOrigin = null;
      renderProjMenu();
      await Promise.allSettled([
        loadSessions(),
        recoverConversation(retained, gen),
        Promise.resolve(callLane("loadArtifacts", retained)),
        Promise.resolve(callLane("loadExecutionLog", retained)),
      ]);
      // Recovery repaints the composer status. Report the failure after it,
      // or the retained conversation's status clears it before anyone sees it.
      if (_openGen.value === gen && currentId.value === retained) {
        hint(projectFilesCopy("projectOpenFailed", projName(id)), true);
      }
    } else renderProjMenu();
    return;
  }
  renderProjMenu();
  const first = result.rows.find((row) => row.project_id === id);
  // Await the conversation. Fire-and-forget let openProject's callers (routing,
  // dashboard rows, createProject) return before the session existed, so the
  // next navigation raced the open this call had not finished.
  // The child takes its own generation; ownership checks belong before this
  // handoff, not after it.
  if (first?.id) {
    pendingProjectOrigin = null;
    if (options?.replaceUrl) await binds.openConversation(first.id, id, { replaceUrl: true });
    else await binds.openConversation(first.id, id);
  } else {
    const origin = pendingProjectOrigin;
    const retained = currentId.value;
    if (retained) await binds.newSession(id, { restoreOnFailure: { frameId: retained, projectId: previousProject } });
    else await binds.newSession(id);
    if (pendingProjectOrigin === origin) pendingProjectOrigin = null;
  }
}

export async function createProject(
  name: string,
  _description: string,
  context: string,
  folderPath?: string,
  dataClass: "normal" | "restricted" = "normal",
): Promise<void> {
  // A navigation that started while the POST was in flight owns the view now;
  // this creation must not yank it to the project it just made.
  const gen = _openGen.value;
  const rootPath = (folderPath ?? "").trim();
  const res = await v2<ProjectRow>("/v2/projects", {
    method: "POST",
    body: { name, root_path: rootPath, data_class: dataClass },
  });
  const p = res.data;
  const pid = p?.id || "";
  if (pid && context.trim()) {
    try {
      await createProjectMemory(pid, context.trim(), "user");
    } catch {
      /* memory save is best-effort on creation */
    }
  }
  if (_openGen.value !== gen) return;
  await loadProjects();
  if (_openGen.value !== gen) return;
  await openProject(pid);
}

let modalContextLoaded = true;
let modalContextDirty = false;
let modalLoadGen = 0;
let editingMemoryId: string | null = null;

export function closeProjectModal(): void {
  modalLoadGen += 1;
  modalContextLoaded = true;
  modalContextDirty = false;
  editingMemoryId = null;
  resetProjectFolderPicker();
  closeModalEl($("#proj-modal"));
  editingProject.value = null;
}

// The folder the edited project opened with. A PATCH sends `root_path` only
// when it changed, so an unrelated edit never revalidates an unavailable folder.
let editingFolderPath = "";

export function openProjectModal(proj?: ProjectLike | null): void {
  const p = proj || null;
  const pid = p ? String(p.project_id || p.id || "") : "";
  editingProject.value = pid || null;
  editingFolderPath = p?.root_path || p?.folder_path || "";
  editingMemoryId = null;
  const needsContextFetch =
    !!p &&
    !!pid &&
    p.context === undefined &&
    p.agent_context === undefined;
  const loadGen = ++modalLoadGen;
  modalContextLoaded = !needsContextFetch;
  modalContextDirty = false;
  const title = $("#proj-modal .modal-head span");
  if (title) title.textContent = t(p ? "projModal.editTitle" : "projModal.title");
  const name = $("#pm-name") as HTMLInputElement | null;
  const desc = $("#pm-desc") as HTMLTextAreaElement | null;
  const ctx = $("#pm-ctx") as HTMLTextAreaElement | null;
  if (name) name.value = p ? p.name || "" : "";
  if (desc) desc.value = p ? p.description || "" : "";
  if (ctx) {
    ctx.value = p ? p.context || p.agent_context || "" : "";
    ctx.oninput = () => {
      modalContextDirty = true;
    };
  }
  resetProjectFolderPicker(editingFolderPath);
  const create = $("#pm-create") as HTMLButtonElement | null;
  if (create) {
    create.textContent = t(p ? "common.save" : "projModal.create");
    create.disabled = false;
  }
  $("#pm-delete")?.classList.toggle("hidden", !p);
  openModalEl($("#proj-modal"));
  requestAnimationFrame(() => name?.focus());
  if (needsContextFetch && pid) {
    void Promise.all([
      v2<ProjectRow>(`/v2/projects/${encodeURIComponent(pid)}`),
      listProjectMemories(pid).catch(() => [] as MemoryRow[]),
    ])
      .then(([projRes, mems]) => {
        if (loadGen !== modalLoadGen || editingProject.value !== pid) return;
        const full = projRes.data;
        if (full) {
          editingFolderPath = full.root_path || editingFolderPath;
          const folderEl = $("#pm-folder") as HTMLInputElement | null;
          if (folderEl && !folderEl.value) folderEl.value = editingFolderPath;
        }
        const firstUserMem = mems.find((m) => m.source === "user") || mems[0] || null;
        editingMemoryId = firstUserMem ? firstUserMem.id : null;
        const loadedCtx = firstUserMem?.text || "";
        if (p) {
          p.context = loadedCtx;
          delete p.context_omitted;
        }
        const ctxEl = $("#pm-ctx") as HTMLTextAreaElement | null;
        if (ctxEl && !modalContextDirty) ctxEl.value = loadedCtx;
        modalContextLoaded = true;
      })
      .catch(() => {
        // Leave modalContextLoaded false so saving cannot erase unread context.
      });
  }
}

export async function submitProjectModal(): Promise<void> {
  const btn = $("#pm-create") as HTMLButtonElement | null;
  const nameEl = $("#pm-name") as HTMLInputElement | null;
  const name = (nameEl?.value || "").trim() || t("palette.action.newProject");
  if (btn) btn.disabled = true;
  try {
    if (editingProject.value) {
      const pid = String(editingProject.value);
      const rootPath = ($("#pm-folder") as HTMLInputElement | null)?.value.trim() || "";
      await v2<ProjectRow>(`/v2/projects/${encodeURIComponent(pid)}`, {
        method: "PATCH",
        body: {
          name,
          ...(rootPath && rootPath !== editingFolderPath ? { root_path: rootPath } : {}),
        },
      });
      if (modalContextLoaded || modalContextDirty) {
        const ctxText = ($("#pm-ctx") as HTMLTextAreaElement | null)?.value.trim() || "";
        if (ctxText && editingMemoryId) {
          await updateMemory(editingMemoryId, { text: ctxText, source: "user" });
        } else if (ctxText && !editingMemoryId) {
          const created = await createProjectMemory(pid, ctxText, "user");
          editingMemoryId = created.id;
        } else if (!ctxText && editingMemoryId) {
          await deleteMemory(editingMemoryId);
          editingMemoryId = null;
        }
      }
      // The directory carries the new name to the header and the switcher; a
      // dashboard showing a search reloads the page its box describes too.
      const dashVisible = !$("#dashboard")?.classList.contains("hidden");
      const q = dashVisible ? normalizeProjectQuery(String(projectsQuery.value || "")) : "";
      await loadProjects();
      if (q) syncProjectSearchFromDirectory(q);
      renderProjMenu();
      if (dashVisible) binds.renderDashProjects();
      closeProjectModal();
    } else {
      await createProject(
        name,
        ($("#pm-desc") as HTMLTextAreaElement | null)?.value || "",
        ($("#pm-ctx") as HTMLTextAreaElement | null)?.value || "",
        ($("#pm-folder") as HTMLInputElement | null)?.value || "",
      );
      closeProjectModal();
    }
  } catch (e) {
    hint(t("artifact.save.err", apiErrorText(e)), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

export async function deleteProject(id: string): Promise<void> {
  try {
    await v2(`/v2/projects/${encodeURIComponent(id)}`, { method: "DELETE" });
    closeProjectModal();
    await loadProjects();
    if (project.value === id) {
      project.value = null;
      showDashboard();
    } else renderProjMenu();
  } catch (e) {
    hint(t("toast.deleteFailed", apiErrorText(e)), true);
  }
}
