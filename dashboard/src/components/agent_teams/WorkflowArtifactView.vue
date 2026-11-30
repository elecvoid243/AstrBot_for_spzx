<template>
  <div class="artifact-reader">
    <div class="artifact-toolbar">
      <slot name="versions" />
      <nav v-if="sections && !raw" class="artifact-tabs" :aria-label="tm('artifactReader.views')">
        <v-btn variant="text" :aria-pressed="visibleView === 'result'" @click="view = 'result'">{{ tm("artifactReader.result") }}</v-btn>
        <v-btn v-if="files?.length" variant="text" :aria-pressed="visibleView === 'files'" @click="view = 'files'">
          {{ tm("artifactReader.files") }} <span class="artifact-file-count">{{ files.length }}</span>
        </v-btn>
        <v-btn v-if="versions?.length" variant="text" :aria-pressed="visibleView === 'history'" @click="view = 'history'">{{ tm("artifactReader.history") }}</v-btn>
      </nav>
      <v-btn
        variant="text"
        prepend-icon="mdi-code-json"
        class="artifact-source-toggle"
        :disabled="content === undefined"
        :aria-pressed="raw"
        data-testid="artifact-toggle-raw"
        @click="raw = !raw"
      >{{ tm(raw ? "artifactReader.readingView" : "artifactReader.raw") }}</v-btn>
    </div>
    <v-progress-linear v-if="loading" indeterminate :aria-label="tm('artifactReader.loading')" />
    <p v-else-if="content === undefined" class="artifact-content">{{ tm("v2.noResult") }}</p>
    <pre v-else-if="raw" class="artifact-raw" data-testid="artifact-raw" :aria-label="tm('artifactReader.raw')">{{ JSON.stringify(content, null, 2) }}</pre>
    <div v-show="!loading && content !== undefined && !raw && visibleView === 'result'" class="artifact-content" :data-testid="contentTestId">
      <h4 v-if="title" class="artifact-title">{{ title }}</h4>
      <MarkdownView v-if="summary && /[\n`*#\[\]<>]/.test(summary)" :source="summary" />
      <p v-else-if="summary" class="artifact-summary">{{ summary }}</p>
      <WorkflowResultFields v-if="fields !== null && fields !== undefined" :value="fields" />
      <p v-else-if="!title && !summary && !files?.length" class="text-medium-emphasis">{{ tm("artifactReader.emptyValue") }}</p>
    </div>
    <div v-if="files?.length" v-show="!raw && (!sections || visibleView === 'files')" class="artifact-content">
      <ul class="artifact-files">
        <li v-for="file in files" :key="file.file_id">
          <v-icon icon="mdi-file-outline" size="20" aria-hidden="true" />
          <span class="artifact-filename">{{ file.filename ?? file.file_id }}</span>
          <div class="d-flex flex-wrap ga-1">
            <v-btn variant="text" size="small" :aria-label="`${tm('v2.previewFile')} · ${file.filename ?? file.file_id}`" @click="emit('file', file.file_id, false)">
              {{ tm("v2.previewFile") }}<span v-if="!sections"> · {{ file.filename ?? file.file_id }}</span>
            </v-btn>
            <v-btn v-if="canDownload" variant="tonal" size="small" :aria-label="`${tm('v2.downloadFile')} · ${file.filename ?? file.file_id}`" @click="emit('file', file.file_id, true)">
              {{ tm("v2.downloadFile") }}<span v-if="!sections"> · {{ file.filename ?? file.file_id }}</span>
            </v-btn>
          </div>
        </li>
      </ul>
      <slot name="file-preview" />
    </div>
    <ul v-if="versions?.length" v-show="!raw && visibleView === 'history'" class="artifact-content artifact-history">
      <li v-for="item in versions" :key="item">
        <strong>v{{ item }}</strong>
        <span v-if="item === version" class="text-medium-emphasis">{{ tm("artifactReader.currentVersion") }}</span>
        <v-btn v-else variant="text" @click="view = 'result'; emit('select-version', item)">{{ tm("artifactReader.openVersion", { version: item }) }}</v-btn>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import MarkdownView from "@/components/shared/MarkdownView.vue";
import { useModuleI18n } from "@/i18n/composables";
import WorkflowResultFields from "./WorkflowResultFields.vue";

const props = defineProps<{
  content: unknown;
  files?: { file_id: string; filename?: string }[];
  versions?: number[];
  version?: number;
  sections?: boolean;
  canDownload?: boolean;
  loading?: boolean;
  contentTestId?: string;
}>();
const emit = defineEmits<{
  file: [fileId: string, download: boolean];
  "select-version": [version: number];
}>();
const { tm } = useModuleI18n("features/agent-teams");
const raw = ref(false);
const view = ref<"result" | "files" | "history">("result");
const visibleView = computed(() => (
  (view.value === "files" && !props.files?.length) ||
  (view.value === "history" && !props.versions?.length)
    ? "result"
    : view.value
));
const record = computed(() => props.content && typeof props.content === "object" && !Array.isArray(props.content)
  ? props.content as Record<string, unknown>
  : null);
const title = computed(() => typeof record.value?.title === "string" ? record.value.title : "");
const primaryKey = computed(() => ["text", "summary", "description"].find((key) => {
  const value = record.value?.[key];
  return typeof value === "string" && value.trim();
}));
const summary = computed(() => typeof props.content === "string" ? props.content : (
  primaryKey.value ? record.value?.[primaryKey.value] as string : ""
));
const fields = computed(() => {
  if (!record.value) return summary.value ? null : props.content;
  const remaining = Object.entries(record.value).filter(([key]) =>
    key !== primaryKey.value && (key !== "title" || !title.value) &&
    (key !== "files" || !props.files?.length));
  return remaining.length || (!title.value && !summary.value && !props.files?.length)
    ? Object.fromEntries(remaining)
    : null;
});
</script>

<style scoped>
.artifact-reader { min-width: 0; container-type: inline-size; }
.artifact-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
  border-bottom: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
}
.artifact-tabs { display: flex; flex-wrap: wrap; gap: 2px; }
.artifact-tabs :deep(.v-btn) { border-bottom: 2px solid transparent; border-radius: 4px 4px 0 0; padding-inline: 8px; }
.artifact-tabs :deep(.v-btn[aria-pressed="true"]) { border-color: var(--at-accent, rgb(var(--v-theme-primary))); color: var(--at-accent, rgb(var(--v-theme-primary))); }
.artifact-source-toggle { margin-inline-start: auto; }
.artifact-file-count { margin-inline-start: 6px; opacity: 0.75; }
.artifact-content { display: grid; gap: 12px; padding-block: 16px; min-width: 0; }
.artifact-title { font-size: 1.2rem; font-weight: 650; line-height: 1.4; overflow-wrap: anywhere; }
.artifact-summary { white-space: pre-wrap; overflow-wrap: anywhere; }
.artifact-raw {
  margin: 16px 0;
  padding: 14px;
  border: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
  border-radius: 8px;
  background: var(--at-paper, rgba(var(--v-theme-on-surface), 0.04));
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 0.875rem;
  line-height: 1.55;
}
.artifact-files, .artifact-history { list-style: none; padding-inline: 0; margin: 0; }
.artifact-files li, .artifact-history li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 9px 0;
  border-bottom: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
}
.artifact-files li > div, .artifact-history li > :last-child { margin-inline-start: auto; }
.artifact-filename { overflow-wrap: anywhere; min-width: 0; }
</style>
