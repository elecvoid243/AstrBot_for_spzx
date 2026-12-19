<!-- Author: elecvoid243, 2026-06-20
     Spec: docs/superpowers/specs/2026-06-20-git-diff-sidebar-file-browser-design.md §4.6 -->
<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { workspaceFileApi } from "@/api/v1";
import type { SpcodeFileBrowserRawResponse } from "@/composables/parseSpcodeFileBrowser";
import { buildBreadcrumbs } from "@/composables/useDirectoryBrowser";

const props = defineProps<{
  currentPath: string;
  hostBrowsing?: boolean;
  worktree?: string | null;
  umo?: string | null;
  /** Root path; null when project not loaded. */
  rootPath: string | null;
  /**
   * 2026-07-09: passed through from the file-browser's `previewPath`
   * so the leaf segment can pick the right icon. When `previewPath`
   * is non-null, the leaf represents the file being previewed and
   * renders a document icon; otherwise the leaf is the directory the
   * user is browsing and renders a folder icon to match its parents.
   */
  previewPath?: string | null;
  /**
   * 2026-07-02: pass through the dashboard's dark-mode flag so the
   * path bar's separator + hover tones map correctly to dark theme.
   */
  isDark?: boolean;
}>();
// 2026-07-20: the event signature switched from `(path: string)` to
// `(payload: { dirPath, previewPath })`. The payload shape mirrors
// the parent's `onFileBrowserNavigate` (FileBrowserView) and lets a
// single emit express both "navigate to this directory" (previewPath
// = null) and "navigate to the parent AND preview this file"
// (previewPath = the file). Without the file slot, the file case
// silently dropped into the empty-page bug — the file browser fetch
// would try to list a file as a directory, the directory listing
// would error out, and the user would see the breadcrumb + the
// "select from left" hint with no way to recover.
const emit = defineEmits<{
  (e: "open-path", path: string): void;
  (
    e: "navigate",
    payload: { dirPath: string; previewPath: string | null },
  ): void;
}>();
const { tm } = useModuleI18n("features/chat");

// 2026-07-09: leaf is "the file currently being previewed" only when
// the caller has a non-null previewPath. In all other cases the leaf
// is just another folder the user is browsing through, so it shares
// the parent folder icon and only changes its color (no border, no
// background, no bold — those treatments all proved visually heavy
// during the 2026-07-08 / 2026-07-09 iterations).
const leafIsFile = computed<boolean>(() => !!props.previewPath);

interface Segment {
  name: string;
  path: string;
  isRoot: boolean;
}

