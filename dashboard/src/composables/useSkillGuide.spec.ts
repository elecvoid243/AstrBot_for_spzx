// useSkillGuide.spec.ts
// Author: elecvoid243 @ 2026-09-08
//
// Unit tests for the "/" palette additions to the Skill Guide singleton:
// candidateSkills (session-effective ∪ globally enabled ∪ show-all) and
// queueSkill, the writer used by the slash-command select path.
import { flushPromises } from "@vue/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/api/v1", () => ({
  skillGuideApi: {
    active: vi.fn(),
    inventory: vi.fn(),
    load: vi.fn(),
    clear: vi.fn(),
  },
  skillApi: { list: vi.fn() },
}));

import { skillGuideApi } from "@/api/v1";
import { resetAccountSession } from "@/utils/accountSession";
import { useSkillGuide } from "@/composables/useSkillGuide";

const activeMock = skillGuideApi.active as ReturnType<typeof vi.fn>;
const loadMock = skillGuideApi.load as ReturnType<typeof vi.fn>;
const listMock = skillGuideApi.inventory as ReturnType<typeof vi.fn>;

const UMO = "webchat:FriendMessage:webchat!alice!sess-1";

// GET /skill-guide/active: session-effective (persona-mounted) skills.
const ACTIVE_PAYLOAD = {
  status: "ok",
  data: {
    persona: null,
    skills: [
      {
        name: "pdf",
        description: "Work with PDF files",
        path: "skills/pdf",
        source_type: "local_only",
      },
    ],
  },
};

// Core GET /skills: every skill on disk. "grilling" is globally disabled
// and "plug-skill" belongs to a disabled plugin — both must stay out of
// the palette unless "show all" is on. (`skillApi.list()` resolves to the
// axios response, so the payload lives at res.data.data.)
const ALL_SKILLS = [
  {
    name: "pdf",
    description: "Work with PDF files",
    path: "skills/pdf/SKILL.md",
    source_type: "local_only",
    active: true,
  },
  {
    name: "brainstorming",
    description: "Explore intent before implementation",
    path: "skills/brainstorming/SKILL.md",
    source_type: "local_only",
    active: true,
  },
  {
    name: "grilling",
    description: "Deep-dive questioning",
    path: "skills/grilling/SKILL.md",
    source_type: "local_only",
    active: false,
  },
  {
    name: "plug-skill",
    description: "Provided by a disabled plugin",
    path: "skills/plug-skill/SKILL.md",
    source_type: "plugin",
    active: true,
    plugin_active: false,
  },
];

const guide = useSkillGuide();

async function primeSession() {
  activeMock.mockResolvedValue({ data: ACTIVE_PAYLOAD });
  listMock.mockResolvedValue({ data: { data: { skills: ALL_SKILLS } } });
  await guide.setSession(UMO);
  // setSession warms the cache fire-and-forget; refetch deterministically.
  await guide.refreshAllSkills();
  await flushPromises();
}

function candidateNames(): string[] {
  return guide.candidateSkills.value.map((skill) => skill.name);
}

it("clears all skill results and rejects a late queue response after account switch", async () => {
  await primeSession();
  let finish!: (value: unknown) => void;
  loadMock.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  const pending = guide.queueSkill("pdf");
  resetAccountSession(false);
  finish({ data: { status: "ok", data: { queued: true } } });
  expect(await pending).toBe(false);
  expect(guide.queued.value).toEqual([]);
  expect(guide.allSkills.value).toEqual([]);
  expect(guide.skills.value).toEqual([]);
});

beforeEach(async () => {
  activeMock.mockReset();
  loadMock.mockReset();
  listMock.mockReset();
  guide.reset();
  // showAll is a persisted preference outside reset() — force it off.
  await guide.setShowAll(false);
});

