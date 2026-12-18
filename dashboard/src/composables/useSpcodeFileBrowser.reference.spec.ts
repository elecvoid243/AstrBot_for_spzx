import { describe, expect, it, vi } from "vitest";
import { effectScope, nextTick, ref } from "vue";
import { useSpcodeFileBrowser } from "./useSpcodeFileBrowser";

const get = vi.hoisted(() => vi.fn());
vi.mock("@/api/v1", () => ({ workspaceFileApi: { get } }));

describe("file navigation request lifecycle", () => {
  it("reports a generic failure for an HTTP 200 error envelope", async () => {
    get.mockResolvedValue({ data: { status: "error", message: "route missing", data: {} } });
    const scope = effectScope();
    const browser = scope.run(() => useSpcodeFileBrowser(ref("G:/a.py"), true))!;
    await vi.waitFor(() => expect(browser.state.value).toEqual({
      kind: "error", reason: "unknown", previousSnapshot: undefined,
    }));
    browser.dispose();
    scope.stop();
  });
  it("sends owned session and worktree routing to the core file endpoint", async () => {
    get.mockResolvedValue({
      data: { status: "ok", data: { type: "file", path: "src/a.py", name: "a.py", content: "x" } },
    });
    const scope = effectScope();
    const browser = scope.run(() =>
      useSpcodeFileBrowser(
        ref("src/a.py"),
        false,
        0,
        ref("F:/repo"),
        ref("webchat:FriendMessage:webchat!owner!sid"),
      ),
    )!;
    await vi.waitFor(() => expect(browser.state.value.kind).toBe("file"));
    expect(get).toHaveBeenLastCalledWith(
      "chat/file-browser",
      expect.objectContaining({
        params: {
          path: "src/a.py",
          umo: "webchat:FriendMessage:webchat!owner!sid",
          worktree: "F:/repo",
        },
      }),
    );
    browser.dispose();
    scope.stop();
  });
  it("ignores late replies, clears old contents and reopens the same current disk target", async () => {
    const replies: Array<(value: unknown) => void> = [];
    get.mockImplementation(
      () => new Promise((resolve) => replies.push(resolve)),
    );
    const path = ref("G:/first.py");
    const request = ref(1);
    const scope = effectScope();
    const browser = scope.run(() => useSpcodeFileBrowser(path, true, request))!;
    path.value = "G:/second.py";
    request.value++;
    await nextTick();
    const response = (path: string, content: string) => ({
      data: { data: { type: "file", path, name: path, content } },
    });
    replies[1](response(path.value, "second"));
    await vi.waitFor(() => expect(browser.state.value.kind).toBe("file"));
    replies[0](response("G:/first.py", "wrong"));
    await nextTick();
    expect(browser.state.value).toMatchObject({
      kind: "file",
      snapshot: { content: "second" },
    });
    request.value++;
    await nextTick();
    expect(browser.state.value.kind).toBe("loading");
    expect(get).toHaveBeenLastCalledWith(
      "chat/file-browser",
      expect.objectContaining({
        params: { path: "G:/second.py", scope: "host" },
      }),
    );
    browser.dispose();
    replies[2](response(path.value, "after disposal"));
    await nextTick();
    expect(browser.state.value.kind).toBe("loading");
    scope.stop();
  });
});
