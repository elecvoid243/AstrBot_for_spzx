import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import {
  CHAT_FONT_SIZE_DEFAULT,
  CHAT_FONT_SIZE_MAX,
  CHAT_FONT_SIZE_MIN,
  CHAT_FONT_SIZE_STORAGE_KEY,
  useChatFontSizeStore,
} from "./chatFontSize";

beforeEach(() => {
  localStorage.clear();
  setActivePinia(createPinia());
});

describe("chat font size store", () => {
  it("starts at the default readable size", () => {
    const store = useChatFontSizeStore();

    expect(store.fontSize).toBe(CHAT_FONT_SIZE_DEFAULT);
  });

  it("restores a saved size inside the supported range", () => {
    localStorage.setItem(CHAT_FONT_SIZE_STORAGE_KEY, "16");
    setActivePinia(createPinia());

    expect(useChatFontSizeStore().fontSize).toBe(16);
    expect(useChatFontSizeStore().fontSize).not.toBe(CHAT_FONT_SIZE_DEFAULT);
  });

  it.each(["", "abc", "14.5", "1e2"])(
    "ignores an invalid stored value (%s)",
    (value) => {
      localStorage.setItem(CHAT_FONT_SIZE_STORAGE_KEY, value);
      setActivePinia(createPinia());

      expect(useChatFontSizeStore().fontSize).toBe(CHAT_FONT_SIZE_DEFAULT);
    },
  );

  it.each([
    ["11", CHAT_FONT_SIZE_MIN],
    ["25", CHAT_FONT_SIZE_MAX],
    ["20", CHAT_FONT_SIZE_MAX],
  ])(
    "clamps a stored size saved under an older range (%s)",
    (value, expected) => {
      localStorage.setItem(CHAT_FONT_SIZE_STORAGE_KEY, value);
      setActivePinia(createPinia());

      expect(useChatFontSizeStore().fontSize).toBe(expected);
    },
  );

  it("applies and persists every integer at the range boundaries", () => {
    const store = useChatFontSizeStore();

    expect(store.setFontSize(CHAT_FONT_SIZE_MIN)).toBe(true);
    expect(store.fontSize).toBe(CHAT_FONT_SIZE_MIN);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBe(
      String(CHAT_FONT_SIZE_MIN),
    );

    expect(store.setFontSize(CHAT_FONT_SIZE_MAX)).toBe(true);
    expect(store.fontSize).toBe(CHAT_FONT_SIZE_MAX);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBe(
      String(CHAT_FONT_SIZE_MAX),
    );
  });

  it("rejects out-of-range and fractional values without changing the setting", () => {
    const store = useChatFontSizeStore();
    store.setFontSize(18);

    for (const value of [
      CHAT_FONT_SIZE_MIN - 1,
      CHAT_FONT_SIZE_MAX + 1,
      14.5,
      Number.NaN,
    ]) {
      expect(store.setFontSize(value)).toBe(false);
    }

    expect(store.fontSize).toBe(18);
    expect(localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY)).toBe("18");
  });

  it("keeps the setting usable in memory when storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    const store = useChatFontSizeStore();
    expect(store.fontSize).toBe(CHAT_FONT_SIZE_DEFAULT);
    expect(store.setFontSize(18)).toBe(true);
    expect(store.fontSize).toBe(18);

    vi.restoreAllMocks();
  });
});
