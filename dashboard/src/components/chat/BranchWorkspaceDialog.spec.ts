import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { describe, expect, it, vi } from "vitest";
import BranchWorkspaceDialog from "./BranchWorkspaceDialog.vue";

vi.mock("@/api/v1", () => ({
  chatApi: {
    browseHostDirectories: async () => ({
      data: {
        status: "ok",
        data: { path: "D:\\", entries: [{ name: "projects", path: "D:\\projects" }] },
      },
    }),
  },
}));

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
  VIcon: true,
  VProgressCircular: true,
  VAlert: slot,
  VList: slot,
  VListItem: slot,
  VListItemTitle: slot,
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
  it("keeps the browsed parent and new subfolder when the branch is renamed", async () => {
    localStorage.setItem("role", "admin");
    try {
      const wrapper = mount(BranchWorkspaceDialog, { global: { stubs } });
      const pending = wrapper.vm.choose(preview);
      await nextTick();
      await wrapper.get('input[value="new"]').setValue(true);
      await wrapper.get('[data-testid="branch-browse"]').trigger("click");
      await flushPromises();
      await wrapper.get(".dir-item").trigger("click");
      await wrapper.get('[data-testid="dir-confirm"]').trigger("click");
      const path = wrapper.get<HTMLInputElement>('[data-testid="branch-path"]');
      expect(path.element.value).toBe("D:\\projects\\astrbot-feature-1234");
      await wrapper.get('[data-testid="branch-name"]').setValue("review");
      expect(path.element.value).toBe("D:\\projects\\astrbot-feature-1234");
      await path.setValue("D:\\projects\\custom");
      await wrapper.get('[data-testid="branch-submit"]').trigger("click");
      expect(await pending).toMatchObject({
        mode: "new",
        path: "D:\\projects\\custom",
        branch: "review",
      });
    } finally {
      localStorage.removeItem("role");
    }
  });

  it("uses the suggested name and supports independent path edits", async () => {
    const wrapper = mount(BranchWorkspaceDialog, { global: { stubs } });
    const pending = wrapper.vm.choose(preview);
    await nextTick();
    await wrapper.get('input[value="new"]').setValue(true);
    expect(wrapper.find('[data-testid="branch-browse"]').exists()).toBe(false);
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
