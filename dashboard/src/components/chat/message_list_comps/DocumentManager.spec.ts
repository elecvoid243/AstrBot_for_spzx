// DocumentManager fullscreen state + Esc wiring.
//
// Mounts the real DocumentManager with a heavy-stub strategy: the
// children that fetch from the backend (FileBrowserTree, DocumentEditor,
// DocumentHistoryPanel, DocumentViewModeTab, FileBrowserCodeView, etc.)
// are stubbed to a no-op div. The point of these tests is to assert
// the fullscreen state behavior, not to render the full tree.

import { beforeEach, describe, it, expect, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick, ref } from "vue";

// 2026-10-06 range-compare: mock useSpcodeGitFileDiff(数据层已单测)
// + useSpcodeProjectStatus:body 区有「请先加载项目」门控,loaded 必须为 true
vi.mock("@/composables/useSpcodeProjectStatus", () => ({
  useSpcodeProjectStatus: () => ({
    status: {
      value: { umo: "test", directory: "D:/repo", loaded: true },
    },
    refresh: vi.fn(),
  }),
}));

const mockFetchDiff = vi.fn();
const mockGetData = vi.fn();
const mockGetState = vi.fn();
const mockDispose = vi.fn();
vi.mock("@/composables/useSpcodeGitFileDiff", () => ({
  useSpcodeGitFileDiff: () => ({
    fetchDiff: (...args: unknown[]) => mockFetchDiff(...args),
    getData: (...args: unknown[]) => mockGetData(...args),
    getState: (...args: unknown[]) => mockGetState(...args),
    invalidateAll: vi.fn(),
    dispose: (...args: unknown[]) => mockDispose(...args),
  }),
}));

import DocumentManager from "./DocumentManager.vue";
import DocumentHistoryPanel from "./DocumentHistoryPanel.vue";
import DiffPreview from "./DiffPreview.vue";

const stubs = {
  FileBrowserTree: { template: "<div />" },
  DocumentEditor: { template: "<div />" },
  DocumentHistoryPanel: { template: "<div />" },
  DocumentViewModeTab: { template: "<div />" },
  DocumentTreePanel: { template: "<div />" },
  DocumentPathBar: { template: "<div />" },
  FileBrowserCodeView: { template: "<div />" },
  FileCommentEditor: { template: "<div />" },
  FileBrowserBreadcrumb: { template: "<div />" },
  DiffPreview: { template: "<div />" },
  MarkdownView: { template: "<div />" },
  RecentFilesBlock: { template: "<div />" },
  "v-icon": { template: "<i />" },
};

describe("DocumentManager fullscreen state", () => {
  beforeEach(() => {
    // 2026-09-15 (elecvoid243): DocumentManager 的 useOpenOnDisk →
    // useToast 需要 active pinia（与 GitDiffSidebar.*.spec.ts 同一处理）。
    setActivePinia(createPinia());
  });

  it("toggles isFullscreen when the fullscreen button is clicked", async () => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const wrapper = mount(DocumentManager as any, {
      // cast: DocumentManager requires gitLog/gitShow in defineProps;
      // only state-handler behavior is exercised here, so the
      // composable-shaped objects are stubbed with empty refs.
      props: {
        umo: "test",
        worktree: null,
        projectRoot: null,
        gitLog: {
          state: ref({ kind: "idle" }),
          filter: ref({}),
          refresh: () => Promise.resolve(),
        },
        gitShow: { cached: ref(new Set()), getState: () => ({ kind: "idle" }) },
      },
      global: { stubs },
    });
    await nextTick();
    const vm = wrapper.vm as unknown as {
      isFullscreen: boolean;
      toggleFullscreen: () => void;
    };
    expect(vm.isFullscreen).toBe(false);
    vm.toggleFullscreen();
    expect(vm.isFullscreen).toBe(true);
    vm.toggleFullscreen();
    expect(vm.isFullscreen).toBe(false);
  });

  it("Esc exits fullscreen when fullscreen is on", async () => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const wrapper = mount(DocumentManager as any, {
      props: {
        umo: "test",
        worktree: null,
        projectRoot: null,
        gitLog: {
          state: ref({ kind: "idle" }),
          filter: ref({}),
          refresh: () => Promise.resolve(),
        },
        gitShow: { cached: ref(new Set()), getState: () => ({ kind: "idle" }) },
      },
      global: { stubs },
    });
    await nextTick();
    const vm = wrapper.vm as unknown as {
      isFullscreen: boolean;
      toggleFullscreen: () => void;
    };
    vm.toggleFullscreen();
    expect(vm.isFullscreen).toBe(true);
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await nextTick();
    expect(vm.isFullscreen).toBe(false);
  });

  it("Esc is a no-op when fullscreen is off (does not throw)", async () => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const wrapper = mount(DocumentManager as any, {
      props: {
        umo: "test",
        worktree: null,
        projectRoot: null,
        gitLog: {
          state: ref({ kind: "idle" }),
          filter: ref({}),
          refresh: () => Promise.resolve(),
        },
        gitShow: { cached: ref(new Set()), getState: () => ({ kind: "idle" }) },
      },
      global: { stubs },
    });
    await nextTick();
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await nextTick();
    const vm = wrapper.vm as unknown as { isFullscreen: boolean };
    expect(vm.isFullscreen).toBe(false);
  });
});