// Split currentPath into clickable segments. root segment is special
// (label = "Project root" / "项目根" / "Корень проекта").
//
// 2026-07-02 revision: case-insensitive root match on Windows, plus a
// "render the basename anyway" fallback when currentPath is outside
// the root. The previous strict equality check left the breadcrumb
// completely hidden when the search-result absolute path and the
// worktree root disagreed by even one case character (very common on
// Windows where the worktree path can be "C:/work/Repo" and the
// search result path can be "c:/work/repo/astrabot/cli/main.py" —
// different drive case). Hiding the breadcrumb was unacceptable
// because the user lost path navigation entirely, so we now render
// the basename as a single segment in that case (and still emit
// `navigate(currentPath)` so clicking it scrolls the file browser
// back to that directory).
function buildSegments(current: string, root: string | null): Segment[] {
  if (!current) return [];
  if (props.hostBrowsing)
    return buildBreadcrumbs(current).map((segment, index, segments) => ({
      name: segment.label,
      path: index === segments.length - 1 ? current : segment.path,
      isRoot: index === 0,
    }));
  const normCurrent = current.replace(/\\/g, "/");

  // Basename fallback (used both for the "no root" case and for the
  // "current is outside root" case). Centralised so the two code
  // paths stay in sync.
  const basenameFallback = (): Segment[] => {
    const parts = normCurrent.split("/").filter(Boolean);
    if (parts.length === 0) return [];
    const basename = parts[parts.length - 1];
    return [{ name: basename, path: normCurrent, isRoot: false }];
  };

  if (!root) return basenameFallback();

  const normRoot = root.replace(/\\/g, "/").replace(/\/$/, "");
  // Case-insensitive comparison on Windows where the drive letter or
  // path segments can differ in case between the worktree root and
  // the absolute path returned by the search backend.
  const ci = (a: string, b: string): boolean =>
    a === b || a.toLowerCase() === b.toLowerCase();

  if (ci(normCurrent, normRoot)) {
    return [
      {
        name: tm("spcodeProjectLoad.fileBrowser.breadcrumbRoot"),
        path: normRoot,
        isRoot: true,
      },
    ];
  }
  if (ci(normCurrent.slice(0, normRoot.length + 1), normRoot + "/")) {
    const relative = normCurrent.slice(normRoot.length + 1);
    const parts = relative.split("/").filter(Boolean);
    const result: Segment[] = [
      {
        name: tm("spcodeProjectLoad.fileBrowser.breadcrumbRoot"),
        path: normRoot,
        isRoot: true,
      },
    ];
    let acc = normRoot;
    for (const p of parts) {
      acc += "/" + p;
      result.push({ name: p, path: acc, isRoot: false });
    }
    return result;
  }
  // currentPath is outside root (or the root comparison still failed
  // despite case-folding — e.g. UNC vs drive-letter, or a symlink
  // boundary). Fall back to the basename so the user always sees
  // SOMETHING and can click it to re-anchor the file browser on
  // this path.
  return basenameFallback();
}

const segments = computed<Segment[]>(() => {
  return buildSegments(props.currentPath, props.rootPath);
});

interface DisplaySegment extends Segment {
  isEllipsis?: boolean;
  hiddenLabel?: string;
}

// 2026-12-19: once the path is deeper than four segments, keep the root
// and the two deepest segments and fold everything in between behind a
// single ellipsis. The full hidden chain is exposed as the title so
// hovering the ellipsis still shows where the gap points. Short paths
// (including host breadcrumbs) render unchanged.
const displaySegments = computed<DisplaySegment[]>(() => {
  const all = segments.value;
  if (all.length <= 4) return all;
  const hidden = all.slice(1, -2);
  return [
    all[0],
    {
      name: "…",
      path: "",
      isRoot: false,
      isEllipsis: true,
      hiddenLabel: hidden.map((segment) => segment.name).join(" / "),
    },
    ...all.slice(-2),
  ];
});

// ── Inline path-edit (2026-07-20, elecvoid243) ────────────────────
// Click the leaf (the "you are here" segment) to replace the
// breadcrumb with a single text input. The user can then type any
// path — absolute (C:/..., /...) or project-relative (foo/bar) —
// and press Enter to jump there, matching the click-to-segment
// behavior of the existing breadcrumb. Escape or blur cancels.
//
// Why drive this off the leaf rather than the whole nav: the
// segments are already click targets for navigation, and turning
// the empty nav background into a click target felt invisible
// (no visual affordance). The leaf is the natural "where I am"
// anchor — the same pattern macOS Finder and Windows Explorer
// use — and the `cursor: text` + subtle hover wash below tells
// the user it is interactive.
//
// Resolution rules (see commitEdit for full logic):
//   1. empty / whitespace → no-op (stay on current path)
//   2. absolute path (leading /, \, or <Drive>:\) → use as-is
//      after backslash → forward-slash normalisation
//   3. anything else → resolve against rootPath, treating the
//      input as project-relative (so `dashboard/src` works the
//      same whether the active worktree is the main repo or a
//      .worktrees/feature-x checkout)
//   4. rootPath missing → cancel (cannot resolve anything)
//
// Legacy document consumers retain project-relative validation. Host browsing
// emits a single target intent instead; its owner performs the authenticated read.
// 2026-07-20 path-relative-only: rule (2) was tightened to
// "must be project-relative". The original commitEdit happily
// navigated to "C:/Windows/System32" if the user typed it, which
// silently broke the "this view shows the project" mental model
// and let users poke at whatever their backend had access to.
// We now reject (with an inline error, no navigation):
//   - any leading "/" (POSIX absolute)
//   - any "C:/" / "C:\" style drive-letter absolute
//   - any ".." segment, which would let the user escape root
//     even from a relative-looking input (e.g. "foo/../../etc")
// `..` is a per-segment match (split on "/"), so "foo..." and
// "..foo" are still valid filenames — only the literal ".."
// segment is rejected. Validation lives in validatePath() so
// commitEdit stays focused on the navigation flow.
const isEditing = ref<boolean>(false);
const isResolving = ref<boolean>(false);
const inputValue = ref<string>("");
// 2026-07-20: last validation failure message shown below the
// input. Null when the user is typing a fresh value or when the
// previous commit succeeded. Cleared on every keystroke (see
// the watch below) so a stale red bar never lingers after the
// user starts typing a corrected version.
const inputError = ref<string | null>(null);
const inputRef = ref<HTMLInputElement | null>(null);
// 2026-07-20: in-flight type-detection request. Cancelled when the
// user starts a new commit so the stale response cannot navigate
// to a path the user has already moved on from.
let resolveAbort: AbortController | null = null;

