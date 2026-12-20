// Tests for the message-search jump reveal (author: elecvoid243, 2026-09-17).
//
// Once an agent turn finishes, ChatMessageList collapses the work trail it
// produced before the final reply (thinking / tool calls / intermediate
// output) behind a "worked for ..." capsule. A message-search jump only
// scrolled the matched row into view, so a keyword that matched inside that
// hidden trail left the user on the right message with nothing to see — the
// reported bug this spec pins.
//
// Chat.vue now hands the target's ABSOLUTE history index down as
// `revealWorkIndex`, and the list opens the matching capsule:
//   1. without a reveal the capsule stays collapsed (unchanged default)
//   2. the reveal expands the target message's capsule
//   3. the reveal resolves against absolute indices, not window-local ones
//   4. a reveal that arrives before its row is loaded is adopted on arrival
//   5. clearing the reveal keeps the capsule open, leaves it manually
//      collapsible, and re-arms a later reveal of the same index
//
// A hit inside the *thinking* text needs more than the capsule: the main list
// renders reasoning only in the reasoning sidebar, so the keyword rides along
// and the matched thinking block is handed to the sidebar (cases below).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { defineComponent, h } from "vue";
import axios from "axios";
import { formatImageComments } from "@/utils/imageAnnotations";
import ChatMessageList from "@/components/chat/ChatMessageList.vue";
import type { ChatContent, ChatRecord } from "@/composables/useMessages";
import { OPEN_FILE_REFERENCE } from "@/composables/fileReference";

// The list mirrors pending interactive choices into Pinia on mount; the
// reveal under test is independent of that store surface.
const storeMock = vi.hoisted(() => ({
  activeChoices: {} as Record<string, Record<string, unknown>>,
  hydrate: vi.fn(),
  injectOrphans: () => 0,
  isIgnored: () => false,
  markIgnored: vi.fn(),
  addChoice: vi.fn(),
  submitChoice: vi.fn(),
  cancelChoice: vi.fn(),
}));

vi.mock("@/stores/fileApproval", () => ({
  useFileApprovalStore: () => ({ forMessage: () => [] }),
}));
vi.mock("@/stores/interactiveChoice", () => ({
  useInteractiveChoiceStore: () => storeMock,
}));
vi.mock("@/stores/interactiveChoiceAttention", () => ({
  useInteractiveChoiceAttentionStore: () => ({ clearByUmo: vi.fn() }),
}));

const THINK = { type: "think", think: "pondering the keyword" };
const TOOL_CALL = {
  type: "tool_call",
  tool_calls: [
    {
      id: "t1",
      name: "astrbot_file_read_tool",
      args: { path: "a.py" },
      result: "ok",
      finished_ts: 2,
    },
  ],
};
const TEXT = (text: string) => ({ type: "plain", text });

function userRecord(id: string | number): ChatRecord {
  return {
    id,
    content: { type: "user", message: [TEXT("find it")] } as ChatContent,
  };
}

/** A bot turn whose work trail (think + tool call) precedes the final reply. */
function workedBotRecord(id: string | number): ChatRecord {
  return {
    id,
    content: {
      type: "bot",
      message: [THINK, TOOL_CALL, TEXT("final answer")],
    } as ChatContent,
  };
}

/** Passthrough stand-in so a Vuetify tag resolves without pulling Vuetify in. */
function passthrough(name: string) {
  return defineComponent({
    name,
    setup: (_props, { slots }) => () => h("div", { class: name }, slots.default?.()),
  });
}

// The capsule is plain markup plus these Vuetify wrappers; the setup file
// stubs v-icon / v-tooltip the same way.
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

function mountList(props: Record<string, unknown> = {}, openFile = vi.fn()) {
  return mount(ChatMessageList, {
    props: { messages: [userRecord("u1"), workedBotRecord("b1")], ...props },
    global: {
      components: vuetifyStubs,
      provide: { [OPEN_FILE_REFERENCE as symbol]: openFile },
    },
  });
}

