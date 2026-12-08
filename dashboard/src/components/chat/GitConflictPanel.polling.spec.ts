// 2026-12-08 regression: the 30 s conflict-status poll must not reset the
// panel while the user is working in it.
//
// The reset watcher used to be keyed on an array built from the snapshot
// (`() => [operation, operationRef]`), which is a fresh value on every poll
// tick - so opening a file card, picking hunk sides or starting a manual
// edit got wiped every 30 s. A poll that failed also blanked the panel.

import { describe, expect, it, vi } from "vitest";
import { defineComponent, h, nextTick, ref } from "vue";
import { mount } from "@vue/test-utils";

vi.mock("@/utils/shiki", () => ({
  ensureShikiLanguages: vi.fn(async () => ({})),
  renderShikiCode: (_highlighter: unknown, code: string) =>
    `<pre><code>${code}</code></pre>`,
  detectLanguage: () => "text",
  escapeHtml: (code: string) => code,
}));

vi.mock("@/components/chat/message_list_comps/CodeMirrorEditor.vue", () => ({
  default: {
    name: "CodeMirrorEditor",
    render: () => h("div", { class: "cm-stub" }),
  },
}));

import GitConflictPanel from "./GitConflictPanel.vue";
import type { ConflictSnapshot } from "@/composables/parseSpcodeGitConflict";
import type {
  ConflictFetchState,
  UseSpcodeGitConflict,
} from "@/composables/useSpcodeGitConflict";

/** No emits declaration on purpose: the panel's `@click` handlers then
 *  fall through to the stub's root <button> as native listeners. */
const VBtnStub = defineComponent({
  name: "VBtn",
  props: {
    value: { type: String, default: undefined },
    disabled: { type: Boolean, default: false },
  },
  setup(props, { slots }) {
    return () =>
      h(
        "button",
        { type: "button", value: props.value, disabled: props.disabled },
        slots.default?.(),
      );
  },
});

const VBtnToggleStub = defineComponent({
  name: "VBtnToggle",
  props: { modelValue: { type: String, default: undefined } },
  emits: ["update:modelValue"],
  setup(_props, { emit, slots }) {
    const pick = (event: MouseEvent) => {
      const button = (event.target as HTMLElement).closest("button");
      if (button?.value) emit("update:modelValue", button.value);
    };
    return () =>
      h("div", { class: "v-btn-toggle", onClick: pick }, slots.default?.());
  },
});

const VDialogStub = defineComponent({
  name: "VDialog",
  props: { modelValue: { type: Boolean, default: false } },
  setup(props, { slots }) {
    return () =>
      props.modelValue
        ? h("div", { class: "v-dialog" }, slots.default?.())
        : null;
  },
});

const passthrough = (name: string) =>
  defineComponent({
    name,
    setup(_props, { slots }) {
      return () => h("div", slots.default?.());
    },
  });

const STUBS = {
  "v-btn": VBtnStub,
  "v-btn-toggle": VBtnToggleStub,
  "v-dialog": VDialogStub,
  "v-spacer": passthrough("VSpacer"),
  "v-card": passthrough("VCard"),
  "v-card-title": passthrough("VCardTitle"),
  "v-card-text": passthrough("VCardText"),
  "v-card-actions": passthrough("VCardActions"),
  "v-textarea": passthrough("VTextarea"),
};

function makeSnapshot(
  overrides: Partial<ConflictSnapshot> = {},
): ConflictSnapshot {
  return {
    inConflict: true,
    operation: "merge",
    operationRef: "abc123",
    operationSubject: "feature/x",
    conflictedFiles: [
      {
        path: "src/a.ts",
        status: "UU",
        hunks: [
          {
            index: 0,
            startLine: 1,
            endLine: 5,
            ours: "ours-0",
            theirs: "theirs-0",
            base: null,
            oursLabel: "HEAD",
            theirsLabel: "feature/x",
          },
          {
            index: 1,
            startLine: 9,
            endLine: 12,
            ours: "ours-1",
            theirs: "theirs-1",
            base: null,
            oursLabel: "HEAD",
            theirsLabel: "feature/x",
          },
        ],
        threeWay: { base: null, ours: "ours", theirs: "theirs" },
        binary: false,
        truncated: false,
      },
    ],
    resolvedFiles: [],
    totalConflicted: 1,
    totalResolved: 0,
    allResolved: false,
    directory: "D:/repo",
    ...overrides,
  };
}

function mountPanel() {
  const state = ref<ConflictFetchState>({
    kind: "ok",
    snapshot: makeSnapshot(),
  });
  const conflict = {
    state,
    refresh: vi.fn(),
    startPolling: vi.fn(),
    stopPolling: vi.fn(),
    resolve: vi.fn(),
    continueOp: vi.fn(),
    abort: vi.fn(),
    dispose: vi.fn(),
  } as unknown as UseSpcodeGitConflict;
  const wrapper = mount(GitConflictPanel, {
    props: { conflict },
    global: { stubs: STUBS },
  });
  return { wrapper, state };
}

/** Expand the panel, open the first file card and pick "ours" on hunk 0. */
async function openCardAndPickSide(
  wrapper: ReturnType<typeof mountPanel>["wrapper"],
): Promise<void> {
  await wrapper.find(".git-conflict-banner").trigger("click");
  await wrapper.find(".git-conflict-file-head").trigger("click");
  await wrapper.findAll(".git-conflict-hunk-choice button")[0].trigger("click");
}

describe("GitConflictPanel polling", () => {
  it("keeps the open card and the hunk choices across a poll tick", async () => {
    const { wrapper, state } = mountPanel();
    await openCardAndPickSide(wrapper);
    expect(wrapper.find(".git-conflict-file-body").exists()).toBe(true);
    expect(wrapper.find(".git-conflict-file-picked").text().trim()).toBe("1/2");

    // Poll tick: a brand-new snapshot object for the SAME operation.
    state.value = { kind: "ok", snapshot: makeSnapshot() };
    await nextTick();

    expect(wrapper.find(".git-conflict-file-body").exists()).toBe(true);
    expect(wrapper.find(".git-conflict-file-picked").text().trim()).toBe("1/2");
  });

  it("stays on screen when a poll fails and is retried", async () => {
    const { wrapper, state } = mountPanel();
    await openCardAndPickSide(wrapper);

    state.value = {
      kind: "error",
      reason: "network",
      previousSnapshot: makeSnapshot(),
    };
    await nextTick();
    expect(wrapper.find(".git-conflict-file-body").exists()).toBe(true);

    state.value = { kind: "loading" };
    await nextTick();
    expect(wrapper.find(".git-conflict-file-body").exists()).toBe(true);
    expect(wrapper.find(".git-conflict-file-picked").text().trim()).toBe("1/2");
  });

  it("resets when a different conflict operation starts", async () => {
    const { wrapper, state } = mountPanel();
    await openCardAndPickSide(wrapper);

    state.value = {
      kind: "ok",
      snapshot: makeSnapshot({ operationRef: "def456" }),
    };
    await nextTick();

    expect(wrapper.find(".git-conflict-body").exists()).toBe(false);
    expect(wrapper.find(".git-conflict-file-picked").exists()).toBe(false);
  });
});
