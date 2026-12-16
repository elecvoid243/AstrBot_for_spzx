<template>
  <div class="session-activity" :class="{ 'activity-wait': activity.wait }">
    <div v-if="activity.wait" class="activity-summary">
      <span class="activity-heading" :data-state="reason">
        <component
          :is="icons[reason] ?? Layers"
          :size="17"
          aria-hidden="true"
        />
        {{ tm(`delivery.${reason}`) }}
      </span>
      <span v-if="rows.length" class="activity-count">
        <span v-if="rows.length > 1" class="activity-meter" aria-hidden="true">
          <span
            v-for="n in rows.length"
            :key="n"
            :class="{ filled: n <= finishedCount }"
          />
        </span>
        {{ waitSummary }}
      </span>
    </div>
    <div v-else-if="!rows.length" class="activity-summary">
      {{ tm(`delivery.${activity.reason}`, { count: activity.count }) }}
    </div>
    <div v-for="(row, index) in rows" :key="index" class="activity-row">
      <div class="activity-identity">
        <component
          :is="row.remote ? Cloud : MessageSquareText"
          :size="16"
          aria-hidden="true"
        />
        <div class="activity-labels">
          <button
            v-if="row.destination"
            type="button"
            class="activity-target"
            @click="row.destination.open()"
          >
            {{ row.destination.name }}
            <ArrowUpRight :size="13" aria-hidden="true" />
          </button>
          <span v-else class="activity-target">{{
            row.fallback || tm("delivery.target", { index: index + 1 })
          }}</span>
          <span class="activity-location">
            {{ tm(row.remote ? "delivery.remote" : "delivery.local") }}
            {{ row.destination?.connection }}
          </span>
          <span
            v-if="
              expanded && row.destination && Number.isSafeInteger(row.position)
            "
            class="activity-location"
          >
            {{ tm("delivery.history", { id: row.position! }) }}
          </span>
        </div>
      </div>
      <div class="activity-states">
        <span class="activity-status" :data-state="row.status">
          <component
            :is="icons[row.status] ?? CircleDot"
            :size="14"
            aria-hidden="true"
          />
          {{ tm(`delivery.${row.reason || row.status}`) }}
        </span>
        <span
          v-if="row.blocked"
          class="activity-status"
          data-state="waiting_for_user"
        >
          <MessageCircleQuestionMark :size="14" aria-hidden="true" />
          {{ tm("delivery.waiting_for_user") }}
        </span>
      </div>
    </div>
    <div v-if="expanded" class="activity-note">
      {{ tm("delivery.snapshotHint") }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, inject, type Component } from "vue";
import {
  ArrowUpRight,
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
  sessionActivity,
  sessionDestinations,
  terminal,
} from "../sessionActivity";

const props = defineProps<{
  tool: ToolCall;
  inert?: boolean;
  expanded?: boolean;
}>();
const destinations = inject(sessionDestinations, null);
const { tm } = useModuleI18n("features/chat");
const updates = inject(latestDeliveries, null);
const activity = computed(() => sessionActivity(props.tool));
const icons: Record<string, Component> = {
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
const finishedCount = computed(
  () =>
    activity.value.rows.filter((row) =>
      row.sessionOnly ? row.status === "idle" : terminal.has(row.status),
    ).length,
);
const waitSummary = computed(() => {
  const targets = activity.value.rows;
  const sessions = targets.filter((row) => row.sessionOnly).length;
  const label =
    sessions === 0
      ? "finished"
      : sessions === targets.length
      ? "idleSessions"
      : "endedOrIdle";
  return tm(`delivery.${label}`, {
    count: finishedCount.value,
    total: targets.length,
  });
});
const reason = computed(() =>
  [
    "timeout",
    "attention",
    "snapshot",
    "any",
    "all",
    "user_input",
    "stopped",
    "waiting",
    "unavailable",
  ].includes(activity.value.reason)
    ? activity.value.reason
    : "unknown",
);
const rows = computed(() =>
  activity.value.rows.map((original) => {
    let row = original;
    if (updates && !activity.value.wait && !props.inert) {
      const checked = row.request
        ? updates.value.get(JSON.stringify([row.target, null, row.request])) ??
          row
        : row;
      row = checked.message
        ? updates.value.get(JSON.stringify([row.target, checked.message])) ??
          checked
        : checked;
    }
    const remote = row.target.startsWith("remote:");
    const visible = row.status !== "unavailable" && !props.inert;
    const destination = visible
      ? destinations?.value.get(row.target)
      : undefined;
    const localId = /^local:([a-zA-Z0-9_-]{1,255})$/.exec(row.target)?.[1];
    return {
      ...row,
      remote,
      destination,
      reason:
        row.status === "unavailable" &&
        [
          "remote_unsupported",
          "remote_protocol_error",
          "remote_unavailable",
          "remote_unauthorized",
          "remote_disabled",
          "remote_rejected",
          "remote_offline",
          "remote_timeout",
          "remote_binding_changed",
        ].includes(row.reason || "")
          ? row.reason
          : undefined,
      fallback: visible && !destinations && !remote ? localId : "",
    };
  }),
);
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
.activity-wait .activity-summary {
  border-radius: 13px 13px 0 0;
  background: rgba(var(--v-theme-on-surface), 0.028);
  padding-block: 12px;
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
  gap: 3px;
  color: rgb(var(--v-theme-primaryText));
  text-align: start;
  font-size: 14px;
  font-weight: 500;
  border-radius: 4px;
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
[data-state="completed"] {
  --tone: var(--green);
}
[data-state="running"],
[data-state="waiting"] {
  --tone: var(--blue);
}
[data-state="failed"],
[data-state="rejected"] {
  --tone: var(--red);
}
[data-state="attention"],
[data-state="waiting_for_user"],
[data-state="timeout"],
[data-state="unknown"] {
  --tone: var(--amber);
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
    width: 44px;
  }
}
</style>
