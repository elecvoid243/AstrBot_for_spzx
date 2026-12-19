import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createPinia } from "pinia";
import { mount } from "@vue/test-utils";
import { nextTick, reactive } from "vue";
import { parse } from "vue/compiler-sfc";
import { expect, it, vi } from "vitest";
import type { ChatRecord } from "@/composables/useMessages";
import ChatMessageList from "./ChatMessageList.vue";
import MarkdownMessagePart from "./message_list_comps/MarkdownMessagePart.vue";
import ReasoningBlock from "./message_list_comps/ReasoningBlock.vue";

const stubs = {
  MarkdownMessagePart: true,
  RegenerateMenu: true,
  "v-btn": true,
  "v-card": true,
  "v-list-item": true,
  "v-list-item-title": true,
  "v-menu": true,
  "v-overlay": true,
  "v-progress-circular": true,
};

it("renders full local timestamps by default and leaves invalid dates blank", async () => {
  const local = "2026-10-23T13:04:05";
  const messages: ChatRecord[] = [local, local, "invalid"].map(
    (created_at, id) => ({
      id,
      created_at,
      content: { type: "bot", message: [{ type: "plain", text: "reply" }] },
    }),
  );
  const wrapper = mount(ChatMessageList, {
    props: { messages },
    global: { plugins: [createPinia()], stubs },
  });
  const timestamps = wrapper.findAll(".message-meta > span");
  const full = "2026-10-23 13:04:05";
  expect(timestamps.map((span) => span.text())).toEqual([full, full, ""]);
  await wrapper.trigger("mousedown", { button: 1 });
  expect(timestamps.map((span) => span.text())).toEqual([full, full, ""]);
  wrapper.unmount();
});

