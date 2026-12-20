<template>
  <div class="tool-call-card" :class="{ expanded: isExpanded, 'session-call': session, ptc: toolCall.ptc }">
    <button
      class="tool-call-header"
      type="button"
      :aria-expanded="isExpanded"
      @click="toggleExpanded"
    >
      <template v-if="session">
        <component :is="session.icon" :size="15" class="tool-call-icon" aria-hidden="true" />
        <span class="tool-call-title" :title="session.title">{{ session.title }}</span>
        <span class="session-call-state">{{ session.label }}</span>
      </template>
      <template v-else-if="toolCall.ptc">
        <CodeXml :size="16" class="tool-call-icon" aria-hidden="true" />
        <span class="tool-call-title">
          <span>{{ programLabel[0] }}</span><strong>run_code</strong><span>{{ programLabel[1] }}</span>
        </span>
        <span class="program-status" :data-state="programStatus">
          <LoaderCircle v-if="programStatus === 'running'" :size="13" aria-hidden="true" />
          {{ tm("ptc." + programStatus) }}
        </span>
      </template>
      <template v-else>
        <v-icon size="16" class="tool-call-icon">{{ toolCallIcon }}</v-icon>
        <span class="tool-call-title">
          {{
            imageAttachmentIds.length
              ? tm("actions.toolCallViewedImage")
              : tm("actions.toolCallUsed", { name: displayToolName })
          }}
        </span>
        <span v-if="isExtraCallTool" class="tool-call-extra-badge">
          {{ tm("toolDiscovery.badge") }}
        </span>
      </template>
      <span v-if="!session || toolCall.finished_ts || isRunning" class="tool-call-duration">{{ toolCallDuration }}</span>
      <v-icon
        size="22"
        class="tool-call-expand-icon"
        :class="{ expanded: isExpanded }"
      >
        mdi-chevron-right
      </v-icon>
    </button>

    <PtcTraceCard
      v-if="toolCall.ptc"
      v-model:expanded="isExpanded"
      :tool-call="toolCall"
      :inert="inert"
      :status="programStatus"
      :is-dark="isDark"
      :output="resolvedResult || toolCall.result || resultPreview"
      :loading="resultLoading"
      :error="resultError"
    />
    <SessionActivity
      v-else-if="session && isExpanded"
      :tools="[sessionTool]"
      :inert="inert"
      expanded
    />
    <div v-else-if="imageAttachmentIds.length" class="tool-call-images">
      <ToolCallImage
        v-for="id in imageAttachmentIds"
        :key="id"
        :attachment-id="id"
        :filename="imageFilename"
        :inert="inert"
      />
    </div>

    <div
      v-else-if="!session && !isExpanded && collapsedResultPreview"
      class="tool-call-result-preview"
    >
      {{ collapsedResultPreview }}
    </div>

    <div v-if="isExpanded && !toolCall.ptc && !sessionTools.has(toolCall.name)" class="tool-call-details">
      <div v-if="toolCall.id" class="tool-call-detail-row">
        <span class="detail-label">ID:</span>
        <code class="detail-value">
          {{ toolCall.id }}
        </code>
      </div>

      <div v-if="extraCallTarget" class="tool-call-detail-row">
        <span class="detail-label">{{ tm("toolDiscovery.tool") }}:</span>
        <div class="extra-tool-identity">
          <v-icon size="16" class="extra-tool-identity-icon">mdi-puzzle-outline</v-icon>
          <div class="extra-tool-identity-main">
            <div class="extra-tool-identity-line">
              <span class="extra-tool-identity-name">{{ extraCallTarget.name }}</span>
              <span class="extra-tool-source">{{ extraCallSourceLabel }}</span>
            </div>
            <CopyableText
              :value="extraCallTarget.toolId"
              mode="code"
              class="extra-tool-identity-id"
            />
          </div>
        </div>
      </div>

      <!-- ── Args: key-value table ──────────────────────────── -->
      <div v-if="argEntries.length" class="tool-call-detail-row">
        <span class="detail-label">Args:</span>
        <div class="args-table">
          <div
            v-for="(entry, i) in displayedArgEntries"
            :key="i"
            class="args-row"
            :class="{ clickable: entry.long }"
            @click="entry.long && toggleArgExpand(i)"
          >
            <span class="args-key">{{ entry.icon }}{{ entry.key }}</span>
            <span v-if="entry.chips?.length" class="args-value args-chips">
              <span v-for="chip in entry.chips" :key="chip" class="args-chip">{{ chip }}</span>
            </span>
            <CopyableText
              v-else

              :value="entry.raw"

              :display-value="entry.display"

              mode="code"

              class="args-value"

              :show-icon="entry.long"

            />

            <span v-if="entry.long && !expandedArgs[i]" class="args-expand-hint">…</span>

          </div>
          <div
            v-if="argEntries.length > maxVisibleArgs"
            class="args-row args-more"
            @click="showAllArgs = !showAllArgs"
          >
            <span class="args-key"></span>
            <span class="args-value args-more-text">
              {{
                showAllArgs
                  ? "Show fewer"
                  : `+${argEntries.length - maxVisibleArgs} more`
              }}
            </span>
          </div>
        </div>
      </div>

      <!-- ── Result ────────────────────────────────────────── -->
      <div v-if="resultLoading" class="tool-call-detail-row tool-result-status">
        Loading…
      </div>
      <div
        v-else-if="resultError"
        class="tool-call-detail-row tool-result-status tool-result-error"
      >
        {{ resultError }}
      </div>
      <!-- apply_patch: one DiffPreview per file so every block carries its path -->
      <div v-else-if="applyPatchFiles.length" class="tool-call-detail-row">
        <span class="detail-label">Result:</span>
        <div class="apply-patch-result">
          <div v-if="applyPatchSummary" class="apply-patch-summary">
            {{ applyPatchSummary }}
          </div>
          <template v-for="file in applyPatchFiles" :key="file.filePath">
            <DiffPreview
              v-if="file.diff"
              :content="file.diff"
              :file-path="file.renamedFrom
                ? `${file.renamedFrom} -> ${file.filePath}`
                : file.filePath"
              :summary="''"
              :is-dark="isDark"
              :max-lines="25"
              :commentable="!inert"
              :collapsible="true"
            />
            <div
              v-else
              class="apply-patch-file-row"
              :class="{
                'apply-patch-file-row--remove': file.kind === 'remove',
              }"
            >
              <v-icon size="14">mdi-delete-outline</v-icon>
              <span class="apply-patch-file-path">{{ file.filePath }}</span>
              <span v-if="file.renamedFrom" class="apply-patch-file-note">
                {{ tm("fileChange.renamedFrom", { path: file.renamedFrom }) }}
              </span>
            </div>
          </template>
        </div>
      </div>

      <div
        v-else-if="isEditTool && editToolDiff"
        class="tool-call-detail-row"
      >
        <span class="detail-label">Result:</span>
        <DiffPreview
          :content="editToolDiff"
          :file-path="editToolFilePath"
          :summary="editToolSummary"
          :is-dark="isDark"
          :max-lines="25"
          :commentable="!inert"
          :collapsible="false"
        />
        <div v-if="editToolNotice" class="edit-tool-notice">{{ editToolNotice }}</div>
      </div>

      <div
        v-else-if="hasResult"
        class="tool-call-detail-row"
      >
        <span class="detail-label">Result:</span>
        <ToolResultView
          :tool-name="toolCall.name ?? ''"
          :result="displayResult"
          :tool-args="toolCall.args"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, inject, onUnmounted, reactive, ref, watch } from "vue";
