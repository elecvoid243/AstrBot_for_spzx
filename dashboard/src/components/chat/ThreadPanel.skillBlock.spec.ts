// Author: elecvoid243, 2026-12-12
// ThreadPanel: the outgoing "[Requested skills]" block must carry the skill
// name (and namespace) the user picked, never the opaque id the composer
// queues. The model reads that block as part of the user message.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { getThreadMock, fetchMock } = vi.hoisted(() => ({
  getThreadMock: vi.fn(),
  fetchMock: vi.fn(),
}));

vi.mock("@/api/v1", () => ({
  fileApi: { upload: vi.fn() },
  chatApi: {
    getThread: getThreadMock,
    resumeRunStreamUrl: (runId: string) => `/runs/${runId}/stream`,
    stopThread: vi.fn(),
    sendThreadMessageUrl: (threadId: string) => `/threads/${threadId}/messages`,
  },
}));
vi.mock("@/api/http", () => ({ fetchWithAuth: fetchMock }));
// The skill guide singleton resolves a queued id to the skill name; the
// panel must use that resolver instead of writing the raw id.
vi.mock("@/composables/useSkillGuide", () => ({
  useSkillGuide: () => ({
    skillLabel: (id: string) =>
      id === "skill_abc123" ? "design:brainstorming" : id,
  }),
}));

import ThreadPanel from "./ThreadPanel.vue";
import type { ChatThread } from "@/composables/useMessages";

const THREAD: ChatThread = {
  thread_id: "thread-1",
  parent_session_id: "session-1",
  parent_message_id: 0,
  base_checkpoint_id: "",
  selected_text: "quoted",
  created_at: "2026-12-12T00:00:00+00:00",
  updated_at: "2026-12-12T00:00:00+00:00",
};

const VBtnStub = defineComponent({
  name: "VBtn",
  props: { icon: { type: String, default: "" } },
  emits: ["click"],
  setup(props, { emit }) {
    return () =>
      h("button", {
        class: "v-btn-stub",
        "data-icon": props.icon,
        onClick: () => emit("click"),
      });
  },
});

function mountPanel() {
  return mount(ThreadPanel, {
    props: { modelValue: true, thread: THREAD, isDark: false },
    global: {
      stubs: {
        ChatMessageList: true,
        ChatInput: defineComponent({
          name: "ChatInput",
          props: { disabled: Boolean, stagedFiles: Array },
          emits: ["send-command", "stop", "send", "file-select"],
          setup(props, { expose }) {
            expose({
              prepareConfig: async () => "profile-a",
              getCurrentSelection: () => ({}),
              getThinkingEffort: () => "",
            });
            return () =>
              h("chat-input-stub", { disabled: String(props.disabled) });
          },
        }),
        ProviderModelMenu: true,
        VBtn: VBtnStub,
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  getThreadMock.mockReset();
  getThreadMock.mockResolvedValue({ data: { data: { history: [] } } });
  fetchMock.mockReset();
  fetchMock.mockResolvedValue({
    ok: true,
    body: new ReadableStream({
      start(controller) {
        controller.close();
      },
    }),
  });
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("ThreadPanel requested-skills block", () => {
  it("sends the skill name and namespace instead of the queued id", async () => {
    const wrapper = mountPanel();
    await flushPromises();
    wrapper
      .getComponent({ name: "ChatInput" })
      .vm.$emit("send", ["skill_abc123"]);
    await flushPromises();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const payload = JSON.parse(fetchMock.mock.calls[0][1].body);
    const text = payload.message[0].text;
    expect(text).toContain("[Requested skills]");
    expect(text).toContain("- `design:brainstorming`");
    expect(text).not.toContain("skill_abc123");
    wrapper.unmount();
  });
});