it("shows a live timer below the newest message while the agent runs", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-17T12:00:00"));
  try {
    const messages: ChatRecord[] = [
      {
        id: 1,
        content: { type: "bot", message: [{ type: "plain", text: "working" }] },
      },
    ];
    const wrapper = mount(ChatMessageList, {
      props: { messages, isStreaming: true },
      global: { plugins: [createPinia()], stubs },
    });
    await nextTick();
    expect(wrapper.find(".run-timer-row").exists()).toBe(true);
    // The timer follows the reply inside the message stack, so the
    // 22 px gap between message rows does not become an empty line.
    expect(wrapper.get(".message-stack").element.lastElementChild).toBe(
      wrapper.get(".run-timer-row").element,
    );
    // The old pulse dot is gone: the label carries the heartbeat and
    // three independent SVG icons that light up from left to right.
    expect(wrapper.find(".run-timer-dot").exists()).toBe(false);
    const ellipsis = wrapper.get(".run-timer-ellipsis");
    const dots = wrapper.findAll(".run-timer-ellipsis-dot");
    expect(ellipsis.text()).toBe("");
    expect(dots).toHaveLength(3);
    for (const dot of dots) {
      expect(dot.element.tagName.toLowerCase()).toBe("svg");
      expect(dot.find("circle").exists()).toBe(true);
    }
    await vi.advanceTimersByTimeAsync(1500);
    expect(wrapper.get(".run-timer-duration").text()).toBe("1.5s");
    await wrapper.setProps({ isStreaming: false });
    expect(wrapper.find(".run-timer-row").exists()).toBe(false);
    wrapper.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the live timer running across session switches", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-17T12:00:00"));
  try {
    const messagesA: ChatRecord[] = [
      {
        id: 1,
        content: { type: "bot", message: [{ type: "plain", text: "working" }] },
      },
    ];
    const messagesB: ChatRecord[] = [
      {
        id: 2,
        content: { type: "bot", message: [{ type: "plain", text: "other" }] },
      },
    ];
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: messagesA,
        isStreaming: true,
        sessionId: "timer-session-a",
      },
      global: { plugins: [createPinia()], stubs },
    });
    await nextTick();
    await vi.advanceTimersByTimeAsync(1500);
    expect(wrapper.get(".run-timer-duration").text()).toBe("1.5s");

    await wrapper.setProps({
      messages: messagesB,
      isStreaming: false,
      sessionId: "timer-session-b",
    });
    await vi.advanceTimersByTimeAsync(1000);
    expect(wrapper.find(".run-timer-row").exists()).toBe(false);

    await wrapper.setProps({
      messages: messagesA,
      isStreaming: true,
      sessionId: "timer-session-a",
    });
    await nextTick();
    expect(wrapper.get(".run-timer-duration").text()).toBe("2.5s");

    await wrapper.setProps({ isStreaming: false });
    await wrapper.setProps({ isStreaming: true });
    await nextTick();
    expect(wrapper.get(".run-timer-duration").text()).toBe("0.0s");
    await wrapper.setProps({ isStreaming: false });
    wrapper.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the live timer start when the list is remounted", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-17T12:00:00"));
  try {
    const messages: ChatRecord[] = [
      {
        id: 1,
        content: { type: "bot", message: [{ type: "plain", text: "working" }] },
      },
    ];
    const props = {
      messages,
      isStreaming: true,
      sessionId: "timer-session-remount",
    };
    const first = mount(ChatMessageList, {
      props,
      global: { plugins: [createPinia()], stubs },
    });
    await nextTick();
    await vi.advanceTimersByTimeAsync(1500);
    expect(first.get(".run-timer-duration").text()).toBe("1.5s");
    first.unmount();

    await vi.advanceTimersByTimeAsync(1000);
    const second = mount(ChatMessageList, {
      props,
      global: { plugins: [createPinia()], stubs },
    });
    await nextTick();
    expect(second.get(".run-timer-duration").text()).toBe("2.5s");
    await second.setProps({ isStreaming: false });
    second.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the run timer readout on the chat body font size", () => {
  const source = readFileSync(
    resolve("src/components/chat/ChatMessageList.vue"),
    "utf8",
  );
  const styles = parse(source)
    .descriptor.styles.map((style) => style.content)
    .join("\n");

  expect(styles).toMatch(
    /\.run-timer-row\s*\{[^}]*font-size:\s*var\(--chat-body-font-size/,
  );
  expect(styles).toMatch(
    /\.run-timer-label\s*\{[^}]*color:\s*rgb\(var\(--v-theme-primary\)/,
  );
  expect(styles).toMatch(/\.run-timer-label\s*\{[^}]*background-clip:\s*text/);
  expect(styles).toMatch(
    /\.run-timer-label\s*\{[^}]*animation:\s*run-timer-flow/,
  );
  expect(styles).toMatch(/\.run-timer-label\s*\{[^}]*display:\s*inline-flex/);
  expect(styles).toMatch(/\.run-timer-label\s*\{[^}]*align-items:\s*center/);
  expect(styles).toMatch(
    /\.run-timer-ellipsis\s*\{[^}]*display:\s*inline-flex/,
  );
  expect(styles).toMatch(/\.run-timer-ellipsis\s*\{[^}]*align-items:\s*center/);
  expect(styles).toMatch(/\.run-timer-ellipsis\s*\{[^}]*height:\s*1\.4em/);
  expect(styles).toMatch(/\.run-timer-ellipsis-dot\s*\{[^}]*width:\s*0\.285em/);
  expect(styles).toMatch(
    /\.run-timer-ellipsis-dot\s*\{[^}]*height:\s*0\.285em/,
  );
  expect(styles).toMatch(
    /\.run-timer-ellipsis-dot\s*\{[^}]*fill:\s*currentColor/,
  );
  expect(styles).toMatch(
    /\.run-timer-ellipsis-dot\s*\{[^}]*animation:\s*run-timer-ellipsis-dot\s+1\.2s\s+ease-in-out/,
  );
  expect(styles).not.toMatch(/\.run-timer-dot\b/);
});

it("marks only reasoning blocks with later content while streaming", async () => {
  const messages = reactive<ChatRecord[]>([
    {
      id: 1,
      content: {
        type: "bot",
        message: [
          { type: "think", think: "first" },
          { type: "plain", text: "intermediate" },
          { type: "think", think: "second" },
        ],
      },
    },
  ]);
  const wrapper = mount(ChatMessageList, {
    props: { messages, isStreaming: true },
    global: {
      plugins: [createPinia()],
      stubs: { ...stubs, ReasoningBlock: true },
    },
  });
  const blocks = wrapper.findAllComponents(ReasoningBlock);
  expect(blocks.map((block) => block.props("hasNonReasoningContent"))).toEqual([
    true,
    false,
  ]);
  messages[0].content.message.push({ type: "plain", text: "reply" });
  await nextTick();
  expect(blocks.map((block) => block.props("hasNonReasoningContent"))).toEqual([
    true,
    true,
  ]);
  wrapper.unmount();
});

it("focuses the inline editor, updates the draft and exits on cancel", async () => {
  const messages: ChatRecord[] = [
    {
      id: 1,
      content: { type: "user", message: [{ type: "plain", text: "original" }] },
    },
  ];
  const wrapper = mount(ChatMessageList, {
    attachTo: document.body,
    props: { messages, enableEdit: true },
    global: { plugins: [createPinia()], stubs },
  });
  try {
    await wrapper.get('[icon="mdi-pencil-outline"]').trigger("click");
    expect(wrapper.emitted("openEdit")).toEqual([[messages[0]]]);
    await wrapper.setProps({ editingMessageId: "1", editDraft: "original" });
    await nextTick();
    const editor = wrapper.get("textarea");
    expect(document.activeElement).toBe(editor.element);
    expect(editor.element.selectionStart).toBe("original".length);
    await editor.setValue("new text");
    expect(wrapper.emitted("update:editDraft")).toEqual([["new text"]]);
    await wrapper.setProps({ editDraft: "updated by parent" });
    expect(editor.element.value).toBe("updated by parent");
    await editor.trigger("keydown", { key: "Escape" });
    expect(wrapper.emitted("cancelEdit")).toHaveLength(1);
    await wrapper.setProps({ editingMessageId: null });
    expect(wrapper.find("textarea").exists()).toBe(false);
    expect(wrapper.find('[icon="mdi-pencil-outline"]').exists()).toBe(true);
  } finally {
    wrapper.unmount();
  }
});

it("renders streamed tokens without reevaluating history row templates", async () => {
  // The timestamp is read by the row template even when the markdown child
  // could skip an update. A stable ID keeps it out of the list key.
  const timestamp = vi.fn(() => "2026-10-23T00:00:00Z");
  const messages = reactive<ChatRecord[]>([
    {
      id: 1,
      get created_at() {
        return timestamp();
      },
      content: { type: "bot", message: [{ type: "plain", text: "old" }] },
    },
    {
      id: 2,
      content: { type: "bot", message: [{ type: "plain", text: "live" }] },
    },
  ]);
  const wrapper = mount(ChatMessageList, {
    props: { messages, isStreaming: true },
    global: { plugins: [createPinia()], stubs },
  });
  await nextTick();
  expect(timestamp).toHaveBeenCalled();
  timestamp.mockClear();
  const [old, live] = wrapper.findAllComponents(MarkdownMessagePart);
  const empty = live.props("refs");
  messages[1].content.message[0].text += " token";
  await nextTick();
  expect(live.props("content")).toBe("live token");
  expect(live.props("refs")).toBe(empty);
  expect(timestamp).not.toHaveBeenCalled();

  messages[1].content.refs = [{ url: "https://example.org", title: "live" }];
  await nextTick();
  const liveRefs = live.props("refs");
  messages[1].content.message.push({ type: "plain", text: "more" });
  await nextTick();
  const last = wrapper.findAllComponents(MarkdownMessagePart)[2];
  expect(last.props("content")).toBe("more");
  expect(last.props("refs")).toBe(liveRefs);
  expect(live.props("refs")).toBe(liveRefs);
  expect(timestamp).not.toHaveBeenCalled();

  messages[0].content.message[0].text = "edited";
  messages[0].content.refs = {
    used: [{ url: "https://example.org", title: "A" }],
  };
  await nextTick();
  expect(old.props("content")).toBe("edited");
  expect(old.props("refs")).toMatchObject({ used: [{ title: "A" }] });
  const beforeEdit = old.props("refs");
  messages[0].content.refs.used[0].title = "B";
  await nextTick();
  expect(old.props("refs")).not.toBe(beforeEdit);
  expect(old.props("refs")).toMatchObject({ used: [{ title: "B" }] });
  await wrapper.setProps({ isDark: true });
  expect(old.props("isDark")).toBe(true);
  wrapper.unmount();
});

it("tracks the first matching quote target across edits and same-ID replacements", async () => {
  const messages = reactive<ChatRecord[]>([
    {
      id: 1,
      content: { type: "bot", message: [{ type: "plain", text: "first" }] },
    },
    {
      id: "1",
      content: { type: "bot", message: [{ type: "plain", text: "second" }] },
    },
    {
      id: 2,
      content: {
        type: "user",
        message: [
          { type: "reply", message_id: "1" },
          { type: "reply", message_id: 1, selected_text: "selection" },
        ],
      },
    },
  ]);
  const wrapper = mount(ChatMessageList, {
    props: { messages },
    global: { plugins: [createPinia()], stubs },
  });
  const quotes = wrapper.findAll(".reply-quote span");
  expect(quotes.map((quote) => quote.text())).toEqual(["first", "selection"]);
  messages[0].content.message[0].text = "edited";
  await nextTick();
  expect(quotes[0].text()).toBe("edited");
  messages[0] = {
    id: 1,
    content: { type: "bot", message: [{ type: "plain", text: "replacement" }] },
  };
  await nextTick();
  expect(quotes[0].text()).toBe("replacement");
  expect(quotes[1].text()).toBe("selection");
  expect(wrapper.getComponent(MarkdownMessagePart).props("content")).toBe(
    "replacement",
  );
  wrapper.unmount();
});

it("distinguishes the last saved user row from the last input for retries", async () => {
  const messages = reactive<ChatRecord[]>([
    {
      id: 1,
      content: { type: "user", message: [{ type: "plain", text: "saved" }] },
    },
    {
      id: "local-2",
      content: { type: "user", message: [{ type: "plain", text: "pending" }] },
    },
    {
      id: 3,
      llm_checkpoint_id: "turn",
      content: { type: "bot", message: [{ type: "plain", text: "reply" }] },
    },
  ]);
  const wrapper = mount(ChatMessageList, {
    props: { messages, enableEdit: true, enableRegenerate: true },
    global: { plugins: [createPinia()], stubs },
  });
  const edit = '[icon="mdi-pencil-outline"]';
  expect(wrapper.get('[data-message-id="1"]').find(edit).exists()).toBe(true);
  expect(wrapper.find("regenerate-menu-stub").exists()).toBe(true);
  messages[1].content.agent_source = {
    kind: "agent",
    account_id: "account",
    login_name: "alice",
    session_id: "source",
    display_name: "Research",
    remote: true,
  };
  await nextTick();
  expect(wrapper.find("regenerate-menu-stub").exists()).toBe(false);
  expect(wrapper.find(edit).exists()).toBe(true);
  messages[1].id = 2;
  await nextTick();
  expect(wrapper.find(edit).exists()).toBe(false);
  delete messages[1].content.agent_source;
  await nextTick();
  expect(wrapper.get('[data-message-id="2"]').find(edit).exists()).toBe(true);
  expect(wrapper.find("regenerate-menu-stub").exists()).toBe(true);
  messages[2].llm_checkpoint_id = null;
  await nextTick();
  expect(wrapper.find("regenerate-menu-stub").exists()).toBe(false);
  wrapper.unmount();
});
