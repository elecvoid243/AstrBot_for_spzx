import { isAxiosError } from "axios";
import {
  accountSessionRevision,
  assertCurrentAccount,
} from "@/utils/accountSession";
import { pluginExtensionApi } from "@/api/v1";

export class ProjectLoadError extends Error {
  constructor(
    public reason: string,
    public data: { substep_messages: string[] },
    public serverMessage?: string,
  ) {
    super(serverMessage || `Codegraph operation failed: ${reason}`);
    this.name = "ProjectLoadError";
  }
}

/** Shared POST with timeout/abort plumbing; returns the flattened data dict. */
async function postSilent(
  path: string,
  body: Record<string, unknown>,
  timeoutMs: number,
): Promise<Record<string, unknown>> {
  const revision = accountSessionRevision.value;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await pluginExtensionApi.post(path, body, {
      signal: controller.signal,
    });
    assertCurrentAccount(revision);
    return ((res.data as { data?: Record<string, unknown> })?.data ??
      {}) as Record<string, unknown>;
  } catch (err) {
    const aborted =
      controller.signal.aborted ||
      (err as { name?: string })?.name === "AbortError";
    const message = isAxiosError(err) ? err.response?.data?.message : undefined;
    throw new ProjectLoadError(
      aborted ? "network_timeout" : "unknown",
      {
        substep_messages: [String((err as Error)?.message ?? err)],
      },
      typeof message === "string" ? message : undefined,
    );
  } finally {
    clearTimeout(timer);
  }
}

/** Throw ProjectLoadError when the envelope reports failure. */
function raiseOnFailure(raw: Record<string, unknown>): void {
  if (raw.success) return;
  throw new ProjectLoadError(String(raw.reason ?? "unknown"), {
    substep_messages: (raw.substep_messages as string[]) ?? [],
  });
}

export function useSpcodeSilentOps() {
  async function silentCodegraphSet(
    umo: string,
    directory: string,
  ): Promise<void> {
    const raw = await postSilent(
      "spcode/codegraph-set",
      { umo, directory },
      200_000, // MCP restart timeout is 180 s on the backend
    );
    raiseOnFailure(raw);
  }

  /** Silent codegraph init/update. Throws ProjectLoadError on failure. */
  async function silentCodegraphInit(
    umo: string,
    directory: string,
  ): Promise<void> {
    const raw = await postSilent(
      "spcode/codegraph-init",
      { umo, directory },
      600_000, // init 300 s + --force retry 180 s + margin
    );
    raiseOnFailure(raw);
  }

  return {
    silentCodegraphSet,
    silentCodegraphInit,
  };
}
