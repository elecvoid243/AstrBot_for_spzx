// 2026-12-09: the composer's next-step suggestion store.
//
// The suggestion is a stateless, browser-held hint: it must expire on its own,
// never cross an account, and never surface an error. These tests pin exactly
// those four behaviours plus the Tab lifecycle contract.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

import { chatApi } from "@/api/v1";
import {
  NEXT_STEP_SUGGESTION_TTL_MS,
  useNextStepSuggestionStore,
} from "./nextStepSuggestion";

const SESSION = "session-1";

function suggestionResponse(suggestion: string) {
  return {
    data: { status: "ok", message: null, data: { suggestion } },
  } as never;
}

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  vi.useRealTimers();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("next-step suggestion store", () => {
  it("offers a generated suggestion for its own session only", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();

    await store.request(SESSION, {});

    expect(store.suggestionFor(SESSION)).toBe("Run the backend tests");
    expect(store.suggestionFor("another-session")).toBe("");
    expect(chatApi.nextStepSuggestion).toHaveBeenCalledWith(
      SESSION,
      expect.objectContaining({}),
    );
  });

  it("treats an empty answer as no suggestion", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse(""),
    );
    const store = useNextStepSuggestionStore();

    await store.request(SESSION, {});

    expect(store.suggestionFor(SESSION)).toBe("");
  });

  it("stays silent when the request fails", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockRejectedValue(
      new Error("network down"),
    );
    const store = useNextStepSuggestionStore();

    await expect(store.request(SESSION, {})).resolves.toBeUndefined();

    expect(store.suggestionFor(SESSION)).toBe("");
    expect(store.pendingIds).toEqual([]);
  });

  it("expires a suggestion past its TTL", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();
    await store.request(SESSION, {});

    vi.useFakeTimers();
    vi.setSystemTime(Date.now() + NEXT_STEP_SUGGESTION_TTL_MS + 1);

    expect(store.suggestionFor(SESSION)).toBe("");
  });

  it("keeps a suggestion inside its TTL", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();
    await store.request(SESSION, {});

    vi.useFakeTimers();
    vi.setSystemTime(Date.now() + NEXT_STEP_SUGGESTION_TTL_MS - 1000);

    expect(store.suggestionFor(SESSION)).toBe("Run the backend tests");
  });

  it("hides a dismissed suggestion until a newer turn retires it", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();
    await store.request(SESSION, {});

    store.dismiss(SESSION);
    expect(store.suggestionFor(SESSION)).toBe("");

    store.retire(SESSION);
    expect(store.suggestionFor(SESSION)).toBe("");
  });

  it("retires the suggestion when a newer turn starts", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();
    await store.request(SESSION, {});

    store.retire(SESSION);

    expect(store.suggestionFor(SESSION)).toBe("");
  });

  it("asks once per turn even if two edges fire", async () => {
    let resolve: (value: unknown) => void = () => {};
    const pending = new Promise((r) => {
      resolve = r;
    });
    vi.spyOn(chatApi, "nextStepSuggestion").mockReturnValue(pending as never);
    const store = useNextStepSuggestionStore();

    void store.request(SESSION, {});
    void store.request(SESSION, {});

    expect(chatApi.nextStepSuggestion).toHaveBeenCalledTimes(1);
    resolve(suggestionResponse("only once"));
    await pending;
  });

  it("does nothing while the user turned the feature off", async () => {
    vi.spyOn(chatApi, "nextStepSuggestion").mockResolvedValue(
      suggestionResponse("Run the backend tests"),
    );
    const store = useNextStepSuggestionStore();

    store.setEnabled(false);
    await store.request(SESSION, {});

    expect(chatApi.nextStepSuggestion).not.toHaveBeenCalled();
    expect(store.suggestionFor(SESSION)).toBe("");
  });

  it("remembers the switch in localStorage, on by default", () => {
    const store = useNextStepSuggestionStore();
    expect(store.enabled).toBe(true);

    store.setEnabled(false);
    expect(localStorage.getItem("chatui.nextStepSuggestion")).toBe("off");

    store.setEnabled(true);
    expect(localStorage.getItem("chatui.nextStepSuggestion")).toBe("on");
  });
});
