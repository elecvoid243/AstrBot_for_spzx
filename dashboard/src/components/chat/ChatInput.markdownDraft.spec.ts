// 2026-12-09: the composer markdown switch.
//
// With the switch on, an idle draft is shown RENDERED inside the composer, and
// clicking it hands the raw field back for editing. A regression here either
// hides the draft behind a block the user cannot edit, or keeps sending a
// rendered copy instead of the text the user typed.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { createVuetify } from "vuetify";
import { mount } from "@vue/test-utils";
import { chatApi, commandApi } from "@/api/v1";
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

function mountComposer(prompt: string) {
  return mount(ChatInput, {
    props: {
      prompt,
      stagedImagesUrl: [],
      stagedAudioUrl: "",
      disabled: false,
      enableStreaming: true,
      isRecording: false,
      isRunning: false,
      sessionId: "session-1",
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

// happy-dom does not resolve computed visibility, so VTU isVisible() reports a
// display:none field as visible; assert the inline style v-show writes instead.
function rawFieldHidden(wrapper: ReturnType<typeof mountComposer>): boolean {
  const field = wrapper.get("input.chat-text-input").element as HTMLElement;
  return field.style.display === "none";
}

describe("composer markdown switch", () => {
  it("renders an idle draft inside the composer and hides the raw field", () => {
    const wrapper = mountComposer("## 标题\n\n正文");

    expect(wrapper.find(".composer-markdown-body").exists()).toBe(true);
    expect(rawFieldHidden(wrapper)).toBe(true);
    wrapper.unmount();
  });

  it("hands the raw field back when the rendered draft is clicked", async () => {
    const wrapper = mountComposer("## 标题");

    await wrapper.get(".composer-markdown-body").trigger("click");
    await wrapper.vm.$nextTick();

    expect(rawFieldHidden(wrapper)).toBe(false);
    wrapper.unmount();
  });

  it("shows plain text when the switch was turned off", () => {
    localStorage.setItem("chatui.markdownComposer", "off");
    const wrapper = mountComposer("## 标题");

    expect(wrapper.find(".composer-markdown-body").exists()).toBe(false);
    expect(rawFieldHidden(wrapper)).toBe(false);
    wrapper.unmount();
  });

  it("remembers the switch in localStorage", async () => {
    const wrapper = mountComposer("## 标题");

    await wrapper.get('button[aria-label="Markdown 预览"]').trigger("click");
    expect(localStorage.getItem("chatui.markdownComposer")).toBe("off");
    expect(wrapper.find(".composer-markdown-body").exists()).toBe(false);

    await wrapper.get('button[aria-label="Markdown 预览"]').trigger("click");
    expect(localStorage.getItem("chatui.markdownComposer")).toBe("on");
    expect(wrapper.find(".composer-markdown-body").exists()).toBe(true);
    wrapper.unmount();
  });

  it("never renders an empty draft", () => {
    const wrapper = mountComposer("");

    expect(wrapper.find(".composer-markdown-body").exists()).toBe(false);
    wrapper.unmount();
  });
});
