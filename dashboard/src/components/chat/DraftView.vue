<template>
  <section class="draft-view" :class="{ 'is-dark': isDark }">
    <div class="draft-view__titlebar">
      <span class="draft-view__window-title">
        <v-icon size="16">mdi-auto-fix</v-icon>
        {{ tm("draft.mode.windowTitle") }}
      </span>
      <span class="draft-view__window-badge">{{ tm("draft.windowBadge") }}</span>
      <button
        type="button"
        class="draft-view__window-close"
        :title="tm('draft.mode.exitHint')"
        :aria-label="tm('draft.mode.exitHint')"
        @click="emit('toggle-draft-mode')"
      >
        <v-icon size="16">mdi-close</v-icon>
      </button>
    </div>
    <header class="draft-view__header">
      <div class="draft-view__picker">
        <label class="draft-view__label" for="draft-thread-select">
          {{ tm("draft.selectLabel") }}
        </label>
        <select
          id="draft-thread-select"
          class="draft-view__select"
          :value="activeDraftId"
          :disabled="loadingDrafts || creatingDraft"
          :aria-label="tm('draft.selectLabel')"
          @change="onDraftSelect"
        >
          <option v-if="!drafts.length" value="">
            {{ tm("draft.empty") }}
          </option>
          <option
            v-for="item in drafts"
            :key="item.thread_id"
            :value="item.thread_id"
          >
            {{ item.title?.trim() || tm("draft.untitled") }}
          </option>
        </select>
        <button
          type="button"
          class="draft-view__action"
          :disabled="creatingDraft || loadingDrafts"
          @click="createDraft"
        >
          {{ tm("draft.new") }}
        </button>
        <button
          type="button"
          class="draft-view__action"
          :disabled="!activeDraftId || deleting || sending"
          @click="deleteCurrentDraft"
        >
          {{ tm("draft.delete") }}
        </button>
      </div>
      <div class="draft-view__controls">
        <ProviderModelMenu variant="input" />
        <button
          type="button"
          class="draft-view__action draft-view__streaming"
          :aria-pressed="enableStreaming"
          :title="tm('draft.streamingHint')"
          @click="enableStreaming = !enableStreaming"
        >
          <v-icon size="16">
            {{
              enableStreaming
                ? "mdi-lightning-bolt"
                : "mdi-lightning-bolt-outline"
            }}
          </v-icon>
          {{
            enableStreaming ? tm("draft.streamingOn") : tm("draft.streamingOff")
          }}
        </button>
      </div>
    </header>

    <div v-if="loadingDrafts" class="draft-view__state">
      <v-progress-circular indeterminate size="28" width="3" />
    </div>
    <div
      v-else-if="loadError"
      class="draft-view__state draft-view__state--error"
    >
      {{ loadError }}
    </div>
    <div v-else-if="!activeDraftId" class="draft-view__state">
      {{ tm("draft.empty") }}
    </div>
    <template v-else>
      <div ref="messagesEl" class="draft-view__messages">
        <div class="draft-view__messages-shell">
          <div v-if="!messages.length" class="draft-view__empty">
            {{ tm("draft.emptyThread") }}
          </div>
          <ChatMessageList
            :messages="messages"
            :session-id="activeDraftId"
            :is-dark="isDark"
            :is-streaming="sending"
          />
        </div>
      </div>

      <div v-if="latestAssistantPrompt" class="draft-view__result-actions">
        <button
          type="button"
          class="draft-view__fill"
          :title="tm('draft.fillHint')"
          @click="fillLatest"
        >
          <v-icon size="16">mdi-keyboard-return</v-icon>
          {{ tm("draft.fill") }}
          <kbd>Alt+Enter</kbd>
        </button>
        <button type="button" class="draft-view__action" @click="copyLatest">
          {{ copied ? tm("draft.copied") : tm("draft.copy") }}
        </button>
      </div>

      <div class="draft-view__composer">
        <ChatInput
          :key="activeDraftId"
          ref="chatInputRef"
          v-model:prompt="draft"
          :staged-images-url="stagedImagesUrl"
          :staged-audio-url="stagedAudioUrl"
          :staged-files="stagedNonImageFiles"
          :failed-uploads="failedUploadViews"
          :active-uploads="activeUploadViews"
          :disabled="sending || selectionLoading"
          :enable-streaming="enableStreaming"
          :is-recording="isRecording"
          :is-running="sending"
          :session-id="activeDraftId"
          :config-session-id="activeDraftId"
          :persist-config-selection="true"
          :current-session="mainSession"
          :show-provider-selector="true"
          :show-file-comments="false"
          :show-workspace-chip="false"
          :workspace-panel-open="false"
          :minimal="true"
          send-shortcut="enter"
          :placeholder="tm('draft.placeholder')"
          :draft-mode="true"
          :show-draft-mode="true"
          @toggle-draft-mode="emit('toggle-draft-mode')"
          @send="sendFromChatInput"
          @send-command="sendCommand"
          @stop="stopDraft"
          @toggle-streaming="enableStreaming = !enableStreaming"
          @remove-image="removeImage"
          @remove-audio="removeAudio"
          @remove-file="removeFile"
          @retry-failed-upload="retryFailedUpload"
          @discard-failed-upload="discardFailedUpload"
          @cancel-active-upload="cancelActiveUpload"
          @start-recording="startRecording"
          @stop-recording="stopRecording"
          @paste-image="() => {}"
          @file-select="() => {}"
          @clear-reply="() => {}"
        />
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  provide,
  reactive,
  ref,
  watch,
} from "vue";
import { chatApi } from "@/api/v1";
import { fetchWithAuth } from "@/api/http";
import {
  accountSessionRevision,
  assertCurrentAccount,
} from "@/utils/accountSession";
import {
  appendPlain,
  appendReasoningPart,
  buildChatRequestFlags,
  extractReasoningText,
  finishToolCall,
  hasPlainText,
  markMessageStarted,
  normalizeMessageParts,
  parseJsonSafe,
  payloadText,
  partToPayload,
  upsertToolCall,
  type ChatRecord,
  type ChatThread,
  type MessagePart,
} from "@/composables/useMessages";
import { useModuleI18n } from "@/i18n/composables";
import ChatMessageList from "@/components/chat/ChatMessageList.vue";
import ChatInput from "@/components/chat/ChatInput.vue";
import ProviderModelMenu from "@/components/chat/ProviderModelMenu.vue";
import { localProviderModelSelectionKey } from "@/composables/useProviderModelSelection";
import { useMediaHandling } from "@/composables/useMediaHandling";
import { useRecording } from "@/composables/useRecording";
import { useToast } from "@/utils/toast";
import { askForConfirmation, useConfirmDialog } from "@/utils/confirmDialog";
import type { Session } from "@/composables/useSessions";
import { parseFileChangesPayload } from "@/utils/fileChangeTool";

