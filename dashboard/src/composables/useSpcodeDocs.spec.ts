import { describe, expect, it, vi } from "vitest";
import { ref } from "vue";

const { post, patch, del } = vi.hoisted(() => ({
  post: vi.fn(),
  patch: vi.fn(),
  del: vi.fn(),
}));
vi.mock("@/api/v1", () => ({
  workspaceFileApi: { post, patch, delete: del },
}));
vi.mock("./useSpcodeSession", () => ({
  useSpcodeSession: () => ({ umo: ref("session") }),
}));
import { useSpcodeDocs } from "./useSpcodeDocs";

describe("core docs CRUD", () => {
  it("creates, renames and deletes documents through /chat/docs", async () => {
    post.mockResolvedValueOnce({ data: { data: { saved: true, created: true } } });
    patch.mockResolvedValueOnce({ data: { data: { renamed: true } } });
    del.mockResolvedValueOnce({ data: { data: { deleted: true } } });
    const docs = useSpcodeDocs(ref("G:/A"));
    expect(await docs.save({ path: "docs/a.md", content: "# A" })).toEqual({
      ok: true,
    });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/docs",
      {
        path: "docs/a.md",
        content: "# A",
        umo: "session",
        worktree: "G:/A",
      },
    ]);
    expect(
      await docs.rename({ path: "docs/a.md", newPath: "docs/b.md" }),
    ).toEqual({ ok: true });
    expect(patch.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/docs",
      {
        path: "docs/a.md",
        new_path: "docs/b.md",
        umo: "session",
        worktree: "G:/A",
      },
    ]);
    expect(await docs.remove("docs/b.md")).toEqual({ ok: true });
    expect(del.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/docs",
      {
        path: "docs/b.md",
        umo: "session",
        worktree: "G:/A",
      },
    ]);
    docs.dispose();
  });

  it("surfaces backend failure reasons and forbidden access", async () => {
    post.mockResolvedValueOnce({
      data: { data: { saved: false, reason: "invalid_param" } },
    });
    const docs = useSpcodeDocs();
    expect(await docs.save({ path: "a.txt", content: "x" })).toEqual({
      ok: false,
      reason: "invalid_param",
      stderr: undefined,
    });
    post.mockRejectedValueOnce({ response: { status: 403 } });
    expect(await docs.save({ path: "a.md", content: "x" })).toEqual({
      ok: false,
      reason: "permission_denied",
    });
    docs.dispose();
  });
});
