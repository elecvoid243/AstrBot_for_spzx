import { describe, expect, it } from "vitest";
import type { ChatRecord } from "./useMessages";
import { computeChatSessionStats } from "./chatSessionStats";

function message(content: ChatRecord["content"]): ChatRecord {
  return { content };
}

describe("computeChatSessionStats", () => {
  it("aggregates rounds, steps, tokens and output speed", () => {
    const stats = computeChatSessionStats([
      message({ type: "user", message: [{ type: "plain", text: "one" }] }),
      message({
        type: "bot",
        message: [
          {
            type: "tool_call",
            tool_calls: [
              { ts: 100, finished_ts: 102 },
              { ts: 100, finished_ts: 101 },
            ],
          },
        ],
        agentStats: {
          token_usage: { input_other: 1000, input_cached: 500, output: 100 },
          start_time: 100,
          end_time: 110,
          time_to_first_token: 1.2,
        },
      }),
      message({ type: "user", message: [{ type: "plain", text: "two" }] }),
      message({
        type: "bot",
        message: [{ type: "plain", text: "done" }],
        agentStats: {
          token_usage: { input_other: 200, input_cached: 300, output: 50 },
          start_time: 200,
          end_time: 205,
          time_to_first_token: 0.8,
        },
      }),
    ]);

    expect(stats).toEqual({
      rounds: 2,
      steps: 4,
      totalTokens: 2150,
      outputTokens: 150,
      throughput: 12.5,
      modelDuration: 12,
      toolDuration: 3,
      averageTtft: 1,
    });
  });

  it("returns null for an empty conversation and handles missing usage", () => {
    expect(computeChatSessionStats([])).toBeNull();
    const stats = computeChatSessionStats([
      message({ type: "user", message: [{ type: "plain", text: "hi" }] }),
      message({ type: "bot", message: [{ type: "plain", text: "hey" }] }),
    ]);
    expect(stats?.rounds).toBe(1);
    expect(stats?.steps).toBe(1);
    expect(stats?.totalTokens).toBe(0);
    expect(stats?.throughput).toBeNull();
    expect(stats?.averageTtft).toBeNull();
  });
});
