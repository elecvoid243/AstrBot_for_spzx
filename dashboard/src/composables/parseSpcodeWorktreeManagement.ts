/** Native worktree error codes shared by the session menu and Git sidebar. */
export type WorktreeMgmtEndpoint = "add" | "remove" | "lock" | "unlock" | "activate";

export interface ReasonMeta {
  i18nKey: string;
  color: "error" | "warning";
  withStderr?: boolean;
  withReason?: boolean;
}

export const WORKTREE_MGMT_REASON_CODES: Record<string, ReasonMeta> = {
  // 前置类
  feature_disabled:        { i18nKey: "error.reason.feature_disabled", color: "error" },
  no_project_loaded:       { i18nKey: "error.reason.no_project_loaded", color: "error" },
  worktree_invalid:        { i18nKey: "error.reason.worktree_invalid", color: "error" },
  directory_missing:       { i18nKey: "error.reason.directory_missing", color: "error" },
  not_a_git_repo:          { i18nKey: "error.reason.not_a_git_repo", color: "error" },
  git_unavailable:         { i18nKey: "error.reason.git_unavailable", color: "error" },
  git_error:               { i18nKey: "error.reason.git_error", color: "error", withStderr: true },
  // body 类
  invalid_body:            { i18nKey: "error.reason.invalid_body", color: "error" },
  invalid_branch:          { i18nKey: "error.reason.invalid_branch", color: "error" },
  invalid_param:           { i18nKey: "error.reason.invalid_param", color: "error" },
  // 路径类
  path_unsafe:             { i18nKey: "error.reason.path_unsafe", color: "error" },
  // 业务类(ADD)
  path_exists_nonempty:    { i18nKey: "error.reason.path_exists_nonempty", color: "warning" },
  cannot_create_existing:  { i18nKey: "error.reason.cannot_create_existing", color: "warning" },
  // 2026-09-17: git reports `fatal: invalid reference: <ref>` when the start
  // point does not exist (plugin maps it here — git_worktree_add.py
  // `_map_add_stderr_to_reason`), and `worktree_not_in_repo` when the
  // post-create git-common-dir check fails. Both were missing from this
  // table, so they rendered as `unknown`.
  cannot_checkout_missing: { i18nKey: "error.reason.cannot_checkout_missing", color: "warning" },
  worktree_not_in_repo:    { i18nKey: "error.reason.worktree_not_in_repo", color: "error" },
  // 业务类(REMOVE/LOCK/UNLOCK)
  worktree_not_found:      { i18nKey: "error.reason.worktree_not_found", color: "warning" },
  cannot_remove_main:      { i18nKey: "error.reason.cannot_remove_main", color: "error" },
  worktree_in_use: { i18nKey: "error.reason.worktree_in_use", color: "warning" },
  worktree_locked:         { i18nKey: "error.reason.worktree_locked", color: "warning" },
  worktree_dirty:          { i18nKey: "error.reason.worktree_dirty", color: "warning" },
  already_locked:          { i18nKey: "error.reason.already_locked", color: "warning" },
  not_locked:              { i18nKey: "error.reason.not_locked", color: "warning" },
  // 网络/未知
  network:                 { i18nKey: "error.reason.network", color: "error" },
  unknown:                 { i18nKey: "error.reason.unknown", color: "error", withReason: true },
};

/** Allowed reason codes per endpoint (spec §4.1). */
export const ALLOWED_WORKTREE_REASONS: Record<WorktreeMgmtEndpoint, readonly string[]> = {
  add: [
    "feature_disabled", "no_project_loaded", "worktree_invalid",
    "directory_missing", "not_a_git_repo", "git_unavailable", "git_error",
    "invalid_body", "invalid_branch", "invalid_param", "path_unsafe",
    "path_exists_nonempty", "cannot_create_existing",
    "cannot_checkout_missing", "worktree_not_in_repo",
  ],
  remove: [
    "feature_disabled", "no_project_loaded", "worktree_invalid",
    "directory_missing", "not_a_git_repo", "git_unavailable", "git_error",
    "invalid_body", "path_unsafe",
    "worktree_not_found", "cannot_remove_main", "worktree_locked", "worktree_dirty", "worktree_in_use",
  ],
  lock: [
    "feature_disabled", "no_project_loaded", "worktree_invalid",
    "directory_missing", "not_a_git_repo", "git_unavailable", "git_error",
    "invalid_body", "path_unsafe",
    "worktree_not_found", "already_locked",
  ],
  unlock: [
    "feature_disabled", "no_project_loaded", "worktree_invalid",
    "directory_missing", "not_a_git_repo", "git_unavailable", "git_error",
    "invalid_body", "path_unsafe",
    "worktree_not_found", "not_locked",
  ],
  activate: [
    "feature_disabled", "no_project_loaded", "worktree_invalid",
    "directory_missing", "not_a_git_repo", "git_unavailable", "git_error",
    "invalid_body", "path_unsafe",
    "worktree_not_found",
  ],
};

/** Classify a reason string to a ReasonMeta.
 *  Returns `unknown` for null / undefined / unknown / endpoint-mismatched codes. */
export function classifyWorktreeReason(
  reason: string | null | undefined,
  endpoint: WorktreeMgmtEndpoint,
): ReasonMeta {
  if (reason === null || reason === undefined) {
    return WORKTREE_MGMT_REASON_CODES.unknown;
  }
  if (reason === "network") {
    return WORKTREE_MGMT_REASON_CODES.network;
  }
  if (!(ALLOWED_WORKTREE_REASONS[endpoint] as readonly string[]).includes(reason)) {
    return WORKTREE_MGMT_REASON_CODES.unknown;
  }
  return WORKTREE_MGMT_REASON_CODES[reason] ?? WORKTREE_MGMT_REASON_CODES.unknown;
}
