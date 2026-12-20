// Capsule vs a still-answerable ask_user_choice box (author: elecvoid243,
// 2026-09-28).
//
// The collapsed capsule renders only the reply region, and that region drops
// its `interactive_choice` parts — the box is "review history" once the run
// continued past it. A box that is still waiting for an answer must therefore
// keep its whole message out of the collapse.
//
// Tab liveness (`is-streaming`) is not a safe gate for that: a page reload
// drops the run's SSE connection (or the run is gone entirely — the server
// restarted, the answer came from another tab, reconcile has not caught up),
// and the pill then appeared while the box was still waiting, hiding it
// behind the capsule until the user happened to expand it. The reported bug.
//
// The gate reads the same state machine `InteractiveChoiceBox` renders from:
// a submitted / cancelled / ignored box is terminal and may fold.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import axios from "axios";
import FileApprovalQueue from "./FileApprovalQueue.vue";
import { useAuthStore } from "@/stores/auth";
import { useFileApprovalStore } from "@/stores/fileApproval";
import { mount } from "@vue/test-utils";
import { defineComponent, h } from "vue";
import ChatMessageList from "@/components/chat/ChatMessageList.vue";
import type { ChatContent, ChatRecord } from "@/composables/useMessages";

const storeMock = vi.hoisted(() => ({
  activeChoices: {} as Record<string, Record<string, unknown>>,
  hydrate: vi.fn(),
  injectOrphans: () => 0,
  isIgnored: () => false,
  isCancelled: vi.fn(() => false),
  getSubmissionState: vi.fn(() => undefined as unknown),
  markIgnored: vi.fn(),
  addChoice: vi.fn(),
  submitChoice: vi.fn(),
  cancelChoice: vi.fn(),
  reconcile: vi.fn(),
}));

vi.mock("@/stores/interactiveChoice", () => ({
  useInteractiveChoiceStore: () => storeMock,
}));
vi.mock("@/stores/interactiveChoiceAttention", () => ({
  useInteractiveChoiceAttentionStore: () => ({ clearByUmo: vi.fn() }),
}));

const THINK = { type: "think", think: "pondering" };
const TEXT = (text: string) => ({ type: "plain", text });
const CHOICE = {
  type: "interactive_choice",
  request_id: "bc6bb8b4-8fa5-42dd-889c-86e3c6f3815a",
  prompt: "方案已给出，请确认实施范围",
  options: [
    { id: "a", label: "A" },
    { id: "b", label: "B" },
  ],
};

/** A finished turn whose reply text carries a trailing choice box. */
function botRecordWithChoice(id: number): ChatRecord {
  return {
    id,
    content: {
      type: "bot",
      message: [THINK, TEXT("实测结论很关键，方案可以落地了。"), CHOICE],
    } as ChatContent,
  };
}

function passthrough(name: string) {
  return defineComponent({
    name,
    setup: (_props, { slots }) => () => h("div", { class: name }, slots.default?.()),
  });
}

const vuetifyStubs = Object.fromEntries(
  [
    "v-avatar",
    "v-btn",
    "v-card",
    "v-list-item",
    "v-list-item-title",
    "v-menu",
    "v-overlay",
    "v-progress-circular",
  ].map((tag) => [tag, passthrough(tag)]),
);

/** Post-refresh mount: history only, no live run attached to the tab. */
function mountList() {
  return mount(ChatMessageList, {
    props: {
      messages: [botRecordWithChoice(8)],
      currentUmo: "webchat:FriendMessage:webchat!u!c",
      isStreaming: false,
    },
    global: { components: vuetifyStubs },
  });
}

