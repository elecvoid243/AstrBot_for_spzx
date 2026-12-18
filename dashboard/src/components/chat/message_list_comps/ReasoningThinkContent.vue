<template>
  <!-- 2026-12-18 (elecvoid243): while the turn is still streaming, only the
       tail of the reasoning text is rendered. A fast model can emit tens of
       thousands of characters per minute, and re-rendering the whole trail on
       every delta made the panel cost grow with the text length. The folded
       head stays one click away and the full text returns when the turn ends. -->
  <button
    v-if="windowed"
    type="button"
    class="reasoning-folded-head"
    data-testid="reasoning-folded-head"
    @click="expandHead = true"
  >
    {{ tm("reasoning.foldedHead", { count: windowed.headChars }) }} ·
    {{ tm("reasoning.expandFull") }}
  </button>
  <button
    v-else-if="expandHead && isLive"
    type="button"
    class="reasoning-folded-head"
    data-testid="reasoning-folded-head"
    @click="expandHead = false"
  >
    {{ tm("reasoning.collapseFull") }}
  </button>
  <template v-if="showOriginalView">
    <template v-for="(segment, index) in originalSegments" :key="index">
      <MarkdownMessagePart
        v-if="segment.kind === 'text' && inert"
        :content="segment.text"
        :refs="null"
        :is-dark="Boolean(isDark)"
        :custom-html-tags="[]"
        :is-streaming="isStreaming"
        inert
      />
      <MarkdownRender
        v-else-if="segment.kind === 'text'"
        :content="segment.text"
        class="chat-markdown reasoning-text markdown-content"
        :final="!isStreaming"
        :smooth-streaming="isStreaming ? 'auto' : false"
        :fade="false"
        :typewriter="false"
        :is-dark="isDark"
        :max-live-nodes="MARKDOWN_RENDER_MAX_LIVE_NODES"
        :code-block-props="CHAT_CODE_BLOCK_PROPS"
        :style="CHAT_MARKDOWN_HEADING_STYLE"
      />
      <SanitizerFoldRule
        v-else-if="segment.kind === 'period' || segment.kind === 'run'"
        :kind="segment.kind"
        :repeats="segment.repeats"
        :period="segment.period"
        :interactive="foldInteractive"
        :active="true"
        @toggle="emit('toggle-original')"
      />
      <SanitizerFallbackBlock
        v-else-if="segment.kind === 'fallback'"
        :lines="segment.lines"
        :chars="segment.chars"
        :interactive="foldInteractive"
        :active="true"
        @toggle="emit('toggle-original')"
      />
    </template>
  </template>
  <template v-else>
    <template v-for="(segment, index) in segments" :key="index">
      <MarkdownMessagePart
        v-if="segment.kind === 'text' && inert"
        :content="segment.text"
        :refs="null"
        :is-dark="Boolean(isDark)"
        :custom-html-tags="[]"
        :is-streaming="isStreaming"
        inert
      />
      <MarkdownRender
        v-else-if="segment.kind === 'text'"
        :content="segment.text"
        class="chat-markdown reasoning-text markdown-content"
        :final="!isStreaming"
        :smooth-streaming="isStreaming ? 'auto' : false"
        :fade="false"
        :typewriter="false"
        :is-dark="isDark"
        :max-live-nodes="MARKDOWN_RENDER_MAX_LIVE_NODES"
        :code-block-props="CHAT_CODE_BLOCK_PROPS"
        :style="CHAT_MARKDOWN_HEADING_STYLE"
      />
      <SanitizerFoldRule
        v-else-if="segment.kind === 'period' || segment.kind === 'run'"
        :kind="segment.kind"
        :repeats="segment.repeats"
        :period="segment.period"
        :interactive="foldInteractive"
        :active="false"
        @toggle="emit('toggle-original')"
      />
      <SanitizerFallbackBlock
        v-else-if="segment.kind === 'fallback'"
        :lines="segment.lines"
        :chars="segment.chars"
        :interactive="foldInteractive"
        :active="false"
        @toggle="emit('toggle-original')"
      />
    </template>
  </template>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { MarkdownRender } from "markstream-vue";
import {
  CHAT_CODE_BLOCK_PROPS,
  CHAT_MARKDOWN_HEADING_STYLE,
  MARKDOWN_RENDER_MAX_LIVE_NODES,
} from "@/components/chat/markdownRenderConfig";
import MarkdownMessagePart from "./MarkdownMessagePart.vue";
import SanitizerFoldRule from "./SanitizerFoldRule.vue";
import SanitizerFallbackBlock from "./SanitizerFallbackBlock.vue";
import {
  buildOriginalSegments,
  parseThinkSegments,
  type ThinkSegment,
} from "./reasoningSanitizer";
import { useModuleI18n } from "@/i18n/composables";

const props = defineProps<{
  content: string;
  originalContent?: string;
  showOriginal?: boolean;
  isDark?: boolean;
  isStreaming?: boolean;
  /**
   * This entry is still growing. Only the growing entry folds its head and
   * follows the stream on a timer; the entries around it are settled and show
   * their whole text.
   */
  isLive?: boolean;
  inert?: boolean;
  interactive?: boolean;
}>();

