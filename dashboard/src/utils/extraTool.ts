// Helpers for tools discovered through the tool-discovery flow.
//
// Extra tool ids are encoded by the backend as
//   mcp:{scope}:{server}:{tool}   or   plugin:{module}:{tool}
// where every segment after the kind is URL-quoted. The UI only needs the
// readable tool name and source label for headers and result views.

export type ExtraToolSourceKind = "mcp" | "plugin" | "unknown";

export interface ExtraToolIdInfo {
  toolId: string;
  name: string;
  sourceId: string;
  kind: ExtraToolSourceKind;
  sourceName: string;
}

function decodeSegment(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

/**
 * Parse a tool_id from search_extra_tools into its readable parts.
 *
 * Args:
 *   toolId: Raw tool_id value (may be missing or malformed).
 *
 * Returns:
 *   Parsed info, or null when the value is not a usable id.
 */
export function parseExtraToolId(toolId: unknown): ExtraToolIdInfo | null {
  if (typeof toolId !== "string") return null;
  const trimmed = toolId.trim();
  if (!trimmed) return null;
  const parts = trimmed.split(":");
  if (parts.length < 2) return null;

  const rawName = parts[parts.length - 1];
  const name = decodeSegment(rawName) || rawName;
  const sourceId = parts.slice(0, -1).join(":");
  let kind: ExtraToolSourceKind = "unknown";
  let sourceName = sourceId;

  if (parts[0] === "mcp") {
    kind = "mcp";
    const serverParts = parts.slice(2, -1);
    sourceName = decodeSegment(serverParts.join(":") || parts[1] || "");
  } else if (parts[0] === "plugin") {
    kind = "plugin";
    const moduleParts = parts.slice(1, -1);
    sourceName = decodeSegment(moduleParts.join(":") || parts[1] || "");
  }

  return { toolId: trimmed, name, sourceId, kind, sourceName };
}
