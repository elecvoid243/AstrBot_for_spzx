// Tests for ToolCallCard's apply_patch result rendering (2026-10-18):
// one DiffPreview per file so every diff block carries its own path.

import { afterEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import ToolCallCard from "./ToolCallCard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({
    tm: (key: string, params?: Record<string, unknown>) =>
      params?.count !== undefined
        ? `${key}:${params.count}`
        : params?.name !== undefined
          ? `${key}:${params.name}`
          : key,
  }),
}));

const STUBS = {
  DiffPreview: {
    name: "DiffPreview",
    props: ["content", "filePath", "summary", "isDark", "maxLines", "collapsible"],
    template: "<div class='diff-stub' />",
  },
  CopyableText: {
    name: "CopyableText",
    props: ["value", "displayValue", "mode", "showIcon"],
    template: "<span class='copy-stub' />",
  },
  ToolResultView: {
    name: "ToolResultView",
    props: ["toolName", "result", "toolArgs"],
    template: "<pre class='raw-stub'>{{ result }}</pre>",
  },
  "v-icon": { template: "<i />" },
};

const PATCH_RESULT = [
  "Applied patch: 3 files changed (+3 -2)",
  "UPDATE C:\\w\\a.txt",
  "UPDATE C:\\w\\b.txt -> C:\\w\\c.txt",
  "DELETE C:\\w\\d.txt",
  "",
  "--- C:\\w\\a.txt",
  "+++ C:\\w\\a.txt",
  "@@ -1 +1 @@",
  "-a",
  "+A",
  "--- C:\\w\\b.txt",
  "+++ C:\\w\\b.txt",
  "@@ -1 +1 @@",
  "-b",
  "+B",
].join("\n");

function mountCard(result: string) {
  return mount(ToolCallCard, {
    props: {
      toolCall: {
        id: "p1",
        name: "astrbot_apply_patch",
        args: { patch: "*** Update File: C:\\w\\a.txt\n-a\n+A\n" },
        result,
        finished_ts: 1,
      },
      isDark: false,
      initialExpanded: true,
    },
    global: { stubs: STUBS },
  });
}

describe("ToolCallCard arguments", () => {
  it.each([
    { full_page: false },
    { items: [{ name: "A long argument that exceeds the preview length", count: 2 }] },
  ])("shows the full JSON for call_extra_tool arguments %j", async (value) => {
    const args = { tool_id: "browser_screenshot", arguments: value };
    const card = mount(ToolCallCard, {
      props: { toolCall: { name: "call_extra_tool", args }, initialExpanded: true },
      global: { stubs: { ...STUBS, CopyableText: false } },
    });
    const [toolId, params] = card.findAll(".args-row");
    expect(toolId.get(".args-value").text()).toBe(args.tool_id);
    const json = JSON.stringify(value);
    expect(params.get(".args-value").text()).toBe(json.slice(0, 60).trimEnd());
    await params.trigger("click");
    expect(params.get(".args-value").text()).toBe(json);
    card.unmount();
  });

  it("resolves the extra tool header, identity and flattened arguments", () => {
    const args = {
      tool_id: "mcp:runtime:astrbot_plugin_windows_mcp:PowerShell",
      arguments: { command: "Get-ChildItem", timeout: 30 },
    };
    const card = mount(ToolCallCard, {
      props: {
        toolCall: {
          name: "call_extra_tool",
          id: "call-1",
          args,
          result: "Name Length\n---- ------",
        },
        initialExpanded: true,
      },
      global: { stubs: { ...STUBS, CopyableText: false } },
    });
    expect(card.get(".tool-call-title").text()).toContain(
      "actions.toolCallUsed:PowerShell",
    );
    expect(card.find(".tool-call-extra-badge").exists()).toBe(true);
    expect(card.get(".extra-tool-identity").text()).toContain(
      "toolDiscovery.sourceMcp:astrbot_plugin_windows_mcp",
    );
    expect(card.get(".extra-tool-identity").text()).toContain(
      "mcp:runtime:astrbot_plugin_windows_mcp:PowerShell",
    );
    const rows = card.findAll(".args-row");
    expect(rows).toHaveLength(2);
    expect(rows[0].get(".args-key").text()).toContain("command");
    expect(rows[0].get(".args-value").text()).toBe("Get-ChildItem");
    expect(rows[1].get(".args-key").text()).toContain("timeout");
    expect(rows[1].get(".args-value").text()).toBe("30");
    card.unmount();
  });

  it("renders search_extra_tools query keywords as chips", () => {
    const card = mount(ToolCallCard, {
      props: {
        toolCall: {
          name: "search_extra_tools",
          args: { query: "astrbot_execute_shell astrbot_execute_python" },
          result: JSON.stringify({ tools: [] }),
        },
        initialExpanded: true,
      },
      global: { stubs: { ...STUBS, CopyableText: false } },
    });
    expect(card.findAll(".args-chip").map((chip) => chip.text())).toEqual([
      "astrbot_execute_shell",
      "astrbot_execute_python",
    ]);
    card.unmount();
  });

  it("summarizes search_extra_tools results in the collapsed preview", () => {
    const card = mount(ToolCallCard, {
      props: {
        toolCall: {
          name: "search_extra_tools",
          args: { query: "shell" },
          result: JSON.stringify({
            tools: [{ tool_id: "plugin:a:Shell", name: "Shell" }],
          }),
        },
        initialExpanded: false,
      },
      global: { stubs: STUBS },
    });
    expect(card.get(".tool-call-result-preview").text()).toContain(
      "toolDiscovery.foundSummary:1",
    );
    card.unmount();
  });
});

