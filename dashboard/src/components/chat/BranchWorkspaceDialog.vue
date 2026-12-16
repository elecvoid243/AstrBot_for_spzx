<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import type { ChatBranchOptions, ChatBranchWorkspace } from "@/api/v1";
import { defaultWorktreePath } from "@/composables/parseSpcodeWorktrees";
import { useModuleI18n } from "@/i18n/composables";
import ProjectDirectoryBrowser from "./ProjectDirectoryBrowser.vue";

const { tm } = useModuleI18n("features/chat");
const preview = ref<ChatBranchOptions>();
const mode = ref<ChatBranchWorkspace["mode"]>("inherit");
const branch = ref("");
const includeUncommitted = ref(true);
const canBrowse = localStorage.getItem("role") === "admin";
const browsing = ref(false);
const manualPath = ref<string>();
const path = computed({
  get: () =>
    manualPath.value ??
    defaultWorktreePath(preview.value?.main_root ?? "", branch.value),
  set: (value: string) => {
    manualPath.value = value;
  },
});
let resolveChoice: ((choice: ChatBranchWorkspace | null) => void) | undefined;

function choose(options: ChatBranchOptions) {
  resolveChoice?.(null);
  browsing.value = false;
  preview.value = options;
  mode.value = "inherit";
  branch.value = options.branch;
  includeUncommitted.value = true;
  manualPath.value = undefined;
  return new Promise<ChatBranchWorkspace | null>((resolve) => {
    resolveChoice = resolve;
  });
}

function finish(confirm: boolean) {
  if (!confirm) resolveChoice?.(null);
  else if (mode.value === "inherit") resolveChoice?.({ mode: "inherit" });
  else if (branch.value.trim() && path.value.trim()) {
    resolveChoice?.({
      mode: "new",
      include_uncommitted: includeUncommitted.value,
      branch: branch.value.trim(),
      automatic: branch.value.trim() === preview.value?.branch,
      ...(manualPath.value !== undefined ? { path: path.value.trim() } : {}),
    });
  } else return;
  resolveChoice = undefined;
  preview.value = undefined;
}

defineExpose({ choose });
onBeforeUnmount(() => finish(false));
</script>

<template>
  <v-dialog
    :model-value="!!preview"
    max-width="560"
    @update:model-value="(open: boolean) => !open && finish(false)"
  >
    <v-card v-if="preview">
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{
        tm("branchWorkspace.title")
      }}</v-card-title>
      <v-card-text>
        <p class="text-body-2">{{ tm("branchWorkspace.hint") }}</p>
        <code class="source"
          >{{ preview.source }} · {{ preview.head.slice(0, 8) }}</code
        >
        <label
          v-for="choice in ['inherit', 'new']"
          :key="choice"
          class="choice"
        >
          <input
            type="radio"
            name="branch-workspace"
            v-model="mode"
            :value="choice"
          />
          {{ tm(`branchWorkspace.${choice}`) }}
        </label>
        <template v-if="mode === 'new'">
          <v-text-field
            v-model="branch"
            data-testid="branch-name"
            variant="outlined"
            :label="tm('branchWorkspace.name')"
            hide-details
            class="my-3"
          />
          <v-text-field
            v-model="path"
            data-testid="branch-path"
            variant="outlined"
            :label="tm('branchWorkspace.path')"
            hide-details
          />
          <v-btn
            v-if="canBrowse"
            variant="text"
            data-testid="branch-browse"
            :disabled="!branch.trim()"
            @click="browsing = true"
          >
            {{ tm("branchWorkspace.browseParent") }}
          </v-btn>
          <ProjectDirectoryBrowser
            v-if="browsing"
            v-model="browsing"
            @select="path = defaultWorktreePath(preview?.main_root ?? '', branch, $event)"
          />
          <label class="choice">
            <input type="checkbox" v-model="includeUncommitted" />
            {{ tm("branchWorkspace.includeUncommitted") }}
          </label>
          <p class="text-caption text-medium-emphasis">
            {{ tm("branchWorkspace.copyHint") }}
          </p>
        </template>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn
          variant="text"
          data-testid="branch-cancel"
          @click="finish(false)"
          >{{ tm("branchWorkspace.cancel") }}</v-btn
        >
        <v-btn
          variant="tonal"
          color="primary"
          data-testid="branch-submit"
          :disabled="mode === 'new' && (!branch.trim() || !path.trim())"
          @click="finish(true)"
        >
          {{ tm("branchWorkspace.confirm") }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.source {
  display: block;
  margin: 10px 0;
  overflow-wrap: anywhere;
}
.choice {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 0;
  cursor: pointer;
}
.choice input {
  accent-color: rgb(var(--v-theme-primary));
}
</style>