interface DraftThread extends ChatThread {
  title?: string | null;
}

interface DraftState {
  messages: ChatRecord[];
  sending: boolean;
  abort: AbortController | null;
  generation: number;
}

const props = defineProps<{
  sessionId: string;
  isDark: boolean;
  mainSession?: Session | null;
  /** Text already typed in the shared main composer before entering draft mode. */
  initialPrompt?: string;
}>();

const emit = defineEmits<{
  fill: [text: string];
  "toggle-draft-mode": [];
  "input-consumed": [];
  "busy-change": [busy: boolean];
}>();

const { tm } = useModuleI18n("features/chat");
const toast = useToast();
const confirmDialog = useConfirmDialog();
const accountRevision = accountSessionRevision.value;

const drafts = ref<DraftThread[]>([]);
const activeDraftId = ref("");
const loadingDrafts = ref(true);
const creatingDraft = ref(false);
const deleting = ref(false);
const loadError = ref("");
const initialPrompt = props.initialPrompt || "";
const draft = ref("");
const copied = ref(false);
const enableStreaming = ref(true);
const messagesEl = ref<HTMLElement | null>(null);
const chatInputRef = ref<InstanceType<typeof ChatInput> | null>(null);

const states = reactive(new Map<string, DraftState>());
const activeState = computed(() =>
  activeDraftId.value ? states.get(activeDraftId.value) : undefined,
);
const messages = computed(() => activeState.value?.messages ?? []);
const sending = computed(() => activeState.value?.sending ?? false);
watch(sending, (busy) => emit("busy-change", busy));
const latestAssistantPrompt = computed(() => {
  for (let index = messages.value.length - 1; index >= 0; index -= 1) {
    const record = messages.value[index];
    if (record.content.type !== "bot") continue;
    return record.content.message
      .filter((part) => part.type === "plain")
      .map((part) => part.text || "")
      .join("")
      .trim();
  }
  return "";
});

