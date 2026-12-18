// Component coverage for a btw caller using the core ChatUI endpoint.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, shallowMount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { postMock } = vi.hoisted(() => ({ postMock: vi.fn() }));

vi.mock("@/api/v1", () => ({
  chatBtwApi: { post: postMock },
}));

import GitSquashDialog from "./GitSquashDialog.vue";

const UMO = "webchat:FriendMessage:webchat!owner!session-a";

describe("GitSquashDialog core btw integration", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    localStorage.clear();
    postMock.mockReset();
  });

  it("calls the core chat/btw endpoint with the owned session origin", async () => {
    postMock.mockResolvedValue({
      data: {
        status: "ok",
        data: {
          success: true,
          reply: '{"subject":"feat: merge","body":""}',
          has_context: true,
          reason: null,
        },
      },
    });
    const wrapper = shallowMount(GitSquashDialog, {
      props: {
        modelValue: false,
        commits: [
          { sha: "a".repeat(40), subject: "first", body: null },
          { sha: "b".repeat(40), subject: "second", body: null },
        ],
        loading: false,
        umo: UMO,
      },
      global: {
        stubs: { "v-dialog": { template: "<div><slot /></div>" } },
      },
    });

    await (wrapper.vm as any).onGenerate();
    await flushPromises();

    expect(postMock).toHaveBeenCalledTimes(1);
    const [path, body] = postMock.mock.calls[0] as [
      string,
      Record<string, unknown>,
    ];
    expect(path).toBe("chat/btw");
    expect(body.umo).toBe(UMO);
    expect(typeof body.prompt).toBe("string");
    expect(body.prompt).toContain("first");
    expect(body.provider_id).toBeUndefined();
    expect((wrapper.vm as any).messageInput).toContain("feat: merge");
  });

  it("forwards the selected provider id to the core endpoint", async () => {
    localStorage.setItem(
      "astrbot.spcode.gitDiffSidebar.commitProviderId",
      "provider-x",
    );
    postMock.mockResolvedValue({
      data: {
        status: "ok",
        data: { success: true, reply: "feat: merge", reason: null },
      },
    });
    const wrapper = shallowMount(GitSquashDialog, {
      props: {
        modelValue: false,
        commits: [
          { sha: "a".repeat(40), subject: "first", body: null },
          { sha: "b".repeat(40), subject: "second", body: null },
        ],
        loading: false,
        umo: UMO,
      },
      global: {
        stubs: { "v-dialog": { template: "<div><slot /></div>" } },
      },
    });

    await (wrapper.vm as any).onGenerate();
    await flushPromises();

    const [, body] = postMock.mock.calls[0] as [string, Record<string, unknown>];
    expect(body.provider_id).toBe("provider-x");
  });
});
