export interface PtcSubcall {
  id: string;
  approval?: string;
  name: string;
  args: unknown;
  status: string;
  result?: string;
  image_indices?: number[];
  file_diff?:
    | { mode: "write" | "remove" | "rollback"; path: string }
    | { mode: "edit"; path: string; diff: string }
    | {
        mode: "preview" | "applied";
        files: {
          path: string;
          kind: "add" | "update" | "delete" | "replace_all";
          move_to?: string | null;
          diff: string;
          added: number;
          removed: number;
        }[];
      };
}

export interface PtcTrace {
  status: string;
  finished_ts?: number;
  subcalls: PtcSubcall[];
}

export function mergePtcTrace(
  record: { content: { message: { tool_calls?: Record<string, unknown>[] }[] } },
  update: unknown,
) {
  if (!update || typeof update !== "object") return;
  const { id, status, subcall, finished_ts, image_attachment_ids } = update as {
    image_attachment_ids?: string[];
    id: string;
    status: string;
    subcall?: PtcSubcall;
    finished_ts?: number;
  };
  if (!id || !status) return;
  for (const part of record.content.message) {
    const parent = part.tool_calls?.find((tool) => tool.id === id);
    const trace = parent?.ptc as PtcTrace | undefined;
    if (!trace || parent?.finished_ts) continue;
    trace.status = status;
    if (parent && Array.isArray(image_attachment_ids)) parent.image_attachment_ids = image_attachment_ids;
    if (finished_ts) trace.finished_ts = finished_ts;
    if (!subcall) return;
    const previous = trace.subcalls.find((item) => item.id === subcall.id);
    if (previous) Object.assign(previous, subcall);
    else trace.subcalls.push(subcall);
    return;
  }
}
