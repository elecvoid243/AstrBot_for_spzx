// SpcodeProjectIndicator.spec.ts
// Author: elecvoid243 @ 2026-08-06
// Updated: 2026-08-15 — services popover (codegraph / vivado status
// integrated from the removed SpcodeCodegraphChip / SpcodeVivadoStatusChip).
// Updated: 2026-10-03 — single-capsule redesign: services + worktree side
// buttons folded into the capsule's unified dropdown (.sp-capsule).
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { defineComponent, nextTick } from "vue";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/api/v1", () => ({
  pluginExtensionApi: { get: vi.fn(), post: vi.fn() },
  chatApi: { getWorktrees: vi.fn(), activateWorktree: vi.fn(), manageWorktree: vi.fn() },
}));

import { useSpcodeOperationProgress } from "@/composables/useSpcodeOperationProgress";
import { useSpcodeProjectStatus } from "@/composables/useSpcodeProjectStatus";
import { useSpcodeCodegraphStatus } from "@/composables/useSpcodeCodegraphStatus";
import { useSpcodeVivadoStatus } from "@/composables/useSpcodeVivadoStatus";
import { useTcMemoryStatus } from "@/composables/useTcMemoryStatus";
import SpcodeProjectIndicator from "./SpcodeProjectIndicator.vue";
import { chatApi, pluginExtensionApi } from "@/api/v1";

enableAutoUnmount(afterEach);

// Minimal stubs: v-tooltip renders its activator slot directly; v-menu
// forwards an onClick to its activator so tests can toggle the popover.
const tooltipStub = defineComponent({
  template: `<div><slot name="activator" :props="{}" /><slot /></div>`,
});
const menuStub = defineComponent({
  props: { modelValue: { type: Boolean, default: false } },
  template: `<div class="v-menu-stub"><slot name="activator" :props="{ onClick: () => $emit('update:modelValue', true) }" /><slot v-if="modelValue" /></div>`,
});
const stubs = {
  WorktreeCreateDialog: {
    props: ["modelValue", "mainWorktreePath"],
    template: `<button v-if="modelValue" class="create" @click="$emit('submit', { branch: 'new', path: mainWorktreePath + '.worktrees/new' })">Create</button>`,
  },
  "v-dialog": { props:["modelValue"], template: '<div v-if="modelValue" role="dialog"><slot /></div>' },
  "v-btn": {template: "<button><slot /></button>"},
  "v-card-title": {template: "<div><slot /></div>"},
  "v-card-actions": {template: "<div><slot /></div>"},
  "v-tooltip": tooltipStub,
  "v-menu": menuStub,
  "v-card": { template: "<div><slot /></div>" },
  "v-card-text": { template: "<div><slot /></div>" },
  "v-icon": { template: "<i><slot /></i>" },
  // Stub <Transition> so leave-animation frames can't delay element removal
  // in fake-timer tests (Vue's nextFrame uses real rAF).
  transition: { template: "<div><slot /></div>" },
};

function setProgress(
  status: "idle" | "running" | "done" | "failed",
  operation:
    | "project_load"
    | "project_unload"
    | "codegraph_set"
    | "codegraph_init"
    | null,
  extra: Partial<{
    currentStep: string;
    messages: string[];
    reason: string;
  }> = {},
) {
  const { progress } = useSpcodeOperationProgress();
  progress.value = {
    status,
    operation,
    currentStep: extra.currentStep ?? "",
    messages: extra.messages ?? [],
    reason: extra.reason ?? null,
  };
}

/** Put both MCP services into a healthy state so popover rows show labels. */
function setServicesHealthy() {
  useSpcodeCodegraphStatus().status.value = {
    enabled: true,
    mcpRunning: true,
    activeProject: "F:/proj",
    fetchedAt: 1,
  };
  useSpcodeVivadoStatus().status.value = {
    overall: "ok",
    enabled: true,
    mcpRunning: true,
    vivadoPath: "C:/vivado/bin/vivado",
    installMissing: false,
    degraded: false,
    sessions: [{ id: "s1", state: "idle" }],
    fetchedAt: 1,
    message: "Vivado 运行中 · 1 会话",
  };
  useTcMemoryStatus().status.value = {
    reachable: true,
    mode: "local",
    enabled: true,
    running: true,
    endpoint: "http://127.0.0.1:8420",
    version: "2.0.1",
    pid: 26532,
    fetchedAt: 1,
  };
}

