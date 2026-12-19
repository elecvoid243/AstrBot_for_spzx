import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";
import { beforeEach, describe, expect, it } from "vitest";
import {
  CHAT_FONT_SIZE_STORAGE_KEY,
  useChatFontSizeStore,
} from "@/stores/chatFontSize";
import ChatFontSizeMenuItem from "./ChatFontSizeMenuItem.vue";

const stubs = {
  "v-list-item": {
    template:
      '<div class="v-list-item-stub"><slot name="prepend" /><slot /><slot name="append" /></div>',
  },
  "v-list-item-title": {
    template: '<span class="v-list-item-title-stub"><slot /></span>',
  },
  "v-list-item-subtitle": {
    template: '<span class="v-list-item-subtitle-stub"><slot /></span>',
  },
};

let pinia: ReturnType<typeof createPinia>;

beforeEach(() => {
  localStorage.clear();
  pinia = createPinia();
  setActivePinia(pinia);
});

function mountItem() {
  return mount(ChatFontSizeMenuItem, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs },
  });
}

function inputValue(input: { element: Element }) {
  return (input.element as HTMLInputElement).value;
}

describe("ChatFontSizeMenuItem", () => {
  it("shows the saved value, native bounds, and the allowed range", () => {
    localStorage.setItem(CHAT_FONT_SIZE_STORAGE_KEY, "18");
    pinia = createPinia();
    setActivePinia(pinia);
    const wrapper = mountItem();
    const input = wrapper.get('[data-test="chat-font-size-input"]');
    const hint = wrapper.get('[data-test="chat-font-size-hint"]');

    expect(inputValue(input)).toBe("18");
    expect(input.attributes("type")).toBe("number");
    expect(input.attributes("min")).toBe("12");
    expect(input.attributes("max")).toBe("18");
    expect(input.attributes("step")).toBe("1");
    expect(hint.text()).toContain("范围 12–18 px");
    wrapper.unmount();
  });

  it("applies and persists a valid value without a save action", async () => {
    const wrapper = mountItem();
    const store = useChatFontSizeStore();
    const input = wrapper.get('[data-test="chat-font-size-input"]');

    await input.setValue("16");

    expect(store.fontSize).toBe(16);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBe("16");
    expect(input.attributes("aria-invalid")).toBeUndefined();
    expect(wrapper.get('[data-test="chat-font-size-hint"]').text()).toContain(
      "范围 12–18 px",
    );
    wrapper.unmount();
  });

  it("does not apply partial or out-of-range input and restores it on blur", async () => {
    const wrapper = mountItem();
    const store = useChatFontSizeStore();
    const input = wrapper.get('[data-test="chat-font-size-input"]');
    const hint = wrapper.get('[data-test="chat-font-size-hint"]');

    await input.setValue("2");
    expect(store.fontSize).toBe(14);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBeNull();
    expect(input.attributes("aria-invalid")).toBe("true");
    expect(hint.text()).toContain("请输入 12–18 的整数");

    await input.setValue("19");
    expect(store.fontSize).toBe(14);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBeNull();

    await input.trigger("blur");
    expect(inputValue(input)).toBe("14");
    expect(input.attributes("aria-invalid")).toBeUndefined();
    expect(hint.text()).toContain("范围 12–18 px");
    wrapper.unmount();
  });

  it("continues from an invalid draft to a valid value", async () => {
    const wrapper = mountItem();
    const store = useChatFontSizeStore();
    const input = wrapper.get('[data-test="chat-font-size-input"]');

    await input.setValue("2");
    expect(input.attributes("aria-invalid")).toBe("true");

    await input.setValue("18");
    expect(store.fontSize).toBe(18);
    expect(input.attributes("aria-invalid")).toBeUndefined();
    wrapper.unmount();
  });

  it("resets an invalid draft when Enter commits the field", async () => {
    const wrapper = mountItem();
    const input = wrapper.get('[data-test="chat-font-size-input"]');
    (input.element as HTMLInputElement).focus();
    await input.setValue("99");

    await input.trigger("keydown", { key: "Enter" });

    expect(inputValue(input)).toBe("14");
    expect(input.attributes("aria-invalid")).toBeUndefined();
    expect(wrapper.find('[data-test="chat-font-size-hint"]').text()).toContain(
      "范围 12–18 px",
    );
    wrapper.unmount();
  });

  it("follows a value changed outside the control", async () => {
    const wrapper = mountItem();
    const store = useChatFontSizeStore();
    const input = wrapper.get('[data-test="chat-font-size-input"]');

    store.setFontSize(16);
    await nextTick();

    expect(inputValue(input)).toBe("16");
    wrapper.unmount();
  });
});
