import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount, type VueWrapper } from "@vue/test-utils";
import { nextTick } from "vue";
import ReasoningSidebar from "./ReasoningSidebar.vue";

const timeline = vi.hoisted(() => ({
  file: vi.fn(),
  text: vi.fn(),
  expandAll: vi.fn(),
  collapseAll: vi.fn(),
}));
vi.mock("@/components/chat/message_list_comps/ReasoningTimeline.vue", () => ({
  default: {
    name: "ReasoningTimeline",
    props: ["isStreaming", "longThinkLimit"],
    template: '<div><button type="button">Expand</button></div>',
    methods: {
      scrollToFile: timeline.file,
      scrollToText: timeline.text,
      expandAllThink: timeline.expandAll,
      collapseAllThink: timeline.collapseAll,
    },
  },
}));

const frames = new Map<number, FrameRequestCallback>();
const wrappers: VueWrapper[] = [];
let frameId = 0;

async function mountSidebar(props: Record<string, unknown> = {}) {
  const wrapper = mount(ReasoningSidebar, {
    props: { modelValue: true, parts: [], reasoning: "thinking", ...props },
    global: { stubs: { "v-btn": true } },
  });
  wrappers.push(wrapper);
  await nextTick();
  const body = wrapper.get(".reasoning-sidebar-body");
  const geometry = { height: 900, top: 120, writes: 0 };
  Object.defineProperties(body.element, {
    scrollHeight: { get: () => geometry.height },
    clientHeight: { get: () => 100 },
    scrollTop: {
      get: () => geometry.top,
      set: (value: number) => {
        geometry.writes++;
        geometry.top = Math.max(0, Math.min(value, geometry.height - 100));
      },
    },
  });
  return { wrapper, body, geometry };
}

function flushFrames() {
  const callbacks = [...frames.values()];
  frames.clear();
  callbacks.forEach((callback) => callback(performance.now()));
}

