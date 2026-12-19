import { afterEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import ChatSessionStats from "./ChatSessionStats.vue";

enableAutoUnmount(afterEach);

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({
    tm: (key: string, params: Record<string, unknown> = {}) =>
      [key, ...Object.values(params)].join(" "),
  }),
}));

const stats = {
  rounds: 4,
  steps: 41,
  totalTokens: 4_600_000,
  outputTokens: 20_000,
  throughput: 139,
  modelDuration: 213,
  toolDuration: 110,
  averageTtft: 1,
};

describe("ChatSessionStats", () => {
  it("shows rounds, steps, speed and total tokens without cache or context metrics", () => {
    const wrapper = mount(ChatSessionStats, {
      props: { stats },
      global: { stubs: { "v-icon": true } },
    });
    const text = wrapper.text();
    expect(text).toContain("sessionStats.roundsAndSteps");
    expect(text).toContain("4");
    expect(text).toContain("41");
    expect(text).toContain("sessionStats.throughput");
    expect(text).toContain("139");
    expect(text).toContain("4.6M");
    expect(text).not.toContain("cache");
    expect(text).not.toContain("context");
  });

  it("opens details only after a click and closes on click outside or Escape", async () => {
    const wrapper = mount(ChatSessionStats, {
      props: { stats },
      attachTo: document.body,
    });
    const root = wrapper.get('[data-testid="chat-session-stats"]');
    const trigger = wrapper.get('[data-testid="chat-session-stats-trigger"]');
    const card = wrapper.get('[data-testid="chat-session-stats-card"]');

    expect(root.classes()).not.toContain("chat-session-stats--open");
    expect(trigger.attributes("aria-expanded")).toBe("false");

    await trigger.trigger("click");
    expect(root.classes()).toContain("chat-session-stats--open");
    expect(trigger.attributes("aria-expanded")).toBe("true");
    expect(card.attributes("role")).toBe("region");

    await trigger.trigger("click");
    expect(root.classes()).not.toContain("chat-session-stats--open");

    await trigger.trigger("keydown", { key: "Enter" });
    expect(root.classes()).toContain("chat-session-stats--open");

    await trigger.trigger("keydown", { key: "Escape" });
    expect(root.classes()).not.toContain("chat-session-stats--open");

    await trigger.trigger("click");
    document.body.dispatchEvent(
      new PointerEvent("pointerdown", { bubbles: true }),
    );
    await nextTick();
    expect(root.classes()).not.toContain("chat-session-stats--open");
  });
});
