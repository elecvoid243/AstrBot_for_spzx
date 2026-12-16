<script setup lang="ts">
import { useModuleI18n } from "@/i18n/composables";

const emit = defineEmits<{ open: [] }>();
const { tm } = useModuleI18n("features/chat");
</script>

<template>
  <v-list-item
    class="styled-menu-item"
    rounded="md"
    @click="emit('open')"
  >
    <template #prepend>
      <v-icon icon="mdi-folder-open-outline" size="small" />
    </template>
    <v-list-item-title>
      {{ tm("spcodeProjectLoad.menuItem") }}
    </v-list-item-title>
  </v-list-item>
</template>