import { Send, Clock3, BookOpen, MessageSquarePlus, List, Inbox, CodeXml, LoaderCircle } from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import { fetchWithAuth } from "@/api/http";
import { chatApi } from "@/api/v1";
import {
  parseFileEditResult,
  parseApplyPatchArgs,
  parseApplyPatchDisplay,
  parseApplyPatchResult,
  APPLY_PATCH_TOOL_NAME,
} from "@/utils/fileChangeTool";
import { findSystemNoticeIndex } from "@/utils/systemNotice";
import { parseExtraToolId } from "@/utils/extraTool";
import DiffPreview from "./DiffPreview.vue";
import PtcTraceCard from "./PtcTraceCard.vue";
import ToolResultView from "./ToolResultView.vue";
import SessionActivity from "./SessionActivity.vue";
import { progressLabel, sessionActivity, sessionDestinations, sessionTools, withoutFollowUps } from "../sessionActivity";
import ToolCallImage from "./ToolCallImage.vue";
import CopyableText from "./__shared__/CopyableText.vue";
import { SPCODE_ICONS } from "./spcode_tools/icons";
import {
  getVivadoIcon,
  VIVADO_TOOL_TITLES,
} from "./spcode_tools/vivado/vivadoIcons";
import {
  SHELL_SESSION_TOOL_NAME,
  getShellSessionActionIcon,
} from "./shell_session_tools/icons";