// ─── 2026-10-06 range-compare wiring ────────────────────────────────
// Spec: docs/superpowers/specs/2026-10-06-git-file-range-diff-frontend-design.md §5
const SHA_A = "a".repeat(40);
const SHA_B = "b".repeat(40);
const SHA_C = "c".repeat(40);

const RANGE_FIXTURE = {
  from: SHA_A,
  to: SHA_B,
  fromSha: SHA_A,
  toSha: SHA_B,
  path: "a.md",
  status: "modified" as const,
  oldPath: null,
  isBinary: false,
  baseContent: "v1\n",
  baseSize: 3,
  baseTruncated: false,
  patch: "@@ -1 +1 @@\n-v1\n+v2\n",
  additions: 1,
  deletions: 1,
  truncated: false,
};

describe("DocumentManager range compare wiring", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    mockFetchDiff.mockReset();
    mockGetData.mockReset();
    mockGetData.mockReturnValue(RANGE_FIXTURE);
    mockGetState.mockReset();
    mockGetState.mockReturnValue({ kind: "idle" });
    mockDispose.mockReset();
  });

  const wiringStubs = {
    ...stubs,
    DocumentHistoryPanel: {
      props: ["gitLog", "fileRelative", "currentRevision", "isLoading", "rangeBase"],
      template: "<div />",
    },
    DiffPreview: {
      props: ["content", "baseContent", "overlayMode", "overlaySupported", "commentable"],
      template: "<div />",
    },
  };

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  function mountWiring(): any {
    const wrapper = mount(DocumentManager as any, {
      props: {
        umo: "test",
        worktree: null,
        projectRoot: null,
        gitLog: {
          state: ref({ kind: "idle" }),
          filter: ref({}),
          refresh: () => Promise.resolve(),
        },
        gitShow: { cached: ref(new Set()), getState: () => ({ kind: "idle" }) },
      },
      global: { stubs: wiringStubs },
    });
    return wrapper;
  }

  it("compare-range → fetchDiff + state set + selectedRevision cleared", async () => {
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    const panel = w.findComponent(DocumentHistoryPanel);
    panel.vm.$emit("set-range-base", SHA_A);
    await nextTick();
    expect(vm.rangeBase).toBe(SHA_A);
    panel.vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    // gitLogPath = projectRelativeFromDoc(docsRoot=".", "a.md") = "a.md"
    // (DEFAULT_DOCS_ROOT is the project root, not /docs.)
    expect(mockFetchDiff).toHaveBeenCalledWith("a.md", SHA_A, SHA_B);
    expect(vm.compareRange).toEqual({ from: SHA_A, to: SHA_B });
    expect(vm.selectedRevision).toBeNull();
    expect(vm.viewMode).toBe("diff");
  });

  it("overlay props flow into DiffPreview (baseContent + commentable=false)", async () => {
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    w.findComponent(DocumentHistoryPanel).vm.$emit(
      "compare-range",
      SHA_A,
      SHA_B,
    );
    await nextTick();
    const dp = w.findComponent(DiffPreview);
    expect(dp.exists()).toBe(true);
    expect(dp.props("content")).toBe(RANGE_FIXTURE.patch);
    expect(dp.props("baseContent")).toBe(RANGE_FIXTURE.baseContent);
    expect(dp.props("overlaySupported")).toBe(true);
    // 叠加是第三种模式,不再由 baseContent 存在与否自动接管正文。
    expect(dp.props("overlayMode")).toBe(false);
    expect(dp.props("commentable")).toBe(false);
  });

  it("select-revision clears compareRange (mutual exclusion)", async () => {
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    const panel = w.findComponent(DocumentHistoryPanel);
    panel.vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    panel.vm.$emit("select-revision", SHA_C);
    await nextTick();
    expect(vm.compareRange).toBeNull();
    expect(vm.selectedRevision).toBe(SHA_C);
  });

  it("onBackToCurrent clears compareRange, keeps rangeBase", async () => {
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    const panel = w.findComponent(DocumentHistoryPanel);
    panel.vm.$emit("set-range-base", SHA_A);
    panel.vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    vm.onBackToCurrent();
    await nextTick();
    expect(vm.compareRange).toBeNull();
    expect(vm.rangeBase).toBe(SHA_A);
  });

  it("unchanged status shows identical hint (I2)", async () => {
    mockGetData.mockReturnValue({ ...RANGE_FIXTURE, status: "unchanged", patch: "" });
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    w.findComponent(DocumentHistoryPanel).vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    expect(w.find('[data-testid="range-identical"]').exists()).toBe(true);
    // 无 hunk 时叠加是唯一能显示全文的视图,默认进入。
    expect(w.findComponent(DiffPreview).props("overlayMode")).toBe(true);
  });

  it("loading state shows placeholder instead of stale content (I3)", async () => {
    mockGetData.mockReturnValue(null);
    mockGetState.mockReturnValue({ kind: "loading" });
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    w.findComponent(DocumentHistoryPanel).vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    expect(w.find('[data-testid="range-loading"]').exists()).toBe(true);
  });

  it("error state shows reason instead of silently showing current file (I3)", async () => {
    mockGetData.mockReturnValue(null);
    mockGetState.mockReturnValue({ kind: "error", reason: "ref_not_found" });
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    w.findComponent(DocumentHistoryPanel).vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    const err = w.find('[data-testid="range-error"]');
    expect(err.exists()).toBe(true);
    expect(err.text()).toContain("ref_not_found");
  });

  it("added status passes no baseContent to DiffPreview (I5 / Review Focus #4)", async () => {
    mockGetData.mockReturnValue({
      ...RANGE_FIXTURE,
      status: "added",
      baseContent: "",
    });
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    w.findComponent(DocumentHistoryPanel).vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    const dp = w.findComponent(DiffPreview);
    expect(dp.props("baseContent")).toBeUndefined();
    expect(dp.props("content")).toContain("@@");
  });

  it("dispose is called on unmount (I4)", async () => {
    const w = mountWiring();
    w.unmount();
    expect(mockDispose).toHaveBeenCalled();
  });

  it("switching doc clears rangeBase + compareRange", async () => {
    const w = mountWiring();
    const vm = w.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    const panel = w.findComponent(DocumentHistoryPanel);
    panel.vm.$emit("set-range-base", SHA_A);
    panel.vm.$emit("compare-range", SHA_A, SHA_B);
    await nextTick();
    vm.selectedDoc = "b.md";
    await nextTick();
    expect(vm.rangeBase).toBeNull();
    expect(vm.compareRange).toBeNull();
  });
});


