// useSpcodeWorktrees.spec.ts
//
// Regression tests (2026-09-16, elecvoid243) for the POST umo contract of
// the 4 worktree-management mutations.
//
// The backend's `_wrap` adapter reads the POST `umo` from the JSON BODY
// (the `?umo=` query string is only a fallback). Sending it exclusively in
// the query made the handler resolve the "most-recently-loaded project
// across ALL sessions", so creating a worktree in conversation A could
// create it inside conversation B's repo.
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { computed, defineComponent, h } from "vue";
import { mount } from "@vue/test-utils";

vi.mock("@/api/v1", () => ({
  pluginExtensionApi: { get: vi.fn(), post: vi.fn() },
  chatApi: { getWorktrees: vi.fn(), activateWorktree: vi.fn() },
}));

import { chatApi, pluginExtensionApi } from "@/api/v1";
import { useSpcodeProjectStatus } from "./useSpcodeProjectStatus";
import { provideSpcodeSession } from "./useSpcodeSession";
import { useSpcodeWorktrees } from "./useSpcodeWorktrees";

const postMock = vi.mocked(pluginExtensionApi.post);
const getMock = vi.mocked(chatApi.getWorktrees);

const UMO = "webchat:FriendMessage:webchat!astrbot!cid-123";
const UMO_A = "webchat:FriendMessage:webchat!astrbot!cid-A";
const UMO_B = "webchat:FriendMessage:webchat!astrbot!cid-B";
const ROOT = "C:/proj/demo";

/** Minimal success envelope ({ status: "ok", data: {...} }) for the 4
 *  worktree-management endpoints. */
function okEnvelope(extra: Record<string, unknown> = {}) {
  return {
    data: {
      status: "ok",
      data: {
        loaded: true,
        directory: ROOT,
        umo: UMO,
        worktree: ROOT,
        worktrees: [],
        reason: null,
        stderr: "",
        elapsed_ms: 1,
        ...extra,
      },
    },
  } as never;
}

/** Extract the JSON body of the Nth POST call. */
function bodyOf(call = 0): Record<string, unknown> {
  return postMock.mock.calls[call][1] as Record<string, unknown>;
}

/** Extract the axios config of the Nth POST call. */
function configOf(call = 0): { params?: Record<string, unknown> } {
  return postMock.mock.calls[call][2] as { params?: Record<string, unknown> };
}

