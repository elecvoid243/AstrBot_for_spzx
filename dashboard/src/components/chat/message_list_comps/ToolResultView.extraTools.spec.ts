import { describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import ToolResultView from "./ToolResultView.vue";

vi.mock("@/utils/shiki", () => ({
  ensureShikiLanguages: vi.fn().mockResolvedValue(null),
  escapeHtml: (value: string) => value,
  renderShikiCode: () => "",
}));

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

const stubs = {
  "v-icon": { template: "<i />" },
  CopyableText: {
    props: ["value"],
    template: "<span class='copy-stub'>{{ value }}</span>",
  },
  ExtraToolSearchResult: {
    props: ["result"],
    template: "<div class='search-stub'>{{ result }}</div>",
  },
};

describe("ToolResultView extra_tools dispatch", () => {
  it("dispatches search_extra_tools to the discovery view", () => {
    const wrapper = mount(ToolResultView, {
      props: {
        toolName: "search_extra_tools",
        result: JSON.stringify({ tools: [] }),
      },
      global: { stubs },
    });
    expect(wrapper.find(".search-stub").exists()).toBe(true);
  });

  it("delegates call_extra_tool results using the resolved tool name", () => {
    const wrapper = mount(ToolResultView, {
      props: {
        toolName: "call_extra_tool",
        result: "plain target output",
        toolArgs: {
          tool_id: "plugin:astrbot_plugin_file_tools:ReadFile",
          arguments: { path: "a.txt" },
        },
      },
      global: { stubs },
    });
    expect(wrapper.findAll(".tool-result-view")).toHaveLength(2);
    expect(wrapper.text()).toContain("plain target output");
  });

  it("keeps the generic fallback when call_extra_tool has no usable tool_id", () => {
    const wrapper = mount(ToolResultView, {
      props: {
        toolName: "call_extra_tool",
        result: "plain target output",
        toolArgs: { tool_id: "", arguments: {} },
      },
      global: { stubs },
    });
    expect(wrapper.findAll(".tool-result-view")).toHaveLength(1);
    expect(wrapper.text()).toContain("plain target output");
  });
});
