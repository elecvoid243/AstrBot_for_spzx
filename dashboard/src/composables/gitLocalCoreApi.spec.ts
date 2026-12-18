import { describe, expect, it, vi, beforeEach } from "vitest";
import { defineComponent, h, ref } from "vue";
import { mount } from "@vue/test-utils";

const { postMock, getMock } = vi.hoisted(() => ({
  postMock: vi.fn(),
  getMock: vi.fn(),
}));

vi.mock("@/api/v1", () => ({
  chatGitApi: { post: postMock, get: getMock },
}));

vi.mock("./useSpcodeSession", () => ({
  useSpcodeSession: () => ({
    umo: ref("umo-test"),
    directory: ref("D:/repo"),
  }),
}));

import { useSpcodeGitStage } from "./useSpcodeGitStage";
import { useSpcodeGitUnstage } from "./useSpcodeGitUnstage";
import { useSpcodeGitCommit } from "./useSpcodeGitCommit";
import { useSpcodeFileRestore } from "./useSpcodeFileRestore";
import { useSpcodeFileDiscardHunk } from "./useSpcodeFileDiscardHunk";
import { useSpcodeGitBranches } from "./useSpcodeGitBranches";

function withSetup<T>(fn: () => T): T {
  let result!: T;
  const Comp = defineComponent({
    setup() {
      result = fn();
      return () => h("div");
    },
  });
  mount(Comp);
  return result;
}

function stageEnvelope(unstaged: boolean) {
  return {
    data: {
      status: "ok",
      data: {
        success: true,
        staged: !unstaged,
        unstaged,
        files: ["a.txt"],
        staged_count: 1,
        directory: "D:/repo",
        umo: "umo-test",
        worktree: "D:/repo",
        reason: null,
        stderr: "",
        elapsed_ms: 1,
      },
    },
  };
}

function branchEnvelope(extra: Record<string, unknown>) {
  return {
    data: {
      status: "ok",
      data: {
        success: true,
        directory: "D:/repo",
        umo: "umo-test",
        branches: [
          {
            name: "main",
            sha: "a",
            upstream: "",
            upstream_track: "",
            current: true,
            remote: false,
          },
        ],
        total: 1,
        current: "main",
        detached: false,
        reason: null,
        stderr: "",
        elapsed_ms: 1,
        ...extra,
      },
    },
  };
}

describe("local Git write composables call core endpoints", () => {
  beforeEach(() => {
    postMock.mockReset();
    getMock.mockReset();
  });

  it("stages, unstages and commits through core chat endpoints", async () => {
    postMock.mockResolvedValueOnce(stageEnvelope(false));
    const stage = useSpcodeGitStage();
    expect(
      await stage.stage({ files: ["a.txt"], worktree: "D:/repo", umo: "umo-test" }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-stage");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      files: ["a.txt"],
      worktree: "D:/repo",
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce(stageEnvelope(true));
    const unstage = useSpcodeGitUnstage();
    expect(
      await unstage.unstage({ all: true, worktree: "D:/repo", umo: "umo-test" }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-unstage");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      all: true,
      worktree: "D:/repo",
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          committed: true,
          sha: "b".repeat(40),
          files: ["a.txt"],
          committed_count: 1,
          staged_count: 0,
          directory: "D:/repo",
          umo: "umo-test",
          worktree: "D:/repo",
          reason: null,
          stderr: "",
          elapsed_ms: 1,
        },
      },
    });
    const commit = useSpcodeGitCommit();
    expect(
      await commit.commit({
        message: "feat: core",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-commit");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      message: "feat: core",
      worktree: "D:/repo",
      umo: "umo-test",
    });
  });

  it("restores files and discards hunks through core chat endpoints", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          restored: true,
          directory: "D:/repo",
          umo: "umo-test",
          worktree: "D:/repo",
          file: "a.txt",
          scope: "unstaged",
          elapsed_ms: 1,
          stderr: "",
          reason: null,
        },
      },
    });
    const restore = useSpcodeFileRestore();
    expect(
      await restore.restore({ file: "a.txt", worktree: "D:/repo", umo: "umo-test" }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/file-restore");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      file: "a.txt",
      worktree: "D:/repo",
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          discarded: true,
          directory: "D:/repo",
          umo: "umo-test",
          worktree: "D:/repo",
          file: "a.txt",
          scope: "staged",
          hunks_reverted: 1,
          patch_sha256: "0123456789abcdef",
          elapsed_ms: 1,
          stderr: "",
          reason: null,
        },
      },
    });
    const discard = useSpcodeFileDiscardHunk();
    expect(
      await discard.discard({
        file: "a.txt",
        hunkIndex: 0,
        patchText: "diff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n-a\n+b\n",
        scope: "staged",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/file-discard-hunk");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      file: "a.txt",
      patch_text: "diff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n-a\n+b\n",
      scope: "staged",
      worktree: "D:/repo",
      umo: "umo-test",
    });
  });

  it("creates, switches and deletes branches through core chat endpoints", async () => {
    const branches = withSetup(() => useSpcodeGitBranches());

    postMock.mockResolvedValueOnce(
      branchEnvelope({ switched: true, name: "feat/x", previous: "main" }),
    );
    await branches.switch({ name: "feat/x" });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-branch-switch");
    expect(postMock.mock.calls.at(-1)?.[1]).toMatchObject({
      name: "feat/x",
      force: false,
      detach: false,
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce(
      branchEnvelope({ created: true, name: "feat/new", start_point: "HEAD" }),
    );
    await branches.create({ name: "feat/new" });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-branch-create");
    expect(postMock.mock.calls.at(-1)?.[1]).toMatchObject({
      name: "feat/new",
      start_point: "HEAD",
      force: false,
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce(
      branchEnvelope({ deleted: true, name: "feat/old", was_current: false }),
    );
    await branches.delete({ name: "feat/old" });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-branch-delete");
    expect(postMock.mock.calls.at(-1)?.[1]).toMatchObject({
      name: "feat/old",
      force: false,
      umo: "umo-test",
    });
    branches.dispose();
  });
});
