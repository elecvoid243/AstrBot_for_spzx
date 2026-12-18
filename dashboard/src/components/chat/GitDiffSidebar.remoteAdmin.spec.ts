// Remote Git write entries are administrator only. The core rejects
// pull, push and remote configuration for ordinary accounts, so the
// sidebar must not offer those entries to them at all, and an
// administrator's actions must reach the core endpoints.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { getMock, postMock, pluginPostMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  pluginPostMock: vi.fn(),
}));

vi.mock("@/api/v1", () => ({
  chatApi: {
    getWorktrees: (umo: string) =>
      getMock("chat/worktrees", { params: { umo } }),
  },
  chatGitApi: { get: getMock, post: postMock },
  pluginExtensionApi: { get: getMock, post: pluginPostMock },
  workspaceFileApi: { get: getMock, post: postMock },
}));

import { useSpcodeProjectStatus } from "@/composables/useSpcodeProjectStatus";
import GitDiffSidebar from "./GitDiffSidebar.vue";

function okEnvelope(inner: unknown) {
  return { data: { status: "ok", data: inner } };
}

const STUBS = {
  FileBrowserView: true,
  DocumentManager: true,
  GitDiffBodyContent: true,
  GitCommitBar: true,
  GitLogView: true,
  GitStatsPanel: true,
  GitIgnoreEditor: true,
  GitConflictPanel: true,
  GitPullDialog: true,
  GitPushDialog: true,
  GitRemoteUrlDialog: true,
  GitStashDialog: true,
  GitMergeDialog: true,
  GitCherryPickDialog: true,
  GitSquashDialog: true,
  GitChangelogDialog: true,
  GitCommitDialog: true,
  GitCommitAmendDialog: true,
  WorktreeCreateDialog: true,
  LockReasonDialogBody: true,
  BranchSwitchConfirmDialog: true,
  BranchDeleteConfirmDialog: true,
};

async function mountSidebar() {
  const wrapper = mount(GitDiffSidebar, {
    props: { modelValue: true },
    global: { stubs: STUBS },
  });
  await flushPromises();
  return wrapper;
}

describe("GitDiffSidebar remote write entries", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    getMock.mockReset();
    postMock.mockReset();
    pluginPostMock.mockReset();
    getMock.mockImplementation(async (path: string) => {
      if (path === "chat/worktrees") {
        return okEnvelope({ worktrees: [] });
      }
      return okEnvelope({});
    });
    const spcodeStatus = useSpcodeProjectStatus();
    spcodeStatus.status.value = {
      loaded: true,
      directory: "F:/github/testproj",
      loadedAt: 1,
      umo: "session:test",
      allLoadedCount: 1,
      fetchedAt: 1,
      agentsMd: false,
    };
  });

  it("hides the remote write dialogs from ordinary accounts", async () => {
    localStorage.setItem("role", "user");
    const wrapper = await mountSidebar();
    expect(wrapper.findComponent({ name: "GitPullDialog" }).exists()).toBe(
      false,
    );
    expect(wrapper.findComponent({ name: "GitPushDialog" }).exists()).toBe(
      false,
    );
    expect(
      wrapper.findComponent({ name: "GitRemoteUrlDialog" }).exists(),
    ).toBe(false);
    expect(wrapper.find(".git-diff-sidebar-sync").exists()).toBe(false);
    wrapper.unmount();
    localStorage.removeItem("role");
  });

  it("keeps the remote write dialogs for administrators", async () => {
    localStorage.setItem("role", "admin");
    const wrapper = await mountSidebar();
    expect(wrapper.findComponent({ name: "GitPullDialog" }).exists()).toBe(true);
    expect(wrapper.findComponent({ name: "GitPushDialog" }).exists()).toBe(true);
    expect(
      wrapper.findComponent({ name: "GitRemoteUrlDialog" }).exists(),
    ).toBe(true);
    wrapper.unmount();
    localStorage.removeItem("role");
  });

  it("sends an administrator push to the core git-push endpoint", async () => {
    localStorage.setItem("role", "admin");
    postMock.mockResolvedValue(
      okEnvelope({
        success: true,
        pushed: true,
        set_upstream: true,
        remote: "origin",
        branch: "main",
        remote_branch: "origin/main",
        upstream: "origin/main",
        reason: null,
        stderr: "",
        elapsed_ms: 4,
      }),
    );
    const wrapper = await mountSidebar();
    wrapper
      .findComponent({ name: "GitPushDialog" })
      .vm.$emit("submit", {
        remote: "origin",
        branch: "main",
        remoteBranch: "main",
      });
    await flushPromises();

    expect(postMock).toHaveBeenCalled();
    const [path] = postMock.mock.calls[0];
    expect(path).toBe("chat/git-push");
    expect(pluginPostMock).not.toHaveBeenCalled();
    wrapper.unmount();
    localStorage.removeItem("role");
  });
});
