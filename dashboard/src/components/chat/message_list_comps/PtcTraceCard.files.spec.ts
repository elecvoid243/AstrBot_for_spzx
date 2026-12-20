import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { expect, it, vi } from "vitest";
import { collectFileChanges } from "@/utils/fileChangeTool";
import ToolCallCard from "./ToolCallCard.vue";
import FileChangeCard from "./FileChangeCard.vue";
import FileApprovalCard from "./FileApprovalCard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));
vi.mock("@/composables/useOpenOnDisk", () => ({
  useOpenOnDisk: () => ({ opening: false }),
}));

it("identifies the same program and subcall in the approval and collapsed trace", () => {
  const id = "1234567890abcdef:6";
  const name = "astrbot_file_write_tool";
  const card = mount(FileApprovalCard, {
    props: { card: {
      request_id: "a", run_id: "r", session_id: "s", call_id: "c", ptc_subcall_id: id,
      operation: "create", tool: name, initiator: "u", cwd: ".", mode: "readonly",
      details: { path: "a" }, decision: "pending", execution: "not_started", expires_at: 1000,
    } },
    global: { plugins: [createPinia()], stubs: { VBtn: true } },
  });
  const trace = mount(ToolCallCard, {
    props: { toolCall: {
      id: "outer", name: "run_code", ptc: { status: "running",
        subcalls: [{ id, name, status: "running", approval: "pending" }] },
    }, inert: true },
    global: { stubs: { "v-icon": true, "v-progress-circular": true } },
  });
  expect(card.text()).toContain("run_code 12345678 · #6");
  expect(trace.text()).toContain("run_code 12345678 · #6");
  expect(trace.text()).toContain("fileApproval.pending");
  card.unmount();
  trace.unmount();
});

it("shows each committed file once after a failed program reload, independent of clipped text", async () => {
  const diff = "@@ -1 +1 @@\n-old\n+" + "x".repeat(70000);
  const files = [
    { path: "a", kind: "update", diff, added: 1, removed: 1 },
    { path: "b", kind: "add", diff: "+b", added: 1, removed: 0 },
    { path: "c", kind: "delete", diff: "-c", added: 0, removed: 1 },
    { path: "d", move_to: "e", kind: "update", diff: "", added: 0, removed: 0 },
  ];
  const patch = { name: "astrbot_apply_patch", status: "completed", result: "result truncated" };
  const subcalls = [
    { ...patch, id: "1", file_diff: { mode: "preview", files } },
    { ...patch, id: "2", file_diff: { mode: "applied", files } },
    { ...patch, id: "3", name: "astrbot_file_edit_tool", file_diff: { mode: "edit", path: "f", diff } },
    { ...patch, id: "4", name: "astrbot_file_write_tool", args: { content: "1\n2" }, file_diff: { mode: "write", path: "g" } },
    { ...patch, id: "5", name: "astrbot_file_remove", file_diff: { mode: "remove", path: "h" } },
    ...["failed", "not_started", "uncertain"].map(status => ({
      id: status, name: "astrbot_file_write_tool", status, args: { path: "blocked" },
    })),
  ];
  const toolCall = JSON.parse(JSON.stringify({
    id: "outer", name: "run_code", finished_ts: 5, ptc: { status: "failed", subcalls },
  }));
  const parts = [{ type: "tool_call", tool_calls: [toolCall] }];
  const entries = collectFileChanges(parts);
  expect(entries.map(e => e.filePath)).toEqual(["a", "b", "c", "e", "f", "g", "h"]);
  expect(entries[5].lineCount).toBe(2);
  expect(new Set(entries.map(e => e.callId)).size).toBe(7);
  expect(collectFileChanges(parts, false)).toEqual([]);

  const wrapper = mount(ToolCallCard, {
    props: { toolCall, inert: true },
    global: { stubs: { "v-icon": true, "v-progress-circular": true, DiffPreview: true } },
  });
  expect(wrapper.find(".ptc .details").exists()).toBe(false);
  expect(wrapper.find(".ptc [data-state=failed]").exists()).toBe(true);
  const cards = wrapper.findAllComponents(FileChangeCard);
  expect(cards).toHaveLength(7);
  for (const i of [0, 4]) {
    await cards[i].get(".file-change-card-header").trigger("click");
    expect(cards[i].get("diff-preview-stub").attributes("content")).toBe(diff);
  }
  await wrapper.get(".ptc > button").trigger("click");
  expect(wrapper.get('[data-tab="output"]').attributes("aria-pressed")).toBe("true");
  await wrapper.get('[data-tab="subcalls"]').trigger("click");
  expect(wrapper.findAll("details diff-preview-stub")).toHaveLength(4);
  expect(wrapper.findAllComponents(FileChangeCard)).toHaveLength(7);
  wrapper.unmount();
});