// Clear the validation error the moment the user edits again.
// We don't want a stale "absolute paths not allowed" red bar to
// linger while the user is mid-typing a corrected version —
// re-validation only happens on the next commit.
watch(inputValue, () => {
  if (inputError.value) inputError.value = null;
});

function startEdit(): void {
  // Pre-fill with the path the user is currently looking at,
  // normalised to forward slashes. The input accepts both, but
  // forward slashes are the canonical form on every platform
  // here (the file-browser fetch normalises either way).
  inputValue.value = (props.currentPath || "").replace(/\\/g, "/");
  inputError.value = null;
  isEditing.value = true;
  // Focus + select on next tick so the input has mounted and the
  // selection is fully visible before the user starts typing.
  // Without nextTick the .focus() call would race the v-if and
  // the cursor would land before the value was painted.
  void nextTick(() => {
    inputRef.value?.focus();
    inputRef.value?.select();
  });
}

function cancelEdit(): void {
  isEditing.value = false;
  isResolving.value = false;
  inputValue.value = "";
  inputError.value = null;
  // 2026-07-20: also drop any in-flight type-detection request so
  // it cannot fire a navigate after the user has moved on (e.g.
  // typed a new path while the first API call was still in flight).
  resolveAbort?.abort();
  resolveAbort = null;
}

/** Compute the parent directory of a path. POSIX + Windows aware —
 *  matches the helper of the same name in FileBrowserView so file
 *  paths the user types in the breadcrumb route to the same parent
 *  string the tree-click path takes. */
function parentOf(p: string): string {
  const isWindows = p.includes("\\");
  const lastSep = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
  if (lastSep <= 0) return isWindows ? "\\" : "/";
  return p.slice(0, lastSep);
}

/** Result of validating a user-typed breadcrumb path. The
 *  discriminated union lets commitEdit's caller (commitEdit
 *  itself) split the two cases without an extra `if (!ok)`
 *  branch hiding the success path. */
type PathValidation =
  | { ok: true; resolved: string }
  | { ok: false; reason: string };

/** Validate a raw user-typed path and, on success, return the
 *  absolute path the file-browser API will accept. Rejection
 *  reasons are localised via tm() so the error string flows
 *  through i18n without a separate mapping layer.
 *
 *  See the path-relative-only comment block on isEditing for
 *  the full rule set. The short version: any input that would
 *  resolve to a path outside `rootPath` is rejected. */
