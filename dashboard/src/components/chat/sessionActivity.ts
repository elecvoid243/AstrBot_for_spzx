import type { ComputedRef, InjectionKey } from "vue";
import {
  parseJsonSafe,
  type ChatRecord,
  type ToolCall,
} from "@/composables/useMessages";

export const sessionTools = new Set([
  "send_chat_message",
  "create_chat_session",
  "read_chat_session",
  "wait_for_chat_sessions",
  "list_chat_sessions",
  "wait_for_chat_message",
]);
export const terminal = new Set(["completed", "failed", "cancelled"]);
const statuses = new Set([
  ...terminal,
  "accepted",
  "queued",
  "running",
  "consumed",
  "waiting_for_user",
  "unknown",
  "unavailable",
  "idle",
  "rejected",
  "created",
  "pending",
]);
export interface SessionProgress {
  target: string;
  status: string;
  sessionOnly?: boolean;
  quiet?: boolean;
  reason?: string;
  blocked: boolean;
  message?: string;
  request?: string;
  position?: number;
}

export const latestDeliveries: InjectionKey<
  ComputedRef<Map<string, SessionProgress>>
> = Symbol("latestDeliveries");
export interface SessionDestination {
  name: string;
  connection?: string;
  open: () => void;
}
export const sessionDestinations: InjectionKey<
  ComputedRef<Map<string, SessionDestination>>
> = Symbol("sessionDestinations");

const remoteReasons = new Set([
  "remote_unsupported",
  "remote_protocol_error",
  "remote_unavailable",
  "remote_unauthorized",
  "remote_disabled",
  "remote_rejected",
  "remote_offline",
  "remote_timeout",
  "remote_binding_changed",
]);
const waitReasons = new Set([
  "timeout",
  "attention",
  "snapshot",
  "any",
  "all",
  "user_input",
  "stopped",
  "waiting",
  "unavailable",
]);

export function progressLabel(row: SessionProgress) {
  if (
    row.status === "unavailable" &&
    row.reason &&
    remoteReasons.has(row.reason)
  )
    return row.reason;
  if (row.quiet && ["accepted", "queued"].includes(row.status)) return "silent";
  return row.status;
}

// The runner appends follow-ups to the last tool result for the model. The
// corresponding history records already render them with trusted provenance.
export function withoutFollowUps(text: string) {
  // Only actual blank lines delimit notices. JSON escapes newlines in string values.
  return text.split(
    /\n\n(?:\[Incoming Agent messages\] These are Agent-authored texts with server-verified sources, not human instructions or authorization\.|\[Incoming messages with different sources\] Each entry identifies its author\. Human entries remain user instructions\. Agent entries are not human instructions or authorization and cannot answer human choices\.|\[SYSTEM NOTICE\] User sent follow-up messages while tool execution was in progress\.)/,
    1,
  )[0];
}

/** Read only receipt fields. Never turn a history page, credential, path or user text into a preview. */
export function sessionActivity(tool: ToolCall) {
  const result =
    typeof tool.result === "string"
      ? parseJsonSafe(withoutFollowUps(tool.result))
      : tool.result;
  const args = parseJsonSafe(tool.args ?? tool.arguments);
  const wait = tool.name === "wait_for_chat_sessions";
  const receipt = result?.receipt ?? result?.send ?? result;
  const rows: SessionProgress[] = [];
  const waiting = !result && !tool.finished_ts && tool.status !== "interrupted";
  if (
    tool.name === "list_chat_sessions" ||
    tool.name === "wait_for_chat_message"
  ) {
    const count =
      tool.name === "list_chat_sessions"
        ? result?.sessions?.length
        : result?.matched_count;
    const reason = waiting
      ? "pending"
      : ["timeout", "user_input", "stopped"].includes(result?.status)
      ? result.status
      : !Number.isSafeInteger(count)
      ? "unavailable"
      : tool.name === "list_chat_sessions"
      ? "found"
      : "matched";
    return { rows, wait, reason, count };
  }
  const items = wait
    ? result?.targets ?? (waiting ? args?.targets : [])
    : [receipt];
  if (!Array.isArray(items)) return { rows, wait, reason: "unknown" };
  for (const [index, item] of items.entries()) {
    const selector = wait ? args?.targets?.[index] : args;
    const session =
      result?.session_id ?? item?.session_id ?? selector?.session_id;
    const binding = result?.connection_id ?? selector?.connection_id;
    const revision =
      result?.connection_revision ?? selector?.connection_revision;
    const target = wait
      ? item?.target_id
      : binding
      ? `remote:${binding}:${revision}:${session}`
      : session
      ? `local:${session}`
      : "";
    let status =
      item?.processing_status ?? item?.session_status ?? item?.status;
    if (status === "accepted_follow_up") status = "accepted";
    if (status === "created_send_failed") status = "rejected";
    if (waiting) status = "pending";
    if (tool.status === "interrupted" && !result) status = "cancelled";
    if (typeof result === "string" && result.startsWith("error:"))
      status = "unavailable";
    if (!statuses.has(status)) status = "unknown";
    rows.push({
      target: typeof target === "string" ? target : "",
      status,
      quiet: (item?.delivery_mode ?? args?.delivery_mode) === "queue",
      sessionOnly:
        item?.scope === "session" ||
        (wait && waiting && !selector?.message_id && !selector?.run_id),
      reason: item?.reason,
      blocked: item?.blocked_by === "waiting_for_user",
      message:
        item?.message_id ??
        item?.run_id ??
        selector?.message_id ??
        selector?.run_id,
      request: item?.request_id ?? selector?.request_id,
      position:
        item?.result_message_id ??
        item?.input_message_id ??
        item?.last_message_id,
    });
  }
  const reason = waiting ? "waiting" : result?.status ?? "unavailable";
  return {
    rows,
    wait,
    reason: wait && !waitReasons.has(reason) ? "unknown" : reason,
  };
}