const props = defineProps({
  toolCall: {
    type: Object,
    required: true,
  },
  isDark: {
    type: Boolean,
    default: false,
  },
  messageId: {
    type: [String, Number],
    default: null,
  },
  initialExpanded: {
    type: Boolean,
    default: false,
  },
  isActive: {
    type: Boolean,
    default: false,
  },
  inert: {
    type: Boolean,
    default: false,
  },
});

const { tm } = useModuleI18n("features/chat");
const programLabel = computed(() =>
  tm("actions.toolCallUsed", { name: "run_code" }).split("run_code"),
);
const programStatus = computed(() => {
  if (props.toolCall.status === "interrupted") return "interrupted";
  const status = props.toolCall.ptc?.status;
  if (status !== "running") return status;
  if (props.toolCall.finished_ts) return "failed";
  return props.isActive ? "running" : "interrupted";
});
const isExpanded = ref(props.initialExpanded);
const resolvedResult = ref("");
const destinations = inject(sessionDestinations, null);
const sessionTool = computed(() =>
  resolvedResult.value ? { ...props.toolCall, result: resolvedResult.value } : props.toolCall,
);
const session = computed(() => {
  const name = props.toolCall.name;
  if (!sessionTools.has(name)) return null;
  const { rows, reason, wait, count } = sessionActivity(sessionTool.value);
  const row = rows[0];
  const destination = !props.inert && row && row.status !== "unavailable"
    ? destinations?.value.get(row.target)
    : null;
  const title = tm(`delivery.actions.${name}`, { count: rows.length });
  const icons = {
    send_chat_message: Send,
    create_chat_session: MessageSquarePlus,
    read_chat_session: BookOpen,
    wait_for_chat_sessions: Clock3,
    list_chat_sessions: List,
    wait_for_chat_message: Inbox,
  };
  const state = wait || !row ? reason : row.blocked ? "waiting_for_user" : progressLabel(row);
  return {
    icon: icons[name],
    title: !wait && destination ? `${title} · ${destination.name}` : title,
    label: tm(`delivery.${state}`, { count }),
  };
});
const resultLoading = ref(false);
const resultError = ref("");
// Ticket 05: large tool results arrive as an out-of-band reference instead of
// an inline `result`, so the card shows a preview and fetches on expand.
const resultRef = computed(() => {
  const ref = props.toolCall.result_ref;
  return ref && typeof ref === "object" ? ref : null;
});
const resultPreview = computed(() => withoutFollowUps(String(props.toolCall.result_preview || "")));
const displayResult = computed(
  () => withoutFollowUps(resolvedResult.value || String(props.toolCall.result ?? "")),
);
const hasResult = computed(
  () =>
    Boolean(props.toolCall.result) ||
    Boolean(resultRef.value) ||
    Boolean(resolvedResult.value),
);
// ── 工具发现（extra_tools） ─────────────────────────────────────
const isExtraSearchTool = computed(
  () => String(props.toolCall.name || "") === "search_extra_tools",
);
const isExtraCallTool = computed(
  () => String(props.toolCall.name || "") === "call_extra_tool",
);
const extraCallTarget = computed(() =>
  isExtraCallTool.value
    ? parseExtraToolId(props.toolCall.args?.tool_id)
    : null,
);
const extraCallArgs = computed(() => {
  const args = props.toolCall.args?.arguments;
  return args && typeof args === "object" && !Array.isArray(args)
    ? args
    : null;
});
const extraCallSourceLabel = computed(() => {
  const target = extraCallTarget.value;
  if (!target) return "";
  if (target.kind === "mcp") {
    return tm("toolDiscovery.sourceMcp", {
      name: target.sourceName || "MCP",
    });
  }
  if (target.kind === "plugin") {
    return tm("toolDiscovery.sourcePlugin", {
      name: target.sourceName || "plugin",
    });
  }
  return tm("toolDiscovery.sourceUnknown");
});
const extraResultSummary = computed(() => {
  if (!isExtraSearchTool.value && !isExtraCallTool.value) return "";
  let text = displayResult.value.trim();
  const noticeIndex = findSystemNoticeIndex(text);
  if (noticeIndex >= 0) text = text.slice(0, noticeIndex).trim();
  if (isExtraSearchTool.value) {
    try {
      const data = JSON.parse(text);
      if (Array.isArray(data?.tools)) {
        const names = data.tools
          .map((item) =>
            item && typeof item === "object"
              ? String(item.name ?? "")
              : "",
          )
          .filter(Boolean);
        if (!names.length) return tm("toolDiscovery.noMatches");
        const shown = names.slice(0, 3).join(", ");
        return tm("toolDiscovery.foundSummary", {
          count: names.length,
          names: names.length > 3 ? `${shown}…` : shown,
        });
      }
    } catch {
      // Not JSON (error text or truncated preview): fall through.
    }
    if (/no matching extra tools/i.test(text)) {
      return tm("toolDiscovery.noMatches");
    }
    return "";
  }
  const firstLine =
    text
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean) || "";
  const name = extraCallTarget.value?.name || "call_extra_tool";
  return firstLine ? `${name} · ${firstLine}` : name;
});
const collapsedResultPreview = computed(() => {
  if (extraResultSummary.value) return extraResultSummary.value;
  const text = resultPreview.value.trim();
  return text.length > 240 ? `${text.slice(0, 240)}…` : text;
});
const currentTime = ref(Date.now() / 1000);
let timer = null;
const isRunning = computed(
  () =>
    props.isActive &&
    !props.toolCall.finished_ts &&
    ((props.toolCall.result === undefined && !props.toolCall.result_ref) ||
      props.toolCall.status === "running") &&
    props.toolCall.status !== "interrupted",
);