describe("ChatMessageList capsule vs a pending choice box", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    storeMock.isCancelled.mockReturnValue(false);
    storeMock.getSubmissionState.mockReturnValue(undefined);
  });

  it("pins a pending approval and shows the result only on its matching message", async () => {
    const wrapper = mountList();
    const store = useFileApprovalStore();
    const card = {
      session_id: "c", request_id: "nonce", run_id: "run", call_id: "invocation",
      tool: "astrbot_file_write_tool", operation: "create", initiator: "admin",
      cwd: "C:/work", mode: "readonly", decision: "pending", execution: "not_started",
      details: { path: "C:/work/report.txt", content: "<b>exact</b>", encoding: "utf-8", reason: "report" },
      expires_at: Date.now() / 1000 + 1800,
    };
    store.receive("c", card);
    await wrapper.setProps({ sessionId: "c" });
    expect(wrapper.find(".file-approval").exists()).toBe(false);
    const msg = botRecordWithChoice(8);
    msg.id = "local-bot-run";
    await wrapper.setProps({ messages: [msg] });
    expect(wrapper.find(".file-approval").exists()).toBe(false);
    useAuthStore().role = "admin";
    const queue = mount(FileApprovalQueue, {
      props: { sessionId: "c" },
      global: { components: vuetifyStubs },
    });
    expect(queue.get(".file-approval pre").text()).toBe("<b>exact</b>");
    expect(queue.findAll(".file-approval__actions button")).toHaveLength(2);
    store.receive("c", {
      ...card, operation: "patch", mode: "workspace",
      details: { changes: [
        { operation: "edit", path: "C:/work/local.txt", diff: "-a", requires_approval: false },
        { operation: "move_destination", path: "C:/outside/new.txt", diff: "+<b>text</b>" },
      ] },
    });
    await wrapper.vm.$nextTick();
    expect(queue.get(".file-approval").text()).toContain("C:/outside/new.txt");
    expect(queue.findAll(".file-approval pre").map(block => block.text())).toEqual(["-a", "+<b>text</b>"]);
    expect(queue.find(".file-approval pre b").exists()).toBe(false);
    store.receive("c", { ...card, decision: "once", execution: "succeeded" });
    await wrapper.vm.$nextTick();
    expect(queue.find(".file-approval").exists()).toBe(false);
    expect(wrapper.get(".file-approval").text()).toContain("report.txt");
    expect(wrapper.find(".file-approval__actions").exists()).toBe(false);
    await wrapper.setProps({ messages: [botRecordWithChoice(8)] });
    expect(wrapper.find(".file-approval").exists()).toBe(false);
    queue.unmount();
  });

  it("restores a second page, switches sessions and clears stale actions after restart", async () => {
    const card = {
      session_id: "c", request_id: "nonce", run_id: "run", call_id: "invocation",
      tool: "astrbot_file_write_tool", operation: "create", initiator: "admin",
      cwd: "C:/work", mode: "readonly", decision: "pending", execution: "not_started",
      details: { path: "C:/work/report.txt" }, expires_at: Date.now() / 1000 + 1800,
    };
    const first = mountList();
    const firstStore = useFileApprovalStore();
    const message = botRecordWithChoice(42);
    message.content.approvalRunId = "run";
    await first.setProps({ sessionId: "c", messages: [message] });
    firstStore.receive("c", card);
    setActivePinia(createPinia());
    useAuthStore().role = "admin";
    const second = mount(FileApprovalQueue, {
      props: { sessionId: "c" },
      global: { components: vuetifyStubs },
    });
    const secondStore = useFileApprovalStore();
    const get = vi.spyOn(axios, "get").mockResolvedValue({
      data: { data: { cards: [card], results: {} } },
    });
    try {
      expect(second.find(".file-approval").exists()).toBe(false);
      await secondStore.refresh();
      await second.vm.$nextTick();
      expect(second.get(".file-approval").text()).toContain("report.txt");
      await second.setProps({ sessionId: "other" });
      expect(second.find(".file-approval").exists()).toBe(false);
      await second.setProps({ sessionId: "c" });
      expect(second.findAll(".file-approval__actions button")).toHaveLength(2);
      firstStore.receive("c", { ...card, decision: "deny" });
      get.mockResolvedValue({ data: { data: { cards: [], results: {} } } });
      await secondStore.refresh();
      await second.vm.$nextTick();
      expect(first.get(".file-approval").text()).toContain("report.txt");
      expect(first.find(".file-approval__actions").exists()).toBe(false);
      expect(second.find(".file-approval").exists()).toBe(false);
    } finally {
      get.mockRestore();
      first.unmount();
      second.unmount();
    }
  });

  it("keeps the box on screen while it still waits for an answer", () => {
    const wrapper = mountList();
    expect(wrapper.find(".agent-work-pill").exists()).toBe(false);
    expect(wrapper.find(".interactive-choice-box").exists()).toBe(true);
  });

  it("collapses the box once it was answered, keeping it reviewable", async () => {
    storeMock.getSubmissionState.mockReturnValue({
      kind: "option",
      optionId: "a",
    });
    const wrapper = mountList();
    expect(wrapper.find(".agent-work-pill").exists()).toBe(true);
    expect(wrapper.find(".interactive-choice-box").exists()).toBe(false);
    // The capsule is the review path the collapse design promises: expanding
    // it renders the box again through the normal choice-box component.
    await wrapper.find(".agent-work-pill").trigger("click");
    expect(wrapper.find(".interactive-choice-box").exists()).toBe(true);
  });

  it("collapses the box once the server cancelled it", () => {
    storeMock.isCancelled.mockReturnValue(true);
    const wrapper = mountList();
    expect(wrapper.find(".agent-work-pill").exists()).toBe(true);
  });

  it("reconciles once a history page carrying a box arrives", async () => {
    // History is fetched asynchronously, so the mount-time reconcile usually
    // runs against an empty list and the boxes it mirrors are never checked
    // against the backend's pending list.
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [] as ChatRecord[],
        currentUmo: "webchat:FriendMessage:webchat!u!c",
        isStreaming: false,
      },
      global: { components: vuetifyStubs },
    });
    expect(storeMock.reconcile).toHaveBeenCalledTimes(1);

    await wrapper.setProps({ messages: [botRecordWithChoice(8)] });
    expect(storeMock.reconcile).toHaveBeenCalledTimes(2);
    expect(storeMock.reconcile).toHaveBeenLastCalledWith(
      "webchat:FriendMessage:webchat!u!c",
    );

    // A later mutation that brings no new box must not re-ask the server —
    // the watcher fires for every streamed chunk.
    await wrapper.setProps({
      messages: [
        botRecordWithChoice(8),
        { id: 9, content: { type: "bot", message: [TEXT("more")] } as ChatContent },
      ],
    });
    expect(storeMock.reconcile).toHaveBeenCalledTimes(2);
  });
});

