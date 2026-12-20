import { defineStore } from "pinia";
import { computed, ref, watch } from "vue";
import axios from "axios";
import { accountSessionRevision } from "@/utils/accountSession";

export interface FileApproval {
  request_id: string;
  session_id: string;
  policy_session_id?: string;
  project_id?: string | null;
  reusable?: boolean;
  run_id: string;
  call_id: string;
  ptc_subcall_id?: string;
  operation: string;
  tool: string;
  initiator: string;
  subagent_name?: string | null;
  cwd: string;
  mode: string;
  details: {
    path?: string;
    reason?: string;
    command?: string;
    parameters?: Record<string, unknown>;
    timeout?: number | null;
    full_access?: boolean;
    writable_roots?: string[];
    includes_workspace?: boolean;
    content?: string;
    encoding?: string;
    diff?: string;
    backup_id?: string;
    changes?: Array<{ operation: string; path: string; diff?: string; requires_approval?: boolean }>;
  };
  decision: string;
  execution: string;
  expires_at: number;
}

export const useFileApprovalStore = defineStore("fileApproval", () => {
  const cards = ref<Record<string, FileApproval>>({});
  let lookup = 0;
  const pending = computed(() => Object.values(cards.value).filter(card => card.decision === "pending"));
  const sessions = computed(() => new Set(pending.value.flatMap(card =>
    [card.session_id, card.policy_session_id || card.session_id]
  )));
  const projects = computed(() => new Set(pending.value.map(card => card.project_id)));
  watch(accountSessionRevision, () => { cards.value = {}; }, { flush: "sync" });

  function receive(sessionId: string, card: FileApproval) {
    if (card?.session_id !== sessionId || !card.request_id || !card.run_id) return;
    const previous = cards.value[card.request_id];
    if (previous && previous.decision !== "pending" && card.decision === "pending") return;
    cards.value[card.request_id] = card;
  }

  async function refresh() {
    const revision = accountSessionRevision.value;
    const current = ++lookup;
    const outstanding = Object.values(cards.value).filter(card =>
      card.decision === "pending" ||
      (["once", "session"].includes(card.decision) && card.execution === "not_started")
    );
    try {
      const response = await axios.get("/api/chat/file-approval", {
        params: { outstanding: outstanding.map(card => card.request_id).join(",") },
      });
      if (current !== lookup || revision !== accountSessionRevision.value) return;
      const snapshot = response.data?.data;
      if (!Array.isArray(snapshot?.cards)) return;
      // An event received while this request was in flight wins over its snapshot.
      for (const card of outstanding) {
        if (cards.value[card.request_id] !== card) continue;
        const result = snapshot.results?.[card.request_id];
        if (result) receive(card.session_id, { ...card, ...result });
        else if (!snapshot.cards.some((item: FileApproval) => item.request_id === card.request_id))
          delete cards.value[card.request_id];
      }
      for (const card of snapshot.cards) {
        if (!cards.value[card.request_id]) receive(card.session_id, card);
      }
    } catch (error) {
      if (revision === accountSessionRevision.value && current === lookup) {
        if (axios.isAxiosError(error) && [401, 403].includes(error.response?.status ?? 0))
          cards.value = {};
        console.warn("Failed to restore file approvals", error);
      }
    }
  }

  function forMessage(sessionId: string, id: unknown, runId?: string) {
    return Object.values(cards.value).filter(card =>
      card.decision !== "pending" && card.session_id === sessionId && (runId
        ? runId === card.run_id
        : ["local-bot-", "local-regenerate-", "active-run-", "system-"].some(prefix => id === prefix + card.run_id))
    );
  }

  return { cards, pending, sessions, projects, receive, refresh, forMessage };
});
