import { beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick, ref } from "vue";
import { flushPromises } from "@vue/test-utils";

const getMock = vi.fn();
vi.mock("@/api/v1", () => ({
  chatGitApi: { get: (...args: unknown[]) => getMock(...args) },
}));

vi.mock("@/composables/useSpcodeSession", () => ({
  useSpcodeSession: () => ({
    umo: { value: "u" },
    directory: { value: "d" },
    scoped: true,
  }),
}));

import {
  GIT_DIFF_PAGE_LIMIT,
  useSpcodeGitDiff,
  type GitDiffScope,
} from "@/composables/useSpcodeGitDiff";

interface DiffParams {
  offset?: number;
  limit?: number;
  scope?: string;
}

interface GetOptions {
  params: DiffParams;
}

function makeFiles(start: number, count: number) {
  return Array.from({ length: count }, (_, i) => ({
    path: `file-${start + i}.txt`,
    status: "M",
    additions: 1,
    deletions: 0,
  }));
}

function pageResponse(offset: number, limit: number, total: number) {
  const end = Math.min(offset + limit, total);
  return {
    status: 200,
    data: {
      status: "ok",
      data: {
        loaded: true,
        directory: "d",
        umo: "u",
        scope: "unstaged",
        etag: "etag-1",
        files_changed: makeFiles(offset, end - offset),
        stat: null,
        total_files: total,
        total_additions: total,
        total_deletions: 0,
        offset,
        limit,
        has_more: end < total,
        elapsed_ms: 1,
        reason: null,
      },
    },
  };
}

function pagedMock(total: number) {
  return (path: string, options: GetOptions) =>
    Promise.resolve(
      pageResponse(
        options.params.offset ?? 0,
        options.params.limit ?? GIT_DIFF_PAGE_LIMIT,
        total,
      ),
    );
}

function fileCount(diff: ReturnType<typeof useSpcodeGitDiff>): number {
  const s = diff.state.value;
  if (s.kind !== "ok" && s.kind !== "ok-loading-more") return 0;
  return s.snapshot.files.length;
}

describe("useSpcodeGitDiff pagination", () => {
  beforeEach(() => {
    getMock.mockReset();
  });

  it("keeps the loaded depth across a polling refresh", async () => {
    getMock.mockImplementation(pagedMock(500));
    const diff = useSpcodeGitDiff(null, "unstaged", true);
    await diff.refresh();
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT);

    await diff.loadMore();
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT * 2);

    await diff.refresh();
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT * 2);
    const lastCall = getMock.mock.calls[getMock.mock.calls.length - 1];
    expect(lastCall[1].params).toMatchObject({
      offset: 0,
      limit: GIT_DIFF_PAGE_LIMIT * 2,
    });
    const s = diff.state.value;
    expect(s.kind === "ok" && s.snapshot.hasMore).toBe(true);
    expect(s.kind === "ok" && s.snapshot.nextOffset).toBe(
      GIT_DIFF_PAGE_LIMIT * 2,
    );
  });

  it("does not interrupt an in-flight load-more with a refresh", async () => {
    getMock.mockImplementationOnce(pagedMock(500));
    const diff = useSpcodeGitDiff(null, "unstaged", true);
    await diff.refresh();

    let resolvePage: ((value: unknown) => void) | undefined;
    getMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePage = resolve;
        }),
    );

    const loading = diff.loadMore();
    expect(diff.state.value.kind).toBe("ok-loading-more");
    const callsBefore = getMock.mock.calls.length;

    await diff.refresh();
    expect(getMock.mock.calls.length).toBe(callsBefore);

    resolvePage?.(pageResponse(GIT_DIFF_PAGE_LIMIT, GIT_DIFF_PAGE_LIMIT, 500));
    await loading;
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT * 2);
  });

  it("resets the loaded depth when the scope changes", async () => {
    getMock.mockImplementation(pagedMock(500));
    const scope = ref<GitDiffScope>("unstaged");
    const diff = useSpcodeGitDiff(null, scope, true);
    await diff.refresh();
    await diff.loadMore();
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT * 2);

    scope.value = "staged";
    await nextTick();
    await flushPromises();

    const lastCall = getMock.mock.calls[getMock.mock.calls.length - 1];
    expect(lastCall[1].params.scope).toBe("staged");
    expect(lastCall[1].params.limit).toBe(GIT_DIFF_PAGE_LIMIT);
    expect(fileCount(diff)).toBe(GIT_DIFF_PAGE_LIMIT);
  });
});
