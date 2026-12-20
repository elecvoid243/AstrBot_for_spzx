<template>
  <button
    v-if="description || counts.size"
    type="button"
    class="program-summary"
    :aria-expanded="expanded"
    @click="emit('update:expanded', !expanded)"
  >
    <span v-if="description" class="purpose">{{ description }}</span>
    <span v-for="call in trace.subcalls.filter(item => item.approval)" :key="call.id">
      <bdi dir="ltr">run_code {{ call.id.slice(0, 8) }} · #{{ call.id.split(":")[1] }}</bdi>
      {{ tm("fileApproval." + call.approval) }}
    </span>
    <span v-if="counts.size" class="counts">
      <span v-for="[kind, count] in counts" :key="kind">{{ tm("ptc." + kind) }} × {{ count }}</span>
    </span>
  </button>

  <FileChangeCard
    v-for="change in changes"
    :key="change.callId"
    :entry="change"
    :is-dark="isDark"
    :read-only="inert"
  />

  <div v-if="expanded" class="details">
    <div class="sections" role="group" aria-label="run_code">
      <button
        v-for="tab in tabs"
        :key="tab"
        type="button"
        :data-tab="tab"
        :aria-pressed="selected === tab"
        @click="selection = tab"
      >
        {{ tab === "code" ? "JavaScript" : tm("ptc." + tab) }}
        <span v-if="tab === 'subcalls'">{{ trace.subcalls.length }}</span>
      </button>
    </div>

    <div v-if="selected === 'output'">
      <pre :class="{ error: error || status === 'failed' }">{{ outputText }}</pre>
      <div v-if="allCompletedBeforeFailure" class="retained">
        <CircleCheck :size="14" aria-hidden="true" />
        {{ tm("ptc.completedBeforeFailure", { count: trace.subcalls.length }) }}
      </div>
    </div>
    <template v-else-if="selected === 'code'">
      <div
        v-if="highlightedCode"
        class="code-highlight"
        v-html="highlightedCode"
      ></div>
      <pre v-else>{{ toolCall.args?.code }}</pre>
    </template>
    <dl v-else-if="selected === 'arguments'" class="args">
      <template v-if="toolCall.id"><dt>ID</dt><dd>{{ toolCall.id }}</dd></template>
      <template v-for="[key, value] in parameters" :key="key">
        <dt>{{ key }}</dt><dd>{{ value }}</dd>
      </template>
    </dl>
    <template v-else>
      <div v-if="!trace.subcalls.length" class="empty">{{ tm("ptc.noSubcalls") }}</div>
      <details v-for="(call, index) in trace.subcalls" :key="call.id">
        <summary>
          <span class="index">#{{ index + 1 }}</span>
          <span class="name">{{ call.name }}</span>
          <span class="status" :data-state="call.status">{{ tm("ptc." + call.status) }}</span>
          <ChevronRight :size="14" aria-hidden="true" />
        </summary>
        <strong>{{ tm("ptc.arguments") }}</strong>
        <pre>{{ JSON.stringify(call.args, null, 2) }}</pre>
        <template v-if="call.result !== undefined">
          <strong>{{ tm("ptc.result") }}</strong>
          <pre>{{ call.result }}</pre>
        </template>
        <template v-if="call.file_diff?.mode === 'preview'">
          <DiffPreview
            v-for="file in call.file_diff.files"
            :key="file.path"
            :content="file.diff"
            :file-path="file.move_to || file.path"
            :is-dark="isDark"
            :commentable="false"
          />
        </template>
        <template v-for="i in call.image_indices" :key="i">
          <ToolCallImage
            v-if="toolCall.image_attachment_ids?.[i]"
            :attachment-id="toolCall.image_attachment_ids[i]"
            :filename="call.name"
            :inert="inert"
          />
        </template>
      </details>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ChevronRight, CircleCheck } from "@lucide/vue";
import ToolCallImage from "./ToolCallImage.vue";
import DiffPreview from "./DiffPreview.vue";
import FileChangeCard from "./FileChangeCard.vue";
import { collectProgramChanges } from "@/utils/fileChangeTool";
import { getShikiHighlighter, renderShikiCode } from "@/utils/shiki";
import { useModuleI18n } from "@/i18n/composables";
import type { PtcTrace } from "@/composables/ptcTrace";

const { tm } = useModuleI18n("features/chat");
const emit = defineEmits<{ "update:expanded": [expanded: boolean] }>();
const props = defineProps<{
  toolCall: Record<string, any>;
  expanded: boolean;
  status: string;
  inert: boolean;
  isDark?: boolean;
  output?: string;
  loading: boolean;
  error?: string;
}>();

const trace = computed(() => props.toolCall.ptc as PtcTrace);
const changes = computed(() => collectProgramChanges(trace.value));
const description = computed(() => props.toolCall.args?.description?.trim?.() || "");
const parameters = computed(() =>
  Object.entries(props.toolCall.args ?? {}).filter(([key]) => key !== "code"),
);
const tabs = ["output", "subcalls", "code", "arguments"] as const;
const selection = ref<(typeof tabs)[number]>();
// Surface a failure immediately unless the reader has already picked a section.
const selected = computed(() => {
  if (selection.value) return selection.value;
  if (props.status === "failed" || props.status === "interrupted" || props.error) return "output";
  return trace.value.subcalls.length || props.status === "running" ? "subcalls" : "output";
});
const outputText = computed(() => {
  if (props.loading) return "…";
  return props.error || props.output ||
    tm(props.status === "running" ? "ptc.pendingOutput" : "ptc.noOutput");
});
const allCompletedBeforeFailure = computed(() =>
  props.status === "failed" && trace.value.subcalls.length > 0 &&
  trace.value.subcalls.every(call => call.status === "completed"),
);