describe("SpcodeProjectIndicator progress states", () => {
  afterEach(() => {
    useSpcodeOperationProgress().clear();
    useSpcodeProjectStatus().reset();
    useSpcodeCodegraphStatus().reset();
    useSpcodeVivadoStatus().reset();
    useTcMemoryStatus().reset();
  });

  it("shows a generic loading label (no live step) while loading and suppresses click", async () => {
    setProgress("running", "project_load", {
      currentStep: "⏳ [2/3] codegraph init",
    });
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    // Live yield steps are deliberately hidden (the codegraph bubble owns
    // those details); the capsule shows one generic loading label instead.
    expect(wrapper.text()).toContain("正在加载项目");
    expect(wrapper.text()).not.toContain("⏳ [2/3] codegraph init");
    await wrapper.find(".sp-capsule").trigger("click");
    expect(wrapper.emitted("open-load-dialog")).toBeUndefined();
  });

  it("shows failed state; the dropdown carries the log and a retry entry", async () => {
    setProgress("failed", "project_load", {
      messages: ["⏳ [1/3] init", "❌ path unsafe"],
      reason: "path_unsafe",
    });
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    expect(wrapper.text()).toContain("加载失败");
    expect(wrapper.find(".sp-capsule--failed").exists()).toBe(true);
    // Open the capsule dropdown → failure log + retry entry.
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.find(".sp-chip-popover-messages").text()).toContain(
      "❌ path unsafe",
    );
    // Retry entry delegates to the load dialog.
    await wrapper.find(".sp-menu-row").trigger("click");
    expect(wrapper.emitted("open-load-dialog")).toHaveLength(1);
  });

  it("non-project operations do not hijack the capsule", () => {
    setProgress("running", "codegraph_set", { currentStep: "🔄 restart" });
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    expect(wrapper.text()).not.toContain("🔄 restart");
    expect(wrapper.find(".sp-capsule--failed").exists()).toBe(false);
  });

  it("idle progress falls back to the unloaded capsule", () => {
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    expect(wrapper.text()).toContain("未加载项目");
    expect(wrapper.find(".sp-capsule--failed").exists()).toBe(false);
  });

  it("keeps native switch and exit controls without optional plugin requests", async () => {
    useSpcodeProjectStatus().setLoaded("webchat:FriendMessage:webchat!owner!id", "C:/demo");
    vi.mocked(pluginExtensionApi.get).mockClear();
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    await wrapper.get(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.find(".sp-svc-row").exists()).toBe(false);
    expect(pluginExtensionApi.get).not.toHaveBeenCalled();
    const buttons = wrapper.findAll("button.sp-menu-row");
    await buttons[0].trigger("click");
    expect(wrapper.emitted("open-load-dialog")).toBeTruthy();
    await wrapper.get(".sp-capsule").trigger("click");
    await wrapper.findAll("button.sp-menu-row")[1].trigger("click");
    expect(wrapper.emitted("work-without-project")).toBeTruthy();
  });

  it("shows only the basename of a loaded project path", () => {
    useSpcodeProjectStatus().setLoaded(
      "webchat:FriendMessage:webchat!astrbot!cid-indicator",
      "F:/project/python/pycharm/testproj1",
    );
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    // Visible capsule: basename only (the status dot conveys "loaded").
    const capsuleText = wrapper.find(".sp-capsule").text();
    expect(capsuleText).toContain("testproj1");
    expect(capsuleText).not.toContain("F:/project");
    // Hover tooltip still exposes the full path and the loaded label.
    expect(wrapper.text()).toContain("已加载项目");
    expect(wrapper.text()).toContain("F:/project/python/pycharm/testproj1");
  });

  it("strips trailing separators before taking the basename", () => {
    useSpcodeProjectStatus().setLoaded(
      "webchat:FriendMessage:webchat!astrbot!cid-indicator",
      "C:\\proj\\demo\\",
    );
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    const capsuleText = wrapper.find(".sp-capsule").text();
    expect(capsuleText).toContain("demo");
    expect(capsuleText).not.toContain("C:\\proj");
  });
});

