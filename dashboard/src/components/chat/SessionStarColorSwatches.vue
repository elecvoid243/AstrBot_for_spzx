<template>
  <div
    class="session-star-swatches"
    role="group"
    :aria-label="tm('conversation.starColor.pick')"
  >
    <button
      v-for="color in SESSION_STAR_COLORS"
      :key="color.hex"
      type="button"
      class="session-star-swatch"
      :class="{ 'is-active': color.hex === modelValue }"
      :style="{
        backgroundColor: sessionStarDisplayColor(color.hex, isDark) ?? undefined,
      }"
      :title="tm(`conversation.starColor.${color.key}`)"
      :aria-label="tm(`conversation.starColor.${color.key}`)"
      :aria-pressed="color.hex === modelValue"
      @click.stop="emit('select', color.hex)"
    ></button>
    <button
      type="button"
      class="session-star-swatch session-star-swatch--clear"
      :title="tm('conversation.removeStar')"
      :aria-label="tm('conversation.removeStar')"
      @click.stop="emit('select', null)"
    >
      <StarOff :size="11" />
    </button>
  </div>
</template>

<script setup lang="ts">
import { StarOff } from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import { SESSION_STAR_COLORS, sessionStarDisplayColor } from "./sessionStarColors";

withDefaults(
  defineProps<{
    modelValue?: string | null;
    /** Dark themes draw the black mark as off-white (see sessionStarColors). */
    isDark?: boolean;
  }>(),
  { modelValue: null, isDark: false },
);
const emit = defineEmits<{ (e: "select", hex: string | null): void }>();

const { tm } = useModuleI18n("features/chat");
</script>

<style scoped>
/* 2026-12-09: nine controls (eight colors + clear) must share one row in
   a narrow context menu. The circles stay small and the row spreads them
   evenly instead of wrapping, so the palette never looks squeezed. */
.session-star-swatches {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 2px;
  flex-wrap: nowrap;
  padding: 2px 9px 8px;
}

.session-star-swatch {
  width: 13px;
  height: 13px;
  flex: 0 0 auto;
  border-radius: 50%;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.25);
  cursor: pointer;
  padding: 0;
  transition:
    transform 0.15s ease,
    box-shadow 0.15s ease;
}

.session-star-swatch:hover {
  transform: scale(1.12);
}

.session-star-swatch.is-active {
  box-shadow: 0 0 0 2px rgba(var(--v-theme-primary), 0.85);
}

.session-star-swatch--clear {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.7);
}

</style>
