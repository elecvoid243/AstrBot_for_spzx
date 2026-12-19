<template>
  <div
    v-if="stats"
    ref="root"
    class="chat-session-stats"
    :class="{ 'chat-session-stats--open': detailOpen }"
    data-testid="chat-session-stats"
  >
    <div
      class="chat-session-stats__summary"
      data-testid="chat-session-stats-trigger"
      role="button"
      tabindex="0"
      :aria-expanded="detailOpen"
      @click="detailOpen = !detailOpen"
      @keydown.enter.prevent="detailOpen = !detailOpen"
      @keydown.space.prevent="detailOpen = !detailOpen"
      @keydown.esc="detailOpen = false"
    >
      <span class="chat-session-stats__metric">
        <Gauge
          :size="14"
          :stroke-width="1.8"
          class="chat-session-stats__icon"
          aria-hidden="true"
        />
        <span>{{ roundsAndStepsText }}</span>
        <template v-if="throughputText">
          <span class="chat-session-stats__separator" aria-hidden="true"
            >·</span
          >
          <span>{{ throughputText }}</span>
        </template>
      </span>
      <span class="chat-session-stats__metric">
        <Database
          :size="14"
          :stroke-width="1.8"
          class="chat-session-stats__icon"
          aria-hidden="true"
        />
        <span>{{ totalTokensText }}</span>
      </span>
    </div>

    <div
      class="chat-session-stats__card"
      role="region"
      :aria-label="tm('sessionStats.title')"
      data-testid="chat-session-stats-card"
    >
      <div class="chat-session-stats__card-head">
        <span class="chat-session-stats__card-title">
          <Gauge
            :size="14"
            :stroke-width="1.8"
            class="chat-session-stats__icon"
            aria-hidden="true"
          />
          {{ tm("sessionStats.title") }}
        </span>
        <strong>{{ roundsAndStepsText }}</strong>
      </div>
      <div class="chat-session-stats__divider" aria-hidden="true"></div>
      <div class="chat-session-stats__row">
        <span>{{ tm("sessionStats.modelTime") }}</span>
        <span>{{ formatSeconds(stats.modelDuration) }}</span>
      </div>
      <div class="chat-session-stats__row">
        <span>{{ tm("sessionStats.toolTime") }}</span>
        <span>{{ formatSeconds(stats.toolDuration) }}</span>
      </div>
      <div class="chat-session-stats__row">
        <span>{{ tm("sessionStats.averageTtft") }}</span>
        <span>{{
          stats.averageTtft === null ? "—" : formatSeconds(stats.averageTtft)
        }}</span>
      </div>
      <div class="chat-session-stats__row">
        <span>{{ tm("sessionStats.outputSpeed") }}</span>
        <span>{{ throughputText || "—" }}</span>
      </div>
      <div class="chat-session-stats__row">
        <span>{{ tm("sessionStats.totalTokensLabel") }}</span>
        <span>{{ totalTokensText }}</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Database, Gauge } from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import { formatTokenCount } from "@/utils/providerMetadata";
import type { ChatSessionStats } from "@/composables/chatSessionStats";

const props = defineProps<{ stats?: ChatSessionStats | null }>();
const { tm } = useModuleI18n("features/chat");
const root = ref<HTMLElement | null>(null);
const detailOpen = ref(false);

function handleDocumentPointerDown(event: PointerEvent) {
  if (!detailOpen.value || root.value?.contains(event.target as Node)) {
    return;
  }
  detailOpen.value = false;
}

onMounted(() => {
  document.addEventListener("pointerdown", handleDocumentPointerDown);
});

onBeforeUnmount(() => {
  document.removeEventListener("pointerdown", handleDocumentPointerDown);
});

watch(
  () => props.stats,
  (value) => {
    if (!value) {
      detailOpen.value = false;
    }
  },
);

const roundsAndStepsText = computed(() =>
  props.stats
    ? tm("sessionStats.roundsAndSteps", {
        rounds: props.stats.rounds,
        steps: props.stats.steps,
      })
    : "",
);

const throughputText = computed(() =>
  props.stats?.throughput != null
    ? tm("sessionStats.throughput", {
        value: Math.round(props.stats.throughput),
      })
    : "",
);

const totalTokensText = computed(() =>
  props.stats
    ? tm("sessionStats.totalTokens", {
        value: formatTokenCount(props.stats.totalTokens),
      })
    : "",
);

function formatSeconds(seconds: number): string {
  const rounded =
    seconds < 10 ? Math.round(seconds * 10) / 10 : Math.round(seconds);
  if (rounded < 60) {
    return tm("sessionStats.durationSeconds", { value: rounded });
  }
  const minutes = Math.floor(rounded / 60);
  const rest = Math.round(rounded % 60);
  return tm("sessionStats.durationMinutes", { minutes, seconds: rest });
}
</script>

<style scoped>
.chat-session-stats {
  position: relative;
  display: inline-flex;
  justify-content: flex-end;
  color: rgba(var(--v-theme-on-surface), 0.55);
  font-size: 12px;
  line-height: 1.4;
  outline: none;
}

.chat-session-stats__summary {
  display: inline-flex;
  align-items: center;
  gap: 16px;
  padding: 2px 6px;
  border-radius: 6px;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
}

.chat-session-stats--open .chat-session-stats__summary,
.chat-session-stats:hover .chat-session-stats__summary,
.chat-session-stats__summary:focus-visible {
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.chat-session-stats__metric {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}

.chat-session-stats__icon {
  opacity: 0.72;
}

.chat-session-stats__separator {
  margin: 0 1px;
  opacity: 0.55;
}

.chat-session-stats__card {
  position: absolute;
  right: 0;
  bottom: calc(100% + 8px);
  z-index: 30;
  width: 280px;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.18);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transition: opacity 0.12s ease;
}

.chat-session-stats--open .chat-session-stats__card {
  opacity: 1;
  visibility: visible;
  pointer-events: auto;
}

.chat-session-stats__card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-weight: 600;
}

.chat-session-stats__card-title {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.chat-session-stats__divider {
  height: 1px;
  margin: 8px 0;
  background: rgba(var(--v-theme-on-surface), 0.1);
}

.chat-session-stats__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 3px 0;
}

.chat-session-stats__row > :last-child {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

@media (max-width: 760px) {
  .chat-session-stats__summary {
    gap: 10px;
  }
}
</style>
