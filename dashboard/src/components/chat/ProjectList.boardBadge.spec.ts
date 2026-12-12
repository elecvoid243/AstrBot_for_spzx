// Author: elecvoid243
// Date: 2026-12-12
//
// The chat sidebar shows one task board button per project. It stays visible
// (not hover-only) so its open-card badge can be read at a glance: the
// unfinished count wins over the in-progress count, and a board with nothing
// open keeps the plain button.

import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createVuetify } from "vuetify";
import {
  VBtn,
  VCard,
  VCheckboxBtn,
  VDivider,
  VList,
  VListItem,
  VListItemTitle,
  VMenu,
  VProgressCircular,
} from "vuetify/components";

import type { Project } from "./ProjectList.vue";
import ProjectList from "./ProjectList.vue";

const project: Project = {
  project_id: "p1",
  title: "Demo Project",
  created_at: "2026-09-01T00:00:00Z",
  updated_at: "2026-09-01T00:00:00Z",
};

enableAutoUnmount(afterEach);
beforeEach(() => {
  vi.stubGlobal("devicePixelRatio", 1);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

function mountList(boardCounts?: Record<string, { todo: number; doing: number }>) {
  return mount(ProjectList, {
    attachTo: document.body,
    props: {
      projects: [project],
      projectSessions: {},
      loadingProjectIds: [],
      ...(boardCounts ? { boardCounts } : {}),
    },
    global: {
      plugins: [
        createPinia(),
        createVuetify({
          components: {
            VBtn,
            VCard,
            VCheckboxBtn,
            VDivider,
            VList,
            VListItem,
            VListItemTitle,
            VMenu,
            VProgressCircular,
          },
        }),
      ],
    },
  });
}

describe("ProjectList task board badge", () => {
  it("renders the board button for every project", () => {
    const wrapper = mountList();

    expect(wrapper.find(".project-board-btn").exists()).toBe(true);
    expect(wrapper.find(".project-board-count").exists()).toBe(false);
    expect(wrapper.find(".project-board-btn").classes()).not.toContain("has-todo");
    expect(wrapper.find(".project-board-btn").classes()).not.toContain("has-doing");
  });

  it("shows the unfinished count and colour when cards are unfinished", () => {
    const wrapper = mountList({ p1: { todo: 2, doing: 3 } });

    const button = wrapper.find(".project-board-btn");
    expect(button.classes()).toContain("has-todo");
    expect(button.classes()).not.toContain("has-doing");
    expect(wrapper.find(".project-board-count").text()).toBe("2");
  });

  it("falls back to the in-progress count and colour when nothing is unfinished", () => {
    const wrapper = mountList({ p1: { todo: 0, doing: 3 } });

    const button = wrapper.find(".project-board-btn");
    expect(button.classes()).toContain("has-doing");
    expect(button.classes()).not.toContain("has-todo");
    expect(wrapper.find(".project-board-count").text()).toBe("3");
  });

  it("keeps the button plain when the board is empty or fully done", () => {
    const wrapper = mountList({ p1: { todo: 0, doing: 0 } });

    expect(wrapper.find(".project-board-count").exists()).toBe(false);
    expect(wrapper.find(".project-board-btn").classes()).not.toContain("has-todo");
    expect(wrapper.find(".project-board-btn").classes()).not.toContain("has-doing");
  });

  it("keeps the button plain for a project without board counts", () => {
    const wrapper = mountList({ p2: { todo: 4, doing: 1 } });

    expect(wrapper.find(".project-board-count").exists()).toBe(false);
    expect(wrapper.find(".project-board-btn").classes()).not.toContain("has-todo");
  });

  it("opens the board of the clicked project", async () => {
    const wrapper = mountList({ p1: { todo: 1, doing: 0 } });

    await wrapper.find(".project-board-btn").trigger("click");

    expect(wrapper.emitted("openBoard")).toEqual([["p1"]]);
  });
});
