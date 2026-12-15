import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { expect, it } from "vitest";
import SessionDeletionDialog from "./SessionDeletionDialog.vue";

const slot = { template: "<div><slot /></div>" };
const stubs = {
  VDialog: {
    props: ["modelValue"],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VCard: slot,
  VCardText: slot,
  VCardTitle: slot,
  VCardActions: slot,
  VSpacer: true,
  VBtn: { template: "<button><slot /></button>" },
};

it("discloses the complete cleanup scope before opting in and resets every time", async () => {
  const wrapper = mount(SessionDeletionDialog, { global: { stubs } });
  const cancel = wrapper.vm.confirm("Branch", "C:/demo.worktrees/review");
  await nextTick();
  const checkbox = wrapper.get<HTMLInputElement>('input[type="checkbox"]');
  expect(checkbox.element.checked).toBe(false);
  expect(wrapper.text()).toContain("同时删除工作树");
  expect(wrapper.text()).toContain(
    "清理会删除该工作树内的所有文件，请谨慎操作。",
  );
  expect(wrapper.text()).toContain("C:/demo.worktrees/review");
  await checkbox.setValue(true);
  await wrapper.get('[data-testid="cancel"]').trigger("click");
  expect(await cancel).toBeNull();
  const keep = wrapper.vm.confirm("Branch", "C:/demo.worktrees/review");
  await nextTick();
  await wrapper.get('[data-testid="delete"]').trigger("click");
  expect(await keep).toBe(false);
  const remove = wrapper.vm.confirm("Branch", "C:/demo.worktrees/review");
  await nextTick();
  await wrapper.get('input[type="checkbox"]').setValue(true);
  await wrapper.get('[data-testid="delete"]').trigger("click");
  expect(await remove).toBe(true);
  const ordinary = wrapper.vm.confirm("Inherited", null);
  await nextTick();
  expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false);
  await wrapper.get('[data-testid="delete"]').trigger("click");
  expect(await ordinary).toBe(false);
});
