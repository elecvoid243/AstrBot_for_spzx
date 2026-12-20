<template>
  <section class="ptc">
    <button type="button" :aria-expanded="expanded" @click="emit('update:expanded', !expanded)">
      <span class="purpose">{{ toolCall.args?.description?.trim?.() || "run_code" }}</span>
      <span class="status" :data-state="status">{{ tm("ptc." + status) }}</span>
      <span class="time">{{ duration }}</span>
      <v-icon size="18">{{ expanded ? "mdi-chevron-down" : "mdi-chevron-right" }}</v-icon>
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
      <strong>JavaScript</strong>
      <pre>{{ toolCall.args?.code }}</pre>
      <details v-for="(call, index) in trace.subcalls" :key="call.id">
        <summary>
          <span class="time">#{{ index + 1 }}</span>
          {{ call.name }}
          <span class="status" :data-state="call.status">{{ tm("ptc." + call.status) }}</span>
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
      <template v-if="toolCall.finished_ts || output || error || loading">
        <strong>{{ tm("ptc.output") }}</strong>
        <pre>{{ loading ? "…" : error || output }}</pre>
      </template>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from "vue";
import ToolCallImage from "./ToolCallImage.vue";
import DiffPreview from "./DiffPreview.vue";
import FileChangeCard from "./FileChangeCard.vue";
import { collectProgramChanges } from "@/utils/fileChangeTool";
import { useModuleI18n } from "@/i18n/composables";
import type { PtcTrace } from "@/composables/ptcTrace";

const { tm } = useModuleI18n("features/chat");
const emit = defineEmits<{ "update:expanded": [expanded: boolean] }>();
const props = defineProps<{
  toolCall: Record<string, any>;
  expanded: boolean;
  active: boolean;
  inert: boolean;
  isDark?: boolean;
  duration: string;
  output?: string;
  loading: boolean;
  error?: string;
}>();

const trace = computed(() => props.toolCall.ptc as PtcTrace);
const changes = computed(() => collectProgramChanges(trace.value));
const status = computed(() => {
  if (props.toolCall.status === "interrupted") return "interrupted";
  if (trace.value.status !== "running") return trace.value.status;
  if (props.toolCall.finished_ts) return "failed";
  return props.active ? "running" : "interrupted";
});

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
.ptc {
  margin: 6px 0;
  font-size: 13px;
  line-height: 1.6;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.13);
  border-radius: 10px;
  color: rgba(var(--v-theme-on-surface), 0.85);
  overflow-wrap: anywhere;
}
button {
  display: grid;
  width: 100%;
  grid-template-columns: minmax(0, 1fr) auto auto auto;
  align-items: center;
  gap: 5px 10px;
  padding: 10px 14px;
  text-align: left;
  color: inherit;
}
button, summary { cursor: pointer; }
.purpose { font-size: 14px; font-weight: 600; }
.counts {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  grid-column: 1 / -1;
}
.time, .counts { opacity: 0.72; font-variant-numeric: tabular-nums; }
.status { font-size: 12px; margin-left: 4px; }
[data-state="completed"] { color: rgb(var(--v-theme-success)); }
[data-state="running"] { color: rgb(var(--v-theme-primary)); }
[data-state="failed"], [data-state="uncertain"] { color: rgb(var(--v-theme-error)); }
.details { padding: 0 14px 6px; }
strong { display: block; margin: 8px 0 4px; font-weight: 500; }
details { border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1); }
summary { padding: 7px 0; }
pre {
  background: rgba(var(--v-theme-on-surface), 0.045);
  border-radius: 6px;
  white-space: pre-wrap;
  max-height: 22rem;
  overflow: auto;
  padding: 10px;
  font: 12px/1.55 monospace;
  margin: 0 0 8px;
}
</style>
