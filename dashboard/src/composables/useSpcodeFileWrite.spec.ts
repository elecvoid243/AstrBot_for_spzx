import { describe, expect, it, vi } from "vitest";
import { ref } from "vue";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("@/api/v1", () => ({ workspaceFileApi: { post } }));
vi.mock("./useSpcodeSession", () => ({
  useSpcodeSession: () => ({ umo: ref("session") }),
}));
import { useSpcodeFileWrite } from "./useSpcodeFileWrite";

describe("manual file saves", () => {
  it("keeps host revision writes separate from workspace parameters", async () => {
    post.mockResolvedValue({
      data: { data: { saved: true, revision: "next" } },
    });
    const writer = useSpcodeFileWrite("G:/project");
    expect(
      await writer.save({
        path: "C:/outside.txt",
        content: "draft",
        baseRevision: "base",
        host: true,
      }),
    ).toEqual({ ok: true, revision: "next" });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/host-file-write",
      {
        path: "C:/outside.txt",
        content: "draft",
        umo: "session",
        base_revision: "base",
      },
    ]);
    await writer.save({ path: "inside.txt", content: "legacy" });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/file-write",
      {
        path: "inside.txt",
        content: "legacy",
        umo: "session",
        worktree: "G:/project",
      },
    ]);
    await writer.save({
      path: "G:/project/inside.txt",
      content: "edited",
      baseRevision: "rev",
      encoding: "gbk",
      newline: "\r\n",
    });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/file-write",
      {
        path: "G:/project/inside.txt",
        content: "edited",
        umo: "session",
        worktree: "G:/project",
        base_revision: "rev",
        encoding: "gbk",
        newline: "\r\n",
      },
    ]);
    writer.dispose();
  });

  it("requires explicit success and preserves conflict revisions", async () => {
    const writer = useSpcodeFileWrite();
    post.mockResolvedValueOnce({ data: { status: "error" } });
    expect(await writer.save({ path: "x", content: "draft" })).toEqual({
      ok: false,
      reason: "unknown",
      revision: undefined,
    });
    post.mockResolvedValueOnce({
      data: {
        data: { saved: false, reason: "conflict", revision: "new-disk" },
      },
    });
    expect(
      await writer.save({
        path: "C:/x",
        content: "draft",
        baseRevision: "old",
        host: true,
      }),
    ).toEqual({ ok: false, reason: "conflict", revision: "new-disk" });
    writer.dispose();
  });

  it("maps forbidden host writes to permission_denied", async () => {
    const writer = useSpcodeFileWrite();
    post.mockRejectedValueOnce({ response: { status: 403 } });
    expect(
      await writer.save({
        path: "C:/x",
        content: "draft",
        baseRevision: "old",
        host: true,
      }),
    ).toEqual({ ok: false, reason: "permission_denied" });
    writer.dispose();
  });

  it("ignores a late response even when transport cancellation is ineffective", async () => {
    let finish!: (value: unknown) => void;
    post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const writer = useSpcodeFileWrite();
    const old = writer.save({
      path: "C:/old",
      content: "old",
      baseRevision: "old",
      host: true,
    });
    post.mockResolvedValueOnce({
      data: { data: { saved: true, revision: "new" } },
    });
    expect(
      (
        await writer.save({
          path: "C:/new",
          content: "new",
          baseRevision: "base",
          host: true,
        })
      ).ok,
    ).toBe(true);
    finish({ data: { data: { saved: true, revision: "late" } } });
    expect(await old).toEqual({ ok: false, reason: "aborted" });
    writer.dispose();
  });
});
