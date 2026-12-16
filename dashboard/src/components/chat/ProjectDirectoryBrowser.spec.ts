import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { defineComponent, nextTick } from "vue";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getMock = vi.fn();
vi.mock("@/api/v1", () => ({
  chatApi: {
    browseHostDirectories: (...args: unknown[]) => getMock(...args),
  },
}));

import ProjectDirectoryBrowser from "./ProjectDirectoryBrowser.vue";
import { initI18n } from "@/i18n/composables";

const stubs = {
  "v-dialog": defineComponent({
    props: { modelValue: { type: Boolean, default: false } },
    template: `<div v-if="modelValue"><slot /></div>`,
  }),
  "v-card": { template: "<div><slot /></div>" },
  "v-card-title": { template: "<div><slot /></div>" },
  "v-card-text": { template: "<div><slot /></div>" },
  "v-card-actions": { template: "<div><slot /></div>" },
  "v-spacer": { template: "<span />" },
  "v-btn": defineComponent({
    props: ["disabled", "title"],
    emits: ["click"],
    template: `<button :disabled="disabled" :title="title" @click="$emit('click')"><slot /><slot name="prepend" /></button>`,
  }),
  "v-icon": { template: "<i><slot /></i>" },
  "v-alert": { template: '<div data-testid="alert"><slot /></div>' },
  "v-progress-circular": { template: '<span data-testid="loading" />' },
  "v-text-field": defineComponent({
    props: ["modelValue", "placeholder", "error"],
    emits: ["update:modelValue"],
    template: `<input :value="modelValue" :placeholder="placeholder" @input="$emit('update:modelValue', $event.target.value)" />`,
  }),
  "v-list": { template: "<div><slot /></div>" },
  "v-list-item": defineComponent({
    emits: ["click", "dblclick"],
    template: `<div data-testid="dir-item" @click="$emit('click')" @dblclick="$emit('dblclick')"><slot name="prepend" /><slot /></div>`,
  }),
  "v-list-item-title": { template: "<span><slot /></span>" },
};

function dirEntry(name: string, path: string) {
  return { name, path };
}

function mockDirListing(
  entries: ReturnType<typeof dirEntry>[],
  home = "/home/user",
  roots: string[] = ["C:\\", "D:\\"],
) {
  getMock.mockImplementation(async ({ path = home, drives }) => ({
    data: {
      status: "ok",
      data: drives
        ? { drives: roots }
        : {
            path,
            entries: path === home ? entries : [dirEntry("leaf", path + "/leaf")],
          },
    },
  }));
}

async function flush(): Promise<void> {
  await flushPromises();
  await nextTick();
}

function mountBrowser(): VueWrapper {
  return mount(ProjectDirectoryBrowser, {
    props: { modelValue: true },
    global: { stubs },
  });
}

beforeEach(async () => {
  getMock.mockReset();
  await initI18n("zh-CN");
});