// 2026-10-04 (elecvoid243): the store mirror must not re-admit a terminal
// box. Mirroring a resolved part persists it to localStorage, and once the
// conversation outgrows the loaded history window, injectOrphans can no
// longer find the part's own record and appends the stale box to the LAST
// bot message — an answered box resurfacing at the conversation tail.
describe("ChatMessageList store mirror vs a terminal choice box", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    storeMock.isCancelled.mockReturnValue(false);
    storeMock.getSubmissionState.mockReturnValue(undefined);
  });

  it("mirrors a genuinely pending choice part into the store", () => {
    mountList();
    expect(storeMock.addChoice).toHaveBeenCalledWith(
      "webchat:FriendMessage:webchat!u!c",
      expect.objectContaining({ request_id: CHOICE.request_id }),
    );
  });

  it("does not mirror a part that already carries an answer", () => {
    const answered = {
      ...CHOICE,
      answer: { choice_id: "a", free_text: "", answered_at: 1 },
    };
    mount(ChatMessageList, {
      props: {
        messages: [
          {
            id: 8,
            content: { type: "bot", message: [TEXT("done"), answered] } as ChatContent,
          },
        ],
        currentUmo: "webchat:FriendMessage:webchat!u!c",
        isStreaming: false,
      },
      global: { components: vuetifyStubs },
    });
    expect(storeMock.addChoice).not.toHaveBeenCalled();
  });

  it("does not mirror a part with a persisted local submission", () => {
    storeMock.getSubmissionState.mockReturnValue({
      kind: "option",
      optionId: "a",
    });
    mountList();
    expect(storeMock.addChoice).not.toHaveBeenCalled();
  });

  it("does not mirror a part the server already cancelled", () => {
    storeMock.isCancelled.mockReturnValue(true);
    mountList();
    expect(storeMock.addChoice).not.toHaveBeenCalled();
  });
});
