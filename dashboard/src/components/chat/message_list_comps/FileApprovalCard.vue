<template>
  <section
    class="file-approval"
    :class="{ 'is-pending': pending }"
    :aria-label="tm('fileApproval.title')"
    aria-live="polite"
  >
    <div class="file-approval__main">
      <div class="file-approval__target">
        <ShieldAlert v-if="pending" :size="18" aria-hidden="true" />
        <div class="file-approval__heading">
          <strong class="file-approval__title">
            {{ pending ? tm("fileApproval.requestAction", { action: operation }) : operation }}
            <bdi v-if="card.details.path" dir="ltr">{{ card.details.path }}</bdi>
          </strong>
          <div class="file-approval__sub">
            <span class="file-approval__meta">
              {{ tm(card.subagent_name ? "fileApproval.subagent" : "fileApproval.mainAgent") }}
              <bdi v-if="card.subagent_name">{{ card.subagent_name }}</bdi>
              · {{ tm("fileApproval." + card.mode) }}
            </span>
            <bdi class="file-approval__reason" :title="tm('fileApproval.reason')">
              {{ card.details.reason || tm("fileApproval.unspecified") }}
            </bdi>
            <span v-if="card.details.command !== undefined">
              {{ tm("fileApproval.limit") }} · {{ card.details.timeout == null ? tm("fileApproval.unlimited") : card.details.timeout + " s" }}
            </span>
          </div>
        </div>
      </div>
      <button
        type="button"
        class="file-approval__toggle"
        :aria-expanded="expanded"
        @click="expanded = !expanded"
      >
        {{ tm(expanded ? "fileApproval.collapse" : "fileApproval.details") }}
        <ChevronDown :size="13" aria-hidden="true" />
      </button>
      <div v-if="pending" class="file-approval__actions">
        <div class="file-approval__allow">
          <button type="button" :disabled="busy" @click="submit('once')">
            {{ tm("fileApproval.allow") }}
          </button>
          <v-menu v-if="canReuse" location="top end" :offset="5" max-width="310">
            <template #activator="{ props: menuProps }">
              <button
                v-bind="menuProps"
                type="button"
                class="file-approval__more"
                :aria-label="tm('fileApproval.reuse')"
                :title="tm('fileApproval.reuse')"
                :disabled="busy"
              >
                <ChevronDown :size="14" aria-hidden="true" />
              </button>
            </template>
            <v-list density="compact">
              <v-list-item :disabled="busy" @click="submit('session')">
                <strong class="file-approval__option">{{ tm("fileApproval.reuse") }}</strong>
                <div class="file-approval__hint">{{ reuseHint }}</div>
              </v-list-item>
            </v-list>
          </v-menu>
        </div>
        <button type="button" class="file-approval__reject" :disabled="busy" @click="submit('deny')">
          {{ tm("fileApproval.reject") }}
        </button>
      </div>
      <span v-else class="file-approval__result">
        {{ tm("fileApproval." + card.decision) }} · {{ tm("fileApproval." + execution) }}
      </span>
    </div>
    <div v-if="card.details.changes?.length" class="file-approval__scope">
      <div v-for="(change, index) in card.details.changes" :key="index">
        {{ tm("fileApproval." + change.operation) }}
        <bdi dir="ltr">{{ change.path }}</bdi>
        <span v-if="change.requires_approval === false" class="file-approval__meta">
          · {{ tm("fileApproval.inScope") }}
        </span>
      </div>
    </div>
    <strong v-if="card.details.full_access" class="file-approval__scope">
      {{ tm("fileApproval.fullAccessWarning") }}
    </strong>
    <div v-else-if="card.details.writable_roots?.length" class="file-approval__scope">
      {{ tm("fileApproval.treeScope") }}
      <bdi v-for="root in card.details.writable_roots" :key="root" dir="ltr" class="d-block">{{ root }}</bdi>
      <strong v-if="card.details.includes_workspace">{{ tm("fileApproval.includesWorkspace") }}</strong>
    </div>
    <p v-if="pending && error" role="alert">{{ tm("fileApproval.error") }}</p>
    <div v-show="expanded" class="file-approval__details">
      <div>
        {{ tm("fileApproval.title") }} · <bdi>{{ card.initiator }}</bdi>
        <span v-if="pending"> · {{ tm("fileApproval.pending") }} · {{ tm("fileApproval.not_started") }}</span>
      </div>
      <div dir="ltr">
        <span v-if="card.ptc_subcall_id">run_code {{ card.ptc_subcall_id.slice(0, 8) }} · #{{ card.ptc_subcall_id.split(":")[1] }} · </span>{{ card.tool }}
      </div>
      <div>{{ tm("fileApproval.review") }} <span v-if="card.details.encoding">· {{ card.details.encoding }}</span></div>
      <code dir="ltr">{{ card.cwd }}</code>
      <template v-if="card.details.command !== undefined">
        <pre dir="ltr">{{ JSON.stringify(card.details.parameters, null, 2) }}</pre>
        <pre dir="ltr">{{ card.details.command }}</pre>
      </template>
      <div v-if="card.details.backup_id">{{ tm("fileApproval.backup") }} · {{ card.details.backup_id }}</div>
      <pre v-if="card.details.content !== undefined" dir="ltr">{{ card.details.content }}</pre>
      <pre v-if="card.details.diff !== undefined" dir="ltr">{{ card.details.diff }}</pre>
      <template v-for="(change, index) in card.details.changes" :key="index">
        <code dir="ltr">{{ change.path }}</code>
        <pre v-if="change.diff !== undefined" dir="ltr">{{ change.diff }}</pre>
      </template>
      <div v-if="pending && canReuse">{{ reuseHint }}</div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import { ChevronDown, ShieldAlert } from "@lucide/vue";