it("rebuilds assistant comments from a saved reply and opens the exact source range", async () => {
  const directive = '::code-comment{title="Finding" body="Explanation" file="app.py" start=1}';
  const comment = {
    title: "Finding", body: "Explanation", path: "G:/repo/app.py", file: "app.py",
    start_line: 1, end_line: 1, priority: null, revision: "a".repeat(64), directive,
  };
  const record: ChatRecord = { id: 1, content: { type: "bot", message: [
    TEXT(`Review complete.\n\n\`\`\`text\n${directive}\n\`\`\`\n\n${directive}`),
    { type: "assistant_file_comments", comments: [comment] },
  ] } };
  const openFile = vi.fn();
  const wrapper = mountList({ messages: [record] }, openFile);
  const prose = wrapper.getComponent({ name: "MarkdownMessagePart" });
  expect(String(prose.props("content")).split(directive)).toHaveLength(2);
  await wrapper.get(".assistant-file-comments button").trigger("click");
  expect(openFile).toHaveBeenCalledWith({
    path: comment.path, startLine: 1, endLine: 1, assistantComment: comment,
  });
  wrapper.unmount();
});

/** `aria-expanded` is the capsule's own view of the collapsed state. */
function capsuleExpanded(wrapper: ReturnType<typeof mountList>) {
  const pill = wrapper.find(".agent-work-pill");
  expect(pill.exists()).toBe(true);
  return pill.attributes("aria-expanded") === "true";
}

describe("ChatMessageList inherited-history anchoring", () => {
  it("keeps existing Markdown nodes when older messages are prepended", async () => {
    const user = userRecord("u1");
    const bot = workedBotRecord("b1");
    const wrapper = mountList({ messages: [user, bot] });
    const original = wrapper
      .findAll(".message-row")
      .at(-1)!
      .findComponent({ name: "MarkdownMessagePart" });
    expect(original.exists()).toBe(true);
    const element = original.element;
    try {
      await wrapper.setProps({ messages: [userRecord("older"), user, bot] });
      expect(
        wrapper
          .findAll(".message-row")
          .at(-1)!
          .findComponent({ name: "MarkdownMessagePart" }).element,
      ).toBe(element);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the existing media player when older messages are prepended", async () => {
    const media = {
      id: "voice",
      content: {
        type: "user",
        message: [{ type: "record", url: "/voice", filename: "voice.wav" }],
      },
    };
    const wrapper = mountList({ messages: [media] });
    const audio = wrapper.find("audio").element;
    try {
      await wrapper.setProps({ messages: [userRecord("older"), media] });
      expect(wrapper.find("audio").element).toBe(audio);
    } finally {
      wrapper.unmount();
    }
  });

  it.each([
    { afterTop: 180, expectedScroll: 300 },
    { afterTop: 260, expectedScroll: 380 },
  ])(
    "corrects only the divider displacement left at $afterTop",
    async ({ afterTop, expectedScroll }) => {
      const parent = document.createElement("div");
      parent.style.overflowY = "auto";
      parent.scrollTop = 300;
      let heightReads = 0;
      Object.defineProperty(parent, "scrollHeight", {
        get: () => (heightReads++ === 0 ? 1000 : 1500),
      });
      document.body.appendChild(parent);
      const wrapper = mountList({
        messages: [
          userRecord("u1"),
          {
            id: "divider",
            content: {
              type: "branch_info",
              source_session_id: "source",
              inherited_count: 1,
            },
          },
        ],
      });
      parent.appendChild(wrapper.element);
      const divider = wrapper.find(".branch-divider-row").element;
      const rect = vi
        .spyOn(divider, "getBoundingClientRect")
        .mockReturnValueOnce({ top: 180 } as DOMRect)
        .mockReturnValue({ top: afterTop } as DOMRect);
      try {
        await wrapper.find(".branch-divider-toggle").trigger("click");
        expect(parent.scrollTop).toBe(expectedScroll);
      } finally {
        rect.mockRestore();
        wrapper.unmount();
        parent.remove();
      }
    },
  );
});

describe("ChatMessageList agent-work reveal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("keeps the capsule collapsed without a reveal", () => {
    expect(capsuleExpanded(mountList())).toBe(false);
  });

  it("opens the capsule of the revealed message", () => {
    expect(capsuleExpanded(mountList({ revealWorkIndex: 1 }))).toBe(true);
  });

  it("opens the final reply's capsule for a saved follow-up search hit", () => {
    const checkpoint = "saved-checkpoint";
    const previous = { ...workedBotRecord("b1"), llm_checkpoint_id: checkpoint };
    const followUp = userRecord("u2");
    followUp.content.follow_up_checkpoint_id = checkpoint;
    const reply: ChatRecord = {
      id: "b2",
      llm_checkpoint_id: checkpoint,
      content: { type: "bot", message: [TEXT("Final reply")] },
    };
    const wrapper = mountList({
      messages: [userRecord("u1"), previous, followUp, reply],
      revealWorkIndex: 2,
    });
    const replyRow = wrapper.get('[data-message-id="b2"]');
    expect(replyRow.get(".agent-work-pill").attributes("aria-expanded")).toBe(
      "true",
    );
    expect(wrapper.findAll(".agent-work-pill")).toHaveLength(1);
  });

  it("resolves the reveal against absolute history indices", () => {
    // Only the bot turn is loaded and it sits at absolute index 5.
    const windowed = mountList({
      messages: [workedBotRecord("b1")],
      historyOffset: 5,
      revealWorkIndex: 5,
    });
    expect(capsuleExpanded(windowed)).toBe(true);
    // The same window-local index must not reveal anything.
    expect(capsuleExpanded(mountList({ revealWorkIndex: 0 }))).toBe(false);
  });

  it("adopts a reveal that lands before its row is loaded", async () => {
    const wrapper = mountList({
      messages: [userRecord("u1")],
      revealWorkIndex: 1,
    });
    expect(wrapper.find(".agent-work-pill").exists()).toBe(false);

    // The jump pages the older history in: the row now exists and must be
    // expanded without a second reveal request.
    await wrapper.setProps({ messages: [userRecord("u1"), workedBotRecord("b1")] });
    expect(capsuleExpanded(wrapper)).toBe(true);
  });

  it("stays expanded after the reveal is cleared, and can be collapsed", async () => {
    const wrapper = mountList({ revealWorkIndex: 1 });
    expect(capsuleExpanded(wrapper)).toBe(true);

    // The parent clears the consumed index once the landing is done; the
    // capsule is local state by then and must not snap shut.
    await wrapper.setProps({ revealWorkIndex: null });
    expect(capsuleExpanded(wrapper)).toBe(true);

    // It toggles like any other expansion.
    await wrapper.find(".agent-work-pill").trigger("click");
    expect(capsuleExpanded(wrapper)).toBe(false);

    // Re-searching the same hit reveals it again.
    await wrapper.setProps({ revealWorkIndex: 1 });
    expect(capsuleExpanded(wrapper)).toBe(true);
  });
});

