/**
 * 2026-12-09: shared state of the "parents only" sidebar mode.
 *
 * The mode lives in one module-level store because two lists render the same
 * tree (the flat session list and each project’s session list) and they must
 * agree on both the mode and which parents are open. Persisting the mode and
 * the open parents mirrors how `chat.projectExpandedIds` already behaves.
 */
import { ref, watch } from "vue";

const MODE_STORAGE_KEY = "chat.parentSessionsOnly";
const EXPANDED_STORAGE_KEY = "chat.parentSessions.expanded";

function readStoredMode(): boolean {
  try {
    return localStorage.getItem(MODE_STORAGE_KEY) === "1";
  } catch {
    // Storage can be unavailable (private mode, embedded webview).
    return false;
  }
}

function readStoredExpanded(): Set<string> {
  try {
    const raw = localStorage.getItem(EXPANDED_STORAGE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((id): id is string => typeof id === "string"));
  } catch {
    return new Set();
  }
}

const parentSessionsOnly = ref(readStoredMode());
const expandedParentIds = ref<Set<string>>(readStoredExpanded());

// A mark filter forces the branches that lead to a match open. Collapsing one
// of them by hand overrides that for the current filter only, so the set is
// transient (never persisted) and cleared when the filter changes.
const filterCollapsedIds = ref<Set<string>>(new Set());

watch(parentSessionsOnly, (value) => {
  try {
    localStorage.setItem(MODE_STORAGE_KEY, value ? "1" : "0");
  } catch {
    // Ignore: the mode still works for this page load.
  }
});

watch(
  expandedParentIds,
  (value) => {
    try {
      localStorage.setItem(EXPANDED_STORAGE_KEY, JSON.stringify([...value]));
    } catch {
      // Ignore: the fold still works for this page load.
    }
  },
  { deep: true },
);

export function useParentSessionsOnly() {
  function isParentExpanded(sessionId: string): boolean {
    return expandedParentIds.value.has(sessionId);
  }

  function toggleParentExpanded(sessionId: string): void {
    const next = new Set(expandedParentIds.value);
    if (next.has(sessionId)) next.delete(sessionId);
    else next.add(sessionId);
    expandedParentIds.value = next;
  }

  /** Drop the per-filter overrides; called when the filter itself changes. */
  function resetFilterCollapsed(): void {
    filterCollapsedIds.value = new Set();
  }

  function toggleFilterCollapsed(sessionId: string): void {
    const next = new Set(filterCollapsedIds.value);
    if (next.has(sessionId)) next.delete(sessionId);
    else next.add(sessionId);
    filterCollapsedIds.value = next;
  }

  return {
    parentSessionsOnly,
    expandedParentIds,
    filterCollapsedIds,
    isParentExpanded,
    toggleParentExpanded,
    resetFilterCollapsed,
    toggleFilterCollapsed,
  };
}
