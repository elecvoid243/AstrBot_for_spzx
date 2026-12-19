import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import FileBrowserBreadcrumb from "./FileBrowserBreadcrumb.vue";

describe("FileBrowserBreadcrumb collapsed path", () => {
  it("folds the middle of a deep path into an ellipsis with the full chain in its title", () => {
    const wrapper = mount(FileBrowserBreadcrumb, {
      props: {
        currentPath: "/repo/a/b/c/d/e/file.txt",
        previewPath: "/repo/a/b/c/d/e/file.txt",
        rootPath: "/repo",
      },
      global: { stubs: { "v-icon": true } },
    });

    expect(
      wrapper
        .findAll(".breadcrumb-segment, .breadcrumb-ellipsis")
        .map((item) => item.text()),
    ).toEqual(["项目根", "…", "e"]);
    expect(wrapper.get(".breadcrumb-leaf").text()).toBe("file.txt");
    expect(wrapper.get(".breadcrumb-ellipsis").attributes("title")).toBe(
      "a / b / c / d",
    );
    expect(
      wrapper.findAll(".breadcrumb-sep").map((item) => item.text()),
    ).toEqual(["/", "/", "/"]);
    wrapper.unmount();
  });

  it("leaves short paths unchanged", () => {
    const wrapper = mount(FileBrowserBreadcrumb, {
      props: {
        currentPath: "/repo/src/a.ts",
        previewPath: "/repo/src/a.ts",
        rootPath: "/repo",
      },
      global: { stubs: { "v-icon": true } },
    });

    expect(wrapper.find(".breadcrumb-ellipsis").exists()).toBe(false);
    expect(
      wrapper.findAll(".breadcrumb-segment").map((button) => button.text()),
    ).toEqual(["项目根", "src"]);
    wrapper.unmount();
  });
});