import { VList, VListItem, VMenu } from "vuetify/components";
import axios from "axios";
import { useModuleI18n } from "@/i18n/composables";
import { useFileApprovalStore, type FileApproval } from "@/stores/fileApproval";

const props = defineProps<{ card: FileApproval }>();
const { tm } = useModuleI18n("features/chat");
const approvals = useFileApprovalStore();
const expanded = ref(false);
const busy = ref(false);
const error = ref(false);
const pending = computed(() => props.card.decision === "pending");
const canReuse = computed(() => props.card.reusable && !props.card.details.full_access);
const operation = computed(() => tm("fileApproval." + props.card.operation));
const execution = computed(() => props.card.operation === "shell" && props.card.execution === "succeeded"
  ? "launched" : props.card.execution);
const reuseHint = computed(() => tm(props.card.details.command !== undefined
  ? "fileApproval.processReuseHint" : "fileApproval.reuseHint"));

async function submit(decision: "once" | "session" | "deny") {
  if (busy.value || !pending.value || (decision === "session" && !canReuse.value)) return;
  busy.value = true;
  error.value = false;
  try {
    await axios.post("/api/chat/file-approval/" + encodeURIComponent(props.card.request_id), { decision });
  } catch {
    void approvals.refresh();
    error.value = true;
    busy.value = false;
  }
}
</script>

<style scoped>
.file-approval {
  margin-block: 6px;
  padding: 10px 14px;
  border: 1px solid var(--sp-chip-border);
  border-radius: 20px;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
  font-size: 12.5px;
  line-height: 18px;
  color: var(--sp-text-primary);
  overflow-wrap: anywhere;
}

:is(.v-theme--PurpleThemeDark, .v-theme--dark, .is-dark) .file-approval {
  background: #262626;
  box-shadow: none;
}

.file-approval.is-pending {
  padding-block: 12px;
  border-color: rgba(191, 145, 50, 0.42);
  --approval-accent: #93600b;
  --approval-badge-bg: rgba(235, 168, 20, 0.16);
}

