import { describe, expect, it, vi } from "vitest";
import { shallowMount, flushPromises } from "@vue/test-utils";
import { ref } from "vue";
import { createPinia, setActivePinia } from "pinia";
import FileBrowserFilePreview from "./FileBrowserFilePreview.vue";
import CodeMirrorEditor from "./CodeMirrorEditor.vue";
import { SPCODE_SESSION_KEY } from "@/composables/useSpcodeSession";
import { workspaceFileApi } from "@/api/v1";

vi.mock("vuetify", async (importOriginal) => ({
  ...(await importOriginal<typeof import("vuetify")>()),
  useDisplay: () => ({ width: ref(1600) }),
}));

function fileState(revision = "base") {
  return {
    kind: "file" as const,
    snapshot: {
      meta: {
        path: "C:/repo/src/a.txt",
        name: "a.txt",
        size: 8,
        mtime: null,
        maxBytes: 1024,
        encoding: "utf-8",
        isBinary: false,
        reason: null,
        elapsedMs: 1,
        fetchedAt: 1,
        revision,
        newline: "\r\n",
      },
      content: "old\n",
    },
  };
}

describe("workspace file editor core API", () => {
  it("saves with base revision and confirms conflict overwrite explicitly", async () => {
    setActivePinia(createPinia());
    const post = vi
      .spyOn(workspaceFileApi, "post")
      .mockResolvedValueOnce({
        data: {
          status: "ok",
          data: { saved: false, reason: "conflict", revision: "newdisk" },
        },
      } as never)
      .mockResolvedValueOnce({
        data: {
          status: "ok",
          data: {
            saved: true,
            revision: "next",
            encoding: "utf-8",
            newline: "\r\n",
            size: 12,
          },
        },
      } as never);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const wrapper = shallowMount(FileBrowserFilePreview, {
      props: {
        isDark: false,
        state: fileState(),
        fileRelativePath: "src/a.txt",
        worktree: "C:/repo",
      },
      global: {
        provide: {
          [SPCODE_SESSION_KEY as symbol]: {
            umo: ref("webchat:FriendMessage:webchat!owner!sid"),
            directory: ref("C:/repo"),
            scoped: true,
          },
        },
        stubs: {
          "v-btn": { template: "<button><slot /></button>" },
          "v-icon": { template: "<i />" },
          CodeMirrorEditor: {
            name: "CodeMirrorEditor",
            template: "<div />",
            methods: { getValue: () => "saved-draft", setBaseline: () => undefined },
          },
        },
      },
    });
    const edit = wrapper
      .findAll("button")
      .find((button) => button.attributes("aria-label") === "编辑");
    expect(edit).toBeDefined();
    expect(edit!.text()).toBe("");
    expect(edit!.attributes("title")).toBe("编辑");
    await edit!.trigger("click");
    await wrapper.vm.$nextTick();
    const editor = wrapper.findComponent(CodeMirrorEditor);
    editor.vm.$emit("dirty-change", true);
    await wrapper.vm.$nextTick();
    await wrapper.get(".editor-bar__btn--primary").trigger("click");
    await flushPromises();
    expect(post.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "chat/file-write",
      expect.objectContaining({
        path: "C:/repo/src/a.txt",
        content: "saved-draft",
        base_revision: "base",
        encoding: "utf-8",
        newline: "\r\n",
        umo: "webchat:FriendMessage:webchat!owner!sid",
        worktree: "C:/repo",
      }),
    ]);
    expect(wrapper.get('[role="alert"]').text()).toContain("磁盘文件已发生变化");
    const overwrite = wrapper
      .findAll("button")
      .find((button) => button.text().includes("覆盖已确认版本"));
    expect(overwrite).toBeDefined();
    await overwrite!.trigger("click");
    await flushPromises();
    expect(confirm).toHaveBeenCalled();
    expect(post.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({ base_revision: "newdisk" }),
    );
    expect(wrapper.emitted("saved")?.[0]?.[0]).toEqual(
      expect.objectContaining({ revision: "next", content: "saved-draft" }),
    );
    wrapper.unmount();
  });
});