function validatePath(raw: string): PathValidation {
  const normalised = raw.replace(/\\/g, "/").trim();
  if (props.hostBrowsing && /^(?:[A-Za-z]:\/|\/)/.test(normalised)) {
    return { ok: true, resolved: normalised };
  }
  if (props.hostBrowsing && props.rootPath && !/^[A-Za-z]:/.test(normalised)) {
    return {
      ok: true,
      resolved: props.rootPath.replace(/[\\/]+$/, "") + "/" + normalised,
    };
  }
  // No need to surface a "path is empty" error here —
  // commitEdit treats whitespace-only input as a cancel, so
  // this branch should never run for that case. Defensive
  // guard anyway in case validatePath is called directly
  // from a future site.
  if (!normalised) {
    return {
      ok: false,
      reason: tm("spcodeProjectLoad.fileBrowser.pathInput.error.empty"),
    };
  }
  // POSIX absolute ("/...") or Windows drive-letter absolute
  // ("C:/...", "C:\..." — backslashes were already normalised
  // above, so the regex only needs to match "C:/" or "C:").
  if (normalised.startsWith("/") || /^[a-zA-Z]:\/?/.test(normalised)) {
    return {
      ok: false,
      reason: tm("spcodeProjectLoad.fileBrowser.pathInput.error.absolute"),
    };
  }
  // ".." as a path segment is the one and only way to escape
  // the project root without using an absolute prefix, so
  // catch it explicitly. Split on "/" (not "\" — already
  // normalised) and match the exact string "..", not
  // filenames that merely start with "..".
  if (normalised.split("/").some((seg) => seg === "..")) {
    return {
      ok: false,
      reason: tm("spcodeProjectLoad.fileBrowser.pathInput.error.parentSegment"),
    };
  }
  if (!props.rootPath) {
    // Same defensive default as the old "fall back to the
    // input verbatim" branch — the file-browser endpoint will
    // then return path_not_found and the user sees the
    // standard error UI. We still treat it as a validation
    // failure (no navigation) because the input is
    // unsatisfiable as a project-relative path.
    return {
      ok: false,
      reason: tm("spcodeProjectLoad.fileBrowser.pathInput.error.noRoot"),
    };
  }
  // Strip any leading "./" so the joined path doesn't carry a
  // redundant prefix; keep internal "./" (e.g. "foo/./bar")
  // intact — it's not a security concern and the backend
  // resolves it the same as "foo/bar".
  const cleaned = normalised.replace(/^\.\//, "");
  const joined = props.rootPath.replace(/[\\/]+$/, "") + "/" + cleaned;
  return { ok: true, resolved: joined };
}

async function commitEdit(): Promise<void> {
  if (isResolving.value) return; // a previous commit is still in flight
  const raw = inputValue.value.trim();
  if (!raw) {
    cancelEdit();
    return;
  }
  // 2026-07-20 path-relative-only: refuse to navigate outside
  // the project. The error string from validatePath goes into
  // inputError (shown below the input); the user stays in
  // edit mode so they can correct the value without having to
  // click the leaf again.
  const validation = validatePath(raw);
  if (!validation.ok) {
    inputError.value = validation.reason;
    return;
  }
  const resolved = validation.resolved;
  if (props.hostBrowsing) {
    cancelEdit();
    emit("open-path", resolved);
    return;
  }
  // Exit edit mode immediately so the user sees the breadcrumb
  // collapse back to the segment row. The resolving state on the
  // input keeps the input mounted + disabled while we ask the
  // backend what kind of path this is, so the user can still
  // see what they typed and knows work is happening.
  isResolving.value = true;
  resolveAbort?.abort();
  resolveAbort = new AbortController();

  try {
    const resp = await workspaceFileApi.get<SpcodeFileBrowserRawResponse>(
      "chat/file-browser",
      {
        params: {
          path: resolved,
          ...(props.umo && !props.hostBrowsing ? { umo: props.umo } : {}),
          ...(props.worktree && !props.hostBrowsing ? { worktree: props.worktree } : {}),
        },
        signal: resolveAbort.signal,
      },
    );
    const data = resp.data?.data;
    if (data?.type === "file") {
      // 2026-07-20 file-vs-dir: the user typed a file path. Emit
      // the same shape <FileTreeList> uses for file clicks — the
      // parent (parentOf(resolved)) becomes the directory listing
      // on the left, and the file itself is previewed on the
      // right. The right-pane preview also opens the per-file
      // git-history pane (it's hidden by default when no file is
      // previewed, but stays visible once the user has opened it
      // — matches DocumentManager's behavior).
      cancelEdit();
      emit("navigate", {
        dirPath: parentOf(resolved),
        previewPath: resolved,
      });
      return;
    }
    // directory / symlink / unknown — treat as a directory. The
    // file-browser fetch will follow the symlink (or return an
    // error if the target is missing); either way the user lands
    // on a directory listing, which is the safe default.
    cancelEdit();
    emit("navigate", { dirPath: resolved, previewPath: null });
  } catch (err) {
    // Network error, AbortError, or path-not-found: fall through
    // to the directory navigation so the user at least sees the
    // file-browser's standard error UI (the "path_not_found"
    // empty state). Cancel first so the resolving state doesn't
    // linger.
    const isAbort =
      (err as { name?: string })?.name === "CanceledError" ||
      (err as { code?: string })?.code === "ERR_CANCELED";
    cancelEdit();
    if (isAbort) return;
    emit("navigate", { dirPath: resolved, previewPath: null });
  }
}
</script>

<template>
  <nav
    v-if="segments.length > 0 || isEditing"
    class="file-browser-breadcrumb"
    :class="{ dark: props.isDark, 'is-editing': isEditing }"
  >
    <!-- 2026-07-20: inline path-edit. Replaces the whole segment
         row with a single text input. The input takes the same
         vertical space as a segment row (padding matches), so
         the bar height stays identical and the file tree below
         does not shift. Auto-focus + select on enter so the user
         can immediately type a replacement. -->
    <input
      v-if="isEditing"
      ref="inputRef"
      v-model="inputValue"
      type="text"
      class="breadcrumb-path-input"
      :class="{ 'is-resolving': isResolving, 'is-error': !!inputError }"
      spellcheck="false"
      autocomplete="off"
      autocorrect="off"
      autocapitalize="off"
      :readonly="isResolving"
      :placeholder="
        tm(
          hostBrowsing
            ? 'spcodeProjectLoad.fileBrowser.host.pathInputPlaceholder'
            : 'spcodeProjectLoad.fileBrowser.pathInputPlaceholder',
        )
      "
      :aria-label="
        tm(
          hostBrowsing
            ? 'spcodeProjectLoad.fileBrowser.host.pathInputPlaceholder'
            : 'spcodeProjectLoad.fileBrowser.pathInputPlaceholder',
        )
      "
      :aria-invalid="!!inputError"
      :aria-describedby="inputError ? 'breadcrumb-path-input-error' : undefined"
      @keydown.enter.prevent="commitEdit"
      @keydown.escape.prevent="cancelEdit"
      @blur="cancelEdit"
    />
    <!-- 2026-07-20: validation error string. Mounted on the
         breadcrumb row (not floated below) so the bar height
         grows by exactly one line of text and the file tree
         below shifts down by a predictable amount instead of
         popping. id matches the input's aria-describedby for
         screen-reader users. role="alert" + aria-live="polite"
         announces the change as soon as validation fails. -->
    <span
      v-if="inputError"
      id="breadcrumb-path-input-error"
      class="breadcrumb-path-input-error"
      role="alert"
      aria-live="polite"
      >{{ inputError }}</span
    >
    <template v-else>
      <template
        v-for="(item, i) in displaySegments"
        :key="item.isEllipsis ? 'ellipsis' : item.path"
      >
        <!-- 2026-12-19: deep paths fold their middle levels into one "…"
             (the full chain is in its title). Parent segments are compact
             text buttons with a slash separator; the leaf keeps its icon
             and still opens the inline path editor on click. -->
        <span
          v-if="item.isEllipsis"
          class="breadcrumb-ellipsis"
          :title="item.hiddenLabel"
          >…</span
        >
        <button
          v-else-if="i < displaySegments.length - 1"
          type="button"
          class="breadcrumb-segment"
          :title="item.path"
          @click="emit('navigate', { dirPath: item.path, previewPath: null })"
        >
          <span class="breadcrumb-segment-name">{{ item.name }}</span>
        </button>
        <button
          v-else
          type="button"
          class="breadcrumb-leaf"
          :title="
            tm(
              hostBrowsing
                ? 'spcodeProjectLoad.fileBrowser.host.pathInputTooltip'
                : 'spcodeProjectLoad.fileBrowser.pathInputTooltip',
            ) +
            ' — ' +
            item.path
          "
          @click="startEdit"
        >
          <v-icon :size="12" class="breadcrumb-leaf-icon">{{
            leafIsFile
              ? "mdi-file-document-outline"
              : item.isRoot
              ? "mdi-folder"
              : "mdi-folder-outline"
          }}</v-icon>
          <span class="breadcrumb-leaf-name">{{ item.name }}</span>
        </button>
        <span
          v-if="i < displaySegments.length - 1"
          class="breadcrumb-sep"
          aria-hidden="true"
          >/</span
        >
      </template>
    </template>
  </nav>
</template>

<style scoped>
/* 2026-12-19: compact breadcrumb for the single-row file-browser topbar.
   The path is secondary information: 11px type, tight hit-padding and
   no per-segment folder icons. The leaf keeps the only accent colour and
   still opens the inline path editor on click. */
.file-browser-breadcrumb {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 1px;
  padding: 0 8px;
  font-size: 11px;
  font-family: inherit;
  line-height: 1.2;
  overflow: hidden;
  /* No background. A single 1px hairline below separates the
     bar from the file tree beneath; using the same chat-border
     token as the sidebar chrome keeps the visual rhythm aligned. */
  border-bottom: 1px solid
    var(--chat-border, rgba(var(--v-theme-on-surface), 0.08));
  /* Editing mode may wrap the path input + its error line. */
  row-gap: 2px;
}
.file-browser-breadcrumb.is-editing {
  flex-wrap: wrap;
}

/* Clickable parent: a quiet text button that becomes obvious on hover
   through a primary-tinted wash. max-width + ellipsis prevents a
   single deep folder name from blowing out the layout. */
.breadcrumb-segment {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 160px;
  height: 24px;
  padding: 0 3px;
  background: transparent;
  border: 0;
  border-radius: 4px;
  cursor: pointer;
  font-family: inherit;
  font-size: inherit;
  line-height: inherit;
  color: rgba(var(--v-theme-on-surface), 0.62);
  transition:
    background 0.12s ease,
    color 0.12s ease;
  overflow: hidden;
  white-space: nowrap;
}
.breadcrumb-segment:hover {
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}
.breadcrumb-segment:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.45);
  outline-offset: 1px;
}
.breadcrumb-segment-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

