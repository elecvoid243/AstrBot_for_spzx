<template>
  <div class="session-activity">
    <div v-if="activity.wait" class="activity-summary">
      <span>{{ tm(`delivery.${reason}`) }}</span>
      <span v-if="rows.length">{{ waitSummary }}</span>
    </div>
    <div v-else-if="!rows.length" class="activity-summary">
      {{ tm(`delivery.${activity.reason}`, { count: activity.count }) }}
    </div>
    <div v-for="(row, index) in rows" :key="index" class="activity-row">
      <span class="activity-location">
        {{ tm(row.remote ? "delivery.remote" : "delivery.local") }}
        {{ row.destination?.connection }}
      </span>
      <button
        v-if="row.destination"
        type="button"
        class="activity-target"
        @click="row.destination.open()"
      >
        {{ row.destination.name }} ↗
      </button>
      <span v-else class="activity-target">{{
        row.fallback || tm("delivery.target", { index: index + 1 })
      }}</span>
      <span class="activity-status" :data-state="row.status">
        {{ tm(`delivery.${row.reason || row.status}`) }}
      </span>
      <span v-if="row.blocked" class="activity-status" data-state="waiting_for_user">{{
        tm("delivery.waiting_for_user")
      }}</span>
      <span v-if="expanded && row.destination && Number.isSafeInteger(row.position)">
        {{ tm("delivery.history", { id: row.position! }) }}
      </span>
    </div>
    <div v-if="expanded" class="activity-note">{{ tm("delivery.snapshotHint") }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, inject } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import type { ToolCall } from "@/composables/useMessages";
import {
  latestDeliveries,
  sessionActivity,
  sessionDestinations,
  terminal,
} from "../sessionActivity";

const props = defineProps<{ tool: ToolCall; inert?: boolean; expanded?: boolean }>();
const destinations = inject(sessionDestinations, null);
const { tm } = useModuleI18n("features/chat");
const updates = inject(latestDeliveries, null);
const activity = computed(() => sessionActivity(props.tool));
const waitSummary = computed(() => {
  const targets = activity.value.rows;
  const sessions = targets.filter((row) => row.sessionOnly).length;
  const label = sessions === 0 ? "finished"
    : sessions === targets.length ? "idleSessions" : "endedOrIdle";
  return tm(`delivery.${label}`, {
    count: targets.filter((row) =>
      row.sessionOnly ? row.status === "idle" : terminal.has(row.status),
    ).length,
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
        ? updates.value.get(JSON.stringify([row.target, null, row.request])) ?? row
        : row;
      row = checked.message
        ? updates.value.get(JSON.stringify([row.target, checked.message])) ?? checked
        : checked;
    }
    const remote = row.target.startsWith("remote:");
    const visible = row.status !== "unavailable" && !props.inert;
    const destination = visible ? destinations?.value.get(row.target) : undefined;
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
  margin: 6px 0 10px;
  padding-inline: 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.13);
  border-radius: 12px;
  max-width: 100%;
  background: rgba(var(--v-theme-on-surface), 0.018);
  font-size: 13px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}
.activity-summary,
.activity-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  padding: 9px 0;
}
.activity-summary {
  justify-content: space-between;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.activity-row:not(:first-child) {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.09);
}
.activity-location,
.activity-note {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.7);
}
.activity-note {
  padding-bottom: 10px;
}
.activity-target {
  margin-inline-end: auto;
  text-align: start;
  overflow-wrap: anywhere;
}
button.activity-target {
  color: rgb(var(--v-theme-primary));
  font-weight: 500;
}
button.activity-target:is(:hover, :focus-visible) {
  text-decoration: underline;
}
.activity-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.activity-status::before {
  content: "";
  width: 7px;
  height: 7px;
  flex: none;
  border-radius: 50%;
  background: rgba(var(--v-theme-on-surface), 0.4);
}
[data-state="completed"]::before {
  background: rgb(var(--v-theme-success));
}
[data-state="running"]::before {
  background: rgb(var(--v-theme-primary));
}
[data-state="failed"]::before,
[data-state="rejected"]::before {
  background: rgb(var(--v-theme-error));
}
[data-state="waiting_for_user"]::before,
[data-state="unknown"]::before {
  background: rgb(var(--v-theme-warning));
}
</style>
