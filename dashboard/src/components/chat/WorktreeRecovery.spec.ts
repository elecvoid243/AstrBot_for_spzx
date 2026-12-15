import { mount, flushPromises } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import { chatApi } from "@/api/v1";
import { useSpcodeProjectStatus } from "@/composables/useSpcodeProjectStatus";
import WorktreeRecovery from "./WorktreeRecovery.vue";

const umo = "webchat:FriendMessage:webchat!admin!session";
const stubs = {
  VBtn: { template: "<button><slot /></button>" },
};

describe("Recover a session working directory", () => {
  it("never activates a checkout before explicit choice, including when Git is missing", async () => {
    const status = useSpcodeProjectStatus();
    status.setActiveUmo(umo);
    const list = vi.spyOn(chatApi, "getWorktrees").mockResolvedValue({
      data: { status:"ok",data:{umo, worktrees:[
        {path:"C:/main",is_main:true},
        {path:"C:/missing",prunable:true},
        {path:"C:/replacement",branch:"dev"},
      ]}},
    } as never);
    const activate = vi.spyOn(chatApi,"activateWorktree").mockImplementation(async (umo,path) => ({
      data: {status:"ok",data:{umo,loaded:true,directory:"C:/main",cwd:path??"C:/main",active_worktree:path}},
    }) as never);
    const wrapper=mount(WorktreeRecovery,{
      props:{umo,path:"C:/missing",gitMissing:true},
      global:{stubs},
    });
    expect(wrapper.text()).toContain("C:/missing");
    expect(wrapper.text()).toContain("Git");
    expect(activate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="recover-main"]').trigger("click");
    await flushPromises();
    expect(activate).toHaveBeenCalledWith(umo,null);
    expect(status.status.value.cwd).toBe("C:/main");
    await wrapper.setProps({gitMissing:false});
    await wrapper.get('[data-testid="recover-picker"]').trigger("click");
    await flushPromises();
    expect(list).toHaveBeenCalledWith(umo);
    expect(activate).toHaveBeenCalledTimes(1);
    expect(wrapper.findAll('[data-testid="recover-checkout"]')).toHaveLength(1);
    await wrapper.get('[data-testid="recover-checkout"]').trigger("click");
    await flushPromises();
    expect(activate).toHaveBeenCalledWith(umo,"C:/replacement");
    expect(status.status.value.cwd).toBe("C:/replacement");
    wrapper.unmount();
    vi.restoreAllMocks();
  });
});
