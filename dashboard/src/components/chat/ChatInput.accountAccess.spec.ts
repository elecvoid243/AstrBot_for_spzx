import { beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { createPinia, setActivePinia } from "pinia";
import { createVuetify } from "vuetify";
import { flushPromises, mount } from "@vue/test-utils";
import {
  chatApi,
  commandApi,
  configProfileApi,
  configRouteApi,
  pluginApi,
  pluginExtensionApi,
} from "@/api/v1";
vi.mock("@/stores/auth", () => ({
  useAuthStore: () => ({ role: localStorage.getItem("role") || "user" }),
}));
import ChatInput from "./ChatInput.vue";
import { useSpcodeProjectStatus } from "@/composables/useSpcodeProjectStatus";

const Button = defineComponent({
  setup(_, { attrs, slots }) {
    return () => h("button", attrs, slots.default?.());
  },
});
const Tooltip = defineComponent({
  setup(_, { slots }) {
    return () =>
      h("span", slots.activator?.({ props: {} }) || slots.default?.());
  },
});

const stubs = {
  VBtn: Button,
  VTooltip: Tooltip,
  VTextarea: true,
  VProgressLinear: true,
  VListItemTitle: true,
  VListItem: true,
  VProgressCircular: true,
  VOverlay: true,
  ProjectLoadDialog: true,
  ThinkingEffortLevelsDialog: true,
  QuickMessagesDialog: true,
  CommentsPreviewDialog: true,
};

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  vi.spyOn(chatApi, "getUiSettings").mockResolvedValue({
    data: { status: "ok", data: { can_edit: false } },
  } as never);
  vi.spyOn(chatApi, "listModels").mockResolvedValue({
    data: { status: "ok", data: [] },
  } as never);
  vi.spyOn(chatApi, "listConfigs").mockResolvedValue({
    data: { status: "ok", data: { info_list: [] } },
  } as never);
});

describe("shared ChatInput for ordinary accounts", () => {
  it("sends text through the existing composer and does not initialize management APIs", async () => {
    const profileList = vi.spyOn(configProfileApi, "list");
    const routes = vi.spyOn(configRouteApi, "list");
    const commands = vi.spyOn(commandApi, "list");
    const wrapper = mount(ChatInput, {
      props: {
        prompt: "Private plain text",
        stagedImagesUrl: [],
        stagedAudioUrl: "",
        disabled: false,
        enableStreaming: true,
        isRecording: false,
        isRunning: false,
      },
      global: {
        plugins: [createVuetify()],
        stubs,
      },
    });
    await wrapper.get('button[aria-label="发送"]').trigger("click");
    expect(wrapper.emitted("send")).toEqual([[[]]]);
    expect(wrapper.find(".input-area__status-row").exists()).toBe(true);
    expect(wrapper.findComponent({ name: "FileAccessModeChip" }).exists()).toBe(
      false,
    );
    expect(wrapper.find(".composer-toolbar__left").exists()).toBe(true);
    expect(wrapper.findComponent({ name: "ProviderModelMenu" }).exists()).toBe(
      false,
    );
    expect(
      wrapper.findComponent({ name: "QuickMessagesChip" }).props("canEdit"),
    ).toBe(true);
    expect(profileList).not.toHaveBeenCalled();
    expect(routes).not.toHaveBeenCalled();
    expect(chatApi.getUiSettings).toHaveBeenCalledTimes(1);
    expect(commands).not.toHaveBeenCalled();
    wrapper.unmount();
    vi.restoreAllMocks();
  });
});