const elapsedTime = computed(() => {
  if (props.toolCall.finished_ts) return "";
  const startTime = Number(props.toolCall.ts);
  if (!Number.isFinite(startTime) || startTime <= 0) return "";
  return formatDuration(currentTime.value - startTime);
});

const imageAttachmentIds = computed(() => {
  const ids = props.toolCall.image_attachment_ids;
  if (props.toolCall.name !== "astrbot_file_read_tool" || !Array.isArray(ids)) {
    return [];
  }
  return ids.filter((id) => typeof id === "string" && id);
});
const imageFilename = computed(() => {
  const path = props.toolCall.args?.path;
  return typeof path === "string" ? path.split(/[\\/]/).pop() || "" : "";
});

// ── Icons ─────────────────────────────────────────────────────

const toolCallIcon = computed(() => {
  const name = String(props.toolCall.name || "");
  if (imageAttachmentIds.value.length) return "mdi-image-outline";
  if (name === "astrbot_file_read_tool") return "mdi-file-document-outline";
  if (name === "astrbot_file_write_tool") return "mdi-content-save-outline";
  if (name === "astrbot_file_edit_tool") return "mdi-file-document-edit-outline";
  if (name === APPLY_PATCH_TOOL_NAME) return "mdi-file-document-multiple-outline";
  if (name === "astrbot_grep_tool") return "mdi-magnify";
  if (name === "search_extra_tools") return "mdi-magnify";
  if (name === "call_extra_tool") return "mdi-puzzle-outline";
  if (name === "astrbot_execute_shell") return "mdi-console-line";
  // 2026-08-11 shell_session: action-aware icon (poll/write/list/…)
  if (name === SHELL_SESSION_TOOL_NAME) {
    return getShellSessionActionIcon(props.toolCall.args?.action);
  }
  if (name === "astrbot_execute_python" || name === "astrbot_execute_ipython") return "mdi-language-python";
  if (name === "astrbot_inta_shell_start") return "mdi-play-circle-outline";
  if (name === "astrbot_inta_shell_send") return "mdi-keyboard-outline";
  if (name === "astrbot_inta_shell_read") return "mdi-eye-outline";
  if (name === "astrbot_inta_shell_stop") return "mdi-stop-circle-outline";
  if (name === "astrbot_inta_shell_list") return "mdi-format-list-bulleted";
  if (name === "astrbot_upload_file") return "mdi-upload-outline";
  if (name === "astrbot_download_file") return "mdi-download-outline";
  if (name.includes("web_search") || name.includes("tavily")) return "mdi-web";
  if (SPCODE_ICONS[name]) return SPCODE_ICONS[name];
  if (name?.startsWith("mcp_vivado__")) return getVivadoIcon(name);
  return "mdi-wrench";
});