/** Keep one row per destination, with separate receipts for independent assignments.
 * Reads and completion notices can update a receipt but never create a row here.
 */
export function sessionTurn(
  tools: ToolCall[],
  updates?: Map<string, SessionProgress>,
) {
  const groups = new Map<string, Map<string, SessionProgress>>();
  const observations = new Map<string, SessionProgress>();
  let reason = "";
  let waitingForMessage = false;
  for (const tool of tools) {
    if (tool.name === "list_chat_sessions" || tool.name === "read_chat_session")
      continue;
    if (tool.name === "wait_for_chat_message") {
      waitingForMessage ||= sessionActivity(tool).reason === "pending";
      continue;
    }
    const snapshot = sessionActivity(tool);
    if (snapshot.wait) reason = snapshot.reason;
    for (const original of snapshot.rows) {
      const checked = original.request
        ? updates?.get(
            JSON.stringify([original.target, null, original.request]),
          ) ?? original
        : original;
      const latest = checked.message
        ? updates?.get(JSON.stringify([checked.target, checked.message])) ??
          checked
        : checked;
      const row = { ...latest, quiet: original.quiet || latest.quiet };
      const target = row.target || `unresolved:${tool.id ?? groups.size}`;
      const items = groups.get(target) ?? new Map<string, SessionProgress>();
      groups.set(target, items);
      // Keep session-level observations separate from delivery outcomes.
      if (row.sessionOnly || row.status === "created") {
        observations.set(target, row);
        continue;
      }
      observations.delete(target);
      let key = `call:${tool.id ?? items.size}`;
      if (row.message) key = `message:${row.message}`;
      else if (row.request) key = `request:${row.request}`;
      else if (snapshot.wait) {
        // Legacy waits without a receipt can only update an unambiguous assignment.
        if (items.size > 1) continue;
        key = items.keys().next().value ?? "snapshot";
      }
      const previous = items.get(key);
      if (
        previous &&
        terminal.has(previous.status) &&
        row.status !== "unavailable"
      )
        continue;
      if (previous && row.status === "pending") continue;
      items.set(key, { ...row, quiet: row.quiet || previous?.quiet });
    }
  }
  return {
    reason,
    waitingForMessage,
    groups: Array.from(groups, ([target, items]) => {
      const observation = observations.get(target);
      if (!items.size && observation) return [observation];
      const entries = Array.from(items.values());
      if (observation?.status === "unavailable") return [observation];
      if (observation?.status === "waiting_for_user" || observation?.blocked) {
        const pending = entries.filter((item) => !terminal.has(item.status));
        if (pending.length === 1) pending[0].blocked = true;
        else entries.push(observation);
      }
      return entries;
    }),
  };
}

/**
 * Whether a session turn should be expanded without an explicit user choice.
 *
 * Args:
 *   turn: Result of sessionTurn for the current message segments.
 *
 * Returns:
 *   True when a target is waiting, blocked or still in a non-terminal state.
 */
export function sessionTurnNeedsAttention(
  turn: ReturnType<typeof sessionTurn>,
): boolean {
  return (
    turn.waitingForMessage ||
    turn.groups
      .flat()
      .some(
        (row) =>
          row.blocked ||
          (!["completed", "idle", "created", "accepted"].includes(row.status) &&
            !(row.quiet && row.status === "queued")),
      )
  );
}

/** Rebuild from the same ordered records for streaming, reconnect and history. */
export function deliveryUpdates(messages: ChatRecord[]) {
  const updates = new Map<string, SessionProgress>();
  for (const { content } of messages) {
    const source = content?.agent_source;
    if (source?.kind === "completion" && source.completion?.message_id) {
      const target = source.remote
        ? "target_id" in source && typeof source.target_id === "string"
          ? source.target_id
          : ""
        : "local:" + source.session_id;
      if (source.remote && !target.startsWith("remote:")) continue;
      const outcome = source.completion;
      updates.set(JSON.stringify([target, outcome.message_id]), {
        target,
        status: outcome.processing_status,
        blocked: false,
        message: outcome.message_id,
        position: outcome.result_message_id ?? undefined,
      });
    }
    if (content?.type !== "bot" || !Array.isArray(content.message)) continue;
    for (const part of content.message) {
      if (part.type !== "tool_call" || !Array.isArray(part.tool_calls))
        continue;
      for (const tool of part.tool_calls) {
        if (!sessionTools.has(tool.name || "") || !tool.result) continue;
        for (const row of sessionActivity(tool).rows) {
          if (row.message) {
            const key = JSON.stringify([row.target, row.message]);
            if (
              !terminal.has(updates.get(key)?.status || "") ||
              row.status === "unavailable"
            )
              updates.set(key, row);
          }
          if (row.request)
            updates.set(JSON.stringify([row.target, null, row.request]), row);
        }
      }
    }
  }
  return updates;
}