it("loads from the composer without a plugin or a previously created conversation", async () => {
  localStorage.setItem("role", "admin");
  vi.spyOn(commandApi, "list").mockResolvedValue({
    data: { status: "ok", data: [] },
  } as never);
  vi.spyOn(pluginApi, "list").mockResolvedValue({
    data: { status: "ok", data: [] },
  } as never);
  vi.spyOn(pluginExtensionApi, "get").mockResolvedValue({
    data: { status: "ok", data: {} },
  } as never);
  const project = { project_id: "reused", title: "Existing" };
  const change = vi.spyOn(chatApi, "changeWorkspace").mockImplementation(
    async (umo) =>
      ({
        data: {
          status: "ok",
          data: { umo, loaded: true, directory: "C:/demo", project },
        },
      }) as never,
  );
  const wrapper = mount(ChatInput, {
    props: {
      prompt: "",
      ensureProjectSession: async () => "created",
      stagedImagesUrl: [],
      stagedAudioUrl: "",
      disabled: false,
      enableStreaming: true,
      isRecording: false,
      isRunning: false,
    },
    global: {
      plugins: [createVuetify()],
      stubs,
    },
  });
  expect(wrapper.find(".input-area__status-row__left").exists()).toBe(true);
  const dialog = wrapper.findAllComponents({ name: "ProjectLoadDialog" })[0];
  dialog.vm.$emit("submit", { mode: "project", path: "C:/demo" });
  await flushPromises();
  expect(change).toHaveBeenCalledWith(
    expect.stringMatching(/!created$/),
    "C:/demo",
  );
  expect(wrapper.emitted("project-changed")).toEqual([["created", project]]);
  expect(wrapper.emitted("send")).toBeUndefined();
  await wrapper.setProps({ sessionId: "created", isRunning: true });
  change.mockImplementationOnce(async (umo) => ({
    data: {
      status: "ok",
      data: { umo, loaded: false, project: null, running_cwd: "C:/demo", cwd: "C:/standalone" },
    },
  }) as never);
  dialog.vm.$emit("submit", { mode: "unload" });
  await flushPromises();
  expect(wrapper.text()).toContain("当前任务");
  expect(wrapper.text()).toContain("C:/demo");
  expect(wrapper.text()).toContain("下次任务");
  expect(wrapper.text()).toContain("C:/standalone");
  await wrapper.setProps({ isRunning: false });
  expect(wrapper.text()).not.toContain("C:/demo");
  const umo = change.mock.calls[0][0];
  vi.spyOn(chatApi, "getWorkspace")
    .mockResolvedValueOnce({data: {status: "ok", data: {umo, loaded:false, unavailable: "project", project}}} as never)
    .mockResolvedValueOnce({data: {status: "ok", data: {umo, loaded:true, directory: "C:/restored", project}}} as never);
  const update = vi.spyOn(chatApi, "updateProject").mockResolvedValue({data: {status: "ok"}} as never);
  await useSpcodeProjectStatus().refresh(umo);
  const recovery = wrapper.getComponent({name: "WorkspaceRecovery"});
  recovery.vm.$emit("relocate", "C:/restored");
  await flushPromises();
  expect(update).toHaveBeenCalledWith("reused", {workspace_type: "custom", workspace_path: "C:/restored"});
  expect(wrapper.findComponent({name: "WorkspaceRecovery"}).exists()).toBe(false);
  expect(wrapper.emitted("project-changed")?.at(-1)).toEqual(["created", project]);
  wrapper.unmount();
  vi.restoreAllMocks();
});

it("keeps workspace selection and permissions on the parent composer", async () => {
  localStorage.setItem("role", "admin");
  localStorage.setItem("resource_owner", "owner");
  vi.spyOn(commandApi, "list").mockResolvedValue({ data: { status: "ok", data: [] } } as never);
  vi.spyOn(pluginApi, "list").mockResolvedValue({ data: { status: "ok", data: [] } } as never);
  const wrapper = mount(ChatInput, {
    props: {
      prompt: "", sessionId: "side", showWorkspaceChip: false,
      stagedImagesUrl: [], stagedAudioUrl: "", disabled: false,
      enableStreaming: true, isRecording: false, isRunning: false,
    },
    global: { plugins: [createVuetify()], stubs: { ...stubs, FileAccessModeChip: true } },
  });
  expect(wrapper.findComponent({name: "SpcodeProjectIndicator"}).exists()).toBe(false);
  expect(wrapper.findComponent({name: "FileAccessModeChip"}).exists()).toBe(false);
  await wrapper.setProps({sideChatGrants: true});
  const chip = wrapper.getComponent({name: "FileAccessModeChip"});
  expect(chip.props("threadId")).toBe("side");
  expect(chip.props("umo")).toBe("webchat:FriendMessage:webchat!owner!side");
  wrapper.unmount();
  vi.restoreAllMocks();
});
