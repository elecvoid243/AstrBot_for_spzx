// 2026-12-09: the ChatUI next-step suggestion. One short line the model offers
// right after a settled turn; the composer renders it as its placeholder, and
// Tab fills it in without sending.
//
// The line comes from a stateless request and lives only here, so a page
// reload drops it. That is deliberate: it describes the turn the user was just
// looking at, not a durable property of the session.

import { defineStore } from "pinia";
import { chatApi } from "@/api/v1";
import { accountSessionRevision } from "@/utils/accountSession";

/**
 * How long a generated suggestion may still be offered. Past this it is
 * treated exactly like a suggestion that was never generated, which is what
 * keeps a session opened hours later from proposing a next step for a turn
 * nobody remembers.
 */
export const NEXT_STEP_SUGGESTION_TTL_MS = 10 * 60 * 1000;

/** Browser-local opt-out; the feature is on unless the user turned it off. */
const ENABLED_STORAGE_KEY = "chatui.nextStepSuggestion";

export interface NextStepSuggestionEntry {
  text: string;
  generatedAt: number;
}

function readEnabled(): boolean {
  if (typeof localStorage === "undefined") return true;
  return localStorage.getItem(ENABLED_STORAGE_KEY) !== "off";
}

export const useNextStepSuggestionStore = defineStore("nextStepSuggestion", {
  state: () => ({
    enabled: readEnabled(),
    /** Suggestion per bare session id; keyed so a switch never mixes them. */
    entries: {} as Record<string, NextStepSuggestionEntry>,
    /** Sessions whose current suggestion the user closed with Esc. */
    dismissedIds: [] as string[],
    /** Sessions with a request in flight, so one turn asks at most once. */
    pendingIds: [] as string[],
    accountRevision: accountSessionRevision.value,
  }),
  actions: {
    setEnabled(value: boolean): void {
      this.enabled = value;
      if (typeof localStorage === "undefined") return;
      localStorage.setItem(ENABLED_STORAGE_KEY, value ? "on" : "off");
      if (!value) {
        this.entries = {};
        this.dismissedIds = [];
      }
    },

    /**
     * The line to render for a session, or an empty string.
     *
     * A suggestion is offered only while it is younger than the TTL and the
     * user has not closed it. Reading it never mutates state, so it is safe to
     * call from a render.
     *
     * Args:
     *   sessionId: Bare conversation id, or null when nothing is open.
     *
     * Returns:
     *   The suggestion text, or "".
     */
    suggestionFor(sessionId?: string | null): string {
      this.syncAccount();
      if (!this.enabled || !sessionId) return "";
      if (this.dismissedIds.includes(sessionId)) return "";
      const entry = this.entries[sessionId];
      if (!entry) return "";
      if (Date.now() - entry.generatedAt > NEXT_STEP_SUGGESTION_TTL_MS) {
        delete this.entries[sessionId];
        return "";
      }
      return entry.text;
    },

    /**
     * Ask for the suggestion that follows a settled turn.
     *
     * Every failure is swallowed: the placeholder simply keeps its normal text,
     * because a hint the user never asked for must not surface an error.
     *
     * Args:
     *   sessionId: Bare conversation id of the session that just settled.
     *   selection: Provider/model the turn used, so the suggestion matches it.
     */
    async request(
      sessionId: string | null | undefined,
      selection: {
        config_id?: string | null;
        selected_provider?: string | null;
        selected_model?: string | null;
      } = {},
    ): Promise<void> {
      this.syncAccount();
      if (!this.enabled || !sessionId) return;
      if (this.pendingIds.includes(sessionId)) return;
      this.pendingIds.push(sessionId);
      try {
        const response = await chatApi.nextStepSuggestion(sessionId, {
          config_id: selection.config_id || undefined,
          selected_provider: selection.selected_provider || undefined,
          selected_model: selection.selected_model || undefined,
        });
        const text = String(response?.data?.data?.suggestion || "").trim();
        if (!text) {
          delete this.entries[sessionId];
          return;
        }
        this.entries[sessionId] = { text, generatedAt: Date.now() };
        this.dismissedIds = this.dismissedIds.filter((id) => id !== sessionId);
      } catch {
        // Silent by design: no suggestion is indistinguishable from a failed one.
      } finally {
        this.pendingIds = this.pendingIds.filter((id) => id !== sessionId);
      }
    },

    /**
     * Close the current suggestion without touching the session.
     *
     * Args:
     *   sessionId: Session whose suggestion the user dismissed.
     */
    dismiss(sessionId?: string | null): void {
      if (!sessionId) return;
      if (!this.dismissedIds.includes(sessionId)) {
        this.dismissedIds.push(sessionId);
      }
    },

    /**
     * Retire a suggestion once a message was sent or a newer turn started:
     * it described a state that no longer exists.
     *
     * Args:
     *   sessionId: Session that moved on.
     */
    retire(sessionId?: string | null): void {
      if (!sessionId) return;
      delete this.entries[sessionId];
      this.dismissedIds = this.dismissedIds.filter((id) => id !== sessionId);
    },

    /** Drop entries past their TTL so a stale line cannot linger. */
    prune(): void {
      const now = Date.now();
      for (const [sessionId, entry] of Object.entries(this.entries)) {
        if (now - entry.generatedAt > NEXT_STEP_SUGGESTION_TTL_MS) {
          delete this.entries[sessionId];
        }
      }
    },

    /** Reset across an account switch: no suggestion may cross accounts. */
    syncAccount(): void {
      if (this.accountRevision === accountSessionRevision.value) return;
      this.accountRevision = accountSessionRevision.value;
      this.entries = {};
      this.dismissedIds = [];
      this.pendingIds = [];
    },
  },
});
