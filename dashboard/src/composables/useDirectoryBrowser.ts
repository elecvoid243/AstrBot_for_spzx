import { computed, ref } from "vue";
import { chatApi } from "@/api/v1";

/** One clickable breadcrumb segment (root first). */
export interface DirectorySegment {
  /** Display label (e.g. "Users" or "C:/") */
  label: string;
  /** Absolute path this segment represents — used to re-list on click. */
  path: string;
}

/** Normalized absolute path with leading/trailing separators stripped to
 *  the OS separator detected in the input (keeps backend fidelity). */
function stripTrailingSeparators(p: string): string {
  return p.replace(/[\\/]+$/, "");
}

/** Parent of an absolute path via pure string-splitting; null at a root. */
export function parentOf(p: string): string | null {
  const trimmed = stripTrailingSeparators(p);
  if (trimmed === "" || isWindowsDriveRoot(trimmed)) return null;
  const idx = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  if (idx < 0) return null;
  const parent = trimmed.slice(0, idx);
  // POSIX root returns "/" (the stripped form of "/home" → "" handled above
  // by the empty check only for the root itself; here we re-add it).
  if (parent === "") return "/";
  // Windows drive root: bare drive letter → re-append the separator so the
  // returned path can be passed straight back to file-browser (a bare "C:"
  // would be resolved as the drive's current dir, not the root).
  if (isWindowsDriveRoot(parent)) {
    return p.includes("\\") ? `${parent}\\` : `${parent}/`;
  }
  return parent;
}

/** True when `p` is a filesystem root (POSIX "/" or a Windows drive root). */
function isRootPath(p: string): boolean {
  return p === "/" || isWindowsDriveRoot(p);
}

/** A Windows drive or UNC share is a single navigation root. */
function isWindowsDriveRoot(p: string): boolean {
  return /^(?:[A-Za-z]:|\\\\[^\\]+\\[^\\]+)[\\/]?$/.test(p);
}

/**
 * Build breadcrumb segments for an absolute path, root first. Preserves the
 * input's OS separator for reconstructed segment paths.
 */
export function buildBreadcrumbs(p: string): DirectorySegment[] {
  const norm = p.replace(/\\/g, "/");
  const isWin = /^[A-Za-z]:/.test(norm);
  const segs = norm.split("/").filter(Boolean);
  if (!segs.length) return norm === "/" ? [{ label: "/", path: "/" }] : [];
  const sep = p.includes("\\") ? "\\" : "/";
  const unc = p.startsWith("\\\\") && segs.length >= 2;
  if (isWin || unc) {
    const drive = unc ? "\\\\" + segs.splice(0, 2).join("\\") : segs.shift();
    const root = `${drive}${sep}`;
    const result: DirectorySegment[] = [{ label: root, path: root }];
    let acc = root;
    for (const s of segs) {
      acc = `${acc}${s}${sep}`;
      result.push({ label: s, path: acc });
    }
    return result;
  }
  const result: DirectorySegment[] = [{ label: "/", path: "/" }];
  let acc = "";
  for (const s of segs) {
    acc = `${acc}/${s}`;
    result.push({ label: s, path: acc });
  }
  return result;
}

/**
 * Reactive directory-browser controller. Instantiate per browser dialog;
 * each instance owns its own navigation state.
 */
export function useDirectoryBrowser() {
  const currentPath = ref("");
  /** Only `directory` entries are kept (files/symlinks are not selectable). */
  const entries = ref<{ name: string; path: string }[]>([]);
  /** Available drive roots (Windows) / root dirs (POSIX) for the "This PC" view. */
  const drives = ref<string[]>([]);
  const loading = ref(false);
  /** Backend reason string (path_not_found / permission_denied / unknown). */
  const error = ref<string | null>(null);
  const truncated = ref(false);
  let generation = 0;

  const breadcrumbs = computed<DirectorySegment[]>(() =>
    currentPath.value ? buildBreadcrumbs(currentPath.value) : [],
  );

  const isAtRoot = computed(() => isRootPath(currentPath.value));

  /** True in the "This PC" view: no folder is being browsed, drives are shown. */
  const computerMode = computed(() => currentPath.value === "");

  /**
   * Whether the "up" action is available: never in This-PC mode; at a
   * Windows drive root it moves up to the drive list; at POSIX "/" there
   * is no parent so it stays disabled.
   */
  const canGoUp = computed(() => {
    if (computerMode.value) return false;
    if (isAtRoot.value) return isWindowsDriveRoot(currentPath.value);
    return true;
  });

  /** An omitted path requests home. Only the computer view requests roots. */
  async function list(path?: string, showDrives = false): Promise<void> {
    const request = ++generation;
    loading.value = true;
    error.value = null;
    try {
      const { data: response } = await chatApi.browseHostDirectories(
        showDrives ? { drives: true } : { path },
      );
      if (request !== generation) return;
      const data = response.data;
      if (response.status === "error" || !data) {
        error.value = response.message || "unknown";
      } else if (showDrives && "drives" in data && Array.isArray(data.drives)) {
        drives.value = data.drives;
        currentPath.value = "";
        entries.value = [];
        truncated.value = false;
      } else if (!showDrives && "path" in data && data.path && Array.isArray(data.entries)) {
        currentPath.value = data.path;
        entries.value = data.entries;
        truncated.value = data.truncated;
      } else {
        error.value = "unknown";
      }
    } catch {
      if (request === generation) error.value = "unknown";
    } finally {
      if (request === generation) loading.value = false;
    }
  }

  function openComputer() {
    return list(undefined, true);
  }

  function goHome() {
    return list();
  }

  /** Navigate to the parent directory; at a Windows drive root, to the
   *  "This PC" drive list. No-op in This-PC mode / at POSIX "/". */
  async function goUp(): Promise<void> {
    if (computerMode.value) return;
    if (isAtRoot.value) {
      if (isWindowsDriveRoot(currentPath.value)) await openComputer();
      return;
    }
    const parent = parentOf(currentPath.value);
    if (parent) await list(parent);
  }

  /** Invalidate picker requests when the dialog closes or unmounts. */
  function cancel(): void {
    generation++;
    loading.value = false;
  }

  return {
    cancel,
    currentPath,
    entries,
    drives,
    loading,
    error,
    truncated,
    breadcrumbs,
    isAtRoot,
    computerMode,
    canGoUp,
    list,
    goHome,
    goUp,
    openComputer,
  };
}