/* 2026-12-19: the folded middle of a deep path. Its title carries the
   complete hidden chain (hover to see where the gap points). */
.breadcrumb-ellipsis {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 24px;
  min-width: 16px;
  padding: 0 3px;
  color: rgba(var(--v-theme-on-surface), 0.42);
  letter-spacing: 0.06em;
  cursor: default;
  flex: 0 0 auto;
}

/* Leaf ("you are here"): button so it is keyboard-focusable and
   announces itself as interactive. The hover wash + cursor: text tells
   the user clicking will let them edit the path. user-select stays
   "text" so the leaf is still drag-selectable for copy. */
.breadcrumb-leaf {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 240px;
  height: 24px;
  padding: 0 4px;
  background: transparent;
  border: 0;
  border-radius: 4px;
  cursor: text;
  font-family: inherit;
  font-size: inherit;
  line-height: inherit;
  font-weight: 500;
  color: rgb(var(--v-theme-primary));
  user-select: text;
  overflow: hidden;
  white-space: nowrap;
  transition: background 0.12s ease;
}
.breadcrumb-leaf:hover {
  background: rgba(var(--v-theme-primary), 0.1);
}
.breadcrumb-leaf:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.45);
  outline-offset: 1px;
}

/* 2026-07-20: inline path-edit input. Replaces the whole segment
   row when active. Sized to match the compact bar's vertical rhythm
   so the bar does not jump on mode swap. */
