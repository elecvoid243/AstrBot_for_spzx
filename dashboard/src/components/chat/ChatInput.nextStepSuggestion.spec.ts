// 2026-12-09: the next-step suggestion in the composer.
//
// It is rendered as the placeholder of an empty composer and accepted with Tab,
// which fills the draft WITHOUT sending. These tests pin that contract, because
// a regression here would either send a message the user never wrote or swallow
// their Tab key.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { createVuetify } from "vuetify";
import { mount } from "@vue/test-utils";
import { chatApi, commandApi } from "@/api/v1";
import { useNextStepSuggestionStore } from "@/stores/nextStepSuggestion";
import ChatInput from "./ChatInput.vue";

const Button = defineComponent({
  setup(_, { attrs, slots }) {
    return () => h("button", attrs, slots.default?.());
  },
});
const Tooltip = defineComponent({
  setup(_, { slots }) {
    return () => h("span", slots.activator?.({ props: {} }) || slots.default?.());
  },
});

const SESSION = "session-1";
const SUGGESTION = "Run the backend tests and report back";

function mountComposer(
  props: Record<string, unknown> = {},
  prompt = "",
) {
  return mount(ChatInput, {
    props: {
      prompt,
      stagedImagesUrl: [],
      stagedAudioUrl: "",
      disabled: false,
      enableStreaming: true,
      isRecording: false,
      isRunning: false,
      sessionId: SESSION,
      enableNextStepSuggestion: true,
      ...props,
    },
    global: {
      plugins: [createVuetify()],
      stubs: {
        VBtn: Button,
        VTooltip: Tooltip,
        VTextarea: true,
        VProgressLinear: true,
        VListItemTitle: true,
        VListItem: true,
        VProgressCircular: true,
        VOverlay: true,
        ProjectLoadDialog: true,
        ThinkingEffortLevelsDialog: true,
        QuickMessagesDialog: true,
        CommentsPreviewDialog: true,
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  vi.spyOn(chatApi, "getUiSettings").mockResolvedValue({
    data: { status: "ok", data: { can_edit: false } },
  } as never);
  vi.spyOn(chatApi, "listModels").mockResolvedValue({
    data: { status: "ok", data: [] },
  } as never);
  vi.spyOn(chatApi, "listConfigs").mockResolvedValue({
    data: { status: "ok", data: { info_list: [] } },
  } as never);
  vi.spyOn(commandApi, "list").mockResolvedValue({
    data: { status: "ok", data: [] },
  } as never);
});

describe("next-step suggestion in the composer", () => {
  it("shows the suggestion as the placeholder and fills it with Tab", async () => {
    const store = useNextStepSuggestionStore();
    store.entries[SESSION] = { text: SUGGESTION, generatedAt: Date.now() };
    const wrapper = mountComposer();

    const field = wrapper.get("input.chat-text-input");
    expect(field.attributes("placeholder")).toBe(SUGGESTION);
    expect(wrapper.find(".composer-suggestion-badge").exists()).toBe(true);

    await field.trigger("keydown", { key: "Tab" });

    // Tab fills the draft and never sends it.
    expect(wrapper.emitted("update:prompt")?.at(-1)).toEqual([SUGGESTION]);
    expect(wrapper.emitted("send")).toBeUndefined();
    wrapper.unmount();
  });

  it("gives the Tab key back once the draft has text", async () => {
    const store = useNextStepSuggestionStore();
    store.entries[SESSION] = { text: SUGGESTION, generatedAt: Date.now() };
    const wrapper = mountComposer({}, "half written");

    const field = wrapper.get("input.chat-text-input");
    expect(field.attributes("placeholder")).toBe("想问什么都可以");
    await field.trigger("keydown", { key: "Tab" });

    expect(wrapper.emitted("update:prompt")).toBeUndefined();
    wrapper.unmount();
  });

  it("hides the suggestion once the user closes it with Escape", async () => {
    const store = useNextStepSuggestionStore();
    store.entries[SESSION] = { text: SUGGESTION, generatedAt: Date.now() };
    const wrapper = mountComposer();

    const field = wrapper.get("input.chat-text-input");
    await field.trigger("keydown", { key: "Escape" });
    await wrapper.vm.$nextTick();

    expect(field.attributes("placeholder")).toBe("想问什么都可以");
    expect(store.suggestionFor(SESSION)).toBe("");
    wrapper.unmount();
  });

  it("ignores a stored suggestion when the composer did not opt in", async () => {
    const store = useNextStepSuggestionStore();
    store.entries[SESSION] = { text: SUGGESTION, generatedAt: Date.now() };
    const wrapper = mountComposer({ enableNextStepSuggestion: false });

    expect(wrapper.get("input.chat-text-input").attributes("placeholder")).toBe(
      "想问什么都可以",
    );
    wrapper.unmount();
  });
});
