import { describe, expect, it, vi } from "vitest";
import { ref } from "vue";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("@/api/v1", () => ({ workspaceFileApi: { post } }));
vi.mock("./useSpcodeSession", () => ({
  useSpcodeSession: () => ({ umo: ref("session") }),
}));
import { useSpcodeFileRename } from "./useSpcodeFileRename";
import { useSpcodeFileRemove } from "./useSpcodeFileRemove";

describe("explicit manual file management", () => {
  it("routes host management to the admin endpoint", async () => {
    const rename = useSpcodeFileRename("G:/A");
    post.mockResolvedValueOnce({
      data: {
        data: { renamed: true, path: "C:/outside.txt", new_path: "C:/new.txt" },
      },
    });
    expect(
      await rename.rename({
        path: "C:/outside.txt",
        newName: "new.txt",
        host: true,
      }),
    ).toEqual({ ok: true, path: "C:/outside.txt", newPath: "C:/new.txt" });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/host-file-manage",
      {
        path: "C:/outside.txt",
        operation: "rename",
        new_name: "new.txt",
        umo: "session",
      },
    ]);
    rename.dispose();
  });
  it("uses the core workspace rename contract", async () => {
    const rename = useSpcodeFileRename("G:/A");
    post.mockResolvedValueOnce({
      data: { data: { renamed: true, path: "src/old.txt", new_path: "src/new.txt" } },
    });
    await rename.rename({ path: "src/old.txt", newName: "new.txt" });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/file-rename",
      {
        path: "src/old.txt",
        new_name: "new.txt",
        umo: "session",
        worktree: "G:/A",
      },
    ]);
    rename.dispose();
  });
  it("routes workspace removal to the core endpoint", async () => {
    const remove = useSpcodeFileRemove("G:/A");
    post.mockResolvedValueOnce({ data: { data: { deleted: true, path: "a.txt" } } });
    expect(await remove.remove({ path: "a.txt" })).toEqual({
      ok: true,
      path: "a.txt",
    });
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/file-remove",
      { path: "a.txt", umo: "session", worktree: "G:/A" },
    ]);
    remove.dispose();
  });
  it("never treats an empty or unavailable response as deletion success", async () => {
    const remove = useSpcodeFileRemove();
    for (const payload of [
      {},
      { status: "error" },
      { data: { deleted: false, reason: "permission_denied" } },
    ]) {
      post.mockResolvedValueOnce({ data: payload });
      expect(
        (await remove.remove({ path: "C:/outside.txt", host: true })).ok,
      ).toBe(false);
    }
    remove.dispose();
  });
  it("requires a host target as well as an explicit success marker", async () => {
    const remove = useSpcodeFileRemove();
    post.mockResolvedValueOnce({ data: { data: { deleted: true } } });
    expect(
      (await remove.remove({ path: "C:/outside.txt", host: true })).ok,
    ).toBe(false);
    post.mockResolvedValueOnce({
      data: { data: { deleted: true, path: "C:/outside.txt" } },
    });
    expect(
      (await remove.remove({ path: "C:/outside.txt", host: true })).ok,
    ).toBe(true);
    remove.dispose();
  });
});