.breadcrumb-path-input {
  flex: 1 1 100%;
  min-width: 0;
  height: 24px;
  padding: 2px 6px;
  background: var(--chat-input-bg, rgb(var(--v-theme-surface)));
  border: 1px solid var(--chat-border, rgba(var(--v-theme-on-surface), 0.16));
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas,
    "Liberation Mono", monospace;
  font-size: 11px;
  line-height: 1.4;
  color: rgb(var(--v-theme-on-surface));
  outline: none;
  transition:
    border-color 0.12s ease,
    box-shadow 0.12s ease;
}
.breadcrumb-path-input:focus {
  border-color: rgb(var(--v-theme-primary));
  box-shadow: 0 0 0 2px rgba(var(--v-theme-primary), 0.18);
}
.breadcrumb-path-input::placeholder {
  color: rgba(var(--v-theme-on-surface), 0.42);
  font-family: inherit;
  font-style: italic;
}
/* 2026-07-20: in-flight state while we ask the file-browser
   endpoint whether the typed path is a file or directory. */
.breadcrumb-path-input.is-resolving {
  cursor: wait;
  background: rgba(var(--v-theme-primary), 0.05);
  border-color: rgba(var(--v-theme-primary), 0.4);
  color: rgba(var(--v-theme-on-surface), 0.7);
}
/* 2026-07-20 path-relative-only: validation failure state. */
.breadcrumb-path-input.is-error {
  border-color: rgb(var(--v-theme-error));
}
.breadcrumb-path-input.is-error:focus {
  box-shadow: 0 0 0 2px rgba(var(--v-theme-error), 0.18);
}
.breadcrumb-path-input-error {
  /* Single-line helper text below the input. */
  flex-basis: 100%;
  font-size: 10.5px;
  line-height: 1.3;
  color: rgb(var(--v-theme-error));
  padding: 2px 4px 0;
  font-style: normal;
}
.breadcrumb-leaf-icon {
  color: rgb(var(--v-theme-primary));
  flex-shrink: 0;
  opacity: 0.85;
}
.breadcrumb-leaf-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

