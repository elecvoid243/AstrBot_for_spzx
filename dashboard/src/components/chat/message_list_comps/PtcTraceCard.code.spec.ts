import { describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import ToolCallCard from "./ToolCallCard.vue";

vi.mock("@/i18n/composables", () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

vi.mock("@/utils/shiki", () => ({
  getShikiHighlighter: vi.fn().mockResolvedValue({}),
  renderShikiCode: vi.fn(
    (_highlighter: unknown, code: string, lang: string, theme: string) =>
      `<pre class="shiki" data-lang="${lang}" data-theme="${theme}"><code>${code}</code></pre>`,
  ),
}));

const STUBS = {
  "v-icon": { template: "<i />" },
  "v-progress-circular": true,
};

function mountProgram(isDark = false) {
  return mount(ToolCallCard, {
    props: {
      toolCall: {
        id: "program",
        name: "run_code",
        args: { code: "const answer = 42;" },
        ptc: { status: "completed", subcalls: [] },
      },
      initialExpanded: true,
      isDark,
    },
    global: { stubs: STUBS },
  });
}

describe("PtcTraceCard JavaScript highlighting", () => {
  it("highlights the code tab as JavaScript using the active theme", async () => {
    const wrapper = mountProgram(false);
    await flushPromises();
    await wrapper.get('[data-tab="code"]').trigger("click");
    const highlighted = wrapper.get(".code-highlight .shiki");
    expect(highlighted.attributes("data-lang")).toBe("javascript");
    expect(highlighted.attributes("data-theme")).toBe("light");
    expect(highlighted.text()).toContain("const answer = 42;");
    wrapper.unmount();
  });

  it("re-renders highlighted code when the theme changes", async () => {
    const wrapper = mountProgram(false);
    await flushPromises();
    await wrapper.setProps({ isDark: true });
    await flushPromises();
    await wrapper.get('[data-tab="code"]').trigger("click");
    expect(wrapper.get(".code-highlight .shiki").attributes("data-theme")).toBe(
      "dark",
    );
    wrapper.unmount();
  });
});
