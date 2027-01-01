/** Read-only source-folder selection and project file browsing. */
import { t } from "../../i18n";
import { _modalMode } from "../../stores/ui";
import { localProjectFolders } from "../../stores/capabilities";
import { ApiError, osd, v2 } from "../../api/v2Client";
import type { PagedList } from "../../api/v2Types";
import { apiErrorText } from "./api";
import { projectFilesCopy as copy } from "./copy";
import { $, el } from "./dom";

type FolderEntry = { name: string; path: string; kind?: "directory" | "file"; size?: number };
type FolderListing = {
  path: string;
  parent_path: string | null;
  folder_path?: string;
  entries: FolderEntry[];
  truncated: boolean;
};

function button(label: string, onClick: () => void, cls = "outline-btn small"): HTMLButtonElement {
  const node = el("button", cls, label);
  node.type = "button";
  node.onclick = onClick;
  return node;
}

function showError(target: HTMLElement, error: unknown, retry: () => void): void {
  target.replaceChildren();
  const message = el("div", "project-folder-error", copy("error", apiErrorText(error)));
  message.setAttribute("role", "alert");
  target.appendChild(message);
  target.appendChild(button(copy("retry"), retry));
}

export interface ProjectFileEntry {
  path: string;
  size: number;
  is_dir: boolean;
  mtime_ns?: number;
  broken_symlink?: boolean;
}

export interface ProjectFileReadResult {
  path: string;
  content: string;
  size: number;
  etag: string | null;
}

/** Save a workspace file with strong `If-Match` concurrency protection. */
export async function saveProjectFile(
  projectId: string,
  path: string,
  content: BodyInit,
  ifMatch: string,
): Promise<{ path: string; size: number; sha256: string; etag: string | null }> {
  const res = await v2<{ path: string; size: number; sha256: string }>(
    `/v2/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}`,
    { method: "PUT", raw: content, ifMatch },
  );
  return { ...res.data, etag: res.etag };
}

/** Delete a workspace file with strong `If-Match` concurrency protection. */
export async function deleteProjectFile(
  projectId: string,
  path: string,
  ifMatch: string,
): Promise<{ deleted: boolean; path: string }> {
  const res = await v2<{ deleted: boolean; path: string }>(
    `/v2/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}`,
    { method: "DELETE", ifMatch },
  );
  return res.data;
}

/** Read a workspace file and preserve its strong `ETag` for subsequent saves. */
export async function readProjectFile(
  projectId: string,
  path: string,
): Promise<ProjectFileReadResult> {
  const res = await v2<string>(
    `/v2/projects/${encodeURIComponent(projectId)}/file?path=${encodeURIComponent(path)}`,
  );
  const content = typeof res.data === "string" ? res.data : JSON.stringify(res.data ?? "", null, 2);
  return {
    path,
    content,
    size: content.length,
    etag: res.etag,
  };
}

let pickerVersion = 0;

/** Reset also retires reads from a closed/reopened project editor. */
export function resetProjectFolderPicker(folderPath?: string | null): void {
  pickerVersion += 1;
  const picker = $("#pm-folder-picker");
  if (picker) {
    picker.replaceChildren();
    picker.classList.add("hidden");
  }
  if (folderPath !== undefined) {
    const field = $("#pm-folder") as HTMLInputElement | null;
    if (field) field.value = folderPath || "";
  }
}

export async function browseProjectFolder(path?: string): Promise<void> {
  const target = $("#pm-folder-picker");
  const modal = $("#proj-modal");
  if (!target || !modal) return;
  const version = ++pickerVersion;
  const requested = path ?? ($("#pm-folder") as HTMLInputElement | null)?.value.trim() ?? "";
  const active = () => version === pickerVersion && !modal.classList.contains("hidden");
  target.classList.remove("hidden");
  target.replaceChildren();
  target.appendChild(el("div", "project-folder-note", t("common.loading")));
  try {
    const res = await osd<FolderListing>(
      `/osd/local-folders?path=${encodeURIComponent(requested)}`,
    );
    const data = res.data;
    if (!active()) return;
    target.replaceChildren();
    target.appendChild(el("div", "project-folder-path", data.path));
    const actions = el("div", "project-folder-actions");
    if (data.parent_path !== null) actions.appendChild(button(copy("up"), () => { void browseProjectFolder(data.parent_path!); }));
    actions.appendChild(button(copy("choose"), () => resetProjectFolderPicker(data.path), "solid-btn small"));
    actions.appendChild(button(copy("closePicker"), () => resetProjectFolderPicker()));
    target.appendChild(actions);
    const list = el("div", "project-folder-list");
    for (const entry of data.entries) {
      list.appendChild(button(entry.name + "/", () => { void browseProjectFolder(entry.path); }, "project-folder-entry"));
    }
    if (!data.entries.length) list.appendChild(el("div", "project-folder-note", copy("noFolders")));
    target.appendChild(list);
    if (data.truncated) target.appendChild(el("div", "project-folder-note", copy("limited")));
  } catch (error) {
    if (error instanceof ApiError && error.status === 403 && error.code === "local_project_folders_only") {
      // A reverse proxy without this daemon's filesystem answered the read;
      // remember it so the picker controls hide until reload.
      localProjectFolders.value = false;
      if (active()) {
        target.classList.add("hidden");
        showLocalFoldersDisabledNote();
      }
      return;
    }
    if (active()) showError(target, error, () => { void browseProjectFolder(requested); });
  }
}