describe("ChatMessageList thinking reveal", () => {
  it("opens the reasoning sidebar on the block holding the keyword", () => {
    // The sidebar renders the thinking text the main list never shows, and its
    // timeline needs the keyword to land on the matched thought.
    const wrapper = mountList({
      revealWorkIndex: 1,
      revealWorkQuery: "  KEYWORD  ",
    });
    const events = wrapper.emitted("openReasoning");
    expect(events).toHaveLength(1);
    expect(events?.[0][0]).toMatchObject({
      blockIndex: 0,
      query: "KEYWORD",
    });
  });

  it("keeps the sidebar closed when the hit is not in the thinking text", () => {
    // "final answer" only occurs in the trailing reply, which is rendered in
    // the message flow — no reasoning panel is needed for it.
    const wrapper = mountList({
      revealWorkIndex: 1,
      revealWorkQuery: "final answer",
    });
    expect(wrapper.emitted("openReasoning")).toBeUndefined();
  });

  it("keeps the sidebar closed when the reveal carries no keyword", () => {
    const wrapper = mountList({ revealWorkIndex: 1 });
    expect(wrapper.emitted("openReasoning")).toBeUndefined();
  });
});

describe("ChatMessageList reveal by record id", () => {
  /** Whether the capsule of one specific row is expanded. */
  function capsuleExpandedFor(wrapper: ReturnType<typeof mountList>, id: string | number) {
    const pill = wrapper.get(`[data-message-id="${id}"]`).find(".agent-work-pill");
    return pill.exists() && pill.attributes("aria-expanded") === "true";
  }

  it("opens the capsule of the record the id names, not the indexed row", () => {
    const wrapper = mountList({
      messages: [userRecord(1), workedBotRecord(2), workedBotRecord(3)],
      revealWorkIndex: 1,
      revealWorkMessageId: 3,
    });
    expect(capsuleExpandedFor(wrapper, 2)).toBe(false);
    expect(capsuleExpandedFor(wrapper, 3)).toBe(true);
  });

  it("does not settle on the indexed row while the matched record is missing", async () => {
    // A jump that arrives before its session is loaded must not latch onto
    // a row of the session still on screen: the index points at record 2,
    // the id names a record that is not in the window yet.
    const wrapper = mountList({
      messages: [userRecord(1), workedBotRecord(2)],
      revealWorkIndex: 1,
      revealWorkMessageId: 99,
    });
    expect(capsuleExpandedFor(wrapper, 2)).toBe(false);

    // The record arrives with the paged-in history and is revealed then.
    await wrapper.setProps({
      messages: [userRecord(1), workedBotRecord(2), workedBotRecord(99)],
    });
    expect(capsuleExpandedFor(wrapper, 99)).toBe(true);
    expect(capsuleExpandedFor(wrapper, 2)).toBe(false);
  });

  it("expands the branch divider for a hit in inherited history", () => {
    const divider = {
      id: "divider",
      content: {
        type: "branch_info",
        source_session_id: "source",
        inherited_count: 1,
      },
    };
    const wrapper = mountList({
      messages: [workedBotRecord(1), divider, userRecord(2)],
      revealWorkIndex: 0,
      revealWorkMessageId: 1,
    });
    // The inherited row hides behind the collapsed divider, so the jump
    // would have nothing to land on. The reveal opens the divider with it.
    const row = wrapper.get('[data-message-id="1"]').element as HTMLElement;
    expect(row.style.display).not.toBe("none");
    expect(capsuleExpandedFor(wrapper, 1)).toBe(true);
  });
});