const displayToolName = computed(() => {
  const name = String(props.toolCall.name || "");
  if (name?.startsWith("mcp_vivado__") && VIVADO_TOOL_TITLES[name]) {
    return VIVADO_TOOL_TITLES[name];
  }
  if (name === "call_extra_tool" && extraCallTarget.value) {
    return extraCallTarget.value.name;
  }
  return name || "tool";
});

// ── Args display ──────────────────────────────────────────────

const maxVisibleArgs = 5;
const showAllArgs = ref(false);
const expandedArgs = reactive({});

const isApplyPatchTool = computed(
  () => String(props.toolCall.name || "") === APPLY_PATCH_TOOL_NAME,
);

const applyPatchSummary = computed(() => {
  if (!isApplyPatchTool.value) return "";
  return parseApplyPatchDisplay(displayResult.value)?.summary ?? "";
});

const applyPatchFiles = computed(() => {
  if (!isApplyPatchTool.value) return [];
  return parseApplyPatchResult(displayResult.value);
});

const argEntries = computed(() => {
  const args = props.toolCall.args;
  if (!args || typeof args !== "object") return [];
  // call_extra_tool: show the wrapped business arguments as normal rows
  // instead of one JSON blob (tool_id is rendered in the TOOL row).
  const source =
    isExtraCallTool.value && extraCallTarget.value && extraCallArgs.value
      ? extraCallArgs.value
      : args;
  return Object.entries(source).map(([key, value], index) => {
    const raw =
      value == null
        ? "—"
        : typeof value === "object"
          ? JSON.stringify(value)
          : String(value);
    const patchSections =
      isApplyPatchTool.value && key === "patch"
        ? parseApplyPatchArgs(args).length
        : 0;
    const long = patchSections === 0 && raw.length > 60;
    const isExpanded = !!expandedArgs[index];
    const chips =
      isExtraSearchTool.value && key === "query" && typeof value === "string"
        ? value.split(/\s+/).filter(Boolean)
        : undefined;
    return {
      key,
      raw,
      long,
      icon: argIcon(key),
      display: patchSections
        ? tm("fileChange.patchFiles", { count: patchSections })
        : long && !isExpanded
          ? raw.slice(0, 60)
          : raw,
      chips,
    };
  });
});