describe("reasoning sidebar scrolling", () => {
  it("passes the selected run's activity to tool cards", async () => {
    const { wrapper } = await mountSidebar();
    const child = wrapper.getComponent({ name: "ReasoningTimeline" });
    expect(child.props("isStreaming")).toBe(false);
    await wrapper.setProps({ isStreaming: true });
    expect(child.props("isStreaming")).toBe(true);
    await wrapper.setProps({ isStreaming: false });
    expect(child.props("isStreaming")).toBe(false);
  });

  it("wires the long-think limit and the header bulk actions", async () => {
    const { wrapper } = await mountSidebar({
      parts: [{ type: "think", think: "x".repeat(3001) }],
    });
    expect(
      wrapper.getComponent({ name: "ReasoningTimeline" }).props("longThinkLimit"),
    ).toBe(3000);

    const collapse = wrapper.get("[data-testid='reasoning-collapse-all']");
    const expand = wrapper.get("[data-testid='reasoning-expand-all']");
    expect(collapse.attributes("disabled")).toBeUndefined();
    expect(expand.attributes("disabled")).toBeUndefined();
    await collapse.trigger("click");
    await expand.trigger("click");
    expect(timeline.collapseAll).toHaveBeenCalledTimes(1);
    expect(timeline.expandAll).toHaveBeenCalledTimes(1);
  });

  it("disables the bulk actions when no think block is long", async () => {
    const { wrapper } = await mountSidebar({
      parts: [{ type: "think", think: "short" }],
    });
    expect(
      wrapper
        .get("[data-testid='reasoning-collapse-all']")
        .attributes("disabled"),
    ).toBeDefined();
    expect(
      wrapper.get("[data-testid='reasoning-expand-all']").attributes("disabled"),
    ).toBeDefined();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    frames.clear();
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      frames.set(++frameId, callback);
      return frameId;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation((id) => {
      frames.delete(id);
    });
  });

  afterEach(() => {
    wrappers.splice(0).forEach((wrapper) => wrapper.unmount());
    vi.restoreAllMocks();
    document.body.innerHTML = "";
  });

  it("follows new activity with at most one scroll per frame", async () => {
    const { wrapper, geometry } = await mountSidebar();
    flushFrames();
    expect(geometry.top).toBe(800);
    geometry.height = 1100;
    await wrapper.setProps({ reasoning: "thinking more" });
    await wrapper.setProps({ parts: [{ type: "think", think: "new step" }] });
    expect(frames.size).toBe(1);
    flushFrames();
    expect(geometry.top).toBe(1000);
    expect(geometry.writes).toBe(2);
  });

  it("cancels a pending follow on upward input and resumes at bottom", async () => {
    const { wrapper, body, geometry } = await mountSidebar();
    flushFrames();
    geometry.height = 1100;
    await wrapper.setProps({ reasoning: "update before wheel" });
    await body.trigger("wheel", { deltaY: -20 });
    flushFrames();
    expect(geometry.top).toBe(800);
    geometry.top = 500;
    await body.trigger("scroll");
    await wrapper.setProps({ reasoning: "still streaming" });
    flushFrames();
    expect(geometry.top).toBe(500);
    await body.trigger("wheel", { deltaY: 500 });
    geometry.top = 1000;
    await body.trigger("scroll");
    geometry.height = 1200;
    await wrapper.setProps({ reasoning: "follow again" });
    flushFrames();
    expect(geometry.top).toBe(1100);
  });

  it.each(["PageUp", "Home", "ArrowUp"])(
    "pauses follow for %s",
    async (key) => {
      const { wrapper, body, geometry } = await mountSidebar();
      flushFrames();
      await body.trigger("keydown", { key });
      geometry.top = 400;
      geometry.height = 1100;
      await wrapper.setProps({ reasoning: "keyboard reading" });
      flushFrames();
      expect(geometry.top).toBe(400);
    },
  );

  it("ignores keys on interactive children and Ctrl-wheel zoom", async () => {
    const { wrapper, body, geometry } = await mountSidebar();
    flushFrames();
    await body.get("button").trigger("keydown", { key: "Home" });
    await body.trigger("wheel", { ctrlKey: true, deltaY: -100 });
    geometry.height = 1100;
    await wrapper.setProps({ reasoning: "keep following" });
    flushFrames();
    expect(geometry.top).toBe(1000);
  });

  it("pauses follow when scrolling up by touch or dragging the scrollbar", async () => {
    const { wrapper, body, geometry } = await mountSidebar();
    flushFrames();
    await body.trigger("touchstart", { touches: [{ clientY: 100 }] });
    await body.trigger("touchmove", { touches: [{ clientY: 150 }] });
    geometry.top = 350;
    await body.trigger("scroll");
    geometry.height = 1100;
    await wrapper.setProps({ reasoning: "touch reading" });
    flushFrames();
    expect(geometry.top).toBe(350);
    await body.trigger("wheel", { deltaY: 1000 });
    geometry.top = 1000;
    await body.trigger("scroll");
    await body.trigger("pointerdown");
    geometry.height = 1200;
    await wrapper.setProps({ reasoning: "scrollbar held" });
    flushFrames();
    expect(geometry.top).toBe(1000);
  });

  it("keeps following when a collapsed block clamps the viewport to bottom", async () => {
    const { wrapper, body, geometry } = await mountSidebar();
    flushFrames();
    geometry.height = 300;
    geometry.top = 200;
    await body.trigger("scroll");
    geometry.height = 400;
    await wrapper.setProps({ reasoning: "activity after collapse" });
    flushFrames();
    expect(geometry.top).toBe(300);
  });

  it.each([
    ["focusCallId", "file-call", timeline.file],
    ["focusQuery", "keyword", timeline.text],
  ] as const)(
    "keeps %s positioning ahead of automatic follow",
    async (prop, value, focus) => {
      const { wrapper, body, geometry } = await mountSidebar({ [prop]: value });
      await nextTick();
      expect(focus).toHaveBeenCalledWith(value);
      geometry.top = 230;
      await body.trigger("scroll");
      geometry.height = 1200;
      await wrapper.setProps({ reasoning: "new content after locate" });
      flushFrames();
      expect(geometry.top).toBe(230);
      await body.trigger("wheel", { deltaY: 1000 });
      geometry.top = 1100;
      await body.trigger("scroll");
      geometry.height = 1300;
      await wrapper.setProps({ reasoning: "user follows again" });
      flushFrames();
      expect(geometry.top).toBe(1200);
    },
  );

  it("lands on the keyword again when the target changes under it", async () => {
    // The search reports one hit per message, so several hits share a
    // keyword. The sidebar must land on the new hit, not stay where the
    // previous one left it.
    const { wrapper } = await mountSidebar({
      focusQuery: "keyword",
      focusKey: "1:0",
    });
    await nextTick();
    expect(timeline.text).toHaveBeenCalledWith("keyword");

    await wrapper.setProps({ focusKey: "2:0" });
    await nextTick();
    await nextTick();
    expect(timeline.text).toHaveBeenCalledTimes(2);
  });

  it("collapses streamed updates into one scroll per window", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
    try {
      const { wrapper, geometry } = await mountSidebar({ isStreaming: true });
      flushFrames();
      expect(geometry.writes).toBe(1);
      geometry.height = 1100;

      await wrapper.setProps({ reasoning: "thinking more" });
      await wrapper.setProps({ reasoning: "thinking more and more" });

      // The scroll waits for the window instead of running per delta.
      expect(frames.size).toBe(0);
      await vi.advanceTimersByTimeAsync(100);
      expect(frames.size).toBe(1);
      flushFrames();
      expect(geometry.top).toBe(1000);
      expect(geometry.writes).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not follow a change that leaves the trail as it was", async () => {
    const { wrapper, geometry } = await mountSidebar({
      parts: [{ type: "think", think: "step" }],
    });
    flushFrames();
    const writes = geometry.writes;

    await wrapper.setProps({ parts: [{ type: "think", think: "step" }] });
    flushFrames();

    expect(geometry.writes).toBe(writes);
  });

  it("cancels scheduled scrolling on close and unmount", async () => {
    const { wrapper, geometry } = await mountSidebar();
    expect(frames.size).toBe(1);
    await wrapper.setProps({ modelValue: false });
    expect(frames.size).toBe(0);
    flushFrames();
    expect(geometry.top).toBe(120);
    await wrapper.setProps({ modelValue: true });
    expect(frames.size).toBe(1);
    wrapper.unmount();
    expect(frames.size).toBe(0);
  });
});
