// 2026-12-09: the ChatUI mark palette. One stored value per mark, but the
// black mark is redrawn as off-white on a dark theme so it never sinks into
// the sidebar surface.
import { describe, expect, it } from "vitest";
import {
  DEFAULT_SESSION_STAR_COLOR,
  SESSION_STAR_COLORS,
  sessionStarColorHex,
  sessionStarDisplayColor,
} from "./sessionStarColors";

describe("session star palette", () => {
  it("offers eight distinct colors", () => {
    expect(SESSION_STAR_COLORS).toHaveLength(8);
    const hexes = SESSION_STAR_COLORS.map((color) => color.hex);
    expect(new Set(hexes).size).toBe(hexes.length);
  });

  it("keeps the black mark last", () => {
    expect(SESSION_STAR_COLORS[SESSION_STAR_COLORS.length - 1].key).toBe(
      "black",
    );
  });

  it("draws the black mark off-white on the dark theme", () => {
    const black = SESSION_STAR_COLORS.find((color) => color.key === "black")!;

    expect(sessionStarDisplayColor(black.hex, false)).toBe(black.hex);
    expect(sessionStarDisplayColor(black.hex, true)).toBe("#e0e0e0");
  });

  it("draws every other mark unchanged in both themes", () => {
    for (const color of SESSION_STAR_COLORS.filter(
      (entry) => entry.key !== "black",
    )) {
      expect(sessionStarDisplayColor(color.hex, false)).toBe(color.hex);
      expect(sessionStarDisplayColor(color.hex, true)).toBe(color.hex);
    }
  });

  it("passes an unknown stored color through untouched", () => {
    expect(sessionStarDisplayColor("#123456", true)).toBe("#123456");
  });

  it("resolves the stored mark of a session", () => {
    expect(sessionStarColorHex(false, "#212121")).toBeNull();
    expect(sessionStarColorHex(true, "#212121")).toBe("#212121");
    // Marks created before the palette existed fall back to amber.
    expect(sessionStarColorHex(true, null)).toBe(DEFAULT_SESSION_STAR_COLOR);
  });

  it("has nothing to draw without a color", () => {
    expect(sessionStarDisplayColor(null, false)).toBeNull();
    expect(sessionStarDisplayColor(undefined, true)).toBeNull();
  });
});
