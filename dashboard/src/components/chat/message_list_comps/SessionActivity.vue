<template>
  <div
    v-if="!rowsOnly || showRows || rowsOnlySummaryVisible"
    class="session-activity"
    :class="{
      'activity-compact': !expanded && (!multiple || !showRows),
      'activity-rows-only': rowsOnly,
    }"
  >
    <component
      :is="expanded || !multiple || rowsOnly ? 'div' : 'button'"
      v-if="
        (!rowsOnly && (multiple || !rows.length || (expanded && detail?.wait))) ||
        rowsOnlySummaryVisible
      "
      class="activity-summary"
      :class="{ 'activity-toggle': !rowsOnly && !expanded && multiple }"
      :type="!rowsOnly && !expanded && multiple ? 'button' : undefined"
      :aria-expanded="!rowsOnly && !expanded && multiple ? showRows : undefined"
      @click="!rowsOnly && !expanded && multiple && emit('toggle', !showRows)"
    >
      <span class="activity-heading" :data-state="heading">
        <component
          :is="icons[heading] ?? Layers"
          :size="15"
          aria-hidden="true"
        />
        {{
          tm(`delivery.${heading}`, { count: detail?.count ?? tasks.length })
        }}
      </span>
      <span
        v-if="rows.length && heading !== 'collaborationDone'"
        class="activity-count"
      >
        <span
          v-if="showRows && tasks.length > 1 && tasks.length <= 8"
          class="activity-meter"
          aria-hidden="true"
        >
          <span
            v-for="n in tasks.length"
            :key="n"
            :class="{ filled: n <= finishedCount }"
          />
        </span>
        {{ waitSummary }}
      </span>
      <ChevronDown
        v-if="!expanded && multiple"
        class="activity-chevron"
        :size="14"
        aria-hidden="true"
      />
    </component>
    <template v-if="showRows">
      <div
        v-for="(row, index) in rows"
        :key="row.target || index"
        class="activity-row"
      >
        <div class="activity-identity">
          <component
            :is="row.remote ? Cloud : MessageSquareText"
            :size="15"
            aria-hidden="true"
          />
          <div class="activity-labels">
            <button
              v-if="row.destination"
              type="button"
              class="activity-target"
              :title="row.destination.name"
              @click="row.destination.open()"
            >
              <span>{{ row.destination.name }}</span>
              <ArrowUpRight :size="13" aria-hidden="true" />
            </button>
            <span v-else class="activity-target">{{
              row.fallback || tm("delivery.target", { index: index + 1 })
            }}</span>
            <span v-if="expanded || row.remote" class="activity-location">
              {{ tm(row.remote ? "delivery.remote" : "delivery.local") }}
              {{ row.destination?.connection }}
            </span>
            <span v-if="row.items.length > 1" class="activity-location">
              {{ tm("delivery.assignments", { count: row.items.length }) }}
            </span>
            <span
              v-if="
                expanded &&
                row.destination &&
                Number.isSafeInteger(row.position)
              "
              class="activity-location"
            >
              {{ tm("delivery.history", { id: row.position! }) }}
            </span>
          </div>
        </div>
        <div class="activity-states">
          <span
            v-if="!expanded && !multiple && turn.waitingForMessage"
            class="activity-location"
          >
            {{ tm("delivery.waitingMessage") }}
          </span>
          <span
            v-else-if="!expanded && !multiple && turn.reason === 'timeout'"
            class="activity-location"
          >
            {{ tm("delivery.timeout") }}
          </span>
          <template v-for="(item, i) in row.items" :key="i">
            <span class="activity-status" :data-state="item.status">
              <component
                :is="icons[item.status] ?? CircleDot"
                :size="13"
                aria-hidden="true"
              />
              {{ tm(`delivery.${item.label}`) }}
            </span>
            <span
              v-if="item.blocked"
              class="activity-status"
              data-state="waiting_for_user"
            >
              <MessageCircleQuestionMark :size="13" aria-hidden="true" />
              {{ tm("delivery.waiting_for_user") }}
            </span>
          </template>
        </div>
      </div>
    </template>
    <div v-if="expanded && !rowsOnly" class="activity-note">
      {{ tm("delivery.snapshotHint") }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, inject, type Component } from "vue";
import {
  ArrowUpRight,
  ChevronDown,
  CircleAlert,
  CircleCheck,
  CircleDashed,
  CircleDot,
  CircleMinus,
  CircleX,
  Clock3,
  Cloud,
  Layers,
  MessageCircleQuestionMark,
  MessageSquareText,
} from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import type { ToolCall } from "@/composables/useMessages";
import {
  latestDeliveries,
  progressLabel,
  sessionActivity,
  sessionDestinations,
  sessionTurn,
  sessionTurnNeedsAttention,
  terminal,
} from "../sessionActivity";

