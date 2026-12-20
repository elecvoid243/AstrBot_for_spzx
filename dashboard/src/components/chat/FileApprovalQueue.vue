<template>
  <div
    v-if="cards.length"
    :key="sessionId"
    class="file-approval-queue"
    role="region"
    :aria-label="tm('fileApproval.pending')"
    tabindex="0"
  >
    <FileApprovalCard v-for="card in cards" :key="card.request_id" :card="card" />
  </div>
</template>

<script setup lang="ts">
import { computed } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { useAuthStore } from "@/stores/auth";
import { useFileApprovalStore } from "@/stores/fileApproval";
import FileApprovalCard from "./message_list_comps/FileApprovalCard.vue";

const props = defineProps<{ sessionId: string }>();
const auth = useAuthStore();
const approvals = useFileApprovalStore();
const { tm } = useModuleI18n("features/chat");
const cards = computed(() =>
  auth.role === "admin"
    ? approvals.pending.filter(card => card.session_id === props.sessionId)
    : [],
);
</script>

<style scoped>
.file-approval-queue {
  flex: none;
  width: var(--chat-content-width, 80%);
  max-width: var(--chat-content-max-width, 960px);
  margin-inline: auto;
  max-height: min(26rem, 36vh);
  max-height: min(26rem, 36dvh);
  overflow: auto;
  overscroll-behavior: contain;
}

@container (max-width: 560px) {
  .file-approval-queue {
    width: 100%;
  }
}

@media (max-width: 768px) {
  .file-approval-queue {
    width: calc(100% - 20px);
  }
}
</style>
