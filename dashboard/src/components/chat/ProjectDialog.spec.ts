// ProjectDialog spec — covers workspace-path handling after the
// 2026-11-07 project-load redesign.
//
// Focus: project-level load-step chips are gone (AGENTS.md is injected
// whenever it exists; codegraph is manual), and the recent-path list is
// shared with the ChatInput project-load dialog.
//
// Author: elecvoid243

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { defineComponent, nextTick, type PropType } from "vue";
import { describe, expect, it, vi } from "vitest";
import ProjectDialog, { type Project } from "./ProjectDialog.vue";
import { useProjectPathHistory } from "@/composables/useProjectPathHistory";

const dialogStub = defineComponent({
  props: { modelValue: { type: Boolean, default: false } },
  template: '<div v-if="modelValue"><slot /></div>',
});

const textFieldStub = defineComponent({
  props: {
    modelValue: { type: String, default: "" },
    label: { type: String, default: "" },
  },
  emits: ["update:modelValue"],
  template: `
    <div><input
      :data-testid="label"
      :value="modelValue"
      @input="$emit('update:modelValue', $event.target.value)"
    /><slot name="append-inner" /></div>
  `,
});

const textareaStub = defineComponent({
  props: { modelValue: { type: String, default: "" } },
  emits: ["update:modelValue"],
  template: `<textarea :value="modelValue" @input="$emit('update:modelValue', $event.target.value)" />`,
});

const selectStub = defineComponent({
  props: {
    modelValue: { type: String, default: "" },
    items: {
      type: Array as PropType<{ label: string; value: string }[]>,
      default: () => [],
    },
  },
  emits: ["update:modelValue"],
  template: `
    <select :value="modelValue" @change="$emit('update:modelValue', $event.target.value)">
      <option v-for="item in items" :key="item.value" :value="item.value">
        {{ item.label }}
      </option>
    </select>
  `,
});

const browse = vi.fn();
vi.mock("@/api/v1", () => ({
  chatApi: { browseHostDirectories: (...args: unknown[]) => browse(...args) },
}));

const stubs = {
  "v-dialog": dialogStub,
  "v-card": { template: "<div><slot /></div>" },
  "v-card-title": { template: "<div><slot /></div>" },
  "v-card-text": { template: "<div><slot /></div>" },
  "v-card-actions": { template: "<div><slot /></div>" },
  "v-text-field": textFieldStub,
  "v-textarea": textareaStub,
  "v-select": selectStub,
  "v-divider": { template: "<hr />" },
  "v-spacer": { template: "<span />" },
  "v-alert": { template: "<div><slot /></div>" },
  "v-list": { template: "<div><slot /></div>" },
  "v-list-item": { template: "<div><slot /></div>" },
  "v-list-item-title": { template: "<div><slot /></div>" },
  "v-btn": {
    props: { disabled: { type: Boolean, default: false } },
    template: "<button :disabled='disabled'><slot /></button>",
  },
  "v-icon": true,
  "v-progress-circular": true,
};

async function mountDialog(project: Project | null = null) {
  // Mount closed, then open — the dialog loads its form in a
  // `watch(modelValue)` handler, exactly like the real open flow.
  const wrapper = mount(ProjectDialog, {
    props: { modelValue: false, project },
    global: { stubs },
  });
  await wrapper.setProps({ modelValue: true });
  await nextTick();
  return wrapper;
}

async function fillAndSave(
  wrapper: VueWrapper,
  path = "C:/projects/demo",
): Promise<Record<string, unknown>> {
  await wrapper.get('[data-testid="项目名称"]').setValue("demo");
  await wrapper.get('[data-testid="工作区路径"]').setValue(path);
  const save = wrapper
    .findAll("button")
    .find((button) => button.text().trim() === "保存");
  expect(save, "save button not found").toBeTruthy();
  await save!.trigger("click");
  await nextTick();
  return wrapper.emitted("save")!.at(-1)![0] as Record<string, unknown>;
}

