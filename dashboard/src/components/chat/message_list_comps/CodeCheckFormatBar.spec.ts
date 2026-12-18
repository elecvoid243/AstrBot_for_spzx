// Regression tests for the SPCODE-dependent code check / format toolbar.
//
// The toolbar drives plugin-owned endpoints (POST /spcode/code-check and
// POST /spcode/code-format), so it must disappear completely while the
// spcode plugin is disabled and reappear once the plugin is enabled.
import { describe, expect, it, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { nextTick } from "vue";

const { controls, postMock, ensurePluginState } = vi.hoisted(() => ({
  controls: { setActivated: (_value: boolean | null): void => {} },
  postMock: vi.fn(),
  ensurePluginState: vi.fn(),
}));

vi.mock("@/composables/useSpcodePluginEnabled", async () => {
  const { ref } = await import("vue");
  const activated = ref<boolean | null>(null);
  controls.setActivated = (value) => {
    activated.value = value;
  };
  return {
    useSpcodePluginEnabled: () => ({
      activated,
      ensure: ensurePluginState,
      refresh: vi.fn(),
    }),
  };
});

vi.mock("@/api/v1", () => ({
  pluginExtensionApi: { post: postMock },
}));

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({
    tm: (key: string) => key,
    getRaw: vi.fn(),
  }),
}));

import CodeCheckFormatBar from "./CodeCheckFormatBar.vue";

// Vuetify elements and the result panels are irrelevant here; stub them so
// the assertions can focus on the toolbar itself.
const stubs = {
  "v-icon": { template: "<i />" },
  "v-progress-circular": { template: "<span />" },
  CodeCheckResultList: { template: "<div />" },
  DiffPreview: { template: "<div />" },
};

function mountBar(filePath = "src/main.py") {
  return mount(CodeCheckFormatBar, {
    props: { filePath, worktree: "C:/repo" },
    global: { stubs },
  });
}

describe("code check / format toolbar visibility", () => {
  beforeEach(() => {
    controls.setActivated(null);
    ensurePluginState.mockClear();
    postMock.mockReset();
    postMock.mockResolvedValue({
      data: {
        status: "ok",
        data: {
          success: true,
          checked: true,
          path: "src/main.py",
          linter: "ruff",
          issues: [],
          count: 0,
        },
      },
    });
  });

  it("hides the toolbar while the spcode plugin is disabled", async () => {
    controls.setActivated(false);
    const wrapper = mountBar();
    await flushPromises();

    expect(wrapper.find(".code-check-format-bar").exists()).toBe(false);
    expect(postMock).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("hides the toolbar while the plugin state is still unknown", async () => {
    controls.setActivated(null);
    const wrapper = mountBar();
    await flushPromises();

    expect(wrapper.find(".code-check-format-bar").exists()).toBe(false);
    // The plugin state has to be resolved before the toolbar can be offered.
    expect(ensurePluginState).toHaveBeenCalled();
    wrapper.unmount();
  });

  it("keeps the toolbar while the spcode plugin is enabled", async () => {
    controls.setActivated(true);
    const wrapper = mountBar();
    await flushPromises();

    expect(wrapper.find(".code-check-format-bar").exists()).toBe(true);
    expect(wrapper.find(".cdfb-toolbar").exists()).toBe(true);
    wrapper.unmount();
  });

  it("sends the check request to the plugin interface", async () => {
    controls.setActivated(true);
    const wrapper = mountBar();
    await flushPromises();

    await wrapper.get(".cdfb-toolbar button").trigger("click");
    await nextTick();
    await flushPromises();

    expect(postMock).toHaveBeenCalledWith(
      "spcode/code-check",
      expect.objectContaining({ path: "src/main.py", worktree: "C:/repo" }),
      expect.anything(),
    );
    wrapper.unmount();
  });
});
