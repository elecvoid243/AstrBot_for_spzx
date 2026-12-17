<template>
  <v-list-item
    class="styled-menu-item settings-menu-item chat-font-size-item"
    rounded="md"
  >
    <template #prepend>
      <ALargeSmall :size="18" class="chat-font-size-icon" />
    </template>
    <v-list-item-title>{{ tm("settings.fontSize") }}</v-list-item-title>
    <v-list-item-subtitle
      id="chat-font-size-hint"
      class="chat-font-size-hint"
      :class="{ 'chat-font-size-hint--error': invalid }"
      data-test="chat-font-size-hint"
    >
      {{
        invalid
          ? tm("settings.fontSizeInvalid", {
              min: CHAT_FONT_SIZE_MIN,
              max: CHAT_FONT_SIZE_MAX,
            })
          : tm("settings.fontSizeHint", {
              min: CHAT_FONT_SIZE_MIN,
              max: CHAT_FONT_SIZE_MAX,
            })
      }}
    </v-list-item-subtitle>
    <template #append>
      <label
        class="chat-font-size-control"
        :class="{ 'chat-font-size-control--invalid': invalid }"
        @click.stop
      >
        <input
          :value="draft"
          class="chat-font-size-input"
          type="number"
          inputmode="numeric"
          :min="CHAT_FONT_SIZE_MIN"
          :max="CHAT_FONT_SIZE_MAX"
          step="1"
          :aria-label="tm('settings.fontSize')"
          aria-describedby="chat-font-size-hint"
          :aria-invalid="invalid || undefined"
          data-test="chat-font-size-input"
          @input="handleInput"
          @blur="resetDraft"
          @keydown.enter.prevent="commitAndBlur"
        />
        <span class="chat-font-size-unit" aria-hidden="true">px</span>
      </label>
    </template>
  </v-list-item>
</template>

<script setup lang="ts">
import { ref, watch } from "vue";
import { ALargeSmall } from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import {
  CHAT_FONT_SIZE_MAX,
  CHAT_FONT_SIZE_MIN,
  useChatFontSizeStore,
} from "@/stores/chatFontSize";

const { tm } = useModuleI18n("features/chat");
const chatFontSize = useChatFontSizeStore();
const draft = ref(String(chatFontSize.fontSize));
const invalid = ref(false);

watch(
  () => chatFontSize.fontSize,
  (value) => {
    draft.value = String(value);
    invalid.value = false;
  },
);

function handleInput(event: Event): void {
  const raw = (event.target as HTMLInputElement).value.trim();
  draft.value = raw;
  const value = Number(raw);
  if (
    raw !== "" &&
    Number.isInteger(value) &&
    value >= CHAT_FONT_SIZE_MIN &&
    value <= CHAT_FONT_SIZE_MAX
  ) {
    invalid.value = false;
    chatFontSize.setFontSize(value);
    return;
  }
  invalid.value = true;
}

function resetDraft(): void {
  draft.value = String(chatFontSize.fontSize);
  invalid.value = false;
}

function commitAndBlur(event: KeyboardEvent): void {
  (event.target as HTMLInputElement | null)?.blur();
}
</script>

<style scoped>
.chat-font-size-item {
  min-height: 54px;
}

.chat-font-size-icon {
  flex: 0 0 auto;
  color: currentcolor;
  stroke-width: 2;
}

.chat-font-size-hint {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 11.5px;
  line-height: 1.35;
}

.chat-font-size-hint--error {
  color: rgb(var(--v-theme-error));
}

.chat-font-size-control {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  box-sizing: border-box;
  min-height: 30px;
  padding: 0 7px 0 6px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.18);
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.025);
  color: rgb(var(--v-theme-on-surface));
  cursor: text;
  transition:
    border-color 140ms ease,
    box-shadow 140ms ease;
}

.chat-font-size-control:focus-within {
  border-color: rgba(var(--v-theme-primary), 0.65);
  box-shadow: 0 0 0 2px rgba(var(--v-theme-primary), 0.14);
}

.chat-font-size-control--invalid,
.chat-font-size-control--invalid:focus-within {
  border-color: rgba(var(--v-theme-error), 0.8);
  box-shadow: 0 0 0 2px rgba(var(--v-theme-error), 0.12);
}

.chat-font-size-input {
  width: 32px;
  min-width: 0;
  padding: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  line-height: 20px;
  text-align: right;
  appearance: textfield;
  -moz-appearance: textfield;
}

.chat-font-size-input::-webkit-inner-spin-button,
.chat-font-size-input::-webkit-outer-spin-button {
  margin: 0;
  -webkit-appearance: none;
}

.chat-font-size-unit {
  color: rgba(var(--v-theme-on-surface), 0.55);
  font-size: 11px;
  line-height: 1;
}
</style>
