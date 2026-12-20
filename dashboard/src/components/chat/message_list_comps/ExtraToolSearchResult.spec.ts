import { describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import ExtraToolSearchResult from "./ExtraToolSearchResult.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({
    tm: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}));

const stubs = {
  CopyableText: {
    props: ["value"],
    template: "<span class='copy-stub'>{{ value }}</span>",
  },
  "v-icon": { template: "<i />" },
};

function mountResult(result: string) {
  return mount(ExtraToolSearchResult, { props: { result }, global: { stubs } });
}

const SAMPLE = JSON.stringify({
  tools: [
    {
      tool_id: "mcp:runtime:astrbot_plugin_windows_mcp:PowerShell",
      name: "Winmcp_PowerShell",
      description: "Shell/command execution. " + "x".repeat(200),
      parameters: {
        type: "object",
        properties: {
          command: { type: "string", description: "PowerShell command" },
          timeout: { type: "number", description: "Timeout in seconds" },
        },
        required: ["command"],
      },
    },
    {
      tool_id: "plugin:astrbot_plugin_file_tools:ReadFile",
      name: "ReadFile",
      description: "Read a file",
      parameters: {
        type: "object",
        properties: { path: { type: "string" } },
        required: ["path"],
      },
    },
  ],
});

describe("ExtraToolSearchResult", () => {
  it("renders discovered tools, source labels and expandable parameters", async () => {
    const wrapper = mountResult(SAMPLE);
    expect(wrapper.findAll(".tool-item")).toHaveLength(2);
    expect(wrapper.text()).toContain("Winmcp_PowerShell");
    expect(wrapper.text()).toContain("toolDiscovery.sourceMcp");
    expect(wrapper.text()).toContain("ReadFile");
    expect(wrapper.text()).toContain("toolDiscovery.sourcePlugin");
    expect(
      wrapper.findAll(".param-chip").filter((chip) => !chip.classes("param-more")),
    ).toHaveLength(3);

    await wrapper.findAll(".param-more")[0].trigger("click");
    const rows = wrapper.findAll(".param-row");
    expect(rows).toHaveLength(2);
    expect(rows[0].get(".param-name").text()).toContain("command");
    expect(rows[0].get(".param-name").text()).toContain("*");
    expect(rows[0].get(".param-type").text()).toBe("string");
    expect(rows[0].get(".param-desc").text()).toBe("PowerShell command");

    expect(wrapper.find(".raw-json").exists()).toBe(false);
    await wrapper.findAll(".raw-toggle")[0].trigger("click");
    expect(wrapper.get(".raw-json").text()).toContain(
      "mcp:runtime:astrbot_plugin_windows_mcp:PowerShell",
    );
  });

  it("expands long descriptions", async () => {
    const wrapper = mountResult(SAMPLE);
    const desc = wrapper.findAll(".tool-desc")[0];
    expect(desc.classes()).not.toContain("is-open");
    await wrapper.findAll(".tool-link")[0].trigger("click");
    expect(desc.classes()).toContain("is-open");
  });

  it("renders an empty state for no matches and a raw fallback for unknown text", () => {
    const empty = mountResult(JSON.stringify({ tools: [] }));
    expect(empty.find(".empty-state").exists()).toBe(true);
    expect(empty.text()).toContain("toolDiscovery.noMatches");

    const message = mountResult("No matching extra tools. Try different keywords.");
    expect(message.find(".empty-state").exists()).toBe(true);
    expect(message.find(".empty-detail").exists()).toBe(false);

    const raw = mountResult("plain text result");
    expect(raw.get(".raw-fallback").text()).toBe("plain text result");
  });
});