:is(.v-theme--PurpleThemeDark, .v-theme--dark, .is-dark) .file-approval.is-pending {
  border-color: rgba(255, 212, 118, 0.28);
  --approval-accent: #ffd476;
  --approval-badge-bg: rgba(255, 212, 118, 0.14);
}

.file-approval__main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
}

.file-approval__target {
  flex: 1 1 240px;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 12px;
}

.file-approval__target > svg {
  flex: none;
  box-sizing: content-box;
  padding: 6px;
  border-radius: 10px;
  color: var(--approval-accent);
  background: var(--approval-badge-bg, rgba(235, 168, 20, 0.16));
}

.file-approval__heading {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.file-approval__title {
  font-size: 14px;
  line-height: 20px;
  font-weight: 600;
}

.file-approval__sub {
  display: flex;
  flex-wrap: wrap;
  gap: 0 6px;
  font-size: 12.5px;
  line-height: 18px;
  color: var(--sp-text-muted);
}

.file-approval__reason::before {
  content: "·";
  margin-inline-end: 4px;
}

.file-approval__scope {
  margin-top: 6px;
}

.file-approval strong,
.file-approval__option {
  font-weight: 600;
}

.file-approval__meta,
.file-approval__reason,
.file-approval__result,
.file-approval__hint {
  color: var(--sp-text-muted);
}

.file-approval__result,
.file-approval__actions {
  margin-inline-start: auto;
}

.file-approval__actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  flex: none;
}

.file-approval button {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 3px;
  height: 32px;
  padding-inline: 14px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  font: inherit;
  font-size: 13px;
  font-weight: 500;
  color: inherit;
  cursor: pointer;
  transition:
    background-color 0.12s ease,
    color 0.12s ease;
}

.file-approval button:focus-visible {
  outline: 2px solid var(--sp-text-primary);
  outline-offset: 2px;
}

.file-approval button:disabled {
  cursor: default;
  opacity: 0.55;
}

.file-approval .file-approval__toggle {
  height: 28px;
  padding-inline: 9px;
  font-size: 12.5px;
  color: var(--sp-text-muted);
}

.file-approval .file-approval__toggle:hover {
  background: var(--sp-ghost-hover-bg);
  color: var(--sp-text-primary);
}

.file-approval__toggle[aria-expanded="true"] svg {
  transform: rotate(180deg);
}

.file-approval .file-approval__reject {
  color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), 0.09);
}

.file-approval .file-approval__reject:hover {
  background: rgba(var(--v-theme-error), 0.16);
}

:is(.v-theme--PurpleThemeDark, .v-theme--dark, .is-dark) .file-approval .file-approval__reject {
  background: rgba(var(--v-theme-error), 0.16);
}

:is(.v-theme--PurpleThemeDark, .v-theme--dark, .is-dark) .file-approval .file-approval__reject:hover {
  background: rgba(var(--v-theme-error), 0.24);
}

.file-approval__allow {
  display: flex;
}

.file-approval__allow button {
  color: #102d28;
  background: var(--sp-composer-action);
  font-weight: 600;
}

.file-approval__allow button:hover {
  background: var(--sp-composer-action-hover);
}

.file-approval__allow button:first-child:not(:only-child) {
  border-start-end-radius: 0;
  border-end-end-radius: 0;
}

.file-approval__allow .file-approval__more {
  border-start-start-radius: 0;
  border-end-start-radius: 0;
  padding-inline: 6px;
  width: 28px;
  border-inline-start: 1px solid var(--sp-ghost-divider);
}

.file-approval__option {
  font-size: 13px;
}

.file-approval__hint {
  font-size: 12px;
  line-height: 18px;
  white-space: normal;
}

.file-approval__details {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--sp-chip-divider);
}

.file-approval code,
.file-approval pre {
  font-size: 12px;
  white-space: pre-wrap;
}

.file-approval pre {
  max-height: 18rem;
  overflow: auto;
  margin-block: 5px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--sp-chip-hover-bg);
}

.file-approval [role="alert"] {
  color: rgb(var(--v-theme-error));
  margin-top: 6px;
}
</style>