describe("SpcodeProjectIndicator services section", () => {
  afterEach(() => {
    useSpcodeOperationProgress().clear();
    useSpcodeProjectStatus().reset();
    useSpcodeCodegraphStatus().reset();
    useSpcodeVivadoStatus().reset();
    useTcMemoryStatus().reset();
  });

  it("renders one capsule whose dropdown hosts the services section", async () => {
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    expect(wrapper.find(".sp-capsule").exists()).toBe(true);
    // No project loaded: the services section is still reachable — the
    // codegraph MCP can run without one.
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("服务状态");
  });

  it("opens the dropdown and shows codegraph + vivado status rows", async () => {
    setServicesHealthy();
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    expect(wrapper.findAll(".sp-svc-row").length).toBe(0);
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".sp-svc-row").length).toBe(3);
    expect(wrapper.text()).toContain("Codegraph 已加载");
    expect(wrapper.text()).toContain("Vivado 已就绪");
    // The codegraph path detail is labelled as the *default* project so
    // users don't mistake it for the only directory codegraph works on.
    const cgDetail = wrapper.find(".sp-svc-row__detail");
    expect(cgDetail.text()).toContain("F:/proj");
    expect(cgDetail.text()).toContain("默认");
  });

  it("treats a running MCP as loaded even without a default project", async () => {
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "",
      fetchedAt: 1,
    };
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();

    expect(wrapper.text()).toContain("Codegraph 已加载");
    expect(wrapper.text()).not.toContain("Codegraph 未加载");
    // The detail line still tells the user no default directory is set.
    expect(wrapper.find(".sp-svc-row__detail").text()).toContain(
      "未设置默认项目",
    );
    // Success dot, not the neutral one.
    expect(wrapper.find(".sp-svc-row__dot").classes()).toContain(
      "sp-svc-row__dot--success",
    );
  });

  it("codegraph row falls back to the not-running label when MCP is down", async () => {
    useSpcodeCodegraphStatus().reset();
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Codegraph 未启动");
  });

  it("shows Agent Memory running state with endpoint and pid", async () => {
    setServicesHealthy();
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Agent Memory 运行中");
    expect(wrapper.text()).toContain("http://127.0.0.1:8420");
    expect(wrapper.text()).toContain("26532");
  });

  it("shows Agent Memory not-running hints by mode", async () => {
    useTcMemoryStatus().status.value = {
      reachable: true,
      mode: "local",
      enabled: false,
      running: false,
      endpoint: "http://127.0.0.1:8420",
      version: null,
      pid: null,
      fetchedAt: 1,
    };
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Agent Memory 未运行");
    expect(wrapper.text()).toContain("自动启动");

    useTcMemoryStatus().status.value = {
      ...useTcMemoryStatus().status.value,
      mode: "server",
    };
    await nextTick();
    expect(wrapper.text()).toContain("无法连接远端服务");
  });

  it("shows Agent Memory not-installed when plugin is unreachable", async () => {
    useTcMemoryStatus().reset(); // reachable=false
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Agent Memory 未安装");
  });

  it("manage button emits open-codegraph-dialog and closes the dropdown", async () => {
    setServicesHealthy();
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".sp-svc-row").length).toBe(3);
    await wrapper.find(".sp-svc-row__action").trigger("click");
    expect(wrapper.emitted("open-codegraph-dialog")).toHaveLength(1);
    await nextTick();
    // Dropdown closed after delegating to the codegraph dialog.
    expect(wrapper.findAll(".sp-svc-row").length).toBe(0);
  });
});