const codeSource = computed(() => String(props.toolCall.args?.code ?? ""));
const highlightedCode = ref("");
let shikiHighlighter: unknown = null;
let highlightToken = 0;

watch(
  [codeSource, () => props.isDark],
  async () => {
    const code = codeSource.value;
    if (!code) {
      highlightedCode.value = "";
      return;
    }
    const token = ++highlightToken;
    if (!shikiHighlighter) shikiHighlighter = await getShikiHighlighter();
    if (token !== highlightToken) return;
    highlightedCode.value = renderShikiCode(
      shikiHighlighter,
      code,
      "javascript",
      props.isDark ? "dark" : "light",
    );
  },
  { immediate: true },
);

const kinds: Record<string, string> = {
  astrbot_file_read_tool: "read",
  astrbot_grep_tool: "grep",
  astrbot_execute_shell: "shell",
  astrbot_shell_session: "shell",
  astrbot_execute_python: "python",
  astrbot_execute_ipython: "python",
  astrbot_file_edit_tool: "write",
  astrbot_file_write_tool: "write",
  astrbot_apply_patch: "write",
  astrbot_file_remove: "write",
  astrbot_upload_file: "transfer",
  astrbot_download_file: "transfer",
};

const counts = computed(() => {
  const totals = new Map<string, number>();
  for (const call of trace.value.subcalls) {
    const kind = ["queued", "not_started"].includes(call.status)
      ? call.status
      : kinds[call.name] ?? "other";
    totals.set(kind, (totals.get(kind) ?? 0) + 1);
  }
  return totals;
});
</script>

<style scoped>
.program-summary, .details {
  margin-left: 24px;
  overflow-wrap: anywhere;
  font-size: 13px;
  line-height: 1.6;
}
.program-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 6px;
  max-width: calc(100% - 24px);
  text-align: left;
  margin-top: 2px;
  color: inherit;
}
.purpose { color: rgba(var(--v-theme-on-surface), 0.78); }
.program-summary:hover .purpose { color: rgb(var(--v-theme-primary)); }
.counts {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 0 6px;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.6);
}
.counts span { white-space: nowrap; }
.counts span + span::before, .purpose + .counts::before { content: "·"; }
.counts span + span::before { margin-right: 6px; }
.details { margin-top: 7px; }
.sections {
  display: flex;
  flex-wrap: wrap;
  gap: 0 14px;
  margin-bottom: 9px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}
.sections button {
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  padding: 3px 0 6px;
  font-size: 12px;
  color: inherit;
}
.sections button:hover, .sections button[aria-pressed="true"] {
  color: rgb(var(--v-theme-primary));
}
.sections button[aria-pressed="true"] { border-color: currentColor; font-weight: 600; }
.retained, summary {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}
.retained svg { color: rgb(var(--v-theme-success)); }
summary { cursor: pointer; padding: 5px 0; }
summary::-webkit-details-marker { display: none; }
summary:hover { color: rgb(var(--v-theme-primary)); }
svg, .status, .index { flex-shrink: 0; }
details[open] summary svg { transform: rotate(90deg); }
.index { opacity: 0.72; font-variant-numeric: tabular-nums; }
[data-state="completed"] { color: rgb(var(--v-theme-success)); }
[data-state="running"] { color: rgb(var(--v-theme-primary)); }
[data-state="failed"], [data-state="uncertain"] { color: rgb(var(--v-theme-error)); }
strong { display: block; font-size: 11.5px; margin: 5px 0; }
.args {
  margin: 0;
  display: grid;
  grid-template-columns: auto 1fr;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 4px;
}
.args > * { margin: 0; padding: 3px 8px; font: 12px/1.6 monospace; }
.args > :nth-child(n+3) { border-top: 1px solid rgba(var(--v-theme-on-surface), 0.06); }
dd { color: rgb(var(--v-theme-on-surface)); }
pre {
  background: rgba(var(--v-theme-on-surface), 0.045);
  color: rgba(var(--v-theme-on-surface), 0.84);
  border-radius: 5px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 22rem;
  overflow: auto;
  padding: 7px 9px;
  font: 12px/1.6 monospace;
  margin: 0 0 8px;
}
pre.error {
  color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), 0.07);
}
.code-highlight {
  margin: 0 0 8px;
  max-height: 22rem;
  overflow: auto;
  border-radius: 5px;
  background: rgba(var(--v-theme-on-surface), 0.045);
}
.code-highlight :deep(pre) {
  margin: 0;
  padding: 7px 9px;
  background: transparent !important;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: 12px/1.6 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  tab-size: 2;
}
.code-highlight :deep(pre code) {
  font: inherit;
  white-space: inherit;
}
@container (max-width: 330px) {
  .details { margin-left: 8px; }
  .sections { gap: 0 9px; }
}
</style>
