import { beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn());
vi.mock("@/api/v1", () => ({ workspaceFileApi: { post } }));

import { useSpcodeFileSearch } from "../useSpcodeFileSearch";

describe("file search core API", () => {
  beforeEach(() => {
    post.mockReset();
    localStorage.clear();
    useSpcodeFileSearch().close();
  });

  it("posts content searches to the core workspace endpoint", async () => {
    post.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          reason: null,
          elapsed_ms: 5,
          results: [{ path: "src/a.py", line: 2, column: 1, snippet: "needle" }],
          truncated: false,
        },
      },
    });
    const search = useSpcodeFileSearch();
    search.setMode("content");
    await search.search({
      umo: "webchat:FriendMessage:webchat!owner!sid",
      worktree: "F:/repo",
      pattern: "needle",
      pathFilter: "src",
      globFilter: "*.py",
      caseSensitive: true,
      regex: false,
      maxResults: 10,
      contextChars: 60,
    });
    expect(post).toHaveBeenCalledWith(
      "chat/file-search",
      expect.objectContaining({
        umo: "webchat:FriendMessage:webchat!owner!sid",
        worktree: "F:/repo",
        pattern: "needle",
        path_filter: "src",
        glob_filter: "*.py",
        case_sensitive: true,
        max_results: 10,
      }),
      expect.any(Object),
    );
    expect(search.state.value).toMatchObject({
      kind: "ok",
      query: "needle",
      results: [{ mode: "content", path: "src/a.py", line: 2 }],
    });
  });

  it("posts filename searches to the core workspace endpoint", async () => {
    post.mockResolvedValueOnce({
      data: {
        status: "ok",
        data: {
          success: true,
          reason: null,
          elapsed_ms: 4,
          results: [
            { path: "src/a.py", name: "a.py", type: "file", size: 12 },
          ],
          truncated: false,
        },
      },
    });
    const search = useSpcodeFileSearch();
    search.setMode("filename");
    await search.search({
      umo: "webchat:FriendMessage:webchat!owner!sid",
      worktree: null,
      pattern: "a",
      pathFilter: "src",
    });
    expect(post).toHaveBeenCalledWith(
      "chat/file-name-search",
      expect.objectContaining({
        umo: "webchat:FriendMessage:webchat!owner!sid",
        pattern: "a",
        path_filter: "src",
      }),
      expect.any(Object),
    );
    expect(search.state.value).toMatchObject({
      kind: "ok",
      results: [{ mode: "filename", path: "src/a.py" }],
    });
  });
});