describe("ProjectDirectoryBrowser", () => {
  it("renders directories returned by the host", async () => {
    mockDirListing([
      dirEntry("src", "/home/user/src"),
      dirEntry("docs", "/home/user/docs"),
    ]);
    const wrapper = mountBrowser();
    await flush();
    expect(wrapper.text()).toContain("src");
    expect(wrapper.text()).toContain("docs");
  });

  it("double-click enters a directory and re-lists it", async () => {
    mockDirListing([dirEntry("src", "/home/user/src")]);
    const wrapper = mountBrowser();
    await flush();

    await wrapper.find('[data-testid="dir-item"]').trigger("dblclick");
    await flush();

    // The nested listing for "/home/user/src" returned ["leaf"].
    expect(wrapper.text()).toContain("leaf");
    // A file-browser call for the entered path was issued.
    expect(getMock).toHaveBeenCalledWith({ path: "/home/user/src" });
  });

  it("confirm emits the browsed folder when nothing is selected", async () => {
    mockDirListing([dirEntry("src", "/home/user/src")]);
    const wrapper = mountBrowser();
    await flush();
    await wrapper.find('[data-testid="dir-confirm"]').trigger("click");
    expect(wrapper.emitted("select")).toEqual([["/home/user"]]);
  });

  it("confirm emits a clicked sub-directory path", async () => {
    mockDirListing([dirEntry("src", "/home/user/src")]);
    const wrapper = mountBrowser();
    await flush();
    await wrapper.find('[data-testid="dir-item"]').trigger("click");
    await wrapper.find('[data-testid="dir-confirm"]').trigger("click");
    expect(wrapper.emitted("select")).toEqual([["/home/user/src"]]);
  });

  it("shows the empty state for an empty folder", async () => {
    mockDirListing([]);
    const wrapper = mountBrowser();
    await flush();
    expect(wrapper.text()).toContain("此文件夹为空");
  });

  it("shows a mapped error message on backend failure", async () => {
    getMock.mockResolvedValueOnce({
      data: { status: "error", message: "path_not_found" },
    });
    const wrapper = mountBrowser();
    await flush();
    expect(wrapper.text()).toContain("路径不存在或已被删除");
  });

  it("can browse drives when home is inaccessible", async () => {
    mockDirListing([]);
    getMock.mockResolvedValueOnce({
      data: { status: "error", message: "permission_denied" },
    });
    const wrapper = mountBrowser();
    await flush();
    expect(wrapper.get('[data-testid="alert"]').text()).toContain("权限");
    await wrapper.get('[data-testid="dir-computer"]').trigger("click");
    await flush();
    expect(wrapper.text()).toContain("D:\\");
  });

  it("navigates up via the up button", async () => {
    mockDirListing([dirEntry("sub", "/home/user/sub")]);
    const wrapper = mountBrowser();
    await flush();
    // Enter "/home/user/sub".
    await wrapper.find('[data-testid="dir-item"]').trigger("dblclick");
    await flush();
    expect(wrapper.text()).toContain("leaf");
    // Up → back to "/home/user".
    await wrapper.find('[data-testid="dir-up"]').trigger("click");
    await flush();
    expect(wrapper.text()).toContain("sub");
  });

  it("disables the up button at the POSIX root (no parent)", async () => {
    mockDirListing([], "/");
    const wrapper = mountBrowser();
    await flush();
    const up = wrapper.find('[data-testid="dir-up"]');
    expect(up.attributes("disabled")).toBeDefined();
  });

  it("at a Windows drive root, up opens the This PC drive list", async () => {
    mockDirListing([], "C:\\");
    const wrapper = mountBrowser();
    await flush();
    // At "C:\" the up button is available (moves to This PC).
    const up = wrapper.find('[data-testid="dir-up"]');
    expect(up.attributes("disabled")).toBeUndefined();
    await up.trigger("click");
    await flush();
    // This-PC view: drive list rendered, up disabled.
    expect(wrapper.text()).toContain("此电脑");
    expect(wrapper.text()).toContain("D:\\");
    expect(
      wrapper.find('[data-testid="dir-up"]').attributes("disabled"),
    ).toBeDefined();
  });

  it("renders the drive list and enters a drive on double-click", async () => {
    mockDirListing([]);
    const wrapper = mountBrowser();
    await flush();
    // Open This PC via the breadcrumb.
    await wrapper.find('[data-testid="dir-computer"]').trigger("click");
    await flush();
    expect(wrapper.text()).toContain("C:\\");
    expect(wrapper.text()).toContain("D:\\");

    // Double-click "D:\" enters that drive.
    const driveItems = wrapper.findAll('[data-testid="dir-item"]');
    const dDrive = driveItems.find((i) => i.text().includes("D:\\"));
    expect(dDrive).toBeDefined();
    await dDrive!.trigger("dblclick");
    await flush();
    expect(getMock).toHaveBeenCalledWith({ path: "D:\\" });
    expect(wrapper.text()).toContain("leaf");
  });

  it("applies the blue selected class and emits a selected drive path", async () => {
    mockDirListing([]);
    const wrapper = mountBrowser();
    await flush();
    await wrapper.find('[data-testid="dir-computer"]').trigger("click");
    await flush();
    // Click a drive → selected (blue highlight class, no black overlay rule).
    await wrapper.find('[data-testid="dir-item"]').trigger("click");
    const selected = wrapper.find(".dir-item--selected");
    expect(selected.exists()).toBe(true);
    expect(selected.text()).toContain("C:\\");
    // Confirm emits the selected drive path.
    await wrapper.find('[data-testid="dir-confirm"]').trigger("click");
    expect(wrapper.emitted("select")).toEqual([["C:\\"]]);
  });

  it("shows the no-drives hint when the drive list is empty", async () => {
    mockDirListing([], "/home/user", []);
    const wrapper = mountBrowser();
    await flush();
    await wrapper.find('[data-testid="dir-computer"]').trigger("click");
    await flush();
    expect(wrapper.text()).toContain("没有可用的磁盘");
  });

  it("surfaces an error when the drives response lacks the drives array", async () => {
    mockDirListing([]);
    getMock.mockResolvedValueOnce({
      data: { status: "ok", data: { path: "/home/user", entries: [] } },
    }).mockResolvedValueOnce({ data: { status: "ok", data: {} } });
    const wrapper = mountBrowser();
    await flush();
    await wrapper.find('[data-testid="dir-computer"]').trigger("click");
    await flush();
    expect(wrapper.text()).toContain("加载失败，请重试");
  });

  it("jumps to a manually typed absolute path on Enter", async () => {
    mockDirListing([dirEntry("src", "/home/user/src")]);
    const wrapper = mountBrowser();
    await flush();

    await wrapper.get('[data-testid="dir-path-input"]').setValue("D:\\repo");
    await wrapper
      .get('[data-testid="dir-path-input"]')
      .trigger("keydown.enter");
    await flush();

    expect(getMock).toHaveBeenCalledWith({ path: "D:\\repo" });
    // The nested listing mock returns ["leaf"] for any non-home path.
    expect(wrapper.text()).toContain("leaf");
  });

  it("shows a hint and skips the request for a non-absolute jump input", async () => {
    mockDirListing([]);
    const wrapper = mountBrowser();
    await flush();

    await wrapper.get('[data-testid="dir-path-input"]').setValue("repo/foo");
    await wrapper.get('[data-testid="dir-jump"]').trigger("click");
    await flush();

    expect(wrapper.text()).toContain("请输入绝对路径");
    expect(getMock).not.toHaveBeenCalledWith({ path: "repo/foo" });
  });
});
