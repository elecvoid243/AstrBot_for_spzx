// Component coverage for the ChatUI terminal page using core terminal APIs.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h } from "vue";
import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";

const { postMock, getMock, fetchMock, terminalDataHandlers, terminalWrites } =
  vi.hoisted(() => ({
    postMock: vi.fn(),
    getMock: vi.fn(),
    fetchMock: vi.fn(),
    terminalDataHandlers: [] as Array<(data: string) => void>,
    terminalWrites: [] as string[],
  }));

vi.mock("@/api/v1", () => ({
  chatTerminalApi: { get: getMock, post: postMock },
}));

vi.mock("@/api/http", () => ({ fetchWithAuth: fetchMock }));

vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    options: Record<string, unknown> = {};
    loadAddon() {}
    open() {}
    onData(handler: (data: string) => void) {
      terminalDataHandlers.push(handler);
    }
    write(text: string) {
      terminalWrites.push(text);
    }
    reset() {}
    clear() {}
    dispose() {}
    focus() {}
  },
}));

vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    fit() {}
  },
}));

vi.mock("@xterm/xterm/css/xterm.css", () => ({}));

import { accountSessionRevision } from "@/utils/accountSession";
import TerminalView from "./TerminalView.vue";

enableAutoUnmount(afterEach);

const UMO = "webchat:FriendMessage:webchat!owner!session-a";
const OTHER_UMO = "webchat:FriendMessage:webchat!owner!session-b";

const BtnStub = defineComponent({
  props: { disabled: Boolean },
  emits: ["click"],
  setup(props, { slots, emit }) {
    return () =>
      h(
        "button",
        {
          disabled: props.disabled,
          onClick: () => emit("click"),
        },
        slots.default?.(),
      );
  },
});

const BtnToggleStub = defineComponent({
  props: { modelValue: String },
  emits: ["update:modelValue"],
  setup(_props, { slots }) {
    return () => h("div", slots.default?.());
  },
});

const STUBS = {
  "v-btn": BtnStub,
  "v-btn-toggle": BtnToggleStub,
};

function installGlobals() {
  (globalThis as any).ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}

function ok(data: unknown) {
  return { data: { status: "ok", data } };
}

const STARTED = {
  session_id: "term_1",
  pid: 1234,
  shell: "powershell",
  cwd: "F:/project",
  status: "running",
};

beforeEach(() => {
  installGlobals();
  terminalDataHandlers.length = 0;
  terminalWrites.length = 0;
  localStorage.clear();
  postMock.mockReset();
  getMock.mockReset();
  fetchMock.mockReset();
  getMock.mockImplementation(async (path: string) => {
    if (path === "chat/terminal/status") {
      return ok({ error: "no_session", reason: "no session" });
    }
    return ok({});
  });
  postMock.mockImplementation(async (path: string) => {
    if (path === "chat/terminal/start") return ok(STARTED);
    return ok({ session_id: "term_1", pid: 1234, status: "running" });
  });
  fetchMock.mockResolvedValue({
    ok: true,
    body: {
      getReader: () => ({
        read: async () => ({ done: true, value: undefined }),
      }),
    },
  });
});

function mountTerminal(umo = UMO) {
  return mount(TerminalView, {
    props: { umo, projectRoot: "F:/project", isDark: true },
    global: { stubs: STUBS },
  });
}

describe("TerminalView core API integration", () => {
  it("starts, streams, inputs, interrupts and stops through core terminal routes", async () => {
    const wrapper = mountTerminal();
    await flushPromises();
    expect(getMock).toHaveBeenCalledWith("chat/terminal/status", {
      params: { umo: UMO },
    });

    await wrapper
      .findAll("button.terminal-action-btn")[0]
      .trigger("click");
    await flushPromises();

    expect(postMock).toHaveBeenCalledWith("chat/terminal/start", {
      umo: UMO,
      shell: "powershell",
      cwd: "F:/project",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [streamUrl] = fetchMock.mock.calls[0] as [string];
    expect(streamUrl).toBe(
      `/api/v1/chat/terminal/stream?umo=${encodeURIComponent(UMO)}&session_id=term_1&cursor=0`,
    );
    expect(streamUrl).not.toContain("plugins/extensions/spcode");

    const sendData = terminalDataHandlers.at(-1)!;
    sendData("p");
    sendData("\r");
    await flushPromises();
    expect(postMock).toHaveBeenCalledWith("chat/terminal/input", {
      umo: UMO,
      session_id: "term_1",
      chars: "p\n",
    });

    let actions = wrapper.findAll("button.terminal-action-btn");
    expect(actions).toHaveLength(3);
    await actions[0].trigger("click");
    await flushPromises();
    expect(postMock).toHaveBeenCalledWith("chat/terminal/interrupt", {
      umo: UMO,
      session_id: "term_1",
    });

    await actions[1].trigger("click");
    await flushPromises();
    expect(postMock).toHaveBeenCalledWith("chat/terminal/stop", {
      umo: UMO,
      session_id: "term_1",
    });
  });

  it("drops the old terminal when the session or account switches", async () => {
    const wrapper = mountTerminal();
    await flushPromises();
    await wrapper
      .findAll("button.terminal-action-btn")[0]
      .trigger("click");
    await flushPromises();
    expect(postMock).toHaveBeenCalledWith("chat/terminal/start", {
      umo: UMO,
      shell: "powershell",
      cwd: "F:/project",
    });
    postMock.mockClear();

    await wrapper.setProps({ umo: OTHER_UMO });
    await flushPromises();
    expect(getMock).toHaveBeenLastCalledWith("chat/terminal/status", {
      params: { umo: OTHER_UMO },
    });
    const sendData = terminalDataHandlers.at(-1)!;
    sendData("x");
    sendData("\r");
    await flushPromises();
    expect(postMock).not.toHaveBeenCalledWith(
      "chat/terminal/input",
      expect.anything(),
    );

    await wrapper
      .findAll("button.terminal-action-btn")[0]
      .trigger("click");
    await flushPromises();
    postMock.mockClear();
    accountSessionRevision.value += 1;
    await flushPromises();
    const nextData = terminalDataHandlers.at(-1)!;
    nextData("y");
    nextData("\r");
    await flushPromises();
    expect(postMock).not.toHaveBeenCalledWith(
      "chat/terminal/input",
      expect.anything(),
    );
  });
});
