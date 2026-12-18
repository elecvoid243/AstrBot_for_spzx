// Author: elecvoid243 @ 2026-08-12
// API doc: astrbot_plugin_spcode_toolkit docs/api/webapi-git-pull-push-remote-api.md
import { describe, it, expect, vi, beforeEach } from "vitest";
import { defineComponent, h } from "vue";
import { mount } from "@vue/test-utils";

vi.mock("../useSpcodeProjectStatus", () => ({
  useSpcodeProjectStatus: () => ({
    status: { value: { umo: "umo-test", directory: "D:/repo", loaded: true } },
    refresh: vi.fn(),
  }),
}));

const mockPost = vi.fn();
const mockGet = vi.fn();
const mockPluginPost = vi.fn();
vi.mock("@/api/v1", () => ({
  chatGitApi: {
    post: (...args: unknown[]) => mockPost(...args),
    get: (...args: unknown[]) => mockGet(...args),
  },
  pluginExtensionApi: {
    post: (...args: unknown[]) => mockPluginPost(...args),
    get: (...args: unknown[]) => mockGet(...args),
  },
}));

import { useSpcodeGitRemoteSync } from "../useSpcodeGitRemoteSync";

function withSetup<T>(fn: () => T): T {
  let result: T;
  const Comp = defineComponent({
    setup() {
      result = fn();
      return () => h("div");
    },
  });
  mount(Comp);
  return result!;
}

describe("useSpcodeGitRemoteSync", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockGet.mockReset();
    mockPluginPost.mockReset();
  });

  it("pull() posts snake_case body and parses an updated pull", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          pulled: true,
          updated: true,
          mode: "rebase",
          remote: "origin",
          branch: "main",
          after_sha: "abc1234",
          files_touched: ["a.ts"],
          upstream: "origin/main",
          reason: null,
          stderr: "",
          elapsed_ms: 5,
        },
      },
    });
    const { pull, isPulling } = withSetup(() => useSpcodeGitRemoteSync());
    const p = pull({ rebase: true, worktree: "D:/repo" });
    expect(isPulling.value).toBe(true);
    const r = await p;
    expect(isPulling.value).toBe(false);
    expect(r).toMatchObject({ ok: true, updated: true, mode: "rebase" });
    const [endpoint, body] = mockPost.mock.calls[0];
    expect(endpoint).toBe("chat/git-pull");
    expect(mockPluginPost).not.toHaveBeenCalled();
    expect(body).toMatchObject({
      umo: "umo-test",
      worktree: "D:/repo",
      ff_only: false,
      rebase: true,
    });
    expect(body).not.toHaveProperty("remote");
  });

  it("pull() surfaces conflicts with conflicted files", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: false,
          reason: "merge_conflict",
          conflicted_files: [{ path: "a.ts", status: "UU" }],
          stderr: "CONFLICT",
          elapsed_ms: 5,
        },
      },
    });
    const { pull } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await pull({});
    expect(r.ok).toBe(false);
    if (!r.ok) {
      expect(r.reason).toBe("merge_conflict");
      expect(r.conflict).toBe(true);
      expect(r.conflictedFiles).toEqual(["a.ts"]);
    }
  });

  it("push() posts to the core git-push and parses set_upstream success", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          pushed: true,
          set_upstream: true,
          remote: "origin",
          branch: "main",
          remote_branch: "origin/main",
          upstream: "origin/main",
          reason: null,
          stderr: "",
          elapsed_ms: 5,
        },
      },
    });
    const { push, isPushing } = withSetup(() => useSpcodeGitRemoteSync());
    const p = push({});
    expect(isPushing.value).toBe(true);
    const r = await p;
    expect(isPushing.value).toBe(false);
    expect(r).toMatchObject({ ok: true, pushed: true, setUpstream: true });
    const [endpoint, body] = mockPost.mock.calls[0];
    expect(endpoint).toBe("chat/git-push");
    expect(mockPluginPost).not.toHaveBeenCalled();
    expect(body).toEqual({ umo: "umo-test" });
  });

  it("setRemoteUrl() posts url + remote and parses action", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          configured: true,
          action: "added",
          remote: "origin",
          url: "https://example.com/o/r.git",
          remotes: ["origin"],
          reason: null,
          stderr: "",
          elapsed_ms: 5,
        },
      },
    });
    const { setRemoteUrl } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await setRemoteUrl({ url: "https://example.com/o/r.git" });
    expect(r).toMatchObject({
      ok: true,
      action: "added",
      remotes: ["origin"],
    });
    const [endpoint, body] = mockPost.mock.calls[0];
    expect(endpoint).toBe("chat/git-remote-set-url");
    expect(mockPluginPost).not.toHaveBeenCalled();
    expect(body).toMatchObject({
      umo: "umo-test",
      url: "https://example.com/o/r.git",
      remote: "origin",
    });
  });

  it("maps network errors to reason network", async () => {
    mockPost.mockRejectedValueOnce({
      code: "ERR_NETWORK",
      message: "Network Error",
    });
    const { push } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await push({});
    expect(r).toMatchObject({ ok: false, reason: "network" });
  });

  it("listRemotes() GETs chat/git-remotes and parses name + url", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          reason: null,
          remotes: [
            { name: "origin", url: "https://example.com/o/r.git" },
            { name: "upstream", url: "git@github.com:org/up.git" },
          ],
          total: 2,
          elapsed_ms: 3,
        },
      },
    });
    const { listRemotes } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await listRemotes();
    expect(r).toMatchObject({
      ok: true,
      remotes: [
        { name: "origin", url: "https://example.com/o/r.git" },
        { name: "upstream", url: "git@github.com:org/up.git" },
      ],
    });
    const [endpoint, config] = mockGet.mock.calls[0];
    expect(endpoint).toBe("chat/git-remotes");
    expect(config).toMatchObject({ params: { umo: "umo-test" } });
  });

  it("removeRemote() POSTs the core git-remote-remove and parses result", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          removed: true,
          remote: "upstream",
          remotes: ["origin"],
          reason: null,
          elapsed_ms: 4,
        },
      },
    });
    const { removeRemote } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await removeRemote("upstream");
    expect(r).toMatchObject({ ok: true, remote: "upstream", remotes: ["origin"] });
    const [endpoint, body] = mockPost.mock.calls[0];
    expect(endpoint).toBe("chat/git-remote-remove");
    expect(mockPluginPost).not.toHaveBeenCalled();
    expect(body).toEqual({ umo: "umo-test", remote: "upstream" });
  });

  it("removeRemote() maps remote_not_found failure", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: false,
          reason: "remote_not_found",
          removed: false,
          stderr: "No such remote",
          elapsed_ms: 2,
        },
      },
    });
    const { removeRemote } = withSetup(() => useSpcodeGitRemoteSync());
    const r = await removeRemote("nope");
    expect(r).toMatchObject({ ok: false, reason: "remote_not_found" });
  });

  it("returns aborted after dispose()", async () => {
    const api = withSetup(() => useSpcodeGitRemoteSync());
    api.dispose();
    const r = await api.pull({});
    expect(r).toMatchObject({ ok: false, reason: "aborted" });
    expect(mockPost).not.toHaveBeenCalled();
  });
});
