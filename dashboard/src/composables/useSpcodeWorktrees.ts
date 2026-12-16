// Author: elecvoid243
// Date: 2026-06-18
// Spec: docs/superpowers/specs/2026-06-18-git-worktree-switcher-design.md §3.3

import { ref, watch, type Ref } from 'vue'
import { accountSessionRevision, assertCurrentAccount } from '@/utils/accountSession'
import { useSpcodeProjectStatus } from './useSpcodeProjectStatus'
import { chatApi } from '@/api/v1'
import { useSpcodeSession } from '@/composables/useSpcodeSession'
import {
  parseSpcodeGitWorktrees,
  type SpcodeGitWorktreesSnapshot,
} from '@/composables/parseSpcodeWorktrees'

export interface WorktreeMgmtParams {
  /** Absolute path of the worktree to act on. For `add`, the new
   *  worktree's location; for the rest, the existing target. */
  path: string;
  /** Session ID. Falls back to the composable's tracked umo if null. */
  umo?: string | null;
}

/** ADD-specific params (extends WorktreeMgmtParams with branch selection and start point). */
export interface WorktreeAddParams extends WorktreeMgmtParams {
  branch?: string;
  existing?: boolean;
  detach?: boolean;
  base?: string;
}

/** REMOVE-specific params (extends with force for dirty bypass). */
export interface WorktreeRemoveParams extends WorktreeMgmtParams {
  force?: boolean;
}

/** LOCK-specific params (extends with reason). */
export interface WorktreeLockParams extends WorktreeMgmtParams {
  reason?: string;
}

/** ACTIVATE-specific params (2026-08-20 worktree-activate): `path: null`
 *  deactivates (clears the activation); a non-null absolute path activates
 *  that worktree (must be in the backend's worktree list). */
export interface WorktreeActivateParams {
  path: string | null;
  umo?: string | null;
}

/** Discriminated union return type for all 4 mutations. Mirrors the
 *  useSpcodeFileRestore pattern (ok / failure-with-reason+stderr). */
export type WorktreeMgmtResult =
  | { ok: true; snapshot: SpcodeGitWorktreesSnapshot }
  | { ok: false; reason: string; stderr?: string };

export type WorktreesFetchState =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'ok'; snapshot: SpcodeGitWorktreesSnapshot }
  | {
      kind: 'error'
      reason: string
      previousSnapshot?: SpcodeGitWorktreesSnapshot
    }

export interface UseSpcodeWorktrees {
  state: Ref<WorktreesFetchState>
  refresh: () => Promise<void>
  /**
   * Start a polling timer that re-fetches the worktree list on a fixed
   * cadence. Used by the orchestrator (GitDiffSidebar) to surface
   * externally-driven worktree changes (e.g. the agent running
   * `git worktree add` while the user is staring at the sidebar).
   *
   * Idempotent: re-calling while a timer is already running is a no-op.
   */
  startPolling: (intervalMs?: number) => void
  /** Cancel the polling timer set by `startPolling`. Idempotent. */
  stopPolling: () => void
  add: (params: WorktreeAddParams) => Promise<WorktreeMgmtResult>
  /**
   * Remove an existing worktree. Frontend must NOT call this for the
   * main worktree (ui-side disabled); backend will refuse with
   * `cannot_remove_main` regardless. The `force` flag bypasses the
   * dirty check only (locked check is structural and is not bypassed).
   */
  remove: (params: WorktreeRemoveParams) => Promise<WorktreeMgmtResult>
  /** Lock a worktree. Optional `reason` is stored alongside the lock
   *  (git 2.30+); backend allows locking the main worktree but the
   *  UI hides the entry for it (see spec §11.2). */
  lock: (params: WorktreeLockParams) => Promise<WorktreeMgmtResult>
  /** Unlock a worktree. Non-idempotent: second unlock returns
   *  `not_locked`. UI should disable when `locked=false`. */
  unlock: (params: WorktreeMgmtParams) => Promise<WorktreeMgmtResult>
  /** Select a worktree for subsequent runs, or null for the project root. */
  activate: (params: WorktreeActivateParams) => Promise<WorktreeMgmtResult>
  dispose: () => void
}

