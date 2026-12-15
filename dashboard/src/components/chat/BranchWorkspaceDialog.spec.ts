import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { describe, expect, it } from "vitest";
import BranchWorkspaceDialog from "./BranchWorkspaceDialog.vue";

const preview = {
  git: true as const,
  source: "C:/feature/app",
  head: "abcdef12",
  main_root: "C:/main",
  branch: "astrbot/feature-1234",
  path: "C:/main.worktrees/astrbot-feature-1234",
};
const slot = { template: "<div><slot /></div>" };
const stubs = {
  VDialog: {
    props: ["modelValue"],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VCard: slot,
  VCardTitle: slot,
  VCardText: slot,
  VCardActions: slot,
  VSpacer: true,
  VBtn: { template: "<button><slot /></button>" },
  VTextField: {
    props: ["modelValue"],
    template: `<input :value="modelValue" @input="$emit('update:modelValue', $event.target.value)"/>`,
  },
};

describe("branch workspace choice", () => {
  it("allows cancellation and defaults to inheriting the source", async () => {
    const wrapper = mount(BranchWorkspaceDialog, { global: { stubs } });
    const cancel = wrapper.vm.choose(preview);
    await nextTick();
    expect(wrapper.text()).toContain(preview.source);
    await wrapper.get('[data-testid="branch-cancel"]').trigger("click");
    expect(await cancel).toBeNull();
    const inherit = wrapper.vm.choose(preview);
    await nextTick();
    await wrapper.get('[data-testid="branch-submit"]').trigger("click");
    expect(await inherit).toEqual({ mode: "inherit" });
  });
  it("uses the suggested name and supports independent path edits", async () => {
    const wrapper = mount(BranchWorkspaceDialog, { global: { stubs } });
    const pending = wrapper.vm.choose(preview);
    await nextTick();
    await wrapper.get('input[value="new"]').setValue(true);
    const copy = wrapper.get<HTMLInputElement>('input[type="checkbox"]');
    expect(copy.element.checked).toBe(true);
    await copy.setValue(false);
    const name = wrapper.get<HTMLInputElement>('[data-testid="branch-name"]');
    const path = wrapper.get<HTMLInputElement>('[data-testid="branch-path"]');
    expect(name.element.value).toBe(preview.branch);
    expect(path.element.value).toBe(preview.path);
    await name.setValue("manual/topic");
    expect(path.element.value).toBe("C:/main.worktrees/manual-topic");
    await path.setValue("D:/separate");
    await name.setValue("review");
    await wrapper.get('[data-testid="branch-submit"]').trigger("click");
    expect(await pending).toMatchObject({
      mode: "new",
      branch: "review",
      path: "D:/separate",
      automatic: false,
      include_uncommitted: false,
    });
    const next = wrapper.vm.choose(preview);
    await nextTick();
    await wrapper.get('input[value="new"]').setValue(true);
    await wrapper.get('[data-testid="branch-submit"]').trigger("click");
    expect(await next).toMatchObject({mode:"new",include_uncommitted:true});
  });
});