// Draft model choices belong to this draft conversation, unlike the global
// ordinary-chat selection owned by Chat.vue.
const selectedProviderId = ref("");
const selectedModelName = ref("");
const draftThinkingEffort = ref<string | null>(null);
const draftEffortPreset = ref<string | null>(null);
const draftDefaultThinkingEffort = ref("auto");
const draftDefaultEffortPreset = ref("");
const selectionLoading = ref(false);
let selectionGeneration = 0;
let selectionSave: Promise<void> = Promise.resolve();

function saveDraftSelection(): Promise<void> {
  const threadId = activeDraftId.value;
  if (!threadId) return Promise.resolve();
  const payload = {
    selected_provider: selectedProviderId.value || null,
    selected_model: selectedModelName.value || null,
    thinking_effort: draftThinkingEffort.value,
    effort_preset: draftEffortPreset.value,
  };
  selectionSave = selectionSave
    .then(async () => {
      const response = await chatApi.setSessionSelection(threadId, payload);
      if (response.data?.status !== "ok") {
        throw new Error(response.data?.message || "Selection update failed");
      }
    })
    .catch((error) => {
      if (accountRevision !== accountSessionRevision.value) return;
      toast.error(error?.message || tm("draft.selectionFailed"));
    });
  return selectionSave;
}

function setDraftSelection(providerId: string, modelName = "") {
  selectedProviderId.value = providerId;
  selectedModelName.value = modelName;
  void saveDraftSelection();
}

function setDraftThinkingEffort(effort: string, preset: string) {
  draftThinkingEffort.value = effort;
  draftEffortPreset.value = preset;
  void saveDraftSelection();
}

provide(localProviderModelSelectionKey, {
  selectedProviderId,
  selectedModelName,
  setSelection: setDraftSelection,
  thinkingEffort: draftThinkingEffort,
  effortPreset: draftEffortPreset,
  defaultThinkingEffort: draftDefaultThinkingEffort,
  defaultEffortPreset: draftDefaultEffortPreset,
  setThinkingEffort: setDraftThinkingEffort,
  prepareSend: () => selectionSave,
});

async function loadDraftSelection(threadId: string) {
  const generation = ++selectionGeneration;
  selectionLoading.value = true;
  try {
    const response = await chatApi.getSessionSelection(threadId);
    if (generation !== selectionGeneration) return;
    const data = response.data?.data || {};
    selectedProviderId.value = data.selected_provider || "";
    selectedModelName.value = data.selected_model || "";
    draftThinkingEffort.value = data.thinking_effort ?? null;
    draftEffortPreset.value = data.effort_preset ?? null;
    draftDefaultThinkingEffort.value = data.default_thinking_effort || "auto";
    draftDefaultEffortPreset.value = data.default_effort_preset || "";
  } catch (error) {
    if (generation !== selectionGeneration) return;
    console.error("Failed to load draft model selection:", error);
  } finally {
    if (generation === selectionGeneration) selectionLoading.value = false;
  }
}

function savedDraftKey(sessionId: string) {
  return `chatui.draftThread.${sessionId}`;
}

function rememberDraft(sessionId: string, threadId: string) {
  try {
    localStorage.setItem(savedDraftKey(sessionId), threadId);
  } catch {
    // Browser storage is optional; selection still works for this page.
  }
}

function ensureState(threadId: string): DraftState {
  if (!states.has(threadId)) {
    states.set(threadId, {
      messages: [],
      sending: false,
      abort: null,
      generation: 0,
    });
  }
  return states.get(threadId)!;
}

function scrollToBottom() {
  nextTick(() => {
    if (messagesEl.value) {
      messagesEl.value.scrollTop = messagesEl.value.scrollHeight;
    }
  });
}

function normalizeRecord(record: any): ChatRecord {
  const content = record.content || {};
  const normalizedMessage = normalizeMessageParts(
    content.message || [],
    content.reasoning || "",
  );
  return {
    ...record,
    content: {
      type: content.type || (record.sender_id === "bot" ? "bot" : "user"),
      message: normalizedMessage,
      reasoning: extractReasoningText(
        normalizedMessage,
        content.reasoning || "",
      ),
      agentStats: content.agentStats || content.agent_stats,
      llmRequestInjections:
        content.llmRequestInjections || content.llm_request_injections,
      refs: content.refs,
      fileChangeSummary:
        content.fileChangeSummary ||
        parseFileChangesPayload(content.file_changes),
      fileChangeRunId: content.fileChangeRunId,
      fileChangeSourceUnavailable: Boolean(
        content._imported || content.fileChangeSourceUnavailable,
      ),
    },
  };
}

