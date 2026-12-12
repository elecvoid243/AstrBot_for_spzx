// Author: elecvoid243
// Date: 2026-12-12
//
// A namespaced skill lands in the message history as an opaque id
// (skill_<hash>), so the card has to resolve it back to the skill name the
// user queued instead of showing that id.

import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";

const skillLabel = vi.hoisted(() =>
  vi.fn((id: string) =>
    id === "skill_e21ff52dfa2a410eba9cd85a156ad5bf"
      ? "superpowers:brainstorming"
      : id,
  ),
);

vi.mock("@/composables/useSkillGuide", () => ({
  useSkillGuide: () => ({ skillLabel }),
}));

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

import SkillRequestCard from "./SkillRequestCard.vue";

function mountCard(skills: string[]) {
  return mount(SkillRequestCard, {
    props: { block: { userText: "hello", skills } },
    global: { plugins: [createVuetify({ components })] },
  });
}

describe("SkillRequestCard", () => {
  it("shows the skill name instead of the stored id", () => {
    const wrap = mountCard(["skill_e21ff52dfa2a410eba9cd85a156ad5bf"]);

    expect(wrap.find(".srq-name").text()).toBe("superpowers:brainstorming");
  });

  it("keeps the raw entry when the skill cannot be resolved", () => {
    const wrap = mountCard(["skill_unknown"]);

    expect(wrap.find(".srq-name").text()).toBe("skill_unknown");
  });

  it("renders one row per queued skill", () => {
    const wrap = mountCard([
      "skill_e21ff52dfa2a410eba9cd85a156ad5bf",
      "pdf",
    ]);

    expect(wrap.findAll(".srq-row")).toHaveLength(2);
  });
});