describe("SpcodeProjectIndicator status bubble", () => {
  afterEach(() => {
    useSpcodeOperationProgress().clear();
    useSpcodeProjectStatus().reset();
    useSpcodeCodegraphStatus().reset();
    useSpcodeVivadoStatus().reset();
    vi.useRealTimers();
  });

  /**
   * Mount the indicator with the watch baseline established: the first
   * observed snapshot is swallowed (no bubble) so pre-existing state on
   * page load never pops.
   */
  async function mountWithBaseline() {
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    setProgress("idle", null); // replace the progress object → first watch tick
    await nextTick();
    return wrapper;
  }

  it("does not pop a bubble for pre-existing state on mount", async () => {
    // codegraph already connected before mount → no change → no bubble.
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/proj",
      fetchedAt: 1,
    };
    const wrapper = mount(SpcodeProjectIndicator, { global: { stubs } });
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
  });

  it("pops a bubble on codegraph connect and hides it after 3s", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    // codegraph goes online → bubble "Codegraph 已连接"
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/proj",
      fetchedAt: 2,
    };
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    expect(wrapper.find(".sp-bubble").text()).toContain("Codegraph 已连接");
    // still visible just before the 3s mark
    vi.advanceTimersByTime(2999);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    // hidden after 3s
    vi.advanceTimersByTime(1);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
  });

  it("resets the 3s timer when state changes while the bubble is visible", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/proj",
      fetchedAt: 2,
    };
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    // 2s later: bubble still visible (user example: init at t0, done at t2)
    vi.advanceTimersByTime(2000);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    // State updates again (project switch) while visible → timer resets.
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/other",
      fetchedAt: 3,
    };
    await nextTick();
    // 2.9s after the reset: still visible (the OLD timer would have expired
    // at t0+3s, i.e. 1s after this point).
    vi.advanceTimersByTime(2999);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    vi.advanceTimersByTime(1);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
  });

  it("dismisses the bubble immediately via the close button", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/proj",
      fetchedAt: 2,
    };
    await nextTick();
    expect(wrapper.find(".sp-bubble__close").exists()).toBe(true);
    await wrapper.find(".sp-bubble__close").trigger("click");
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
    // And it stays hidden past the old expiry point.
    vi.advanceTimersByTime(5000);
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
  });

  it("does not pop a bubble for a project load", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    setProgress("running", "project_load", {
      currentStep: "⏳ 正在加载 AGENTS.md: F:/proj/AGENTS.md",
    });
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
    setProgress("done", "project_load");
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(false);
  });

  it("shows a restarting bubble while codegraph_set runs", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    setProgress("running", "codegraph_set", { currentStep: "🔄 restart" });
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    expect(wrapper.find(".sp-bubble").text()).toContain("正在重启 codegraph");
  });

  it("shows an indexing bubble while codegraph_init runs", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    setProgress("running", "codegraph_init", {
      currentStep: "⏳ 正在 初始化 codegraph 项目 F:/proj...",
    });
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    expect(wrapper.find(".sp-bubble").text()).toContain(
      "正在初始化 codegraph 索引",
    );
  });

  it("shows a disconnected bubble when the MCP goes down outside an operation", async () => {
    vi.useFakeTimers();
    const wrapper = await mountWithBaseline();
    // baseline: connected
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: true,
      activeProject: "F:/proj",
      fetchedAt: 2,
    };
    await nextTick();
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    expect(wrapper.find(".sp-bubble").text()).toContain("Codegraph 已连接");
    // MCP stops (no operation running) → disconnected bubble
    useSpcodeCodegraphStatus().status.value = {
      enabled: true,
      mcpRunning: false,
      activeProject: "",
      fetchedAt: 3,
    };
    await nextTick();
    expect(wrapper.find(".sp-bubble").text()).toContain("Codegraph 已断开");
  });
});

