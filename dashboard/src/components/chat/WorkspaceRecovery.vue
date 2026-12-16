<script setup lang="ts">
import { ref } from "vue";
import type { ChatWorkspace } from "@/api/v1";
import { useModuleI18n } from "@/i18n/composables";
import ProjectLoadDialog from "./ProjectLoadDialog.vue";

defineProps<{ project: NonNullable<ChatWorkspace["project"]>; busy: boolean }>();
const emit = defineEmits<{
  retry: [];
  relocate: [path: string];
  leave: [];
}>();
const { tm } = useModuleI18n("features/chat");
const dialog = ref<InstanceType<typeof ProjectLoadDialog>>();
</script>

<template>
  <section class="workspace-recovery">
    <div role="status">
      <strong>{{ tm("project.recovery.title") }} · {{ project.title }}</strong>
      <code>{{ project.resolved_workspace_path || project.workspace_path }}</code>
      {{ tm("project.recovery.hint") }}
    </div>
    <div class="d-flex flex-wrap ga-1 mt-1">
      <v-btn size="small" variant="tonal" :disabled="busy" @click="emit('retry')">
        {{ tm("project.recovery.retry") }}
      </v-btn>
      <v-btn size="small" variant="tonal" :disabled="busy" @click="dialog?.openLoadDialog()">
        {{ tm("project.recovery.relocate") }}
      </v-btn>
      <v-btn size="small" variant="text" :disabled="busy" @click="emit('leave')">
        {{ tm("project.recovery.leave") }}
      </v-btn>
    </div>
    <ProjectLoadDialog
      ref="dialog"
      :wake-prefixes="[]"
      relocate
      @submit="payload => payload.mode === 'project' && emit('relocate', payload.path)"
    />
  </section>
</template>

<style scoped>
.workspace-recovery {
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
.workspace-recovery code {
  display: block;
}
</style>
