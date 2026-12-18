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

import { useSpcodeGitMerge } from "./useSpcodeGitMerge";
import { useSpcodeGitRevert } from "./useSpcodeGitRevert";
import { useSpcodeGitReset } from "./useSpcodeGitReset";
import { useSpcodeGitSquash } from "./useSpcodeGitSquash";
import { useSpcodeGitConflict } from "./useSpcodeGitConflict";
import { useSpcodeGitStash } from "./useSpcodeGitStash";
import { useSpcodeGitTag } from "./useSpcodeGitTag";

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

function ok(data: Record<string, unknown> = {}) {
  return { status: 200, data: { status: "ok", data }, headers: {} };
}

describe("Git history composables call core endpoints", () => {
  beforeEach(() => {
    postMock.mockReset();
    getMock.mockReset();
  });

  it("calls core merge, cherry-pick, revert, reset, squash and tag routes", async () => {
    const mergeApi = withSetup(() => useSpcodeGitMerge());
    postMock.mockResolvedValueOnce(
      ok({ merged: true, source: "f/x", reason: null }),
    );
    expect(await mergeApi.merge({ source: "f/x", noFf: true })).toMatchObject({
      ok: true,
    });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-merge");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      umo: "umo-test",
      source: "f/x",
      no_ff: true,
      ff_only: false,
      squash: false,
    });

    postMock.mockResolvedValueOnce(
      ok({ picked: true, ref: "abc123", reason: null }),
    );
    expect(await mergeApi.cherryPick({ ref: "abc123" })).toMatchObject({
      ok: true,
    });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-cherry-pick");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      umo: "umo-test",
      ref: "abc123",
    });

    const revertApi = withSetup(() => useSpcodeGitRevert());
    postMock.mockResolvedValueOnce(
      ok({ reverted: true, ref: "abc123", reason: null }),
    );
    expect(
      await revertApi.revert({
        ref: "abc123",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-revert");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      ref: "abc123",
      no_edit: true,
      worktree: "D:/repo",
      umo: "umo-test",
    });

    const resetApi = withSetup(() => useSpcodeGitReset());
    postMock.mockResolvedValueOnce(
      ok({ reset: true, ref: "abc123", mode: "hard", reason: null }),
    );
    expect(
      await resetApi.reset({
        ref: "abc123",
        mode: "hard",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-reset");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      ref: "abc123",
      mode: "hard",
      worktree: "D:/repo",
      umo: "umo-test",
    });

    const squashApi = withSetup(() => useSpcodeGitSquash());
    postMock.mockResolvedValueOnce(
      ok({ squashed: true, new_sha: "b".repeat(40), reason: null }),
    );
    expect(
      await squashApi.squash({
        shas: ["a".repeat(40), "b".repeat(40)],
        message: "squashed",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-squash");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      commits: ["a".repeat(40), "b".repeat(40)],
      message: "squashed",
      worktree: "D:/repo",
      umo: "umo-test",
    });

    const tagApi = withSetup(() => useSpcodeGitTag());
    postMock.mockResolvedValueOnce(
      ok({ created: true, tag: "v1.0.0", rev: "HEAD", reason: null }),
    );
    expect(
      await tagApi.createTag({
        tag: "v1.0.0",
        worktree: "D:/repo",
        umo: "umo-test",
      }),
    ).toMatchObject({ ok: true });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-tag-create");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      tag: "v1.0.0",
      worktree: "D:/repo",
      umo: "umo-test",
    });
    mergeApi.dispose();
    revertApi.dispose();
    resetApi.dispose();
    squashApi.dispose();
    tagApi.dispose();
  });

  it("calls core conflict and stash routes", async () => {
    getMock.mockResolvedValue(
      ok({
        in_conflict: false,
        operation: null,
        operation_ref: null,
        operation_subject: null,
        conflicted_files: [],
        resolved_files: [],
        total_conflicted: 0,
        total_resolved: 0,
        all_resolved: true,
        reason: null,
      }),
    );
    const conflictApi = withSetup(() =>
      useSpcodeGitConflict(ref("D:/repo")),
    );
    await conflictApi.refresh();
    expect(getMock.mock.calls.at(-1)?.[0]).toBe("chat/git-conflict-status");
    expect(getMock.mock.calls.at(-1)?.[1]?.params).toEqual({
      umo: "umo-test",
      worktree: "D:/repo",
    });

    postMock.mockResolvedValueOnce(
      ok({ resolved: true, file: "a.txt", reason: null }),
    );
    await conflictApi.resolve({ mode: "whole", file: "a.txt", resolution: "ours" });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-conflict-resolve");

    postMock.mockResolvedValueOnce(
      ok({ continued: true, operation: "merge", reason: null }),
    );
    await conflictApi.continueOp("merge message");
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-conflict-continue");

    postMock.mockResolvedValueOnce(
      ok({ aborted: true, operation: "merge", reason: null }),
    );
    await conflictApi.abort();
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-conflict-abort");
    conflictApi.dispose();

    getMock.mockResolvedValue(
      ok({
        count: 0,
        truncated: false,
        max_stashes: 50,
        stashes: [],
        reason: null,
      }),
    );
    const stashApi = withSetup(() => useSpcodeGitStash(ref("D:/repo")));
    await stashApi.refreshList();
    expect(getMock.mock.calls.at(-1)?.[0]).toBe("chat/git-stash");

    postMock.mockResolvedValueOnce(
      ok({ stashed: true, ref: "stash@{0}", files: [], reason: null }),
    );
    await stashApi.stash({ message: "wip", worktree: "D:/repo", umo: "umo-test" });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-stash");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      message: "wip",
      worktree: "D:/repo",
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce(
      ok({ popped: true, ref: "stash@{0}", files: [], reason: null }),
    );
    await stashApi.pop({
      index: 0,
      ref: "stash@{0}",
      worktree: "D:/repo",
      umo: "umo-test",
    });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-stash-pop");
    expect(postMock.mock.calls.at(-1)?.[1]).toEqual({
      index: 0,
      worktree: "D:/repo",
      umo: "umo-test",
    });

    postMock.mockResolvedValueOnce(
      ok({ dropped: true, ref: "stash@{0}", reason: null }),
    );
    await stashApi.drop({
      index: 0,
      ref: "stash@{0}",
      worktree: "D:/repo",
      umo: "umo-test",
    });
    expect(postMock.mock.calls.at(-1)?.[0]).toBe("chat/git-stash-drop");
    stashApi.dispose();
  });
});