async function readSseStream(
  stream: ReadableStream<Uint8Array>,
  onPayload: (payload: any) => void,
) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() || "";
    for (const chunk of chunks) {
      const data = chunk
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (!data) continue;
      try {
        onPayload(JSON.parse(data));
      } catch (error) {
        console.error("Failed to parse draft SSE payload:", error, data);
      }
    }
  }
}

function processPayload(
  botRecord: ChatRecord,
  userRecord: ChatRecord,
  payload: any,
) {
  const normalized =
    payload?.ct === "chat"
      ? { ...payload, type: payload.type || payload.t }
      : payload;
  const type = normalized?.type || normalized?.t;
  const chainType = normalized?.chain_type;
  const data = normalized?.data ?? "";

  if (type === "run_snapshot") {
    const snapshot = normalizeRecord({
      id: data.history_record_id || botRecord.id,
      content: data.content,
    });
    botRecord.id = snapshot.id;
    botRecord.content = snapshot.content;
    botRecord.content.fileChangeRunId = data.run_id;
    botRecord.llm_checkpoint_id = data.llm_checkpoint_id;
    return;
  }
  if (
    type === "session_id" ||
    type === "session_bound" ||
    type === "run_started"
  ) {
    botRecord.content.fileChangeRunId =
      normalized.run_id || data?.run_id || botRecord.content.fileChangeRunId;
    return;
  }
  if (type === "file_changes" || chainType === "file_changes") {
    markMessageStarted(botRecord);
    botRecord.content.fileChangeSummary = parseFileChangesPayload(data);
    return;
  }
  if (type === "user_message_saved") {
    userRecord.id = data?.id || userRecord.id;
    userRecord.created_at = data?.created_at || userRecord.created_at;
    userRecord.llm_checkpoint_id =
      data?.llm_checkpoint_id || userRecord.llm_checkpoint_id;
    return;
  }
  if (type === "message_saved") {
    markMessageStarted(botRecord);
    botRecord.id = data?.id || botRecord.id;
    botRecord.created_at = data?.created_at || botRecord.created_at;
    botRecord.llm_checkpoint_id =
      data?.llm_checkpoint_id || botRecord.llm_checkpoint_id;
    if (data?.refs) botRecord.content.refs = data.refs;
    return;
  }
  if (type === "agent_stats" || chainType === "agent_stats") {
    markMessageStarted(botRecord);
    botRecord.content.agentStats = data;
    return;
  }
  if (type === "error") {
    markMessageStarted(botRecord);
    appendPlain(botRecord, `\n\n${String(data)}`);
    return;
  }
  if (type === "complete" || type === "break") {
    markMessageStarted(botRecord);
    const finalText = payloadText(data);
    const existingText = botRecord.content.message
      .filter((part) => part.type === "plain")
      .map((part) => part.text || "")
      .join("");
    const missingText = finalText.slice(existingText.length);
    if (
      type === "complete" &&
      missingText &&
      finalText.startsWith(existingText)
    ) {
      appendPlain(botRecord, missingText);
    } else if (finalText && !hasPlainText(botRecord)) {
      appendPlain(botRecord, finalText, false);
    }
    return;
  }
  if (type === "end") {
    markMessageStarted(botRecord);
    return;
  }
  if (type === "plain") {
    markMessageStarted(botRecord);
    if (chainType === "reasoning") {
      appendReasoningPart(botRecord, payloadText(data));
      return;
    }
    if (chainType === "tool_call") {
      upsertToolCall(botRecord, parseJsonSafe(data));
      return;
    }
    if (chainType === "tool_call_result") {
      finishToolCall(botRecord, parseJsonSafe(data));
      return;
    }
    appendPlain(botRecord, payloadText(data), normalized.streaming !== false);
    return;
  }
  if (["image", "record", "file", "video"].includes(type)) {
    markMessageStarted(botRecord);
    const rawFilename = String(data)
      .replace("[IMAGE]", "")
      .replace("[RECORD]", "")
      .replace("[FILE]", "")
      .replace("[VIDEO]", "");
    const separatorIndex = rawFilename.indexOf("|");
    const storedFilename =
      separatorIndex >= 0 ? rawFilename.slice(0, separatorIndex) : rawFilename;
    const filename =
      separatorIndex >= 0
        ? rawFilename.slice(separatorIndex + 1)
        : storedFilename;
    const mediaPart: MessagePart = {
      type,
      filename: filename || storedFilename,
    };
    if (normalized.attachment_id)
      mediaPart.attachment_id = normalized.attachment_id;
    if (storedFilename && storedFilename !== filename) {
      mediaPart.stored_filename = storedFilename;
    }
    botRecord.content.message.push(mediaPart);
  }
}

