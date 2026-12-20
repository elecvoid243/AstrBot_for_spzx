import { mount } from "@vue/test-utils";
import { expect, it, vi } from "vitest";
import { mergePtcTrace } from "@/composables/ptcTrace";
import ToolCallCard from "./ToolCallCard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

it("keeps previews on the original subcalls after out-of-order completion and reload", () => {
  const parent = { id: "program", name: "run_code", ptc: { status: "running", subcalls: [] } };
  const record = { content: { message: [{ tool_calls: [parent] }] } };
  for (const id of ["a", "b"]) {
    mergePtcTrace(record, {
      id: parent.id, status: "running",
      subcall: { id, name: "astrbot_file_read_tool", status: "queued" },
    });
  }
  for (const [i, id] of ["b", "a"].entries()) {
    mergePtcTrace(record, {
      id: parent.id, status: "running",
      image_attachment_ids: ["second", "first"].slice(0, i + 1),
      subcall: { id, status: "completed", image_indices: [i] },
    });
  }
  mergePtcTrace(record, { id: parent.id, status: "completed" });
  const wrapper = mount(ToolCallCard, {
    props: { toolCall: JSON.parse(JSON.stringify(parent)), initialExpanded: true, inert: true },
    global: {
      stubs: {
        "v-icon": true,
        ToolCallImage: {
          props: ["attachmentId", "inert"],
          template: "<span>{{ attachmentId }} {{ inert }}</span>",
        },
      },
    },
  });
  const calls = wrapper.findAll("details");
  expect(calls[0].text()).toContain("first true");
  expect(calls[1].text()).toContain("second true");
  wrapper.unmount();
});
