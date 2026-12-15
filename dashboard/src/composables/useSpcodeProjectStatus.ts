import {
  computed,
  reactive,
  ref,
  toValue,
  type ComputedRef,
  type MaybeRefOrGetter,
} from "vue";
import {
  accountSessionRevision,
  assertCurrentAccount,
} from "@/utils/accountSession";
import { chatApi, type ChatWorkspace } from "@/api/v1";
import { EMPTY_STATUS, type SpcodeProjectStatus } from "./parseSpcodeStatus";

// Re-export the type so existing consumers of this module keep working.
export type { SpcodeProjectStatus } from "./parseSpcodeStatus";

const status = ref<SpcodeProjectStatus>({ ...EMPTY_STATUS });

// 2026-09-16 (elecvoid243): per-umo entries. The shared `status` ref is a
// mirror of the ACTIVE session's entry, so a refresh for another session
// can no longer overwrite what the sidebar/chip display. Kept unpinned by
// default (= legacy "last writer wins") so standalone callers and specs
// that never call setActiveUmo() behave exactly as before.
const entries = reactive(new Map<string, SpcodeProjectStatus>());
let activeUmo: string | null = null;
let pinned = false;

/** Whether a write for `umo` may update the shared ref. */
function shouldMirror(umo: string): boolean {
  return !pinned || umo === activeUmo;
}

const inflightRefresh = new Map<string, Promise<SpcodeProjectStatus>>();
window.addEventListener?.("astrbot:account-changed", () => {
  entries.clear();
  inflightRefresh.clear();
  activeUmo = null;
  pinned = false;
  status.value = { ...EMPTY_STATUS };
});

/** Native project selection shared by the composer and developer tools. */
export function useSpcodeProjectStatus() {
  async function refresh(
    umo?: string | null,
    force = false,
  ): Promise<SpcodeProjectStatus> {
    if (!umo) {
      status.value = { ...EMPTY_STATUS };
      return status.value;
    }
    const revision = accountSessionRevision.value;
    const existing = inflightRefresh.get(umo);
    if (existing && !force) return existing;
    const request = chatApi.getWorkspace(umo);
    const promise: Promise<SpcodeProjectStatus> = request
      .then((res) => {
        assertCurrentAccount(revision);
        const data = res.data?.data;
        if (inflightRefresh.get(umo) !== promise || data?.umo !== umo) {
          return entries.get(umo) ?? { ...EMPTY_STATUS };
        }
        return applyWorkspace(data);
      })
      .catch(() => entries.get(umo) ?? { ...EMPTY_STATUS });
    inflightRefresh.set(umo, promise);
    try {
      return await promise;
    } finally {
      if (inflightRefresh.get(umo) === promise) inflightRefresh.delete(umo);
    }
  }

  function applyWorkspace(data: ChatWorkspace): SpcodeProjectStatus {
    const next = {
      ...EMPTY_STATUS,
      loaded: data.loaded,
      directory: data.directory,
      cwd: data.cwd,
      activeWorktree: data.active_worktree ?? null,
      project: data.project,
      unavailable: data.unavailable,
      runningCwd: data.running_cwd,
      gitStatus: data.git_status,
      umo: data.umo,
      fetchedAt: Date.now(),
      agentsMd: Boolean(data.agents_md),
    };
    // Discard any older GET that could overwrite the confirmed selection.
    inflightRefresh.delete(data.umo);
    entries.set(data.umo, next);
    if (shouldMirror(data.umo)) status.value = { ...next };
    return next;
  }

  async function change(umo: string, directory: string | null) {
    const revision = accountSessionRevision.value;
    const res = await chatApi.changeWorkspace(umo, directory);
    assertCurrentAccount(revision);
    const data = res.data.data;
    if (res.data.status !== "ok" || data?.umo !== umo) {
      throw new Error(res.data.message || "Workspace unavailable");
    }
    applyWorkspace(data);
    return data.project;
  }

  function setLoaded(
    umo: string,
    directory: string,
    loadedAt: number = Date.now() / 1000,
  ) {
    const base = entries.get(umo) ?? status.value;
    const next: SpcodeProjectStatus = {
      ...base,
      loaded: true,
      directory,
      loadedAt,
      umo,
      fetchedAt: Date.now(),
      // A different directory means any previous AGENTS.md answer is
      // stale; the next refresh supplies the authoritative value.
      agentsMd: base.directory === directory ? base.agentsMd : false,
      gitStatus: base.directory === directory ? base.gitStatus : null,
    };
    entries.set(umo, next);
    // Mirror a copy: the shared ref must never alias a cache entry, or a
    // later write through one would silently mutate the other.
    if (shouldMirror(umo)) status.value = { ...next };
  }

  /** Optimistically mark `umo` (default: the displayed session) as unloaded. */
  function setUnloaded(umo?: string | null) {
    const target = umo ?? (pinned ? activeUmo : status.value.umo);
    const base = target ? entries.get(target) ?? status.value : status.value;
    const next: SpcodeProjectStatus = {
      ...EMPTY_STATUS,
      umo: target,
      allLoadedCount: Math.max(0, base.allLoadedCount - 1),
      fetchedAt: Date.now(),
    };
    if (target) entries.set(target, next);
    // Mirror a copy for the same no-alias reason as setLoaded() above.
    if (!target || shouldMirror(target)) status.value = { ...next };
  }

  /**
   * Pin the shared ref to `umo`'s entry. Called by Chat.vue on every
   * session switch — after this, only that session's writes may change
   * the shared ref.
   */
  function setActiveUmo(umo: string | null): void {
    pinned = true;
    activeUmo = umo;
    status.value = umo
      ? { ...(entries.get(umo) ?? EMPTY_STATUS) }
      : { ...EMPTY_STATUS };
  }

  /** Reactive read-only accessor for a specific session's status. */
  function statusFor(
    umo: MaybeRefOrGetter<string | null>,
  ): ComputedRef<SpcodeProjectStatus> {
    return computed(
      () =>
        entries.get(toValue(umo) ?? "") ??
        (EMPTY_STATUS as SpcodeProjectStatus),
    );
  }

  /**
   * Reset the status to the empty state (e.g. on logout or session switch).
   * Unpins as well, so callers that never re-pin fall back to the legacy
   * "last writer wins" mirroring.
   */
  function reset() {
    pinned = false;
    activeUmo = null;
    inflightRefresh.clear();
    status.value = { ...EMPTY_STATUS };
  }

  return {
    status,
    refresh,
    change,
    applyWorkspace,
    setLoaded,
    setUnloaded,
    reset,
    setActiveUmo,
    statusFor,
  };
}
