import type { ChatRecord, MessagePart } from "@/composables/useMessages";

export interface ChatSessionStats {
  rounds: number;
  steps: number;
  totalTokens: number;
  outputTokens: number;
  throughput: number | null;
  modelDuration: number;
  toolDuration: number;
  averageTtft: number | null;
}

function readCount(value: unknown): number {
  const count = Number(value ?? 0);
  return Number.isFinite(count) && count > 0 ? count : 0;
}

function readSeconds(value: unknown): number | null {
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

function statsDuration(stats: any): number | null {
  const direct = readSeconds(stats?.duration ?? stats?.total_duration);
  if (direct !== null && direct > 0) return direct;
  const start = readSeconds(stats?.start_time);
  const end = readSeconds(stats?.end_time);
  if (start === null || end === null || end < start) return null;
  return end - start;
}

function toolCallDuration(parts: MessagePart[]): number {
  let total = 0;
  for (const part of parts) {
    if (part.type !== "tool_call" || !Array.isArray(part.tool_calls)) continue;
    for (const tool of part.tool_calls) {
      const start = Number(tool.ts);
      const end = Number(tool.finished_ts);
      if (Number.isFinite(start) && Number.isFinite(end) && end >= start) {
        total += end - start;
      }
    }
  }
  return total;
}

/**
 * Aggregate the conversation-level statistics shown above the composer.
 *
 * Rounds are user messages; a step is one assistant response plus every
 * tool call it made. Token totals come from each message's agent_stats; the
 * output speed excludes tool-call time so it matches model throughput.
 */
export function computeChatSessionStats(
  messages: ChatRecord[],
): ChatSessionStats | null {
  let rounds = 0;
  let steps = 0;
  let totalTokens = 0;
  let outputTokens = 0;
  let totalDuration = 0;
  let toolDuration = 0;
  let ttftTotal = 0;
  let ttftCount = 0;
  let hasStats = false;

  for (const message of messages) {
    const content = message.content;
    if (!content) continue;
    if (content.type === "user") {
      rounds += 1;
      continue;
    }
    if (content.type !== "bot") continue;

    const parts = Array.isArray(content.message) ? content.message : [];
    const toolCalls = parts.reduce(
      (count, part) =>
        count +
        (part.type === "tool_call" && Array.isArray(part.tool_calls)
          ? part.tool_calls.length
          : 0),
      0,
    );
    steps += 1 + toolCalls;
    toolDuration += toolCallDuration(parts);

    const stats = content.agentStats;
    if (!stats) continue;
    hasStats = true;

    const usage = stats.token_usage ?? {};
    const total =
      readCount(usage.input_other) +
      readCount(usage.input_cached) +
      readCount(usage.output);
    totalTokens += total;
    outputTokens += readCount(usage.output);

    const duration = statsDuration(stats);
    if (duration !== null) totalDuration += duration;
    const ttft = readSeconds(stats.time_to_first_token);
    if (ttft !== null && ttft > 0) {
      ttftTotal += ttft;
      ttftCount += 1;
    }
  }

  if (!hasStats && rounds === 0 && steps === 0) return null;

  const modelDuration = Math.max(0, totalDuration - toolDuration);
  return {
    rounds,
    steps,
    totalTokens,
    outputTokens,
    throughput:
      outputTokens > 0 && modelDuration > 0
        ? outputTokens / modelDuration
        : null,
    modelDuration,
    toolDuration,
    averageTtft: ttftCount > 0 ? ttftTotal / ttftCount : null,
  };
}