/**
 * Polling cadence for the worktree list. Picked deliberately slower
 * than the diff/status/log cadence (10s) for two reasons:
 *
 *   1. **Worktree churn is rare.** Most sessions add/remove worktrees
 *      only at task boundaries (`/project load`, agent bootstrapping).
 *      30s is frequent enough to catch that within one human attention
 *      span, infrequent enough to avoid hitting the spcode plugin on
 *      every tab switch.
 *   2. **`git worktree list` is not free.** It shells out to git
 *      (porcelain v1) and walks `.git/worktrees/` on every call. A
 *      cheap refresh every 30s is the right cost/value trade-off;
 *      running it every 10s would 3x the I/O for a list that changes
 *      on the order of minutes, not seconds.
 */
const DEFAULT_POLL_MS = 30_000

// The indicator and Git sidebar may request the same list concurrently.
let sharedWorktreesInflight: {
  key: string
  promise: ReturnType<typeof chatApi.getWorktrees>
} | null = null

function fetchWorktreesShared(umo: string, directory: string | null) {
  const key = JSON.stringify([accountSessionRevision.value, umo, directory])
  if (sharedWorktreesInflight?.key === key) return sharedWorktreesInflight.promise
  const promise = chatApi.getWorktrees(umo)
  const entry = { key, promise }
  sharedWorktreesInflight = entry
  const clear = () => {
    if (sharedWorktreesInflight === entry) sharedWorktreesInflight = null
  }
  void promise.then(clear, clear)
  return promise
}

