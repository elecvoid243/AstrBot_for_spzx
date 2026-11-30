<template>
  <template v-if="Array.isArray(value)">
    <ul v-if="value.length" class="result-list">
      <li v-for="(item, index) in value" :key="index">
        <WorkflowResultFields :value="item" />
      </li>
    </ul>
    <span v-else class="text-medium-emphasis">{{ tm("artifactReader.emptyList") }}</span>
  </template>
  <template v-else-if="entries">
    <dl v-if="entries.length" class="result-fields">
      <div v-for="[key, item] in entries" :key="key" :class="{ 'result-collection': Array.isArray(item) }">
        <dt>{{ key.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/[_-]+/g, " ") || tm("artifactReader.unnamedField") }}</dt>
        <dd><WorkflowResultFields :value="item" /></dd>
      </div>
    </dl>
    <span v-else class="text-medium-emphasis">{{ tm("artifactReader.emptyObject") }}</span>
  </template>
  <span v-else-if="typeof value === 'boolean'" class="result-boolean" :class="{ 'text-success': value }">
    {{ tm(value ? "artifactReader.yes" : "artifactReader.no") }}
  </span>
  <span v-else-if="value == null || value === ''" class="text-medium-emphasis">{{ tm("artifactReader.emptyValue") }}</span>
  <span v-else class="result-value" :class="{ 'result-number': typeof value === 'number' }">{{ value }}</span>
</template>

<script setup lang="ts">
import { computed } from "vue";
import { useModuleI18n } from "@/i18n/composables";

const props = defineProps<{ value: unknown }>();
const { tm } = useModuleI18n("features/agent-teams");
const entries = computed(() => props.value && typeof props.value === "object" && !Array.isArray(props.value)
  ? Object.entries(props.value)
  : null);
</script>

<style scoped>
.result-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: start;
  gap: 8px;
  margin: 0;
}
.result-fields > div {
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
  border-radius: 8px;
}
.result-fields > :is(.result-collection, :only-child) { grid-column: 1 / -1; }
.result-fields dt {
  margin-bottom: 4px;
  color: var(--at-muted, rgba(var(--v-theme-on-surface), 0.72));
  font-size: 0.8rem;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.result-fields dd { margin: 0; min-width: 0; }
.result-fields .result-fields { grid-template-columns: 1fr; gap: 0; }
.result-fields .result-fields > div { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; padding: 4px 0; border: 0; }
.result-fields .result-fields > .result-collection { display: block; }
.result-fields .result-fields dt { margin-bottom: 0; }
.result-list { margin: 0; padding-inline-start: 1.25em; }
.result-list > li + li { margin-block-start: 6px; }
.result-value { white-space: pre-wrap; overflow-wrap: anywhere; }
.result-number { font-weight: 650; font-variant-numeric: tabular-nums; }
.result-boolean { font-weight: 600; }
@container (max-width: 420px) {
  .result-fields { grid-template-columns: 1fr; }
}
</style>
