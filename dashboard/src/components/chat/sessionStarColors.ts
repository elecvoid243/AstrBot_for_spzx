/**
 * 2026-12-09: the ChatUI sidebar marks a session with one of eight colors.
 * The API only accepts these hex values (see SESSION_STAR_COLORS in
 * astrbot/dashboard/schemas.py), so the palette lives in one place here and
 * is sent to the backend verbatim.
 */
export interface SessionStarColor {
  /** Stable identifier used for the translation key of the color name. */
  key: string;
  /** Stored value: what the API receives and what a session row holds. */
  hex: string;
  /**
   * Color used to DRAW the mark on a dark surface. Only colors that would
   * vanish on the dark theme set it; everything else draws as `hex`.
   */
  darkHex?: string;
}

export const SESSION_STAR_COLORS: readonly SessionStarColor[] = [
  { key: "red", hex: "#ef5350" },
  { key: "orange", hex: "#ff7043" },
  { key: "amber", hex: "#f9a825" },
  { key: "green", hex: "#66bb6a" },
  { key: "teal", hex: "#26a69a" },
  { key: "blue", hex: "#42a5f5" },
  { key: "purple", hex: "#ab47bc" },
  // The 8th mark is black. A black glyph is invisible on the dark sidebar,
  // so the dark theme draws it as an off-white instead — the mark keeps one
  // stored value while both themes stay readable.
  { key: "black", hex: "#212121", darkHex: "#e0e0e0" },
];

/**
 * Sessions marked before the palette existed carry no color. They keep the
 * amber mark so they still show up under the amber filter.
 */
export const DEFAULT_SESSION_STAR_COLOR =
  SESSION_STAR_COLORS.find((color) => color.key === "amber")!.hex;

/**
 * Resolve the mark color of a session row.
 *
 * @param starred Whether the session carries a mark.
 * @param starColor Hex color stored for the mark, if any.
 * @returns The mark color, or null when the session is not marked.
 */
export function sessionStarColorHex(
  starred?: boolean,
  starColor?: string | null,
): string | null {
  if (!starred) return null;
  return starColor || DEFAULT_SESSION_STAR_COLOR;
}

/**
 * Resolve the color to DRAW for a stored mark color.
 *
 * A mark keeps one stored value across themes; only the glyph color
 * changes, so the same session is black in the light theme and off-white
 * on the dark one instead of disappearing into the surface.
 *
 * @param hex Stored mark color (a palette hex), or null when unmarked.
 * @param isDark Whether the active theme is a dark one.
 * @returns The color to render, or null when there is nothing to draw.
 */
export function sessionStarDisplayColor(
  hex: string | null | undefined,
  isDark: boolean,
): string | null {
  if (!hex) return null;
  if (!isDark) return hex;
  const entry = SESSION_STAR_COLORS.find((color) => color.hex === hex);
  return entry?.darkHex ?? hex;
}
