import { defineStore } from "pinia";

export const CHAT_FONT_SIZE_MIN = 12;
export const CHAT_FONT_SIZE_MAX = 24;
export const CHAT_FONT_SIZE_DEFAULT = 14;
export const CHAT_FONT_SIZE_STORAGE_KEY = "chatui.fontSize";

/**
 * Read the browser-local chat font size.
 *
 * Invalid or out-of-range stored values fall back to the default so a bad
 * value can never leave the chat with an unreadable layout.
 *
 * Returns:
 *   The stored integer font size in CSS pixels.
 */
function readFontSize(): number {
  try {
    if (typeof localStorage === "undefined") return CHAT_FONT_SIZE_DEFAULT;
    const raw = localStorage.getItem(CHAT_FONT_SIZE_STORAGE_KEY);
    const value = Number(raw);
    if (
      raw !== null &&
      Number.isInteger(value) &&
      value >= CHAT_FONT_SIZE_MIN &&
      value <= CHAT_FONT_SIZE_MAX
    ) {
      return value;
    }
  } catch {
    // Storage may be unavailable in restricted browsing contexts.
  }
  return CHAT_FONT_SIZE_DEFAULT;
}

export const useChatFontSizeStore = defineStore("chatFontSize", {
  state: () => ({
    fontSize: readFontSize(),
  }),
  actions: {
    /**
     * Apply a font size immediately and remember it for future visits.
     *
     * Args:
     *   value: Candidate chat font size in CSS pixels.
     *
     * Returns:
     *   True when the value is an integer inside the supported range.
     */
    setFontSize(value: number): boolean {
      if (
        !Number.isInteger(value) ||
        value < CHAT_FONT_SIZE_MIN ||
        value > CHAT_FONT_SIZE_MAX
      ) {
        return false;
      }
      this.fontSize = value;
      try {
        if (typeof localStorage !== "undefined") {
          localStorage.setItem(CHAT_FONT_SIZE_STORAGE_KEY, String(value));
        }
      } catch {
        // Keep the preference for this visit when storage is unavailable.
      }
      return true;
    },
  },
});