export function useSpcodeWorktrees(enabled: () => boolean = () => true): UseSpcodeWorktrees {
  const state = ref<WorktreesFetchState>({ kind: 'idle' })
  const session = useSpcodeSession({ requireScoped: true })
  const { applyWorkspace } = useSpcodeProjectStatus()
  let abortController: AbortController | null = null
  // Single-flight guard for mutation methods (separate from the read
  // path's `abortController` so a read in progress doesn't cancel a
  // pending write or vice versa).
  let mutationAbort: AbortController | null = null
  let pollTimer: ReturnType<typeof setInterval> | null = null
  let isMounted = true

  async function refresh(): Promise<void> {
    if (!isMounted || !enabled()) return

    const umo = session.umo.value
    if (!umo || !session.directory.value) return

    abortController?.abort()
    const ctrl = new AbortController()
    abortController = ctrl
    const isFirst = state.value.kind !== 'ok'
    if (isFirst) state.value = { kind: 'loading' }
    try {
      const revision = accountSessionRevision.value
      const resp = await fetchWorktreesShared(umo, session.directory.value)
      assertCurrentAccount(revision)
      if (!isMounted || ctrl.signal.aborted) return
      const data = resp.data?.data
      if (resp.data.status !== 'ok' || data?.umo !== umo) throw new Error(resp.data.message || 'Worktrees unavailable')
      state.value = { kind: 'ok', snapshot: parseSpcodeGitWorktrees(data) }
    } catch (err) {
      if (!isMounted || ctrl.signal.aborted) return
      if ((err as { name?: string })?.name === 'CanceledError') return
      const prev = state.value.kind === 'ok' ? state.value.snapshot : undefined
      state.value = {
        kind: 'error',
        reason: classifyError(err),
        previousSnapshot: prev,
      }
    }
  }

  watch([session.umo, session.directory, enabled], () => {
    abortController?.abort()
    state.value = { kind: 'idle' }
    if (session.umo.value && session.directory.value && enabled()) void refresh()
  })

  function startPolling(intervalMs: number = DEFAULT_POLL_MS): void {
    if (pollTimer) return
    pollTimer = setInterval(() => {
      void refresh()
    }, intervalMs)
  }

  function stopPolling(): void {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  async function manage(
    action: "add" | "lock" | "unlock" | "remove",
    params: WorktreeMgmtParams,
  ): Promise<WorktreeMgmtResult> {
    const umo = params.umo ?? session.umo.value;
    if (!umo) return { ok: false, reason: "no_project_loaded" };
    if (!isMounted || !enabled()) return { ok: false, reason: "aborted" };
    const directory = session.directory.value;
    const revision = accountSessionRevision.value;
    const ctrl = new AbortController();
    mutationAbort?.abort();
    mutationAbort = ctrl;
    try {
      const response = await chatApi.manageWorktree({ ...params, action, umo });
      assertCurrentAccount(revision);
      if (ctrl.signal.aborted || !isMounted || (session.umo.value && session.umo.value !== umo)
          || session.directory.value !== directory) {
        return { ok: false, reason: "aborted" };
      }
      const data = response.data.data;
      if (response.data.status !== "ok" || data?.umo !== umo) {
        return { ok: false, reason: response.data.message || "unknown" };
      }
      abortController?.abort();
      sharedWorktreesInflight = null;
      const snapshot = parseSpcodeGitWorktrees(data);
      state.value = { kind: "ok", snapshot };
      return { ok: true, snapshot };
    } catch (err) {
      if (!isMounted || ctrl.signal.aborted || accountSessionRevision.value !== revision) {
        return { ok: false, reason: "aborted" };
      }
      return { ok: false, reason: classifyError(err) };
    }
  }

  async function activate(
    params: WorktreeActivateParams,
  ): Promise<WorktreeMgmtResult> {
    if (!isMounted) return { ok: false, reason: "aborted" };
    const umo = params.umo ?? session.umo.value;
    if (!umo) return { ok: false, reason: "no_project_loaded" };
    const revision = accountSessionRevision.value;
    const ctrl = new AbortController();
    mutationAbort?.abort();
    mutationAbort = ctrl;
    try {
      const directory = session.directory.value;
      const response = await chatApi.activateWorktree(umo, params.path);
      assertCurrentAccount(revision);
      // A later project load on this session supersedes the pending switch.
      if (ctrl.signal.aborted || !isMounted ||
          (session.umo.value === umo && session.directory.value !== directory)) {
        return { ok: false, reason: "aborted" };
      }
      const data = response.data.data;
      if (response.data.status !== "ok" || data?.umo !== umo) {
        return { ok: false, reason: response.data.message || "unknown" };
      }
      applyWorkspace(data);
      if (session.umo.value !== umo) return { ok: false, reason: "aborted" };
      abortController?.abort();
      sharedWorktreesInflight = null;
      const snapshot = state.value.kind === "ok"
        ? state.value.snapshot
        : parseSpcodeGitWorktrees({ ...data, worktrees: [] });
      const refreshed = {
        ...snapshot,
        meta: { ...snapshot.meta, activeWorktree: data.active_worktree },
      };
      state.value = { kind: "ok", snapshot: refreshed };
      return { ok: true, snapshot: refreshed };
    } catch (err) {
      if (!isMounted || ctrl.signal.aborted || accountSessionRevision.value !== revision ||
          session.umo.value !== umo) return { ok: false, reason: "aborted" };
      return { ok: false, reason: classifyError(err) };
    }
  }

  function dispose(): void {
    isMounted = false
    stopPolling()
    abortController?.abort()
    abortController = null
    mutationAbort?.abort()
    mutationAbort = null
  }

  return {
    state, refresh, startPolling, stopPolling, activate, dispose,
    add: params => manage("add", params),
    remove: params => manage("remove", params),
    lock: params => manage("lock", params),
    unlock: params => manage("unlock", params),
  }
}

function classifyError(err: unknown): string {
  if (typeof err === 'object' && err !== null) {
    const anyErr = err as { code?: string; message?: string }
    if (anyErr.code === 'ERR_NETWORK' || /network/i.test(anyErr.message ?? '')) {
      return 'network'
    }
  }
  return 'unknown'
}