describe("useSpcodeWorktrees POST umo contract", () => {
  // Mounted wrappers are torn down after each test: a live wrapper keeps
  // the composable's watchers registered, so a later test's status change
  // would silently drive this test's instance (hidden coupling).
  let mounted: ReturnType<typeof mount> | null = null;

  afterEach(() => {
    mounted?.unmount();
    mounted = null;
  });

  beforeEach(() => {
    postMock.mockReset();
    // mount() below runs useSpcodeWorktrees inside a component; keep the
    // GET side resolvable so any internal load path has a valid envelope
    // to settle against. This is defensive, NOT an assertion premise: the
    // mutation assertions below never depend on these GET responses.
    getMock.mockReset();
    getMock.mockResolvedValue(okEnvelope());
    useSpcodeProjectStatus().reset();
  });

  it("add() puts umo in the JSON body, not only in the query string", async () => {
    postMock.mockResolvedValue(okEnvelope({ created: { path: ROOT } }));
    const { add } = useSpcodeWorktrees();

    const result = await add({
      umo: UMO,
      path: `${ROOT}/.worktrees/feat-x`,
      branch: "feat-x",
      create: true,
    });

    expect(result.ok).toBe(true);
    expect(postMock).toHaveBeenCalledTimes(1);
    expect(postMock.mock.calls[0][0]).toBe("spcode/git-worktree-add");
    expect(bodyOf()).toMatchObject({
      umo: UMO,
      path: `${ROOT}/.worktrees/feat-x`,
      branch: "feat-x",
      create: true,
    });
    // Belt & braces: the query param is still sent (backend fallback path).
    expect(configOf().params?.umo).toBe(UMO);
  });

  it("remove() puts umo in the JSON body", async () => {
    postMock.mockResolvedValue(okEnvelope({ removed_path: `${ROOT}/.worktrees/x` }));
    const { remove } = useSpcodeWorktrees();

    await remove({ umo: UMO, path: `${ROOT}/.worktrees/x`, force: true });

    expect(postMock.mock.calls[0][0]).toBe("spcode/git-worktree-remove");
    expect(bodyOf()).toMatchObject({
      umo: UMO,
      path: `${ROOT}/.worktrees/x`,
      force: true,
    });
  });

  it("lock() puts umo in the JSON body", async () => {
    postMock.mockResolvedValue(okEnvelope({ lock_reason: "busy" }));
    const { lock } = useSpcodeWorktrees();

    await lock({ umo: UMO, path: `${ROOT}/.worktrees/x`, reason: "busy" });

    expect(postMock.mock.calls[0][0]).toBe("spcode/git-worktree-lock");
    expect(bodyOf()).toMatchObject({
      umo: UMO,
      path: `${ROOT}/.worktrees/x`,
      reason: "busy",
    });
  });

  it("unlock() puts umo in the JSON body", async () => {
    postMock.mockResolvedValue(okEnvelope());
    const { unlock } = useSpcodeWorktrees();

    await unlock({ umo: UMO, path: `${ROOT}/.worktrees/x` });

    expect(postMock.mock.calls[0][0]).toBe("spcode/git-worktree-unlock");
    expect(bodyOf()).toMatchObject({ umo: UMO, path: `${ROOT}/.worktrees/x` });
  });

  it("ignores a late activation after the session loads a different project", async () => {
    const status = useSpcodeProjectStatus();
    status.setLoaded(UMO, ROOT);
    const api = useSpcodeWorktrees();
    try {
      vi.mocked(chatApi.activateWorktree).mockResolvedValue(
        okEnvelope({ cwd: "C:/old-tree", active_worktree: "C:/old-tree" }),
      );
      const pending = api.activate({ path: "C:/old-tree" });
      status.setLoaded(UMO, "C:/next");
      await pending;
      expect(status.status.value.directory).toBe("C:/next");
    } finally {
      api.dispose();
    }
  });

  // Every repository-writing mutation must carry the caller's session umo,
  // not the shared status'. Session B owns the shared status below while
  // the component tree belongs to session A.
  type Api = ReturnType<typeof useSpcodeWorktrees>;
  const WT_PATH = "C:/proj/a/.worktrees/feat-x";
  it.each<[string, string, (api: Api) => Promise<unknown>]>([
    ["add", "spcode/git-worktree-add", (api) => api.add({ path: WT_PATH, branch: "feat-x", create: true })],
    ["remove", "spcode/git-worktree-remove", (api) => api.remove({ path: WT_PATH, force: true })],
    ["lock", "spcode/git-worktree-lock", (api) => api.lock({ path: WT_PATH, reason: "busy" })],
    ["unlock", "spcode/git-worktree-unlock", (api) => api.unlock({ path: WT_PATH })],
    ["activate", "activateWorktree", (api) => api.activate({ path: WT_PATH })],
  ])(
    "%s() carries the session umo even when the shared status holds another session",
    async (_name, endpoint, invoke) => {
      // Session B owns the shared status (e.g. the user was looking at it
      // a moment ago).
      const spcodeStatus = useSpcodeProjectStatus();
      spcodeStatus.setLoaded(UMO_B, "C:/proj/b");
      spcodeStatus.setActiveUmo(UMO_B);

      // The sidebar belongs to session A. The composable must run in a
      // CHILD of the provider: `provide()` is not visible to the providing
      // component's own `inject()`, only to its descendants — which is
      // exactly the real tree (Chat.vue provides, the sidebar subtree
      // consumes).
      let api!: ReturnType<typeof useSpcodeWorktrees>;
      const Child = defineComponent({
        setup() {
          api = useSpcodeWorktrees();
          return () => h("div");
        },
      });
      const Host = defineComponent({
        setup() {
          provideSpcodeSession({
            umo: computed(() => UMO_A),
            directory: computed(() => "C:/proj/a"),
          });
          return () => h(Child);
        },
      });
      mounted = mount(Host);
      postMock.mockResolvedValue(
        okEnvelope({ created: { path: "C:/proj/a/.worktrees/feat-x" } }),
      );

      if (_name === "activate") {
        vi.mocked(chatApi.activateWorktree).mockResolvedValue(
          okEnvelope({ umo: UMO_A, directory: "C:/proj/a", cwd: WT_PATH, active_worktree: WT_PATH }),
        );
        await invoke(api);
        expect(chatApi.activateWorktree).toHaveBeenCalledWith(UMO_A, WT_PATH);
        expect(spcodeStatus.statusFor(UMO_A).value.cwd).toBe(WT_PATH);
        expect(spcodeStatus.status.value.directory).toBe("C:/proj/b");
        expect(postMock).not.toHaveBeenCalled();
        return;
      }
      await invoke(api);

      expect(postMock.mock.calls[0][0]).toBe(endpoint);
      expect(bodyOf().umo).toBe(UMO_A);
      expect(configOf().params?.umo).toBe(UMO_A);
    },
  );
});