/* Slash separator. Low-contrast so the eye flows past it to the
   breadcrumb text. */
.breadcrumb-sep {
  color: rgba(var(--v-theme-on-surface), 0.28);
  font-size: 10px;
  line-height: 1;
  padding: 0 1px;
  user-select: none;
  flex-shrink: 0;
  opacity: 0.65;
}

/* ── Dark mode ──────────────────────────────────────────────────── */
.file-browser-breadcrumb.dark .breadcrumb-segment {
  color: rgba(var(--v-theme-on-surface), 0.7);
}
.file-browser-breadcrumb.dark .breadcrumb-segment:hover {
  background: rgba(var(--v-theme-primary), 0.16);
  color: rgb(var(--v-theme-primary));
}
.file-browser-breadcrumb.dark .breadcrumb-ellipsis {
  color: rgba(var(--v-theme-on-surface), 0.5);
}
.file-browser-breadcrumb.dark .breadcrumb-sep {
  color: rgba(var(--v-theme-on-surface), 0.35);
}
.file-browser-breadcrumb.dark .breadcrumb-leaf:hover {
  background: rgba(var(--v-theme-primary), 0.16);
}
.file-browser-breadcrumb.dark .breadcrumb-path-input {
  background: rgba(var(--v-theme-on-surface), 0.04);
  border-color: rgba(var(--v-theme-on-surface), 0.2);
}
.file-browser-breadcrumb.dark .breadcrumb-path-input.is-resolving {
  background: rgba(var(--v-theme-primary), 0.08);
  border-color: rgba(var(--v-theme-primary), 0.5);
  color: rgba(var(--v-theme-on-surface), 0.8);
}
</style>
