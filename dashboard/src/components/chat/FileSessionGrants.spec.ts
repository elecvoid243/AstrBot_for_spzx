import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createVuetify } from "vuetify";
import axios from "axios";
import { beforeEach, expect, it, vi } from "vitest";
import FileAccessModeChip from "./FileAccessModeChip.vue";
import { useFileApprovalStore } from "@/stores/fileApproval";
import FileApprovalCard from "./message_list_comps/FileApprovalCard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

const stubs = {
  VBtn: { template: "<button><slot /></button>" },
  VMenu: {
    template: `<div><button class="open" @click="$emit('update:modelValue', true)" /><slot /></div>`,
  },
  VCard: { template: "<div><slot /></div>" },
  VCardText: { template: "<div><slot /></div>" },
  VTooltip: true,
  VIcon: true,
  VDivider: true,
  VDialog: true,
  VCardActions: true,
  VCardTitle: true,
  VSpacer: true,
  VTextField: true,
};

beforeEach(() => {
  setActivePinia(createPinia());
  vi.restoreAllMocks();
});

it("only offers session reuse on eligible cards and submits the nonce and decision", async () => {
  vi.stubGlobal("devicePixelRatio", 1);
  const post = vi.spyOn(axios, "post").mockResolvedValue({});
  const card = {
    request_id: "n",
    session_id: "s",
    run_id: "r",
    call_id: "c",
    operation: "edit",
    tool: "edit",
    initiator: "owner",
    cwd: "work",
    mode: "readonly",
    details: { path: "report" },
    decision: "pending",
    execution: "not_started",
    expires_at: 5000,
    reusable: false,
  };
  const wrapper = mount(FileApprovalCard, {
    props: { card },
    attachTo: document.body,
    global: { plugins: [createVuetify()] },
  });
  try {
    expect(wrapper.find(".file-approval__more").exists()).toBe(false);
    expect(wrapper.text()).toContain("fileApproval.mainAgent");
    await wrapper.setProps({ card: { ...card, subagent_name: "researcher", reusable: true } });
    expect(wrapper.text()).toContain("fileApproval.subagent");
    expect(wrapper.text()).toContain("researcher");
    expect(wrapper.get(".file-approval__details").isVisible()).toBe(false);
    await wrapper.get(".file-approval__toggle").trigger("click");
    expect(wrapper.get(".file-approval__details").isVisible()).toBe(true);
    await wrapper.get(".file-approval__more").trigger("click");
    await flushPromises();
    expect(post).not.toHaveBeenCalled();
    const option = document.querySelector<HTMLElement>(".v-overlay .v-list-item");
    expect(option?.textContent).toContain("fileApproval.reuseHint");
    option!.click();
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith("/api/chat/file-approval/n", {
      decision: "session",
    });
  } finally {
    wrapper.unmount();
    vi.unstubAllGlobals();
  }
});

it.each([[".file-approval__reject", "deny"], [".file-approval__allow button", "once"]])(
  "submits %s once without opening the menu",
  async (selector, decision) => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({});
    const wrapper = mount(FileApprovalCard, {
      props: { card: {
        request_id: "n", session_id: "s", run_id: "r", call_id: "c",
        operation: "delete", tool: "remove", initiator: "owner", cwd: "work",
        mode: "readonly", details: { path: "report" }, decision: "pending",
        execution: "not_started", expires_at: 5000,
      } },
    });
    expect(wrapper.classes()).toContain("is-pending");
    expect(wrapper.find(".file-approval__more").exists()).toBe(false);
    await wrapper.get(selector).trigger("click");
    await wrapper.get(selector).trigger("click");
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith("/api/chat/file-approval/n", { decision });
    await wrapper.setProps({ card: { ...wrapper.props("card"), decision } });
    expect(wrapper.classes()).not.toContain("is-pending");
    expect(wrapper.find(".file-approval__actions").exists()).toBe(false);
    wrapper.unmount();
  },
);