describe("SpcodeProjectIndicator worktree activation", () => {
  afterEach(() => {
    useSpcodeOperationProgress().clear();
    useSpcodeProjectStatus().reset();
    useSpcodeCodegraphStatus().reset();
    useSpcodeVivadoStatus().reset();
    vi.mocked(chatApi.getWorktrees).mockReset();
    vi.mocked(chatApi.activateWorktree).mockReset();
    vi.mocked(pluginExtensionApi.get).mockReset();
    vi.mocked(pluginExtensionApi.post).mockReset();
  });

  function setProjectLoaded() {
    useSpcodeProjectStatus().status.value = {
      loaded: true,
      gitStatus: "repository",
      directory: "F:/proj",
      loadedAt: 1,
      umo: "webchat-1",
      allLoadedCount: 1,
      fetchedAt: 1,
      agentsMd: false,
    };
  }

  function mockWorktreesFetch(active: string | null = null) {
    vi.mocked(chatApi.getWorktrees).mockResolvedValue({
      data: {
        status: "ok",
        data: {
          loaded: true,
          directory: "F:/proj",
          umo: "webchat-1",
          worktrees: [
            {
              path: "F:/proj",
              head_sha: "aaaaaaa",
              branch: "main",
              is_main: true,
              prunable: false,
              locked: null,
            },
            {
              path: "F:/proj/.worktrees/feat",
              head_sha: "bbbbbbb",
              branch: "feat",
              is_main: false,
              prunable: false,
              locked: null,
            },
          ],
          active_worktree: active,
          reason: null,
          stderr: "",
          elapsed_ms: 5,
        },
      },
    } as any);
  }

  function mockActivatePost(active: string | null) {
    vi.mocked(chatApi.activateWorktree).mockResolvedValue({
      data: {
        status: "ok",
        data: {
          git_status: "repository",
          cwd: active ? active + "/module" : "F:/proj",
          running_cwd: "F:/proj",
          loaded: true,
          directory: "F:/proj",
          umo: "webchat-1",
          worktree: active ?? "",
          active_worktree: active,
          worktrees: [],
          reason: null,
          stderr: "",
          elapsed_ms: 3,
        },
      },
    } as any);
  }

  it("hides the worktree section when no project is loaded", async () => {
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".sp-wt-row").length).toBe(0);
  });

  it("does not offer administrator worktree controls to consumers", async () => {
    setProjectLoaded();
    const wrapper = mount(SpcodeProjectIndicator, { props:{ consumerOnly: true }, global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.findAll(".sp-wt-row")).toHaveLength(0);
    expect(chatApi.getWorktrees).not.toHaveBeenCalled();
  });

  it("lists worktrees in the capsule dropdown", async () => {
    mockWorktreesFetch();
    setProjectLoaded();
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    // Menu content only renders once opened (v-menu stub gates on modelValue).
    expect(wrapper.findAll(".sp-wt-row").length).toBe(0);
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    expect(chatApi.getWorktrees).toHaveBeenCalledWith("webchat-1");
    expect(pluginExtensionApi.get).not.toHaveBeenCalled();
    // Project directory plus two worktrees
    expect(wrapper.findAll(".sp-wt-row").length).toBe(3);
    expect(wrapper.text()).toContain("main");
    expect(wrapper.text()).toContain("feat");
  });

  it("marks the active worktree with a check and pins its branch on the capsule", async () => {
    mockWorktreesFetch("F:/proj/.worktrees/feat");
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    // Project status arrives AFTER mount (Chat.vue refresh) — that change
    // is what drives the composable's directory watcher to first fetch.
    setProjectLoaded();
    await flushPromises();
    // The activated worktree renders directly on the capsule label.
    expect(wrapper.find(".sp-capsule__wt").exists()).toBe(true);
    expect(wrapper.find(".sp-capsule__wt").text()).toContain("feat");
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    const selected = wrapper.findAll(".sp-wt-row--selected");
    expect(selected.length).toBe(1);
    expect(selected[0].text()).toContain("feat");
    expect(selected[0].find(".sp-wt-row__check").exists()).toBe(true);
  });

  it("selecting a worktree POSTs activate (umo in body) and pops a bubble", async () => {
    mockWorktreesFetch();
    setProjectLoaded();
    mockActivatePost("F:/proj/.worktrees/feat");
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    const featRow = wrapper
      .findAll(".sp-wt-row")
      .find((r) => r.text().includes("feat"))!;
    await featRow.trigger("click");
    await flushPromises();
    expect(chatApi.activateWorktree).toHaveBeenCalledWith("webchat-1", "F:/proj/.worktrees/feat");
    expect(pluginExtensionApi.post).not.toHaveBeenCalled();
    expect(useSpcodeProjectStatus().status.value).toMatchObject({
      cwd: "F:/proj/.worktrees/feat/module",
      runningCwd: "F:/proj",
      activeWorktree: "F:/proj/.worktrees/feat",
    });
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
    expect(wrapper.find(".sp-bubble").text()).toContain("feat");
    // Menu closed after a successful selection.
    expect(wrapper.findAll(".sp-wt-row").length).toBe(0);
  });

  it("keeps the previous selection and displays a rejected switch", async () => {
    mockWorktreesFetch();
    setProjectLoaded();
    vi.mocked(chatApi.activateWorktree).mockResolvedValue({
      data: { status: "error", message: "Missing module directory" },
    } as never);
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    await wrapper.get(".sp-capsule").trigger("click");
    await flushPromises();
    await wrapper.findAll(".sp-wt-row")[2].trigger("click");
    await flushPromises();
    expect(wrapper.get(".sp-bubble").text()).toContain("Missing module directory");
    expect(wrapper.findAll(".sp-wt-row")[0].classes()).toContain("sp-wt-row--selected");
    expect(useSpcodeProjectStatus().status.value.directory).toBe("F:/proj");
  });

  it("creates the first linked worktree and manages it without SPCode", async () => {
    setProjectLoaded();
    const main = { path: "F:/proj", branch: "main", is_main: true };
    const path = "F:/proj.worktrees/new";
    const peer = { path, branch: "new", is_main: false };
    function response(worktrees: object[]) {
      return { data: { status:"ok", data: { umo:"webchat-1", directory:"F:/proj", loaded:true, worktrees } } } as never;
    }
    vi.mocked(chatApi.getWorktrees).mockResolvedValueOnce(response([main]));
    const manage = vi.mocked(chatApi.manageWorktree);
    manage.mockResolvedValueOnce(response([main,peer]))
      .mockResolvedValueOnce(response([main,{...peer,locked:"review"}]))
      .mockResolvedValueOnce(response([main,peer]))
      .mockResolvedValueOnce(response([main]));
    const wrapper=mount(SpcodeProjectIndicator,{props:{pluginEnabled:false},global:{stubs}});
    await wrapper.get(".sp-capsule").trigger("click");
    await flushPromises();
    expect(wrapper.find(".sp-wt-more").exists()).toBe(false);
    await wrapper.get(".sp-wt-create").trigger("click");
    await wrapper.get(".create").trigger("click");
    await flushPromises();
    expect(manage).toHaveBeenCalledWith(expect.objectContaining({umo:"webchat-1",action:"add",path,branch:"new"}));
    for (const action of ["lock", "unlock", "remove"]) {
      await wrapper.get(".sp-wt-more").trigger("click");
      await wrapper.get(".sp-wt-" + action).trigger("click");
      if (action==="remove") await wrapper.get(".sp-wt-confirm").trigger("click");
      await flushPromises();
      expect(manage).toHaveBeenLastCalledWith(expect.objectContaining({umo:"webchat-1",action,path}));
    }
    expect(wrapper.find(".sp-wt-more").exists()).toBe(false);
    expect(pluginExtensionApi.post).not.toHaveBeenCalled();
  });

  it("the not-specified option deactivates (path null)", async () => {
    mockWorktreesFetch("F:/proj/.worktrees/feat");
    setProjectLoaded();
    mockActivatePost(null);
    const wrapper = mount(SpcodeProjectIndicator, { props: { pluginEnabled: false }, global: { stubs } });
    await wrapper.find(".sp-capsule").trigger("click");
    await flushPromises();
    await wrapper.findAll(".sp-wt-row")[0].trigger("click");
    await flushPromises();
    expect(chatApi.activateWorktree).toHaveBeenCalledWith("webchat-1", null);
    expect(useSpcodeProjectStatus().status.value.cwd).toBe("F:/proj");
    expect(wrapper.find(".sp-bubble").exists()).toBe(true);
  });
});

it("warns once for missing Git, independently of optional plugin state", async () => {
  const {status, setLoaded, reset} = useSpcodeProjectStatus();
  reset();
  const wrapper = mount(SpcodeProjectIndicator, {props:{pluginEnabled: false}, global:{stubs}});
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  setLoaded("test:one", "C:/documents");
  status.value.gitStatus = "not_repository";
  await wrapper.get(".sp-capsule").trigger("click");
  expect(wrapper.text()).toContain("非 Git 仓库");
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  status.value.gitStatus = "missing";
  await nextTick();
  const dialog = wrapper.get('[role="dialog"]');
  expect(dialog.text()).toContain("AstrBot");
  expect(dialog.text()).toContain("PATH");
  expect(dialog.text()).toContain("工作树");
  await dialog.get("button").trigger("click");
  status.value.gitStatus = "repository";
  await nextTick();
  status.value.gitStatus = "missing";
  await nextTick();
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  reset();
});
