<template>
  <figure class="artifact-file">
    <figcaption>{{ filename }}</figcaption>
    <p v-if="error" class="text-error pa-3" role="alert">{{ tm("errors.operationFailed") }}</p>
    <pre v-else-if="text !== null" :data-testid="contentTestId">{{ text || tm("artifactReader.emptyFile") }}</pre>
    <ImagePreview v-else-if="image" :blob="blob" :filename="filename" />
    <PdfPreview v-else-if="pdf" :blob="blob" />
    <iframe v-else-if="url" :src="url" sandbox="" :title="filename" />
  </figure>
</template>

<script setup lang="ts">
import { computed, ref, watch } from "vue";
import ImagePreview from "@/components/chat/message_list_comps/binary_preview/ImagePreview.vue";
import PdfPreview from "@/components/chat/message_list_comps/binary_preview/PdfPreview.vue";
import { useModuleI18n } from "@/i18n/composables";

const props = defineProps<{ blob: Blob; filename: string; contentTestId?: string }>();
const { tm } = useModuleI18n("features/agent-teams");
const image = computed(() => props.blob.type.startsWith("image/"));
const pdf = computed(() => props.blob.type === "application/pdf");
const text = ref<string | null>(null);
const url = ref("");
const error = ref(false);

watch([() => props.blob, () => props.filename], ([blob, filename], _, onCleanup) => {
  text.value = null;
  url.value = "";
  error.value = false;
  if (image.value || pdf.value) return;
  if (blob.type.startsWith("text/") || /^(application\/(?:json|xml|javascript|toml|yaml))\b/.test(blob.type) ||
      (!blob.type || blob.type === "application/octet-stream") && /\.(?:patch|diff|log|txt|md|json|csv|py|ts|js|vue|rs|go|java|c|cpp|sh)$/i.test(filename)) {
    let current = true;
    onCleanup(() => { current = false; });
    void blob.text().then((value) => {
      if (current) text.value = value;
    }).catch(() => {
      if (current) error.value = true;
    });
  } else {
    const objectUrl = URL.createObjectURL(blob);
    url.value = objectUrl;
    onCleanup(() => URL.revokeObjectURL(objectUrl));
  }
}, { immediate: true });
</script>

<style scoped>
.artifact-file {
  margin: 0;
  min-width: 0;
  border: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
  border-radius: 8px;
}
.artifact-file figcaption {
  padding: 10px 14px;
  background: var(--at-paper, rgba(var(--v-theme-on-surface), 0.04));
  font-weight: 600;
  overflow-wrap: anywhere;
}
.artifact-file pre { padding: 14px; white-space: pre-wrap; overflow-wrap: anywhere; }
.artifact-file iframe { width: 100%; height: 60vh; border: 0; }
</style>