it("lists and revokes individual grants and clears the list on session change", async () => {
  vi.spyOn(axios, "get")
    .mockResolvedValueOnce({
      data: {
        data: [
          { grant_id: "first", operation: "edit", path: "first.txt" },
          { grant_id: "second", operation: "create", path: "second.txt" },
          { grant_id: "job", operation: "shell", path: JSON.stringify({
            command: "echo " + "x".repeat(120), cwd: "D:/work",
            writable_roots: ["D:/export"], parameters: { env: { MARK: "ready" } }, timeout: 42,
          }) },
        ],
      },
    })
    .mockResolvedValue({ data: { data: [] } });
  const revoke = vi.spyOn(axios, "delete").mockResolvedValue({});
  const wrapper = mount(FileAccessModeChip, {
    props: { umo: "owner" },
    global: { stubs },
  });
  await wrapper.get(".open").trigger("click");
  await flushPromises();
  expect(wrapper.text()).toContain("first.txt");
  expect(wrapper.get(".fa-process summary").text()).toContain("…");
  expect(wrapper.get(".fa-process").text()).toContain("D:/export");
  expect(wrapper.get(".fa-process details").text()).toContain("42 s");
  expect(wrapper.get(".fa-process details").text()).toContain("ready");
  await wrapper.get(".fa-grants button").trigger("click");
  await flushPromises();
  expect(revoke).toHaveBeenCalledWith("/api/chat/file-grants/first", {
    params: { umo: "owner" },
  });
  expect(wrapper.text()).not.toContain("first.txt");
  expect(wrapper.text()).toContain("second.txt");
  await wrapper.setProps({ umo: "other" });
  await flushPromises();
  expect(wrapper.text()).not.toContain("second.txt");
  wrapper.unmount();
});

it("shows only the side chat's grants after approval and hides the menu after revocation", async () => {
  const get = vi.spyOn(axios, "get").mockResolvedValueOnce({ data: { data: [] } })
    .mockResolvedValue({ data: { data: [{ grant_id: "side", operation: "edit", path: "side.txt" }] } });
  const revoke = vi.spyOn(axios, "delete").mockResolvedValue({});
  const wrapper = mount(FileAccessModeChip, {
    props: { umo: "thread-origin", threadId: "thread" },
    global: { stubs },
  });
  await flushPromises();
  expect(wrapper.find(".open").exists()).toBe(false);
  const store = useFileApprovalStore();
  const card = {
    request_id: "main", session_id: "main", run_id: "run", call_id: "call", operation: "edit",
    tool: "edit", initiator: "owner", cwd: "work", mode: "readonly", details: {},
    decision: "session", execution: "succeeded", expires_at: 10000,
  };
  store.receive("main", card);
  await flushPromises();
  expect(get).toHaveBeenCalledTimes(1);
  store.receive("thread", { ...card, request_id: "child", session_id: "thread" });
  await flushPromises();
  await wrapper.get(".open").trigger("click");
  await flushPromises();
  expect(wrapper.text()).toContain("side.txt");
  expect(wrapper.text()).not.toContain("fileAccessChip.menuTitle");
  await wrapper.get(".fa-grants button").trigger("click");
  await flushPromises();
  expect(revoke).toHaveBeenCalledWith("/api/chat/file-grants/side", { params: { umo: "thread-origin" } });
  expect(wrapper.find(".open").exists()).toBe(false);
  wrapper.unmount();
});

it("shows process scope, execution limit and complete source independently of the reason", async () => {
  const card = {
    request_id: "n",
    session_id: "s",
    run_id: "r",
    call_id: "c",
    operation: "python",
    tool: "astrbot_execute_python",
    initiator: "owner",
    cwd: "work",
    mode: "readonly",
    details: {
      command: "print('first')\nprint('last')",
      reason: "export",
      writable_roots: ["D:/parent"],
      includes_workspace: true,
      timeout: 45 as number | null,
      parameters: { silent: false },
    },
    decision: "pending",
    execution: "not_started",
    expires_at: 5000,
  };
  const wrapper = mount(FileApprovalCard, { props: { card }, global: { plugins: [createVuetify()] } });
  for (const text of ["D:/parent", "fileApproval.includesWorkspace", "45 s", "export", "work", "silent", card.details.command]) {
    expect(wrapper.text()).toContain(text);
  }
  await wrapper.setProps({ card: { ...card, reusable: true } });
  expect(wrapper.text()).toContain("fileApproval.processReuseHint");
  expect(wrapper.text()).not.toContain("fileApproval.reuseHint");
  await wrapper.setProps({ card: { ...card, operation: "shell", reusable: true, details: { ...card.details, writable_roots: [], includes_workspace: false, full_access: true, timeout: null } } });
  expect(wrapper.text()).toContain("fileApproval.fullAccessWarning");
  expect(wrapper.text()).not.toContain("fileApproval.reuse");
  expect(wrapper.text()).toContain("fileApproval.unlimited");
  expect(wrapper.find(".file-approval__more").exists()).toBe(false);
  await wrapper.setProps({ card: { ...wrapper.props("card"), decision: "once", execution: "succeeded" } });
  expect(wrapper.text()).toContain("fileApproval.launched");
  wrapper.unmount();
});