describe("ChatMessageList sent media", () => {
  it("renders audio and video controls beside downloadable sent attachments", async () => {
    const wrapper = mountList({
      messages: [{
        id: "media",
        content: {
          type: "user",
          message: [
            { type: "record", filename: "voice.wav", embedded_url: "/voice" },
            { type: "video", filename: "movie.mp4", embedded_url: "/movie" },
            { type: "file", filename: "notes.txt", embedded_url: "/notes" },
            { type: "image", filename: "picture.png", embedded_url: "/picture" },
          ],
        },
      }],
    });
    expect(wrapper.find("audio").attributes("src")).toBe("/voice");
    expect(wrapper.find("video").attributes("src")).toBe("/movie");
    expect(wrapper.find("audio").attributes()).toHaveProperty("controls");
    expect(wrapper.find("video").attributes()).toHaveProperty("controls");
    expect(wrapper.findAll(".sent-media-card")).toHaveLength(2);
    expect(wrapper.findAll(".sent-file-card [icon='mdi-download']")).toHaveLength(3);
    expect(wrapper.find(".sent-image-card img").attributes("src")).toBe("/picture");
    expect(wrapper.find(".sent-attachments").classes()).toContain("has-media");

    const get = vi.spyOn(axios, "get").mockResolvedValue({ data: new Blob(["audio"]) });
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:voice");
    const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.download).toBe("voice.wav");
    });
    try {
      await wrapper.find(".sent-media-card [icon='mdi-download']").trigger("click");
      await vi.waitFor(() => expect(revokeUrl).toHaveBeenCalledWith("blob:voice"));
      expect(get).toHaveBeenCalledWith("/voice", { responseType: "blob" });
      expect(click).toHaveBeenCalledOnce();
    } finally {
      get.mockRestore();
      createUrl.mockRestore();
      revokeUrl.mockRestore();
      click.mockRestore();
      wrapper.unmount();
    }
  });
});

it("shows read-only comments only under images one and three after history reload", async () => {
  const text = formatImageComments([
    { image: 1, comments: ["First note"] },
    { image: 3, comments: ["Last note"] },
  ]);
  const messages = [ {
    id: "images",
    content: {
      type: "user",
      message: [
        TEXT("My message\n\n" + text),
        ...[1, 2, 3].map(i => ({type: "image", attachment_id: String(i), embedded_url: "/image" + i})),
      ],
    },
  } ];
  const wrapper = mountList({ messages });
  try {
    await wrapper.setProps({ messages: JSON.parse(JSON.stringify(messages)) });
    const items = wrapper.findAll(".sent-item");
    expect(items).toHaveLength(3);
    expect(items[0].get("details").text()).toContain("First note");
    expect(items[1].find("details").exists()).toBe(false);
    expect(items[2].get("details b").text()).toBe("1");
    expect(items[2].get("details").text()).toContain("Last note");
    expect(wrapper.get(".message-bubble").text()).toContain("My message");
    expect(wrapper.get(".message-bubble").text()).not.toContain("First note");
  } finally {
    wrapper.unmount();
  }
});
