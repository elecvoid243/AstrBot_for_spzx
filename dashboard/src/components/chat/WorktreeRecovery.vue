<script setup lang="ts">
import { ref } from "vue";
import { chatApi, type ChatWorktrees } from "@/api/v1";
import { useSpcodeWorktrees } from "@/composables/useSpcodeWorktrees";
import { useModuleI18n } from "@/i18n/composables";
import { accountSessionRevision, assertCurrentAccount } from "@/utils/accountSession";

const props = defineProps<{ umo: string; path?: string | null; gitMissing: boolean }>();
const { tm } = useModuleI18n("features/chat");
const { activate } = useSpcodeWorktrees(() => false);
const choices = ref<ChatWorktrees["worktrees"]>([]);
const busy = ref(false);
const failed = ref(false);

async function recover(path?: string | null) {
  if (busy.value) return;
  busy.value = true;
  failed.value = false;
  const revision = accountSessionRevision.value;
  try {
    if (path === undefined) {
      const result = await chatApi.getWorktrees(props.umo);
      assertCurrentAccount(revision);
      const data = result.data.data;
      choices.value = result.data.status === "ok" && data?.umo === props.umo
        ? data.worktrees.filter(tree => !tree.is_main && !tree.prunable)
        : [];
      failed.value = choices.value.length === 0;
    } else {
      const result = await activate({ umo: props.umo, path });
      failed.value = !result.ok;
    }
  } catch {
    failed.value = true;
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="worktree-recovery">
    <div role="status">
      <strong>{{ tm("project.worktreeRecovery.title") }}</strong>
      <code class="d-block">{{ path }}</code>
      <div v-if="gitMissing">{{ tm("spcodeProjectLoad.indicator.gitMissingHelp") }}</div>
      {{ tm("project.worktreeRecovery.hint") }}
    </div>
    <div class="d-flex flex-wrap ga-1 mt-1">
      <v-btn size="small" variant="tonal" data-testid="recover-picker" :disabled="busy" @click="recover()">
        {{ tm("project.worktreeRecovery.choose") }}
      </v-btn>
      <v-btn size="small" variant="text" data-testid="recover-main" :disabled="busy" @click="recover(null)">
        {{ tm("project.worktreeRecovery.reset") }}
      </v-btn>
    </div>
    <div v-if="failed" role="alert">{{ tm("project.worktreeRecovery.failed") }}</div>
    <div v-if="choices.length" class="checkout-list">
      <button v-for="tree of choices" :key="tree.path" type="button"
        :disabled="busy" data-testid="recover-checkout" @click="recover(tree.path)">
        <strong>{{ tree.branch || tree.head_sha.slice(0, 7) }}</strong>
        <code>{{ tree.path }}</code>
      </button>
    </div>
  </section>
</template>

<style scoped>
.worktree-recovery {
  margin: 4px auto;
  max-width: var(--chat-content-max-width, 960px);
  width: var(--chat-content-width, 80%);
  padding: 8px 12px;
  border-inline-start: 3px solid rgb(var(--v-theme-warning));
  border-radius: 6px;
  background: rgba(var(--v-theme-warning), 0.1);
  font-size: 13px;
  overflow-wrap: anywhere;
  pointer-events: auto;
}
.checkout-list {
  max-height: 160px;
  overflow: auto;
}
.checkout-list button {
  display: flex;
  gap: 8px;
  padding: 6px;
  width: 100%;
  text-align: start;
}
.checkout-list button:hover {
  background: rgba(var(--v-theme-primary), 0.08);
}
</style>
