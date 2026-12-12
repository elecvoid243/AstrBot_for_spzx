// Author: elecvoid243
// Date: 2026-12-12
//
// Board cards carry their creation and last modification time, so a user can
// tell how old a task is and when it last changed. Cards created before the
// timestamps existed keep an unknown time and show no chip at all.

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";
import axios from "axios";
import ProjectTodoBoard from "./ProjectTodoBoard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
  useI18n: () => ({ locale: { value: "en-US" } }),
}));

const CREATED = 1700000000;
const UPDATED = 1700003600;

function card(overrides: Record<string, unknown> = {}) {
  return {
    id: "card-1",
    title: "Review the board",
    description: "",
    labels: [],
    checklist: [],
    status: "todo",
    revision: 1,
    reminder: null,
    next_due: null,
    unread_at: null,
    session_id: null,
    created_at: CREATED,
    updated_at: UPDATED,
    ...overrides,
  };
}

function mountBoard(cards: unknown[]) {
  vi.spyOn(axios, "get").mockImplementation(async () => ({
    data: { data: cards, lane_order: ["todo", "doing", "done"] },
  }));
  return mount(ProjectTodoBoard, {
    attachTo: document.body,
    props: { projectId: "p1" },
    global: { plugins: [createPinia(), createVuetify({ components })] },
  });
}

beforeEach(() => {
  localStorage.removeItem("chat.boardShowTimes");
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ProjectTodoBoard card timestamps", () => {
  it("shows the creation and the modification time on the card", async () => {
    const wrap = mountBoard([card()]);
    await flushPromises();

    const stamps = wrap.findAll(".meta-chip.stamp");
    expect(stamps).toHaveLength(2);
    expect(stamps[0].get("time").attributes("datetime")).toBe(
      new Date(CREATED * 1000).toISOString(),
    );
    expect(stamps[1].get("time").attributes("datetime")).toBe(
      new Date(UPDATED * 1000).toISOString(),
    );
    // Each chip names its own timestamp so the two are distinguishable.
    expect(stamps[0].text()).toContain("board.created");
    expect(stamps[1].text()).toContain("board.updated");
    wrap.unmount();
  });

  it("hides the times for cards created before the timestamps existed", async () => {
    const wrap = mountBoard([card({ created_at: 0, updated_at: 0 })]);
    await flushPromises();

    expect(wrap.findAll(".meta-chip.stamp")).toHaveLength(0);
    wrap.unmount();
  });

  it("hides every card time when the toggle is switched off", async () => {
    const wrap = mountBoard([card()]);
    await flushPromises();

    expect(wrap.findAll(".meta-chip.stamp")).toHaveLength(2);

    await wrap.find(".time-toggle").trigger("click");
    await flushPromises();

    expect(wrap.findAll(".meta-chip.stamp")).toHaveLength(0);
    expect(localStorage.getItem("chat.boardShowTimes")).toBe("0");
    wrap.unmount();
  });

  it("remembers the hidden times on the next board", async () => {
    localStorage.setItem("chat.boardShowTimes", "0");
    const wrap = mountBoard([card()]);
    await flushPromises();

    expect(wrap.findAll(".meta-chip.stamp")).toHaveLength(0);
    expect(
      wrap.find(".time-toggle").attributes("aria-pressed"),
    ).toBe("false");
    wrap.unmount();
  });

  it("shows both times in the card editor", async () => {
    const wrap = mountBoard([card()]);
    await flushPromises();

    await wrap.find(".todo-card").trigger("click");
    await flushPromises();

    // The editor lives in a Vuetify dialog, which is teleported to the body.
    const stamps = document.querySelectorAll(".card-stamps .stamp");
    expect(stamps).toHaveLength(2);
    expect(stamps[0].textContent).toContain("board.created");
    expect(stamps[1].textContent).toContain("board.updated");
    wrap.unmount();
  });
});