async function loadThread(threadId: string) {
  const state = ensureState(threadId);
  if (state.sending) return;
  const generation = ++state.generation;
  try {
    const response = await chatApi.getThread(threadId);
    assertCurrentAccount(accountRevision);
    if (generation !== state.generation || state.sending) return;
    const history = response.data?.data?.history || [];
    state.messages = history.map(normalizeRecord);
    const run = (response.data?.data?.active_runs || []).find(
      (item: any) => item.status === "running",
    );
    if (run) {
      const botRecord = normalizeRecord({
        id: run.history_record_id || `resume-${run.run_id}`,
        content: run.content,
      });
      const existing = state.messages.findIndex(
        (record) => record.id === run.history_record_id,
      );
      if (existing >= 0) state.messages.splice(existing, 1, botRecord);
      else state.messages.push(botRecord);
      const resumedBot =
        state.messages[existing >= 0 ? existing : state.messages.length - 1];
      resumedBot.content.fileChangeRunId = run.run_id;
      const userRecord =
        [...state.messages]
          .reverse()
          .find((record) => record.content.type === "user") || resumedBot;
      const abort = new AbortController();
      state.abort = abort;
      state.sending = true;
      void (async () => {
        try {
          const stream = await fetchWithAuth(
            chatApi.resumeRunStreamUrl(run.run_id),
            { signal: abort.signal },
          );
          if (!stream.ok || !stream.body) {
            throw new Error("Draft stream is unavailable");
          }
          await readSseStream(stream.body, (payload) => {
            assertCurrentAccount(accountRevision);
            processPayload(resumedBot, userRecord, payload);
            if (activeDraftId.value === threadId) scrollToBottom();
          });
        } catch (error) {
          if (
            !abort.signal.aborted &&
            accountRevision === accountSessionRevision.value
          ) {
            console.error("Failed to resume draft:", error);
          }
        } finally {
          if (state.abort === abort) {
            state.sending = false;
            state.abort = null;
            resumedBot.content.isLoading = false;
          }
        }
      })();
    }
    if (activeDraftId.value === threadId) scrollToBottom();
  } catch (error) {
    if (accountRevision !== accountSessionRevision.value) return;
    console.error("Failed to load draft:", error);
  }
}

async function chooseDraft(threadId: string) {
  activeDraftId.value = threadId;
  rememberDraft(props.sessionId, threadId);
  draft.value = "";
  copied.value = false;
  selectionGeneration++;
  await Promise.all([loadDraftSelection(threadId), loadThread(threadId)]);
  if (activeDraftId.value === threadId) scrollToBottom();
}

async function createDraft(): Promise<void> {
  if (creatingDraft.value || !props.sessionId) return;
  creatingDraft.value = true;
  try {
    const response = await chatApi.createThread({
      session_id: props.sessionId,
      draft: true,
    });
    assertCurrentAccount(accountRevision);
    const thread = response.data?.data as DraftThread | undefined;
    if (response.data?.status !== "ok" || !thread) {
      throw new Error(response.data?.message || tm("draft.createFailed"));
    }
    drafts.value = [
      thread,
      ...drafts.value.filter((item) => item.thread_id !== thread.thread_id),
    ];
    await chooseDraft(thread.thread_id);
  } catch (error: any) {
    toast.error(error?.message || tm("draft.createFailed"));
    console.error("Failed to create draft:", error);
  } finally {
    creatingDraft.value = false;
  }
}

async function refreshDrafts() {
  const sessionId = props.sessionId;
  try {
    const response = await chatApi.listDraftThreads(sessionId);
    assertCurrentAccount(accountRevision);
    if (sessionId !== props.sessionId) return;
    drafts.value = response.data?.data?.threads || [];
  } catch (error) {
    console.error("Failed to refresh drafts:", error);
  }
}

