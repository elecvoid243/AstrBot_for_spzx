// Author: elecvoid243
// Date: 2026-07-18
// Vue composable wrapping the core workspace/host rename endpoints
// backing the file-browser editor toolbar. Lifecycle mirrors
// useSpcodeFileWrite.

import { ref, toValue, type MaybeRef } from "vue";
import { workspaceFileApi } from "@/api/v1";
import { useSpcodeSession } from "@/composables/useSpcodeSession";

export type FileRenameResult =
  | { ok: true; path?: string; newPath?: string }
  | { ok: false; reason: string };

export interface UseSpcodeFileRename {
  isRenaming: import("vue").Ref<boolean>;
  rename: (params: {
    path: string;
    newName: string;
    host?: boolean;
  }) => Promise<FileRenameResult>;
  dispose: () => void;
}

export function useSpcodeFileRename(
  worktreeRef: MaybeRef<string | null> = null,
): UseSpcodeFileRename {
  const session = useSpcodeSession({ requireScoped: true });
  const isRenaming = ref(false);
  let ctrl: AbortController | null = null;
  let isMounted = true;

  async function rename(params: {
    path: string;
    newName: string;
    host?: boolean;
  }): Promise<FileRenameResult> {
    if (!isMounted) return { ok: false, reason: "aborted" };
    ctrl?.abort();
    ctrl = new AbortController();
    isRenaming.value = true;
    try {
      const resp = await workspaceFileApi.post<unknown>(
        params.host ? "chat/host-file-manage" : "chat/file-rename",
        {
          path: params.path,
          ...(params.host ? { operation: "rename" } : {}),
          new_name: params.newName,
          umo: session.umo.value ?? undefined,
          ...(params.host
            ? {}
            : { worktree: toValue(worktreeRef) ?? undefined }),
        },
        { signal: ctrl.signal },
      );
      if (!isMounted) return { ok: false, reason: "aborted" };
      const payload = resp.data as {
        status?: string;
        data?: {
          renamed?: boolean;
          deleted?: boolean;
          path?: string;
          new_path?: string;
          reason?: string | null;
        };
      };
      const data = payload?.data;
      if (data?.renamed !== true || (params.host && !data.path)) {
        return {
          ok: false,
          reason:
            data?.reason ||
            (payload?.status === "error" ? "unavailable" : "unknown"),
        };
      }
      return { ok: true, path: data.path, newPath: data.new_path };
    } catch (err) {
      if (!isMounted) return { ok: false, reason: "aborted" };
      const e = err as {
        name?: string;
        code?: string;
        message?: string;
        response?: { status?: number };
      };
      if (e?.name === "CanceledError") return { ok: false, reason: "aborted" };
      if (e?.response?.status === 403)
        return { ok: false, reason: "permission_denied" };
      if (e?.code === "ERR_NETWORK" || /network/i.test(e?.message ?? "")) {
        return { ok: false, reason: "network" };
      }
      return { ok: false, reason: "unknown" };
    } finally {
      if (isMounted) isRenaming.value = false;
    }
  }

  function dispose(): void {
    isMounted = false;
    ctrl?.abort();
    ctrl = null;
  }

  return { isRenaming, rename, dispose };
}