/** One read-only sentence where the picker controls would have been. */
export function showLocalFoldersDisabledNote(): void {
  const picker = $("#pm-folder-picker");
  if (!picker) return;
  picker.classList.remove("hidden");
  picker.replaceChildren();
  picker.appendChild(el("div", "project-folder-note", copy("localDisabled")));
}

let browserVersion = 0;

export async function openProjectFiles(projectId: string, projectName: string): Promise<void> {
  const mode = `project-files:${++browserVersion}:${projectId}`;
  _modalMode.value = mode;
  const modal = $("#modal");
  const body = $("#modal-body");
  if (!modal || !body) return;
  const title = $("#modal-title");
  if (title) title.textContent = copy("title", projectName);
  const download = $("#modal-download");
  if (download) download.style.display = "none";
  body.replaceChildren();
  modal.classList.remove("hidden");
  const sourcePath = el("div", "project-folder-path");
  body.appendChild(sourcePath);
  body.appendChild(el("p", "project-folder-note", copy("readOnly")));
  const toolbar = el("div", "project-folder-actions");
  const pathInput = el("input", "project-folder-input");
  pathInput.type = "text";
  pathInput.setAttribute("aria-label", copy("path"));
  pathInput.placeholder = copy("root");
  toolbar.appendChild(pathInput);
  body.appendChild(toolbar);
  const content = el("div", "project-files-content");
  content.setAttribute("aria-live", "polite");
  body.appendChild(content);
  let request = 0;
  let directory = "";
  let parentPath: string | null = null;
  const active = (version: number) => _modalMode.value === mode && request === version && !modal.classList.contains("hidden");
  const showFile = async (path: string): Promise<void> => {
    const version = ++request;
    content.replaceChildren();
    content.appendChild(el("div", "project-folder-note", t("common.loading")));
    try {
      const data = await readProjectFile(projectId, path);
      if (!active(version)) return;
      content.replaceChildren();
      content.appendChild(button(copy("back"), () => { void showDirectory(directory); }));
      content.appendChild(el("div", "project-folder-path", data.path));
      content.appendChild(el("div", "project-folder-note", copy("bytes", data.size.toLocaleString())));
      content.appendChild(el("p", "project-folder-note", copy("previewHelp")));
      // textContent only: a project HTML file is data, never executable markup.
      const pre = el("pre", "project-file-preview", data.content);
      if (data.etag) pre.dataset.etag = data.etag;
      content.appendChild(pre);
    } catch (error) {
      if (active(version)) {
        showError(content, error, () => { void showFile(path); });
        content.appendChild(button(copy("back"), () => { void showDirectory(directory); }));
        content.appendChild(el("p", "project-folder-path", path));
        content.appendChild(el("p", "project-folder-note", copy("previewHelp")));
      }
    }
  };
  const showDirectory = async (path: string): Promise<void> => {
    const version = ++request;
    content.replaceChildren();
    content.appendChild(el("div", "project-folder-note", t("common.loading")));
    try {
      const res = await v2<PagedList<ProjectFileEntry>>(
        `/v2/projects/${encodeURIComponent(projectId)}/files?path=${encodeURIComponent(path)}`,
      );
      if (!active(version)) return;
      const items = Array.isArray(res.data?.items) ? res.data.items : [];
      directory = path;
      const parts = path.split("/").filter(Boolean);
      parentPath = parts.length ? parts.slice(0, -1).join("/") : null;
      up.disabled = parentPath === null;
      pathInput.value = directory;
      sourcePath.textContent = path || "/";
      content.replaceChildren();
      const list = el("div", "project-folder-list");
      for (const entry of items) {
        const isFolder = !!entry.is_dir;
        const name = entry.path.split("/").pop() || entry.path;
        const row = button(name + (isFolder ? "/" : ""), () => {
          if (isFolder) void showDirectory(entry.path);
          else void showFile(entry.path);
        }, "project-folder-entry");
        row.title = entry.path;
        list.appendChild(row);
      }
      if (!items.length) list.appendChild(el("div", "project-folder-note", copy("empty")));
      content.appendChild(list);
    } catch (error) {
      if (active(version)) showError(content, error, () => { void showDirectory(path); });
    }
  };
  toolbar.appendChild(button(copy("open"), () => { void showDirectory(pathInput.value.trim()); }));
  const up = button(copy("up"), () => { if (parentPath !== null) void showDirectory(parentPath); });
  up.disabled = true;
  toolbar.appendChild(up);
  toolbar.appendChild(button(copy("refresh"), () => { void showDirectory(directory); }));
  pathInput.onkeydown = (event) => {
    // Enter that commits an IME candidate must not navigate to a partial path.
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter") {
      event.preventDefault();
      void showDirectory(pathInput.value.trim());
    }
  };
  await showDirectory("");
}