async function initialize() {
  if (!props.sessionId) return;
  while (states.size) states.clear();
  activeDraftId.value = "";
  loadError.value = "";
  loadingDrafts.value = true;
  try {
    const response = await chatApi.listDraftThreads(props.sessionId);
    assertCurrentAccount(accountRevision);
    if (!props.sessionId) return;
    drafts.value = response.data?.data?.threads || [];
    let stored = "";
    try {
      stored = localStorage.getItem(savedDraftKey(props.sessionId)) || "";
    } catch {
      stored = "";
    }
    const savedExists = drafts.value.some((item) => item.thread_id === stored);
    const chosen = savedExists ? stored : drafts.value[0]?.thread_id || "";
    if (!chosen) {
      await createDraft();
    } else {
      await chooseDraft(chosen);
    }
    if (initialPrompt && !draft.value) draft.value = initialPrompt;
  } catch (error: any) {
    loadError.value = error?.message || tm("draft.loadFailed");
    console.error("Failed to load drafts:", error);
  } finally {
    loadingDrafts.value = false;
  }
}

async function onDraftSelect(event: Event) {
  const threadId = (event.target as HTMLSelectElement).value;
  if (threadId && threadId !== activeDraftId.value) await chooseDraft(threadId);
}

async function deleteCurrentDraft() {
  const threadId = activeDraftId.value;
  if (!threadId || deleting.value || sending.value) return;
  if (!(await askForConfirmation(tm("draft.confirmDelete"), confirmDialog)))
    return;
  deleting.value = true;
  try {
    const response = await chatApi.deleteThread(threadId);
    assertCurrentAccount(accountRevision);
    if (response.data?.status !== "ok") {
      throw new Error(response.data?.message || tm("draft.deleteFailed"));
    }
    states.delete(threadId);
    drafts.value = drafts.value.filter((item) => item.thread_id !== threadId);
    activeDraftId.value = "";
    if (drafts.value[0]) await chooseDraft(drafts.value[0].thread_id);
    else await createDraft();
  } catch (error: any) {
    toast.error(error?.message || tm("draft.deleteFailed"));
    console.error("Failed to delete draft:", error);
  } finally {
    deleting.value = false;
  }
}

function buildOutgoingParts(text: string): MessagePart[] {
  const parts: MessagePart[] = [];
  if (text) parts.push({ type: "plain", text });
  stagedFiles.value.forEach((file) => {
    parts.push({
      type: file.type,
      attachment_id: file.attachment_id,
      filename: file.filename,
      embedded_url: file.url,
    } as MessagePart);
  });
  return parts;
}

async function sendDraftParts(
  parts: MessagePart[],
  threadId: string,
  configId?: string,
) {
  const state = states.get(threadId);
  if (!state || state.sending || !parts.length) return;
  state.generation += 1;
  const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
  const userRecord: ChatRecord = {
    id: `local-draft-user-${messageId}`,
    created_at: new Date().toISOString(),
    content: { type: "user", message: parts },
  };
  const botRecord: ChatRecord = {
    id: `local-draft-bot-${messageId}`,
    created_at: new Date().toISOString(),
    content: { type: "bot", message: [], reasoning: "", isLoading: true },
  };
  state.messages.push(userRecord, botRecord);
  const draftUserRecord = state.messages[state.messages.length - 2];
  const draftBotRecord = state.messages[state.messages.length - 1];
  scrollToBottom();

  const abort = new AbortController();
  state.abort = abort;
  state.sending = true;
  try {
    const response = await fetchWithAuth(
      chatApi.sendThreadMessageUrl(threadId),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: parts.map(partToPayload),
          config_id: configId || undefined,
          flags: buildChatRequestFlags(enableStreaming.value),
          selected_provider: selectedProviderId.value || undefined,
          selected_model: selectedModelName.value || undefined,
          thinking_effort: chatInputRef.value?.getThinkingEffort() || undefined,
        }),
        signal: abort.signal,
      },
    );
    if (response.headers?.get("content-type")?.includes("application/json")) {
      const result = await response.json();
      throw new Error(result.message || "Draft request failed");
    }
    if (!response.ok || !response.body) {
      throw new Error(`Draft request failed: ${response.status}`);
    }
    await readSseStream(response.body, (payload) => {
      assertCurrentAccount(accountRevision);
      processPayload(draftBotRecord, draftUserRecord, payload);
      if (activeDraftId.value === threadId) scrollToBottom();
    });
  } catch (error) {
    if (
      abort.signal.aborted ||
      accountRevision !== accountSessionRevision.value
    )
      return;
    appendPlain(
      draftBotRecord,
      `\n\n${String((error as Error)?.message || error)}`,
    );
    console.error("Failed to send draft message:", error);
  } finally {
    if (state.abort === abort) {
      state.sending = false;
      state.abort = null;
    }
    if (accountRevision === accountSessionRevision.value) void refreshDrafts();
  }
}