describe("ProjectDialog workspace path", () => {
  it("offers only shared modes and clears custom paths for managed projects", async () => {
    const wrapper = await mountDialog();
    expect(wrapper.findAll("option").map(option => option.attributes("value"))).toEqual(["project", "custom"]);
    await wrapper.get('[data-testid="项目名称"]').setValue("demo");
    await wrapper.get('[data-testid="工作区路径"]').setValue("C:/unused");
    await wrapper.get("select").setValue("project");
    expect(wrapper.find('[data-testid="工作区路径"]').exists()).toBe(false);
    await wrapper.findAll("button").find(button => button.text().trim() === "保存")!.trigger("click");
    expect(wrapper.emitted("save")![0][0]).toMatchObject({
      workspace_type: "project",
      workspace_path: "",
    });
  });

  it("submits only the workspace fields (no legacy load-step flags)", async () => {
    const wrapper = await mountDialog();

    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(0);
    const payload = await fillAndSave(wrapper);
    expect(payload).toMatchObject({
      workspace_type: "custom",
      workspace_path: "C:/projects/demo",
    });
    expect(payload.spcode_no_agentsmd).toBeUndefined();
    expect(payload.spcode_no_codegraph).toBeUndefined();
    expect(payload.spcode_auto_load).toBeUndefined();
  });

  it("opens an existing custom project without resurrecting legacy flags", async () => {
    const legacyProject = {
      project_id: "p-1",
      title: "demo",
      workspace_type: "custom",
      workspace_path: "C:/projects/demo",
      spcode_no_agentsmd: true,
      spcode_no_codegraph: false,
      created_at: "",
      updated_at: "",
    } as const;
    const wrapper = await mountDialog(legacyProject);

    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(0);
    const payload = await fillAndSave(wrapper);
    expect(payload.spcode_no_agentsmd).toBeUndefined();
    expect(payload.spcode_no_codegraph).toBeUndefined();
  });

  it("fills the path from the shared recent list and records saved paths", async () => {
    const { addToPathHistory, recentPaths } = useProjectPathHistory();
    addToPathHistory("C:/recent/one");

    const wrapper = await mountDialog();
    await nextTick();

    const recentRow = wrapper
      .findAll(".history-item")
      .find((row) => row.text().includes("C:/recent/one"));
    expect(recentRow, "recent path row not rendered").toBeTruthy();
    await recentRow!.trigger("click");

    const pathInput = wrapper.get<HTMLInputElement>(
      '[data-testid="工作区路径"]',
    );
    expect(pathInput.element.value).toBe("C:/recent/one");

    await fillAndSave(wrapper, "C:/projects/another");
    expect(recentPaths.value[0]).toBe("C:/projects/another");
  });
});

it("lets an administrator pick a host directory and save before creating a session", async () => {
  localStorage.setItem("role", "admin");
  try {
    browse.mockResolvedValueOnce({
      data: { status: "ok", data: {
        path: "/home",
        entries: [{ name: "demo", path: "/home/demo" }],
      } },
    });
    const wrapper = await mountDialog();
    await wrapper.get('[data-testid="项目名称"]').setValue("demo");
    await wrapper.get('[data-testid="browse-directory"]').trigger("click");
    await flushPromises();
    await wrapper.get(".dir-item").trigger("click");
    await wrapper.get('[data-testid="dir-confirm"]').trigger("click");
    expect((wrapper.get('[data-testid="工作区路径"]').element as HTMLInputElement).value).toBe("/home/demo");
    await wrapper.findAll("button").find(button => button.text().trim() === "保存")!.trigger("click");
    expect(wrapper.emitted("save")![0][0]).toMatchObject({
      workspace_type: "custom", workspace_path: "/home/demo",
    });
  } finally {
    localStorage.removeItem("role");
  }
});

it("hides host browsing without administrator privileges", async () => {
  const wrapper = await mountDialog();
  expect(wrapper.find('[data-testid="browse-directory"]').exists()).toBe(false);
});