const emit = defineEmits<{ "toggle-original": [] }>();

const { tm } = useModuleI18n("features/chat");

type RenderSegment = {
  kind: ThinkSegment["kind"];
  text: string;
  repeats: number;
  period: number;
  lines: number;
  chars: number;
};

function toRenderSegment(segment: ThinkSegment): RenderSegment {
  return {
    kind: segment.kind,
    text: segment.kind === "text" ? segment.text : "",
    repeats:
      segment.kind === "period" || segment.kind === "run"
        ? segment.repeats
        : 0,
    period: segment.kind === "period" ? segment.period : 1,
    lines: segment.kind === "fallback" ? segment.lines : 0,
    chars: segment.kind === "fallback" ? segment.chars : 0,
  };
}

/**
 * 2026-12-18 (elecvoid243): live throttle for the streamed reasoning text.
 *
 * The provider pushes one delta per few characters, so re-rendering on every
 * delta made the cost of the panel proportional to the text length for each
 * token. The rendered text now follows the stream on a short interval: the
 * first change after a quiet moment lands immediately, further changes within
 * the interval collapse into one trailing update. A finished turn always
 * renders its final text at once.
 */
const LIVE_UPDATE_THROTTLE_MS = 100;

/** Characters kept visible while the turn is still streaming. */
const LIVE_WINDOW_CHARS = 12000;

const rendered = ref({
  content: props.content,
  original: props.originalContent,
});
const expandHead = ref(false);
let pendingTimer: ReturnType<typeof setTimeout> | null = null;
let lastApplyAt = 0;

function applyNow() {
  rendered.value = {
    content: props.content,
    original: props.originalContent,
  };
  lastApplyAt = Date.now();
}

function cancelPending() {
  if (pendingTimer !== null) {
    clearTimeout(pendingTimer);
    pendingTimer = null;
  }
}

function scheduleApply() {
  if (!props.isLive) {
    cancelPending();
    applyNow();
    return;
  }
  const elapsed = Date.now() - lastApplyAt;
  if (elapsed >= LIVE_UPDATE_THROTTLE_MS) {
    cancelPending();
    applyNow();
    return;
  }
  if (pendingTimer !== null) return;
  pendingTimer = setTimeout(() => {
    pendingTimer = null;
    applyNow();
  }, LIVE_UPDATE_THROTTLE_MS - elapsed);
}

watch(
  [() => props.content, () => props.originalContent],
  () => scheduleApply(),
  { immediate: true },
);

watch(
  () => props.isLive,
  (live) => {
    if (!live) {
      // The entry stopped growing: show the text it ended with.
      cancelPending();
      applyNow();
      return;
    }
    // A new entry starts growing collapsed: the expansion of an earlier one
    // was about text the user already read.
    expandHead.value = false;
  },
);

onBeforeUnmount(cancelPending);

/**
 * The visible window while streaming: everything before the tail is folded
 * behind one line. The cut lands on a line boundary so the visible text
 * starts with a whole line.
 */
const windowed = computed(() => {
  if (!props.isLive || expandHead.value) return null;
  const text = rendered.value.content;
  if (text.length <= LIVE_WINDOW_CHARS) return null;
  const cut = text.length - LIVE_WINDOW_CHARS;
  const newline = text.indexOf("\n", cut);
  const headEnd = newline === -1 ? cut : newline + 1;
  return { headChars: headEnd, tail: text.slice(headEnd) };
});

const segments = computed(() =>
  parseThinkSegments(windowed.value ? windowed.value.tail : rendered.value.content).map(
    toRenderSegment,
  ),
);

const originalSegments = computed(() => {
  const original = rendered.value.original;
  // The original view lines the two texts up row by row, so it only makes
  // sense on the full text: the folded window hides it until the turn ends.
  if (!original || windowed.value) return [];
  return buildOriginalSegments(rendered.value.content, original).map(
    toRenderSegment,
  );
});

const showOriginalView = computed(
  () => Boolean(props.showOriginal) && originalSegments.value.length > 0,
);

/** The fold rules cannot switch views while the head is folded away. */
const foldInteractive = computed(
  () => Boolean(props.interactive) && !windowed.value,
);
</script>

<style scoped>
/* The folded head is a status line, not a control: it reads as part of the
   reasoning text and only offers the click that brings the trail back. */
.reasoning-folded-head {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin: 2px 0 6px;
  padding: 2px 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 9px;
  background: rgba(var(--v-theme-on-surface), 0.03);
  color: rgba(var(--v-theme-on-surface), 0.62);
  font: inherit;
  font-size: 12px;
  line-height: 1.5;
  cursor: pointer;
  transition:
    background 0.15s ease,
    color 0.15s ease;
}

.reasoning-folded-head:hover {
  background: rgba(var(--v-theme-on-surface), 0.07);
  color: rgba(var(--v-theme-on-surface), 0.85);
}
</style>