describe("DocumentManager open on disk menu", () => {
  const menuStubs = {
    ...stubs,
    "v-menu": {
      template:
        '<div class="v-menu-stub"><slot name="activator" :props="{}" /><slot /></div>',
    },
    "v-list": { template: "<div><slot /></div>" },
    "v-list-item": {
      template: "<button><slot name='prepend' /><slot /></button>",
    },
    "v-list-item-title": { template: "<span><slot /></span>" },
    "v-btn": { template: "<button><slot /></button>" },
  };

  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("offers both opening the file and opening its containing folder", async () => {
    const wrapper = mount(DocumentManager as any, {
      props: {
        umo: "test",
        worktree: null,
        projectRoot: null,
        gitLog: {
          state: ref({ kind: "idle" }),
          filter: ref({}),
          refresh: () => Promise.resolve(),
        },
        gitShow: { cached: ref(new Set()), getState: () => ({ kind: "idle" }) },
      },
      global: { stubs: menuStubs },
    });
    const vm = wrapper.vm as any;
    vm.selectedDoc = "a.md";
    await nextTick();
    vm.fileBrowser.state.value = {
      kind: "file",
      snapshot: {
        meta: {
          path: "/repo/docs/a.md",
          name: "a.md",
          size: 8,
          mtime: null,
          maxBytes: 1024,
          encoding: "utf-8",
          isBinary: false,
          reason: null,
          elapsedMs: 1,
          fetchedAt: 1,
          revision: "base",
        },
        content: "hello",
      },
    };
    await nextTick();
    const activator = wrapper
      .findAll("button")
      .find((button) => button.attributes("title") === "在磁盘中打开");
    expect(activator).toBeDefined();
    expect(activator!.text()).toBe("");
    expect(wrapper.text()).toContain("打开文件");
    expect(wrapper.text()).toContain("打开文件夹");
    wrapper.unmount();
  });
});
