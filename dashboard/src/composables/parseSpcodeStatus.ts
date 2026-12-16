/**
 * Shared types and constants for the spcode "currently loaded project"
 * chip state.
 *
 * Author: elecvoid243
 */

import type { ChatWorkspace } from "@/api/v1";

export interface SpcodeProjectStatus {
  gitStatus?: ChatWorkspace["git_status"];
  loaded: boolean;
  cwd?: string | null;
  activeWorktree?: string | null;
  project?: ChatWorkspace["project"];
  unavailable?: ChatWorkspace["unavailable"];
  runningCwd?: string | null;
  directory: string | null;
  loadedAt: number | null;
  /** The umo the status was reported for; may be null when nothing is loaded. */
  umo: string | null;
  /** Total number of umos with a project loaded, across all sessions. */
  allLoadedCount: number;
  /** Local timestamp of the last successful refresh (ms). */
  fetchedAt: number | null;
  /** Whether the project's AGENTS.md is currently injected into the
   * system prompt (2026-11-07). */
  agentsMd: boolean;
}

export const EMPTY_STATUS: SpcodeProjectStatus = {
  loaded: false,
  directory: null,
  loadedAt: null,
  umo: null,
  allLoadedCount: 0,
  fetchedAt: null,
  agentsMd: false,
};