const props = withDefaults(
  defineProps<{
    tools: ToolCall[];
    inert?: boolean;
    expanded?: boolean;
    open?: boolean | null;
    /** Render only the per-session rows; the parent owns the summary toggle. */
    rowsOnly?: boolean;
  }>(),
  { open: null, rowsOnly: false },
);
const emit = defineEmits<{ toggle: [value: boolean] }>();
const destinations = inject(sessionDestinations, null);
const { tm } = useModuleI18n("features/chat");
const updates = inject(latestDeliveries, null);
const detail = computed(() =>
  props.expanded && !props.rowsOnly ? sessionActivity(props.tools[0]) : null,
);
const turn = computed(() => {
  if (detail.value)
    return {
      groups: detail.value.rows.map((row) => [row]),
      reason: detail.value.reason,
      waitingForMessage: false,
    };
  return sessionTurn(props.tools, props.inert ? undefined : updates?.value);
});
const icons: Record<string, Component> = {
  collaborationDone: CircleCheck,
  failure: CircleX,
  waitingMessage: Clock3,
  attention: CircleAlert,
  waiting_for_user: MessageCircleQuestionMark,
  completed: CircleCheck,
  failed: CircleX,
  rejected: CircleX,
  cancelled: CircleMinus,
  unknown: CircleAlert,
  timeout: Clock3,
  queued: Clock3,
  waiting: CircleDashed,
  running: CircleDashed,
};
const tasks = computed(() => turn.value.groups.flat());
const multiple = computed(() => tasks.value.length > 1);
const finishedCount = computed(
  () =>
    tasks.value.filter((row) =>
      row.sessionOnly ? row.status === "idle" : terminal.has(row.status),
    ).length,
);
const waitSummary = computed(() => {
  const sessions = tasks.value.filter((row) => row.sessionOnly).length;
  const label =
    sessions === 0
      ? "finished"
      : sessions === tasks.value.length
      ? "idleSessions"
      : "endedOrIdle";
  return tm(`delivery.${label}`, {
    count: finishedCount.value,
    total: tasks.value.length,
  });
});
const heading = computed(() => {
  const { reason, waitingForMessage } = turn.value;
  if (detail.value && !detail.value.wait) return reason;
  if (!props.expanded) {
    if (reason === "timeout" && showRows.value) return "timeout";
    if (
      tasks.value.some(
        (row) =>
          row.blocked ||
          ["waiting_for_user", "unknown", "unavailable"].includes(row.status),
      )
    )
      return "attention";
    if (tasks.value.some((row) => ["failed", "rejected"].includes(row.status)))
      return "failure";
    if (tasks.value.some((row) => row.status === "cancelled"))
      return "cancelled";
    if (waitingForMessage) return "waitingMessage";
    if (
      !showRows.value &&
      tasks.value.every((row) => row.status === "completed")
    )
      return "collaborationDone";
    if (
      tasks.value.length &&
      (!reason || ["all", "any", "snapshot", "attention"].includes(reason))
    )
      return "collaboration";
  }
  return reason || "unknown";
});
const showRows = computed(() => {
  if (props.expanded || !multiple.value) return true;
  if (props.open != null) return props.open;
  return sessionTurnNeedsAttention(turn.value);
});
const rows = computed(() =>
  turn.value.groups.map((items) => {
    const { target, position } = items[0];
    const remote = target.startsWith("remote:");
    const visible =
      !props.inert && items.every((row) => row.status !== "unavailable");
    const destination = visible ? destinations?.value.get(target) : undefined;
    const localId = /^local:([a-zA-Z0-9_-]{1,255})$/.exec(target)?.[1];
    return {
      target,
      position,
      remote,
      destination,
      fallback: visible && !destinations && !remote ? localId : "",
      items: items.map((row) => ({ ...row, label: progressLabel(row) })),
    };
  }),
);

// In rows-only mode the parent supplies the toggle pill. Keep the status
// line for non-default states (waiting, attention, timeout snapshots) so a
// collapsed panel still flags abnormal or pending work; hide the plain
// "completed" heading because the pill already carries the count.
const rowsOnlySummaryVisible = computed(() => {
  if (!props.rowsOnly) return false;
  if (!(multiple.value || !rows.value.length)) return false;
  return heading.value !== "collaborationDone";
});
</script>

<style scoped>
.session-activity {
  --muted: rgba(var(--v-theme-on-surface), 0.62);
  --line: rgba(var(--v-theme-on-surface), 0.09);
  --blue: #176ca6;
  --green: #117450;
  --amber: #965400;
  --red: #b3343b;
  container-type: inline-size;
  width: min(100%, 560px);
  margin: 4px 0 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 14px;
  background: rgb(var(--v-theme-surface));
  box-shadow: 0 2px 5px rgba(25, 43, 66, 0.035);
  color: rgb(var(--v-theme-primaryText));
  font-size: 13px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}