const displayedArgEntries = computed(() => {
  const entries = argEntries.value;
  if (showAllArgs.value) return entries;
  return entries.slice(0, maxVisibleArgs);
});

function argIcon(key) {
  const k = key.toLowerCase();
  if (k.includes("path") || k === "file" || k.includes("dir")) return "📁 ";
  if (k.includes("content") || k === "old" || k === "new" || k === "text") return "📝 ";
  if (k.includes("pattern") || k.includes("query") || k.includes("search")) return "🔍 ";
  if (k.includes("command") || k.includes("cmd")) return "⚡ ";
  if (k.includes("code") || k.includes("python")) return "🐍 ";
  if (k.includes("replace_all")) return "🔄 ";
  if (k.includes("offset") || k.includes("limit") || k.includes("result_limit")) return "#⃣ ";
  return "";
}

function toggleArgExpand(index) {
  expandedArgs[index] = !expandedArgs[index];
}

// ── file_edit_tool diff rendering ─────────────────────────────

const isEditTool = computed(
  () => props.toolCall.name === "astrbot_file_edit_tool",
);

// 2026-08-11 file-change visibility: parsing delegated to the shared
// parseFileEditResult (utils/fileChangeTool.ts) so FileChangeCard can
// reuse it. The [SYSTEM NOTICE] suffix handling (cleanResult vs notice)
// lives there too, using findSystemNoticeIndex() to avoid stripping
// notice-like text inside the edited file's diff content.
const editToolParsed = computed(() =>
  isEditTool.value
    ? parseFileEditResult(displayResult.value)
    : null,
);

const editToolNotice = computed(() => editToolParsed.value?.notice ?? null);

const editToolDiff = computed(() => editToolParsed.value?.diff ?? "");

const editToolFilePath = computed(() => editToolParsed.value?.filePath ?? "");

const editToolSummary = computed(() => editToolParsed.value?.summary ?? "");

// ── Duration ──────────────────────────────────────────────────

const toolCallDuration = computed(() => {
  if (props.toolCall.ptc?.finished_ts) {
    return formatDuration(Number(props.toolCall.ptc.finished_ts) - Number(props.toolCall.ts));
  }
  if (props.toolCall.status === "interrupted" && !props.toolCall.ptc) return tm("toolStatus.interrupted");
  if (!props.toolCall.finished_ts && !isRunning.value) {
    if (props.toolCall.ptc) return "";
    return tm(
      props.toolCall.result === undefined && !props.toolCall.result_ref
        ? "toolStatus.interrupted"
        : "toolStatus.done",
    );
  }
  const startTime = Number(props.toolCall.ts);
  if (!Number.isFinite(startTime) || startTime <= 0) return "";
  if (props.toolCall.finished_ts) {
    return formatDuration(Number(props.toolCall.finished_ts) - startTime);
  }
  return elapsedTime.value;
});

const formatDuration = (seconds) => {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 1) {
    return `${Math.round(seconds * 1000)}ms`;
  } else if (seconds < 60) {
    return `${seconds.toFixed(1)}s`;
  } else {
    const minutes = Math.floor(seconds / 60);
    const secs = Math.round(seconds % 60);
    return `${minutes}m ${secs}s`;
  }
};

const loadFullResult = async () => {
  const ref = resultRef.value;
  if (!ref?.run_id || !ref?.tool_call_id) return;
  if (resolvedResult.value || resultLoading.value) return;
  resultLoading.value = true;
  resultError.value = "";
  try {
    let response = await fetchWithAuth(
      chatApi.runToolResultUrl(String(ref.run_id), String(ref.tool_call_id)),
    );
    let body = await response.json().catch(() => null);
    // The run may be gone (history reload); fall back to the persisted message.
    if ((!response.ok || body?.status === "error") && props.messageId != null) {
      response = await fetchWithAuth(
        chatApi.messageToolResultUrl(props.messageId, String(ref.tool_call_id)),
      );
      body = await response.json().catch(() => null);
    }
    if (!response.ok || body?.status === "error") {
      throw new Error(body?.message || `Load failed (${response.status})`);
    }
    const result = body?.data?.result;
    resolvedResult.value =
      typeof result === "string" ? result : JSON.stringify(result ?? "");
  } catch (error) {
    resultError.value = String(error?.message || error);
  } finally {
    resultLoading.value = false;
  }
};