async function sendFromChatInput() {
  const threadId = activeDraftId.value;
  if (!threadId || sending.value) return;
  const text = draft.value.trim();
  const parts = buildOutgoingParts(text);
  if (!parts.length) return;
  const configId = await chatInputRef.value?.prepareConfig();
  assertCurrentAccount(accountRevision);
  draft.value = "";
  emit("input-consumed");
  clearStaged({ revokeUrls: false });
  await sendDraftParts(parts, threadId, configId);
}

async function sendPrompt(text: string): Promise<boolean> {
  const threadId = activeDraftId.value;
  if (!threadId || sending.value || !text.trim()) return false;
  draft.value = text.trim();
  await sendFromChatInput();
  return true;
}

async function sendCommand(command: string) {
  if (!activeDraftId.value || sending.value) return;
  const configId = await chatInputRef.value?.prepareConfig();
  assertCurrentAccount(accountRevision);
  await sendDraftParts(
    [{ type: "plain", text: command }],
    activeDraftId.value,
    configId,
  );
}

async function stopDraft() {
  const threadId = activeDraftId.value;
  const state = threadId ? states.get(threadId) : undefined;
  const abort = state?.abort;
  abort?.abort();
  try {
    if (threadId) await chatApi.stopThread(threadId);
  } catch (error) {
    console.error("Failed to stop draft:", error);
  } finally {
    if (state && state.abort === abort) state.sending = false;
  }
}

defineExpose({ sendPrompt, stopDraft });

function fillLatest() {
  if (!latestAssistantPrompt.value) return;
  emit("fill", latestAssistantPrompt.value);
}

async function copyLatest() {
  if (!latestAssistantPrompt.value || !navigator.clipboard) return;
  try {
    await navigator.clipboard.writeText(latestAssistantPrompt.value);
    copied.value = true;
    window.setTimeout(() => {
      copied.value = false;
    }, 1500);
  } catch (error) {
    console.error("Failed to copy draft result:", error);
  }
}

function onWindowKeydown(event: KeyboardEvent) {
  if (
    event.key !== "Enter" ||
    !event.altKey ||
    event.ctrlKey ||
    event.metaKey ||
    event.isComposing
  ) {
    return;
  }
  if (!latestAssistantPrompt.value) return;
  event.preventDefault();
  event.stopPropagation();
  fillLatest();
}

const {
  stagedFiles,
  failedUploadViews,
  activeUploadViews,
  retryFailedUpload,
  discardFailedUpload,
  cancelActiveUpload,
  stagedImagesUrl,
  stagedAudioUrl,
  stagedNonImageFiles,
  processAndUploadFile,
  removeImage,
  removeAudio,
  removeFile,
  clearStaged,
} = useMediaHandling();
const {
  isRecording,
  startRecording: startRecorder,
  stopRecording: stopRecorder,
} = useRecording();

async function startRecording() {
  try {
    await startRecorder();
  } catch (error) {
    console.error("Failed to start recording:", error);
    toast.error(tm("voice.error"));
  }
}

async function stopRecording() {
  try {
    const audioFile = await stopRecorder();
    const uploaded = await processAndUploadFile(audioFile);
    if (!uploaded) toast.error(tm("voice.error"));
  } catch (error) {
    console.error("Failed to stop recording:", error);
    toast.error(tm("voice.error"));
  }
}

function clearAccountDrafts() {
  for (const state of states.values()) {
    state.abort?.abort();
    state.generation += 1;
  }
  states.clear();
  drafts.value = [];
  activeDraftId.value = "";
  draft.value = "";
  clearStaged();
}

watch(
  () => props.sessionId,
  (sessionId, previous) => {
    if (sessionId && sessionId !== previous) void initialize();
  },
  { immediate: true },
);
watch(accountSessionRevision, () => {
  clearAccountDrafts();
  void initialize();
});

onMounted(() => {
  window.addEventListener("keydown", onWindowKeydown, true);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onWindowKeydown, true);
  clearAccountDrafts();
});
</script>

<style scoped>
.draft-view {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  width: 100%;
  color: rgb(var(--v-theme-on-surface));
}

.draft-view__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  width: var(--chat-content-width, 80%);
  max-width: var(--chat-content-max-width, 960px);
  margin: 0 auto;
  padding: 16px 0 10px;
}