describe("ToolCallCard apply_patch result", () => {
  it("renders one DiffPreview per file with its path", () => {
    const wrapper = mountCard(PATCH_RESULT);
    const diffs = wrapper.findAllComponents(STUBS.DiffPreview);
    expect(diffs).toHaveLength(2);
    expect(diffs[0].props("filePath")).toBe("C:\\w\\a.txt");
    expect(diffs[0].props("content")).toContain("-a");
    expect(diffs[1].props("filePath")).toBe("C:\\w\\b.txt -> C:\\w\\c.txt");
    expect(diffs[1].props("content")).toContain("-b");
    expect(wrapper.findComponent(STUBS.ToolResultView).exists()).toBe(false);
  });

  it("shows a path row for a file without a diff", () => {
    const wrapper = mountCard(PATCH_RESULT);
    const rows = wrapper.findAll(".apply-patch-file-row");
    expect(rows).toHaveLength(1);
    expect(rows[0].text()).toContain("C:\\w\\d.txt");
  });

  it("marks the delete row with the red modifier", () => {
    const wrapper = mountCard(PATCH_RESULT);
    const row = wrapper.find(".apply-patch-file-row");
    expect(row.classes()).toContain("apply-patch-file-row--remove");
  });

  it("keeps plain text rendering for dry-run results", () => {
    const wrapper = mountCard(
      "Dry run: no files were written. 1 files, +1 -1\nUPDATE C:\\w\\a.txt\n",
    );
    expect(wrapper.findAllComponents(STUBS.DiffPreview)).toHaveLength(0);
    expect(wrapper.findComponent(STUBS.ToolResultView).exists()).toBe(true);
  });
});