watch(
  isExpanded,
  (expanded) => {
    if (expanded && !props.inert) void loadFullResult();
  },
  { immediate: true },
);

const toggleExpanded = () => {
  isExpanded.value = !isExpanded.value;
};

const updateTime = () => {
  currentTime.value = Date.now() / 1000;
};

watch(
  isRunning,
  (running) => {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
    if (running) {
      updateTime();
      timer = setInterval(updateTime, 100);
    }
  },
  { immediate: true },
);

onUnmounted(() => {
  if (timer) {
    clearInterval(timer);
  }
});
</script>

<style scoped>
.tool-call-card {
  margin: 6px 0;
  max-width: 100%;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: inherit;
  line-height: inherit;
}

.tool-call-card.expanded {
  width: 100%;
}

.tool-call-header {
  max-width: 100%;
  border: 0;
  padding: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  user-select: none;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font: inherit;
  text-align: left;
}

.tool-call-header:hover {
  color: rgba(var(--v-theme-on-surface), 0.88);
}

.ptc {
  container-type: inline-size;
}

.ptc .tool-call-header {
  display: flex;
  align-items: center;
  line-height: 22px;
}

.ptc .tool-call-title,
.ptc .program-status,
.ptc .tool-call-duration {
  display: inline-flex;
  align-items: center;
  line-height: inherit;
  white-space: nowrap;
}

.ptc .tool-call-title span { white-space: pre; }

.ptc .tool-call-title strong {
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.86);
}

.ptc .program-status,
.ptc .tool-call-duration {
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}

.ptc .tool-call-duration { font-size: 13px; }

.program-status {
  gap: 4px;
}

.program-status[data-state="completed"] { --state-color: var(--v-theme-success); }
.program-status[data-state="running"] { --state-color: var(--v-theme-primary); }
.program-status[data-state="failed"] { --state-color: var(--v-theme-error); }
.program-status[data-state] {
  color: color-mix(in srgb, rgb(var(--state-color, var(--v-theme-on-surface))) 72%, rgb(var(--v-theme-on-surface)));
}

@media (prefers-reduced-motion: no-preference) {
  .program-status svg { animation: ptc-spin 1.5s linear infinite; }
}

@keyframes ptc-spin {
  to { transform: rotate(360deg); }
}

@container (max-width: 330px) {
  .ptc .tool-call-header { gap: 5px; }
  .ptc .tool-call-title span { display: none; }
}

.session-call {
  margin: 0;
}
.session-call .tool-call-header {
  width: 100%;
  min-height: 30px;
  gap: 6px;
  font-size: 13px;
}
.session-call .tool-call-icon {
  flex-shrink: 0;
}
.session-call .tool-call-title {
  margin-inline-end: auto;
}
.session-call-state {
  flex-shrink: 0;
  max-width: 45%;
  font-size: 12px;
  overflow-wrap: anywhere;
}

.tool-call-expand-icon {
  color: currentcolor;
  transition: transform 0.2s ease;
  flex-shrink: 0;
}

.tool-call-expand-icon.expanded {
  transform: rotate(90deg);
}

.tool-call-icon {
  color: currentcolor;
  flex-shrink: 0;
}

.tool-call-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tool-call-duration {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.48);
}

.tool-call-extra-badge {
  flex-shrink: 0;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1.5;
}

.tool-call-details {
  margin-top: 8px;
  padding-left: 26px;
  animation: fadeIn 0.2s ease-in-out;
}