describe("candidateSkills", () => {
  it("retains same-name skills from different namespaces by stable id", async () => {
    activeMock.mockResolvedValue({ data: { status: "ok", data: { persona: null, skills: [] } } });
    listMock.mockResolvedValue({ data: { data: { skills: [
      { name: "brainstorming", skill_id: "first", namespace: "superpowers", qualified_name: "superpowers:brainstorming", description: "", path: "a", source_type: "local_only" },
      { name: "brainstorming", skill_id: "second", namespace: "design", qualified_name: "design:brainstorming", description: "", path: "b", source_type: "local_only" },
    ] } } });
    await guide.setSession(UMO);
    await guide.refreshAllSkills();
    expect(guide.candidateSkills.value.map((item) => item.qualified_name)).toEqual([
      "superpowers:brainstorming", "design:brainstorming",
    ]);
  });
  it("unions session-effective and globally enabled skills, deduped by name", async () => {
    await primeSession();

    expect(candidateNames()).toEqual(["pdf", "brainstorming"]);
    // Session-effective entries come first and stay flagged as mounted.
    expect(guide.candidateSkills.value[0].mounted).toBe(true);
    expect(guide.candidateSkills.value[1].mounted).toBe(false);
  });

  it("hides globally disabled and disabled-plugin skills", async () => {
    await primeSession();

    expect(candidateNames()).not.toContain("grilling");
    expect(candidateNames()).not.toContain("plug-skill");
  });

  it("includes every skill on disk when show-all is on", async () => {
    await primeSession();
    await guide.setShowAll(true);
    await flushPromises();

    expect(candidateNames()).toEqual([
      "pdf",
      "brainstorming",
      "grilling",
      "plug-skill",
    ]);
  });
});

describe("skillLabel", () => {
  it("resolves a namespaced skill id to its qualified name", async () => {
    activeMock.mockResolvedValue({ data: { status: "ok", data: { persona: null, skills: [
      { name: "brainstorming", skill_id: "skill_e21ff52dfa2a410eba9cd85a156ad5bf", namespace: "superpowers", qualified_name: "superpowers:brainstorming", description: "", path: "a", source_type: "local_only" },
    ] } } });
    await guide.setSession(UMO);

    expect(guide.skillLabel("skill_e21ff52dfa2a410eba9cd85a156ad5bf")).toBe(
      "superpowers:brainstorming",
    );
  });

  it("keeps the plain name for a skill without a qualified name", async () => {
    await primeSession();

    expect(guide.skillLabel("pdf")).toBe("pdf");
  });

  it("falls back to the raw entry for an unknown skill", async () => {
    await primeSession();

    expect(guide.skillLabel("skill_unknown")).toBe("skill_unknown");
  });
});

describe("queueSkill", () => {
  it("queues a namespaced skill selected in the skill menu", async () => {
    activeMock.mockResolvedValue({ data: { status: "ok", data: { persona: null, skills: [
      { name: "brainstorming", skill_id: "first", namespace: "superpowers", qualified_name: "superpowers:brainstorming", description: "", path: "a", source_type: "local_only" },
    ] } } });
    listMock.mockResolvedValue({ data: { data: { skills: [
      { name: "brainstorming", skill_id: "first", namespace: "superpowers", qualified_name: "superpowers:brainstorming(first-dir)", description: "", path: "a", source_type: "local_only" },
    ] } } });
    loadMock.mockResolvedValue({ data: { status: "ok", data: { queued: true } } });
    await guide.setSession(UMO);
    await guide.refreshAllSkills();
    await guide.setShowAll(true);
    expect(guide.displaySkills.value[0].qualified_name).toBe("superpowers:brainstorming(first-dir)");
    expect(await guide.toggleSkill("first")).toBe(true);
    expect(loadMock).toHaveBeenCalledWith(UMO, "first");
  });
  it("POSTs /skill-guide/load and mirrors the queue locally", async () => {
    await primeSession();
    loadMock.mockResolvedValue({
      data: { status: "ok", data: { skill_name: "pdf", queued: true } },
    });

    await expect(guide.queueSkill("pdf")).resolves.toBe(true);
    expect(loadMock).toHaveBeenCalledWith(UMO, "pdf");
    expect(guide.queued.value).toEqual(["pdf"]);
  });

  it("soft-fails without touching the local queue", async () => {
    await primeSession();
    loadMock.mockRejectedValue(new Error("boom"));

    await expect(guide.queueSkill("pdf")).resolves.toBe(false);
    expect(guide.queued.value).toEqual([]);
  });

  it("refuses to queue without a session", async () => {
    await expect(guide.queueSkill("pdf")).resolves.toBe(false);
    expect(loadMock).not.toHaveBeenCalled();
  });
});