describe("PTC preview in the reasoning timeline", () => {
  it("keeps run_code in the header and the description and counts below it", async () => {
    const toolCall = {
      name: "run_code", id: "program", ts: 10, finished_ts: 11.1,
      args: { description: "Inspect files", code: "return 7", timeout_ms: 300000 },
      result: "Program failed",
      ptc: {
        status: "failed",
        subcalls: [{ id: "sub-1", name: "astrbot_file_read_tool", status: "completed", result: "file text" }],
      },
    };
    const card = mount(ToolCallCard, { props: { toolCall }, global: { stubs: STUBS } });
    const header = card.get(".tool-call-header");
    expect(header.get(".tool-call-title").text()).toContain("run_code");
    expect(header.text()).not.toContain("Inspect files");
    expect(header.get(".program-status").attributes("data-state")).toBe("failed");
    expect(header.get(".tool-call-duration").text()).toBe("1.1s");
    expect(card.get(".program-summary").text()).toContain("Inspect files");
    expect(card.get(".counts").text()).toContain("ptc.read × 1");
    await card.get(".program-summary").trigger("click");
    expect(card.get('[data-tab="output"]').attributes("aria-pressed")).toBe("true");
    expect(card.get(".details").text()).toContain("Program failed");
    expect(card.get(".retained").text()).toContain("ptc.completedBeforeFailure:1");
    await card.get('[data-tab="subcalls"]').trigger("click");
    expect(card.get("summary").text()).toContain("astrbot_file_read_tool");
    await card.get('[data-tab="code"]').trigger("click");
    expect(card.get(".details pre").text()).toBe("return 7");
    await card.get('[data-tab="arguments"]').trigger("click");
    expect(card.get(".args").text()).toContain("300000");
    await header.trigger("click");
    expect(card.find(".details").exists()).toBe(false);
    card.unmount();
  });

  it("shows an interrupted program's confirmation request without failure styling", () => {
    const toolCall = {
      name: "run_code", id: "program", ts: 10, finished_ts: 11,
      result: "run_code interrupted: User confirmation required.",
      ptc: {
        status: "interrupted",
        subcalls: [{ id: "sub-1", name: "astrbot_apply_patch", status: "not_started" }],
      },
    };
    const card = mount(ToolCallCard, {
      props: { toolCall, initialExpanded: true },
      global: { stubs: STUBS },
    });
    expect(card.get(".program-status").text()).toBe("ptc.interrupted");
    expect(card.get('[data-tab="output"]').attributes("aria-pressed")).toBe("true");
    expect(card.get(".details pre").text()).toBe(toolCall.result);
    expect(card.get(".details pre").classes()).not.toContain("error");
    card.unmount();
  });

  it("keeps the reader's section when a live program fails", async () => {
    const toolCall = {
      id: "live", name: "run_code", ts: 10, args: { code: "return 7" },
      ptc: { status: "running", subcalls: [] },
    };
    const card = mount(ToolCallCard, {
      props: { toolCall, initialExpanded: true, isActive: true },
      global: { stubs: STUBS },
    });
    expect(card.get(".program-status").attributes("data-state")).toBe("running");
    expect(card.find(".purpose").exists()).toBe(false);
    await card.get('[data-tab="code"]').trigger("click");
    await card.setProps({
      toolCall: { ...toolCall, ptc: { status: "failed", finished_ts: 12, subcalls: [] } },
      isActive: false,
    });
    expect(card.get(".program-status").attributes("data-state")).toBe("failed");
    expect(card.get(".tool-call-duration").text()).toBe("2.0s");
    expect(card.get('[data-tab="code"]').attributes("aria-pressed")).toBe("true");
    expect(card.find(".retained").exists()).toBe(false);
    card.unmount();
  });
});

describe("ToolCallCard execution lifetime", () => {
  afterEach(() => { vi.useRealTimers(); });

  it("does not restart a timer for an unfinished historical poll", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(100_000);
    const wrapper = mount(ToolCallCard, {
      props: { toolCall: { id: "poll", name: "astrbot_shell_session", ts: 1 } },
      global: { stubs: STUBS },
    });
    expect(wrapper.find(".tool-call-duration").text()).toBe("toolStatus.interrupted");
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(wrapper.find(".tool-call-duration").text()).toBe("toolStatus.interrupted");
    wrapper.unmount();
  });

  it("starts on active-run recovery and stops when the run ends", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(10_000);
    const wrapper = mount(ToolCallCard, {
      props: { toolCall: { id: "poll", ts: 10 } },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ isActive: true });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(wrapper.find(".tool-call-duration").text()).toBe("5.0s");
    await wrapper.setProps({ isActive: false });
    expect(wrapper.find(".tool-call-duration").text()).toBe("toolStatus.interrupted");
    expect(vi.getTimerCount()).toBe(0);
    wrapper.unmount();
  });

  it("keeps a completed duration fixed and releases its timer", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(10_000);
    const wrapper = mount(ToolCallCard, {
      props: { toolCall: { id: "poll", ts: 10 }, isActive: true },
      global: { stubs: STUBS },
    });
    await wrapper.setProps({ toolCall: { id: "poll", ts: 10, finished_ts: 15, result: "ok" } });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(wrapper.find(".tool-call-duration").text()).toBe("5.0s");
    expect(vi.getTimerCount()).toBe(0);
    wrapper.unmount();
  });

  it("does not label persisted interrupted calls as successful", () => {
    const wrapper = mount(ToolCallCard, {
      props: { toolCall: { id: "poll", ts: 10, finished_ts: 15, status: "interrupted" } },
      global: { stubs: STUBS },
    });
    expect(wrapper.find(".tool-call-duration").text()).toBe("toolStatus.interrupted");
    wrapper.unmount();
  });

  it("keeps timing an explicitly running tool with partial output", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(10_000);
    const wrapper = mount(ToolCallCard, {
      props: { toolCall: { id: "poll", ts: 10, status: "running", result: "partial" }, isActive: true },
      global: { stubs: STUBS },
    });
    await vi.advanceTimersByTimeAsync(1_000);
    expect(wrapper.find(".tool-call-duration").text()).toBe("1.0s");
    wrapper.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
