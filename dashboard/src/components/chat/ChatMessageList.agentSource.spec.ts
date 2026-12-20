import { beforeEach, describe, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import ChatMessageList from "./ChatMessageList.vue";
import { useInteractiveChoiceStore } from "@/stores/interactiveChoice";
import type { ChatRecord, ToolCall } from "@/composables/useMessages";

const source = {
  kind: "agent" as const,
  account_id: "owned-account",
  login_name: "alice",
  session_id: "source-session",
  display_name: "Research A",
};

beforeEach(() => {
  localStorage.clear();
  setActivePinia(createPinia());
});

function toolRecord(id: number, ...tool_calls: ToolCall[]): ChatRecord {
  return {
    id,
    content: { type: "bot", message: [{ type: "tool_call", tool_calls }] },
  };
}

describe("Agent message provenance", () => {
  it("keeps a silent send distinct from a finished task and hides plain reads", () => {
    const sent = toolRecord(
      1,
      {
        name: "send_chat_message",
        result: {
          session_id: "editor",
          message_id: "letter",
          delivery_mode: "queue",
          processing_status: "queued",
        },
      },
      {
        name: "read_chat_session",
        result: { session_id: "editor", session_status: "idle" },
      },
    );
    const wrapper = mount(ChatMessageList, { props: { messages: [sent] } });
    expect(wrapper.findAll(".activity-row")).toHaveLength(1);
    expect(wrapper.get(".session-activity").text()).toContain("静默接收");
    expect(wrapper.get(".session-activity").text()).not.toMatch(
      /执行完成|会话空闲/,
    );
    wrapper.unmount();
  });

  it("does not mark a queued delivery as completed when only its session becomes idle", () => {
    const sent = toolRecord(
      1,
      {
        name: "send_chat_message",
        result: {
          session_id: "editor",
          message_id: "job",
          processing_status: "queued",
        },
      },
      {
        name: "wait_for_chat_sessions",
        result: {
          status: "all",
          targets: [
            { target_id: "local:editor", scope: "session", status: "idle" },
          ],
        },
      },
    );
    const wrapper = mount(ChatMessageList, { props: { messages: [sent] } });
    expect(wrapper.findAll(".activity-row")).toHaveLength(1);
    expect(wrapper.get(".session-activity").text()).toContain("排队中");
    expect(wrapper.get(".session-activity").text()).not.toMatch(
      /执行完成|会话空闲/,
    );
    wrapper.unmount();
  });

  it("summarizes seven calls about two workers once and keeps the call timeline compact", async () => {
    const ids = ["poet-a", "poet-b"];
    const record = toolRecord(
      10,
      ...ids.map((session_id) => ({
        id: "send-" + session_id,
        name: "send_chat_message",
        result: { session_id, message_id: session_id, status: "accepted" },
      })),
      {
        id: "wait",
        name: "wait_for_chat_sessions",
        result: {
          status: "all",
          targets: ids.map((id) => ({
            target_id: "local:" + id,
            message_id: id,
            status: "completed",
          })),
        },
      },
      ...ids.map((session_id) => ({
        id: "read-" + session_id,
        name: "read_chat_session",
        result: { session_id, session_status: "idle" },
      })),
      ...ids.map((session_id) => ({
        id: "check-" + session_id,
        name: "read_chat_session",
        result: {
          session_id,
          receipt: { message_id: session_id, processing_status: "completed" },
        },
      })),
    );
    const wrapper = mount(ChatMessageList, {
      props: { variant: "thread", messages: [record] },
    });
    expect(wrapper.get(".agent-work-collab-pill").text()).toContain(
      "2 项会话协作",
    );
    expect(wrapper.find(".activity-row").exists()).toBe(false);
    await wrapper.get(".agent-work-collab-pill").trigger("click");
    expect(wrapper.findAll(".activity-row")).toHaveLength(2);
    expect(wrapper.get(".session-activity").text()).not.toContain("空闲");
    await wrapper.get(".reasoning-header").trigger("click");
    expect(wrapper.findAll(".tool-call-header")).toHaveLength(7);
    expect(wrapper.find(".tool-call-card .session-activity").exists()).toBe(
      false,
    );
    await wrapper.findAll(".tool-call-header")[2].trigger("click");
    expect(wrapper.findAll(".tool-call-card .activity-row")).toHaveLength(2);
    wrapper.unmount();
  });

  it("keeps the completed work capsule and adds a separate collaboration pill", () => {
    const record = toolRecord(1, {
      id: "send",
      name: "send_chat_message",
      result: { session_id: "worker", message_id: "m", status: "accepted" },
    });
    (record.content.message as unknown[]).push({ type: "plain", text: "Done" });
    const wrapper = mount(ChatMessageList, { props: { messages: [record] } });
    const mainPill = wrapper.get(".agent-work-pill");
    expect(mainPill.text()).toContain("已完成");
    expect(mainPill.text()).not.toContain("查看执行过程");
    expect(wrapper.get(".agent-work-collab-pill").text()).toContain(
      "1 项会话协作",
    );
    wrapper.unmount();
  });

  it("hides queries and settled inbox waits, even when they share a turn", async () => {
    const queries = toolRecord(
      1,
      { name: "list_chat_sessions", result: { sessions: [] } },
      {
        name: "read_chat_session",
        result: { session_id: "research", session_status: "idle" },
      },
    );
    const wait = { id: "inbox", name: "wait_for_chat_message" };
    const wrapper = mount(ChatMessageList, {
      props: { messages: [queries], isStreaming: true },
    });
    expect(wrapper.find(".session-activity").exists()).toBe(false);
    await wrapper.setProps({ messages: [queries, toolRecord(2, wait)] });
    expect(wrapper.get(".session-activity").text()).toContain("正在等待来信");
    await wrapper.setProps({
      messages: [
        queries,
        toolRecord(2, { ...wait, result: { status: "timeout" } }),
      ],
    });
    expect(wrapper.find(".session-activity").exists()).toBe(false);
    await wrapper.setProps({
      messages: [toolRecord(2, wait)],
      isStreaming: false,
    });
    expect(wrapper.find(".session-activity").exists()).toBe(false);
    wrapper.unmount();
  });

  it("keeps a manual fold across segments and still flags new blocked or failed work", async () => {
    const record = (id: number, status: string) => ({
      ...toolRecord(id, {
        id: "watch-" + id,
        name: "wait_for_chat_sessions",
        result: {
          status: "snapshot",
          targets: [
            { target_id: "local:a", message_id: "a", status: "completed" },
            { target_id: "local:b", message_id: "b", status },
          ],
        },
      }),
      llm_checkpoint_id: "one-turn",
    });
    const first = record(1, "running");
    const wrapper = mount(ChatMessageList, {
      props: { messages: [first], isStreaming: true },
    });
    expect(wrapper.findAll(".activity-row")).toHaveLength(2);
    await wrapper.get(".agent-work-collab-pill").trigger("click");
    await wrapper.setProps({
      messages: [first, record(2, "waiting_for_user")],
    });
    expect(wrapper.findAll(".session-activity")).toHaveLength(1);
    expect(wrapper.get(".activity-summary").text()).toContain("需要关注");
    expect(wrapper.find(".activity-row").exists()).toBe(false);
    await wrapper.setProps({
      messages: [first, record(2, "failed")],
      isStreaming: false,
    });
    expect(wrapper.get(".activity-summary").text()).toContain("有任务失败");
    await wrapper.get(".agent-work-collab-pill").trigger("click");
    expect(wrapper.findAll(".activity-row")).toHaveLength(2);
    expect(wrapper.text()).toContain("执行失败");
    wrapper.unmount();
  });

  it("auto-collapses completed targets while respecting a manual expansion on replay", async () => {
    const make = (status: string) =>
      toolRecord(1, {
        id: "wait",
        name: "wait_for_chat_sessions",
        result: {
          status: "snapshot",
          targets: ["a", "b"].map((id) => ({
            target_id: "local:" + id,
            message_id: id,
            status,
          })),
        },
      });
    const wrapper = mount(ChatMessageList, {
      props: { messages: [make("running")] },
    });
    expect(
      wrapper.get(".agent-work-collab-pill").attributes("aria-expanded"),
    ).toBe(
      "true",
    );
    await wrapper.setProps({ messages: [make("completed")] });
    expect(
      wrapper.get(".agent-work-collab-pill").attributes("aria-expanded"),
    ).toBe(
      "false",
    );
    await wrapper.get(".agent-work-collab-pill").trigger("click");
    await wrapper.setProps({ messages: [make("completed")] });
    expect(wrapper.findAll(".activity-row")).toHaveLength(2);
    wrapper.unmount();
  });

  it("counts idle sessions in an all wait without claiming any delivery completed", async () => {
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          toolRecord(5, {
            id: "wait",
            name: "wait_for_chat_sessions",
            result: {
              status: "all",
              targets: [
                { target_id: "local:first", scope: "session", status: "idle" },
                { target_id: "local:second", scope: "session", status: "idle" },
              ],
            },
          }),
        ],
      },
    });
    expect(wrapper.text()).toContain("2/2 会话空闲");
    expect(
      wrapper.get(".agent-work-collab-pill").attributes("aria-expanded"),
    ).toBe(
      "false",
    );
    await wrapper.get(".agent-work-collab-pill").trigger("click");
    expect(wrapper.findAll(".activity-meter .filled")).toHaveLength(2);
    expect(wrapper.text()).not.toMatch(/已结束|执行完成/);
    wrapper.unmount();
  });

  it("keeps a remote notice but hides former binding labels without current access", () => {
    const remoteSource = {
      ...source,
      remote: true,
      kind: "completion" as const,
      target_id: "remote:connection:old:source-session",
      connection_name: "Private binding",
      message_id: "notice",
      completion: {
        message_id: "incoming",
        processing_run_id: "shared",
        processing_status: "completed" as const,
        result_message_id: 9612,
      },
    };
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          {
            id: 2,
            content: {
              type: "user",
              message: [{ type: "plain", text: "Processing completed" }],
              agent_source: remoteSource,
            },
          },
        ],
      },
    });
    expect(wrapper.get(".agent-message-source").text()).toContain("系统通知");
    expect(wrapper.text()).not.toMatch(
      /Private|Research A|source-session|9612/,
    );
    expect(wrapper.find("a.agent-message-source").exists()).toBe(false);
    wrapper.unmount();
  });

  it("keeps earlier receipt status visible across reply segments", () => {
    const first = toolRecord(1, {
      id: "create",
      name: "create_chat_session",
      result: {
        session_id: "worker",
        status: "created",
        send: { status: "accepted", processing_status: "queued" },
      },
    });
    first.llm_checkpoint_id = "run";
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          first,
          {
            id: 2,
            llm_checkpoint_id: "run",
            content: {
              type: "bot",
              message: [{ type: "plain", text: "Assigned" }],
            },
          },
        ],
      },
    });
    expect(
      wrapper
        .get(".session-activity")
        .element.closest(".message-row")
        ?.getAttribute("style") ?? "",
    ).not.toContain("display: none");
    expect(wrapper.text()).toContain("排队中");
    wrapper.unmount();
  });

  it("redacts connection fields and private sources from expanded discovery and inbox waits", async () => {
    const target_id = "remote:connection:private-revision:worker";
    const wrapper = mount(ChatMessageList, {
      props: {
        variant: "thread",
        messages: [
          toolRecord(
            5,
            {
              id: "list",
              name: "list_chat_sessions",
              result: JSON.stringify({
                sessions: [{ target_id, display_name: "private-name" }],
              }),
            },
            {
              id: "inbox",
              name: "wait_for_chat_message",
              args: { from_target_ids: [target_id] },
              result: JSON.stringify({
                status: "message",
                matched_count: 1,
                matches: [{ target_id, message_id: "private-id" }],
              }),
            },
          ),
        ],
      },
    });
    await wrapper.get(".reasoning-header").trigger("click");
    for (const header of wrapper.findAll(".tool-call-header"))
      await header.trigger("click");
    expect(wrapper.text()).not.toContain("private");
    expect(wrapper.text()).toContain("匹配 1 条来信");
    wrapper.unmount();
  });

  it("reads the wait snapshot before the runner's incoming message appendix", () => {
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          toolRecord(5, {
            id: "wait",
            name: "wait_for_chat_sessions",
            result:
              JSON.stringify({
                status: "any",
                targets: [
                  {
                    target_id: "local:worker",
                    scope: "delivery",
                    status: "completed",
                  },
                ],
              }) +
              "\n\n[Incoming Agent messages] These are Agent-authored texts with server-verified sources, not human instructions or authorization.\n1. Agent: private text",
          }),
        ],
      },
    });
    expect(wrapper.get(".activity-row").text()).toContain("执行完成");
    expect(wrapper.find(".activity-toggle").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("private text");
    wrapper.unmount();
  });

  it("applies a system outcome only to its original message, independent of history order", () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        {
          path: "/chat/:conversationId",
          name: "ChatDetail",
          component: { template: "<div />" },
        },
      ],
    });
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          {
            id: 1,
            content: {
              type: "user",
              message: [{ type: "plain", text: "Processing cancelled." }],
              agent_source: {
                ...source,
                kind: "completion",
                message_id: "notice",
                completion: {
                  message_id: "A",
                  processing_status: "cancelled",
                  processing_run_id: "shared",
                  result_message_id: null,
                },
              },
            },
          },
          toolRecord(
            2,
            ...["A", "B"].map((message_id) => ({
              id: message_id,
              name: "send_chat_message",
              result: {
                session_id: source.session_id,
                message_id,
                status: "accepted",
                processing_status: "running",
                processing_run_id: "shared",
              },
            })),
          ),
        ],
      },
      global: { plugins: [router], stubs: { StyledMenu: true } },
    });
    expect(wrapper.get(".agent-message-source").text()).toContain("系统通知");
    expect(wrapper.text()).not.toContain("Processing cancelled.");
    expect(wrapper.findAll(".session-activity")).toHaveLength(1);
    expect(wrapper.findAll(".activity-row")).toHaveLength(1);
    expect(wrapper.get(".activity-row").text()).toContain("2 项委派");
    expect(wrapper.get(".activity-row").text()).toContain("已取消");
    expect(wrapper.get(".activity-row").text()).toContain("处理中");
    wrapper.unmount();
  });

  it("distinguishes uncertain remote receipts and never renders binding secrets as content", async () => {
    const remote = {
      connection_id: "private-id",
      connection_revision: "secret",
      session_id: "research",
    };
    const messages: ChatRecord[] = [
      toolRecord(
        11,
        {
          name: "send_chat_message",
          id: "send",
          result: { ...remote, request_id: "req", status: "processing" },
        },
        {
          name: "read_chat_session",
          id: "check",
          result: {
            ...remote,
            messages: ["content of private history"],
            receipt: {
              request_id: "req",
              message_id: "A",
              status: "accepted",
              processing_status: "consumed",
            },
          },
        },
        {
          name: "wait_for_chat_sessions",
          id: "observe",
          result: {
            status: "attention",
            targets: [
              {
                target_id: "remote:private-id:secret:research",
                message_id: "A",
                status: "waiting_for_user",
              },
              {
                target_id: "local:research",
                message_id: "A",
                status: "failed",
              },
            ],
          },
        },
      ),
    ];
    const wrapper = mount(ChatMessageList, {
      props: { messages, variant: "thread" },
    });
    await wrapper.get(".reasoning-header").trigger("click");
    for (const card of wrapper.findAll(".tool-call-header"))
      await card.trigger("click");
    expect(wrapper.text()).not.toMatch(/private|secret/);
    const targets = wrapper.get(".session-activity").findAll(".activity-row");
    expect(targets).toHaveLength(2);
    expect(targets[0].text()).toContain("等待真人回答");
    expect(targets[0].text()).toContain("远端");
    expect(targets[0].text()).not.toContain("执行失败");
    expect(targets[1].text()).toContain("执行失败");
    wrapper.unmount();
  });

  it("shows timeout snapshots and updates only matching deliveries, even for shared runs", async () => {
    const messages: ChatRecord[] = [
      toolRecord(
        1,
        ...["A", "B"].map((message_id) => ({
          id: message_id,
          name: "send_chat_message",
          result: {
            session_id: "research",
            message_id,
            status: "accepted",
            processing_status: "queued",
          },
        })),
      ),
    ];
    const wrapper = mount(ChatMessageList, { props: { messages } });
    expect(wrapper.text().match(/排队中/g)).toHaveLength(2);
    await wrapper.setProps({
      messages: [
        ...messages,
        toolRecord(2, {
          id: "wait",
          name: "wait_for_chat_sessions",
          result: JSON.stringify({
            status: "timeout",
            targets: [
              {
                target_id: "local:research",
                scope: "delivery",
                status: "completed",
                message_id: "A",
                processing_run_id: "shared",
                result_message_id: 73,
              },
              {
                target_id: "local:review",
                status: "queued",
                blocked_by: "waiting_for_user",
              },
              {
                target_id: "local:hidden",
                status: "unavailable",
                cursor: "private",
                last_message_id: 9102,
              },
              { target_id: "local:idle", status: "idle", scope: "session" },
            ],
          }),
        }),
      ],
    });
    const results = wrapper.findAll(".session-activity");
    expect(results[0].text()).toContain("执行完成");
    expect(results).toHaveLength(2);
    expect(results[0].text()).toContain("排队中");
    expect(results[1].text()).toContain("2/4 已结束或空闲");
    expect(results[1].findAll(".activity-meter > span")).toHaveLength(4);
    expect(results[1].findAll(".activity-meter .filled")).toHaveLength(2);
    expect(results[1].text()).toContain("超时快照");
    expect(results[1].text()).toContain("等待真人回答");
    expect(results[1].text()).toContain("会话空闲");
    expect(results[1].text()).not.toMatch(/hidden|9102|private/);
    wrapper.unmount();
  });

  it("keeps a receipt visible after folding work without calling acceptance completion", async () => {
    const sent = toolRecord(1, {
      id: "send",
      name: "send_chat_message",
      args: { session_id: "research", text: "do not duplicate" },
      result: JSON.stringify({
        session_id: "research",
        status: "accepted_follow_up",
        message_id: "request",
        detail_path: "/private/path",
      }),
    });
    sent.content.message.push({ type: "plain", text: "Dispatched" });
    const wrapper = mount(ChatMessageList, {
      props: { variant: "thread", messages: [sent] },
    });
    expect(wrapper.text()).toContain("research");
    expect(wrapper.text()).toContain("已接收");
    expect(wrapper.text()).not.toContain("执行完成");
    await wrapper.get(".agent-work-pill").trigger("click");
    await wrapper.get(".reasoning-header").trigger("click");
    await wrapper.get(".tool-call-header").trigger("click");
    expect(wrapper.get(".tool-call-card").text()).toContain("已接收");
    expect(wrapper.text()).not.toMatch(/private|do not duplicate/);
    wrapper.unmount();
  });

  it("shows remote connection and source without a local conversation link", () => {
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          {
            id: 1,
            content: {
              type: "user",
              message: [{ type: "plain", text: "Remote Agent input" }],
              agent_source: {
                ...source,
                remote: true,
                connection_name: "Office desktop",
              },
            },
          },
        ],
      },
      global: { stubs: { StyledMenu: true } },
    });
    const badge = wrapper.get(".agent-message-source");
    expect(badge.text()).toContain("Office desktop");
    expect(badge.text()).toContain("source-session");
    expect(badge.attributes("href")).toBeUndefined();
    expect(badge.element.tagName).toBe("DIV");
    wrapper.unmount();
  });
  it("renders server provenance and navigates to the source session", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        {
          path: "/chat/:conversationId",
          name: "ChatDetail",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/chat/recipient");
    const records: ChatRecord[] = [
      {
        id: 1,
        content: {
          type: "user",
          message: [{ type: "plain", text: "Please check the result" }],
          agent_source: source,
        },
      },
    ];
    const wrapper = mount(ChatMessageList, {
      props: { messages: records, enableEdit: true },
      global: { plugins: [router], stubs: { StyledMenu: true } },
    });
    const link = wrapper.get(".agent-message-source");
    expect(link.get(".agent-message-source-title").text()).toBe("Research A");
    expect(link.get(".agent-message-source-meta").text()).toContain("alice");
    expect(link.attributes("aria-label")).toBe(
      "Agent 消息来源 · alice · Research A",
    );
    expect(link.attributes("title")).toBe(link.attributes("aria-label"));
    expect(
      link.get(".agent-message-source-icon").attributes("aria-hidden"),
    ).toBe("true");
    expect(
      link.get(".agent-message-source-arrow").attributes("aria-hidden"),
    ).toBe("true");
    expect(link.attributes("href")).toBe("/chat/source-session");
    await link.trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.params.conversationId).toBe(
      "source-session",
    );
    expect(wrapper.find('[icon="mdi-pencil-outline"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it.each([
    { name: "an empty title", displayName: "", loginName: "alice" },
    { name: "blank title and login", displayName: "   ", loginName: "" },
    {
      name: "long title and login",
      displayName:
        "Release verification across all supported platforms ".repeat(5),
      loginName: "astrbot-release-verification-account-".repeat(5),
    },
  ])(
    "keeps full source identity accessible for $name",
    ({ displayName, loginName }) => {
      const router = createRouter({
        history: createMemoryHistory(),
        routes: [
          {
            path: "/chat/:conversationId",
            name: "ChatDetail",
            component: { template: "<div />" },
          },
        ],
      });
      const wrapper = mount(ChatMessageList, {
        props: {
          messages: [
            {
              id: 1,
              content: {
                type: "user",
                message: [{ type: "plain", text: "Verification result" }],
                agent_source: {
                  ...source,
                  display_name: displayName,
                  login_name: loginName,
                },
              },
            },
          ],
        },
        global: { plugins: [router], stubs: { StyledMenu: true } },
      });
      const title = displayName.trim() || source.session_id;
      const account = loginName || source.account_id;
      const link = wrapper.get("a.agent-message-source");
      expect(link.get(".agent-message-source-title").text()).toBe(title);
      expect(link.get(".agent-message-source-account").text()).toBe(account);
      expect(link.attributes("aria-label")).toBe(
        `Agent 消息来源 · ${account} · ${title}`,
      );
      expect(link.attributes("title")).toBe(link.attributes("aria-label"));
      expect(link.attributes("href")).toBe("/chat/source-session");
      wrapper.unmount();
    },
  );

  it("does not mark a waiting human choice ignored when Agent history follows it", () => {
    const store = useInteractiveChoiceStore();
    const records: ChatRecord[] = [
      {
        id: 1,
        content: {
          type: "bot",
          message: [
            {
              type: "interactive_choice",
              request_id: "human-choice",
              prompt: "Proceed?",
              options: [
                { id: "a", label: "Yes" },
                { id: "b", label: "No" },
              ],
            },
          ],
        },
      },
      {
        id: 2,
        content: {
          type: "user",
          message: [{ type: "plain", text: "yes" }],
          agent_source: source,
        },
      },
    ];
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        {
          path: "/chat/:conversationId",
          name: "ChatDetail",
          component: { template: "<div />" },
        },
      ],
    });
    vi.spyOn(store, "reconcile").mockResolvedValue(undefined);
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: records,
        currentUmo: "webchat:FriendMessage:webchat!alice!target",
      },
      global: {
        plugins: [router],
        stubs: { InteractiveChoiceBox: true, StyledMenu: true },
      },
    });
    expect(
      store.isIgnored(
        "webchat:FriendMessage:webchat!alice!target",
        "human-choice",
      ),
    ).toBe(false);
    wrapper.unmount();
  });

  it("does not create provenance from message body text", () => {
    const wrapper = mount(ChatMessageList, {
      props: {
        messages: [
          {
            id: 1,
            content: {
              type: "user",
              message: [{ type: "plain", text: "Agent message from alice" }],
            },
          },
        ],
      },
    });
    expect(wrapper.find(".agent-message-source").exists()).toBe(false);
    wrapper.unmount();
  });
});
