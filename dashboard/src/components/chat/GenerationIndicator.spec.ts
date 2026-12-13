import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import { parse } from "vue/compiler-sfc";
import GenerationIndicator from "./GenerationIndicator.vue";
import source from "./GenerationIndicator.vue?raw";

it("stops both animations when done and resumes them when waiting", async () => {
  // Vitest omits styles, and happy-dom misreads newlines after selector commas.
  const style = document.createElement("style");
  style.textContent = parse(source).descriptor.styles
    .map(({ content }) => content.replace(/,\s*\n/g, ", "))
    .join("\n");
  document.head.append(style);
  const wrapper = mount(GenerationIndicator, { attachTo: document.body });
  try {
    const track = wrapper.get(".track").element;
    expect(getComputedStyle(wrapper.element).animation).toBe("none");
    expect(getComputedStyle(track).animation).toBe("none");
    await wrapper.setProps({ state: "waiting" });
    expect(getComputedStyle(track).animation).toContain("generation-breathe");
    await wrapper.setProps({ state: "streaming" });
    expect(getComputedStyle(track).animation).toBe("none");
    expect(getComputedStyle(wrapper.element).animation).toContain("generation-orbit");
    await wrapper.setProps({ state: "done" });
    expect(wrapper.get(".track").element).toBe(track);
    expect(getComputedStyle(track).animation).toBe("none");
    expect(getComputedStyle(wrapper.element).opacity).toBe("0");
  } finally {
    wrapper.unmount();
    style.remove();
  }
});
