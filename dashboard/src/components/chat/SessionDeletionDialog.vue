<script setup lang="ts">
import { onBeforeUnmount, ref } from "vue";
import { useI18n, useModuleI18n } from "@/i18n/composables";

const { t } = useI18n();
const { tm } = useModuleI18n("features/chat");
const open = ref(false);
const title = ref("");
const path = ref<string | null>(null);
const cleanup = ref(false);
let resolveChoice: ((decision: boolean | null) => void) | undefined;

function confirm(name: string, worktree: string | null) {
  resolveChoice?.(null);
  title.value = name;
  path.value = worktree;
  cleanup.value = false;
  open.value = true;
  return new Promise<boolean | null>((resolve) => {
    resolveChoice = resolve;
  });
}

function finish(submit: boolean) {
  resolveChoice?.(submit ? Boolean(path.value && cleanup.value) : null);
  resolveChoice = undefined;
  open.value = false;
}

defineExpose({ confirm });
onBeforeUnmount(() => finish(false));
</script>

<template>
  <v-dialog
    :model-value="open"
    max-width="500"
    @update:model-value="(value) => !value && finish(false)"
  >
    <v-card>
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{
        tm("sessionDeletion.title")
      }}</v-card-title>
      <v-card-text>
        <p>{{ tm("conversation.confirmDelete", { name: title }) }}</p>
        <template v-if="path">
          <code class="checkout-path">{{ path }}</code>
          <label class="d-flex align-center ga-2">
            <input
              v-model="cleanup"
              type="checkbox"
              aria-describedby="checkout-warning"
            />
            {{ tm("sessionDeletion.cleanup") }}
          </label>
          <p id="checkout-warning" class="text-caption mt-1 text-error">
            {{ tm("sessionDeletion.warning") }}
          </p>
        </template>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" data-testid="cancel" @click="finish(false)">{{
          t("core.common.cancel")
        }}</v-btn>
        <v-btn
          variant="tonal"
          color="error"
          data-testid="delete"
          @click="finish(true)"
          >{{ t("core.common.delete") }}</v-btn
        >
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.checkout-path {
  display: block;
  margin: 12px 0;
  overflow-wrap: anywhere;
}
</style>
