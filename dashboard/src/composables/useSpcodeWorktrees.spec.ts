import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { computed, defineComponent, h } from "vue";
import { mount } from "@vue/test-utils";

vi.mock("@/api/v1", () => ({
  chatApi: { manageWorktree: vi.fn(), getWorktrees: vi.fn(), activateWorktree: vi.fn() },
}));

import { chatApi } from "@/api/v1";
import { useSpcodeProjectStatus } from "./useSpcodeProjectStatus";
import { provideSpcodeSession } from "./useSpcodeSession";
import { useSpcodeWorktrees } from "./useSpcodeWorktrees";

const postMock = vi.mocked(chatApi.manageWorktree);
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

  it("sends explicit options for the native session mutation", async () => {
    postMock.mockResolvedValue(okEnvelope());
    const api = useSpcodeWorktrees();
    const path = ROOT + ".worktrees/feat-x";
    try {
      expect((await api.add({ umo: UMO, path, branch: "feat/x" })).ok).toBe(true);
      expect(postMock).toHaveBeenCalledWith({ action: "add", umo: UMO, path, branch: "feat/x" });
      await api.lock({ umo: UMO, path, reason: "review" });
      expect(postMock).toHaveBeenCalledWith({ action: "lock", umo: UMO, path, reason: "review" });
      await api.unlock({ umo: UMO, path });
      expect(postMock).toHaveBeenCalledWith({ action: "unlock", umo: UMO, path });
      await api.remove({ umo: UMO, path, force: true });
      expect(postMock).toHaveBeenCalledWith({ action: "remove", umo: UMO, path, force: true });
    } finally {
      api.dispose();
    }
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
  it.each<[string, (api: Api) => Promise<unknown>]>([
    ["add", (api) => api.add({ path: WT_PATH, branch: "feat-x" })],
    ["remove", (api) => api.remove({ path: WT_PATH, force: true })],
    ["lock", (api) => api.lock({ path: WT_PATH, reason: "busy" })],
    ["unlock", (api) => api.unlock({ path: WT_PATH })],
    ["activate", (api) => api.activate({ path: WT_PATH })],
  ])(
    "%s() carries the session umo even when the shared status holds another session",
    async (_name, invoke) => {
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
        okEnvelope({ umo: UMO_A, directory: "C:/proj/a" }),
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

      expect(postMock).toHaveBeenCalledWith(expect.objectContaining({ action: _name, umo: UMO_A }));
    },
  );
});