.draft-view__picker,
.draft-view__controls {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.draft-view__label {
  font-size: 13px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.draft-view__select {
  min-width: 180px;
  max-width: min(360px, 46vw);
  padding: 5px 28px 5px 10px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.16);
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  color: inherit;
  font: inherit;
}

.draft-view__action,
.draft-view__fill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 8px;
  padding: 5px 10px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 12px;
  cursor: pointer;
}

.draft-view__action:hover:not(:disabled),
.draft-view__fill:hover {
  border-color: rgba(var(--v-theme-primary), 0.55);
  color: rgb(var(--v-theme-primary));
}

.draft-view__action:disabled {
  opacity: 0.45;
  cursor: default;
}

.draft-view__state {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 1 1 auto;
  min-height: 160px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.draft-view__state--error {
  color: rgb(var(--v-theme-error));
}

.draft-view__messages {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 0 12px;
  scrollbar-gutter: stable;
}

.draft-view__messages-shell {
  width: var(--chat-content-width, 80%);
  max-width: var(--chat-content-max-width, 960px);
  margin: 0 auto;
}

.draft-view__empty {
  padding: 56px 16px;
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.55);
  font-size: 13px;
}

.draft-view__result-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  width: var(--chat-content-width, 80%);
  max-width: var(--chat-content-max-width, 960px);
  margin: 0 auto;
  padding: 0 0 8px;
}

.draft-view__fill {
  border-color: rgba(var(--v-theme-primary), 0.4);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.draft-view__fill kbd {
  border: 1px solid currentColor;
  border-radius: 4px;
  padding: 0 4px;
  font-size: 10px;
  line-height: 16px;
  opacity: 0.75;
}

.draft-view__composer {
  flex: 0 0 auto;
  padding: 0 0 12px;
}

.draft-view__composer :deep(.input-area) {
  border-top: 0;
}

/* Floating prompt-draft window: sits above the still-visible chat page. */
.draft-view {
  position: fixed;
  top: 72px;
  right: 24px;
  z-index: 1400;
  width: min(520px, calc(100vw - 48px));
  max-height: min(72vh, 640px);
  min-height: 180px;
  border: 1px solid rgba(var(--v-theme-primary), 0.45);
  border-top: 3px solid rgb(var(--v-theme-primary));
  border-radius: 16px;
  background: var(--chat-page-bg, rgb(var(--v-theme-surface)));
  box-shadow:
    0 20px 56px rgba(18, 27, 48, 0.22),
    0 0 0 4px rgba(var(--v-theme-primary), 0.08);
  overflow: hidden;
}

.draft-view__titlebar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 0 0 auto;
  padding: 10px 14px 2px;
}

.draft-view__window-title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: rgb(var(--v-theme-primary));
  font-size: 13px;
  font-weight: 800;
}

.draft-view__window-badge {
  padding: 2px 7px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-size: 10px;
  font-weight: 700;
}

.draft-view__window-close {
  display: inline-grid;
  place-items: center;
  width: 26px;
  height: 26px;
  margin-left: auto;
  padding: 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.6);
  cursor: pointer;
}

.draft-view__window-close:hover {
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgb(var(--v-theme-on-surface));
}

.draft-view .draft-view__header {
  width: 100%;
  max-width: none;
  margin: 0;
  padding: 4px 14px 8px;
  gap: 8px;
  align-items: center;
}

.draft-view .draft-view__picker {
  flex: 1 1 260px;
  min-width: 0;
  flex-wrap: nowrap;
  gap: 5px;
}

.draft-view .draft-view__label {
  display: none;
}

.draft-view .draft-view__select {
  flex: 1 1 auto;
  min-width: 0;
  max-width: none;
}

.draft-view .draft-view__controls {
  flex: 0 0 auto;
  gap: 5px;
}

.draft-view .draft-view__messages {
  padding: 2px 14px 8px;
}

.draft-view .draft-view__messages-shell {
  width: 100%;
  max-width: none;
}

.draft-view .draft-view__result-actions {
  width: 100%;
  max-width: none;
  padding: 0 14px 10px;
}

/* The shared main composer is the only visible input for draft mode. */
.draft-view__composer {
  display: none;
}

@media (max-width: 760px) {
  .draft-view {
    top: 64px;
    right: 12px;
    width: calc(100vw - 24px);
    max-height: 68vh;
  }
}
</style>