.v-theme--PurpleThemeDark .session-activity {
  --blue: #8acbff;
  --green: #73dcb1;
  --amber: #ffca75;
  --red: #ff979e;
}
.activity-summary,
.activity-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px 12px;
  padding: 10px 16px;
}
.activity-summary {
  flex-wrap: wrap;
  font-weight: 600;
}
.session-activity:not(.activity-compact) .activity-summary {
  border-radius: 13px 13px 0 0;
  background: rgba(var(--v-theme-on-surface), 0.028);
  padding-block: 12px;
}
.activity-toggle {
  width: 100%;
  flex-wrap: nowrap;
  color: inherit;
  text-align: start;
  cursor: pointer;
}
.activity-toggle:is(:hover, :focus-visible) {
  color: var(--blue);
}
.activity-chevron {
  color: var(--muted);
}
.activity-toggle[aria-expanded="true"] .activity-chevron {
  transform: rotate(180deg);
}
.activity-heading,
.activity-count,
.activity-identity,
.activity-labels,
.activity-target,
.activity-states,
.activity-status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.activity-heading {
  gap: 8px;
  font-size: 14px;
}
.activity-heading svg {
  color: var(--tone, var(--muted));
}
.activity-count {
  margin-inline-start: auto;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  font-weight: 500;
  color: var(--muted);
  gap: 9px;
}
.activity-meter {
  display: flex;
  gap: 3px;
  width: 72px;
}
.activity-meter span {
  flex: 1;
  height: 5px;
  border-radius: 3px;
  background: rgba(var(--v-theme-on-surface), 0.12);
}
.activity-meter .filled {
  background: rgb(var(--v-theme-primary));
}
.activity-summary + .activity-row {
  border-top: 1px solid var(--line);
  padding-top: 12px;
}
.activity-row + .activity-row {
  padding-top: 4px;
}
.activity-row:last-child {
  padding-bottom: 12px;
}
.activity-identity {
  gap: 10px;
  color: rgb(var(--v-theme-primary));
}
.session-activity svg {
  flex: none;
}
.activity-labels {
  flex-wrap: wrap;
  gap: 2px 12px;
}
.activity-location,
.activity-note {
  color: var(--muted);
  font-size: 12px;
}
.activity-note {
  border-top: 1px solid var(--line);
  padding: 9px 16px;
}
.activity-target {
  max-width: 100%;
  gap: 3px;
  color: rgb(var(--v-theme-primaryText));
  text-align: start;
  font-size: 14px;
  font-weight: 500;
  border-radius: 4px;
}
.activity-target span {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}
.activity-target svg {
  color: var(--muted);
}
button.activity-target:is(:hover, :focus-visible),
button.activity-target:is(:hover, :focus-visible) svg {
  color: var(--blue);
}
button.activity-target:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 3px;
}
.activity-states {
  flex: none;
  max-width: 52%;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
}
.activity-status {
  padding: 4px 9px;
  gap: 5px;
  border-radius: 20px;
  color: var(--tone, var(--muted));
  background: color-mix(in srgb, currentColor 9%, transparent);
  font-size: 12px;
  font-weight: 500;
}
[data-state="completed"],
[data-state="collaborationDone"] {
  --tone: var(--green);
}
[data-state="running"],
[data-state="waiting"] {
  --tone: var(--blue);
}
[data-state="failed"],
[data-state="failure"],
[data-state="rejected"] {
  --tone: var(--red);
}
[data-state="attention"],
[data-state="waiting_for_user"],
[data-state="timeout"],
[data-state="unknown"] {
  --tone: var(--amber);
}
.activity-compact {
  width: 100%;
  background: transparent;
  box-shadow: none;
  border: none;
  color: var(--muted);
  margin: 0 0 6px;
}
.activity-compact .activity-summary,
.activity-compact .activity-row {
  width: fit-content;
  max-width: 100%;
  justify-content: flex-start;
  gap: 8px;
  padding: 4px 0;
  min-height: 32px;
}
.activity-compact .activity-heading,
.activity-compact .activity-target {
  font-size: 13px;
  font-weight: 500;
}
.activity-compact .activity-count {
  margin: 0;
}
.activity-compact .activity-status {
  padding: 2px 7px;
}
.session-activity.activity-rows-only {
  width: 100%;
  margin: 0 0 10px;
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  color: inherit;
}
.activity-rows-only .activity-row {
  width: 100%;
  padding: 7px 0;
  justify-content: flex-start;
  gap: 6px 12px;
}
.activity-rows-only .activity-row + .activity-row {
  border-top: 1px solid var(--line);
  padding-top: 7px;
}
.activity-rows-only .activity-row:last-child {
  padding-bottom: 7px;
}
.activity-rows-only .activity-states {
  margin-inline-start: auto;
  max-width: 60%;
}
.session-activity.activity-rows-only .activity-summary {
  width: 100%;
  padding: 4px 0;
  border-radius: 0;
  background: transparent;
}
.activity-rows-only .activity-heading {
  font-size: 13px;
}
@container (max-width: 380px) {
  .activity-row,
  .activity-summary,
  .activity-note {
    padding-inline: 12px;
    column-gap: 8px;
  }
  .activity-labels {
    align-items: flex-start;
    flex-direction: column;
  }
  .activity-identity > svg {
    display: none;
  }
  .activity-states {
    max-width: 58%;
  }
  .activity-status {
    padding-inline: 7px;
  }
  .activity-meter {
    display: none;
  }
}
</style>