.tool-call-result-preview {
  margin: 4px 0 0 24px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  line-height: 1.5;
  color: rgba(var(--v-theme-on-surface), 0.5);
}

.tool-call-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 4px 0 0 24px;
}

.tool-result-status {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.tool-result-error {
  color: rgb(var(--v-theme-error));
}

.edit-tool-notice {
  margin-top: 6px;
  padding: 4px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.03);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  line-height: 1.55;
  color: rgba(var(--v-theme-on-surface), 0.55);
  white-space: pre-wrap;
  word-break: break-word;
}

.tool-call-detail-row {
  display: flex;
  flex-direction: column;
  margin-bottom: 8px;
}

.tool-call-detail-row:last-child {
  margin-bottom: 0;
}

.detail-label {
  font-size: 11px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.55);
  text-transform: uppercase;
  margin-bottom: 4px;
}

.detail-value {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.8);
  word-break: break-all;
}

.extra-tool-identity {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 5px 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 5px;
}

.extra-tool-identity-icon {
  color: rgba(var(--v-theme-on-surface), 0.55);
  margin-top: 1px;
  flex-shrink: 0;
}

.extra-tool-identity-main {
  min-width: 0;
  flex: 1;
}

.extra-tool-identity-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.extra-tool-identity-name {
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.84);
}

.extra-tool-source {
  flex: none;
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.055);
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.extra-tool-identity-id {
  margin-top: 1px;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.42);
  max-width: 100%;
}

/* ── apply_patch result: per-file diff blocks ────────────────── */

.apply-patch-result {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

/* DiffPreview ships with `margin: 4px 0`; the stack gap already separates
   the blocks, so drop it to keep the tool card compact. */
.apply-patch-result :deep(.diff-preview) {
  margin: 0;
}

.apply-patch-summary {
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.apply-patch-file-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.75);
}

.apply-patch-file-path {
  min-width: 0;
  overflow-wrap: anywhere;
}

/* Delete rows mirror the red tone used by FileChangeCard removals. */
.apply-patch-file-row--remove {
  border-color: rgba(207, 34, 46, 0.35);
  background: rgba(207, 34, 46, 0.07);
  color: rgb(207, 34, 46);
}

.apply-patch-file-row--remove .apply-patch-file-note {
  color: rgba(207, 34, 46, 0.7);
}

.apply-patch-file-note {
  color: rgba(var(--v-theme-on-surface), 0.5);
}

/* ── Args table ─────────────────────────────────────────────── */

.args-table {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 4px;
  overflow: visible;
}

.args-row {
  display: flex;
  align-items: baseline;
  padding: 3px 8px;
  font-size: 11.5px;
  line-height: 1.55;
}

.args-row + .args-row {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.05);
}

.args-row.clickable {
  cursor: pointer;
}

.args-row.clickable:hover {
  background: rgba(var(--v-theme-on-surface), 0.03);
}

.args-key {
  flex-shrink: 0;
  width: 110px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.5);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding-right: 8px;
}

.args-value {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.8);
  white-space: pre-wrap;
  word-break: break-all;
  min-width: 0;
}

.args-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.args-chip {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 6px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.025);
  font-size: 10.5px;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.args-expand-hint {
  color: rgba(var(--v-theme-on-surface), 0.35);
  font-style: italic;
  margin-left: 4px;
}

.args-more {
  cursor: pointer;
  background: rgba(var(--v-theme-on-surface), 0.02);
}

.args-more:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.args-more-text {
  color: rgba(var(--v-theme-on-surface), 0.45) !important;
  font-style: italic;
}

/* ── Legacy detail rows ─────────────────────────────────────── */

.detail-json {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  white-space: pre-wrap;
  max-height: 200px;
  overflow-y: auto;
  margin: 0;
}

.animate-fade-in {
  animation: fadeIn 0.2s ease-in-out;
}

@keyframes fadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}
</style>
