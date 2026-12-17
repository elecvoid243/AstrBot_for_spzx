<!-- Author: elecvoid243, 2026-07-30
     Updated 2026-10-01 (elecvoid243): skill-request block support.
     Message text layout is
     [userText][comments block][references block][skills block]
     (send-time concat in Chat.vue). Each parser scans the FULL text and
     returns only the text BEFORE its own marker, so the earliest block's
     userText is the true display prefix: comments > references > skills.
     Historical messages get the rich rendering automatically because all
     blocks are parsed back out of the stored message text.
     2026-12-09: long user messages fold to a short preview (expand / collapse)
     and the user text renders as markdown by default (raw / rendered toggle).
     Both states live in this component instance, i.e. per message. -->
<template>
  <div
    class="user-plain-part"
    :class="{ 'user-plain-part--with-mode': showModeButton }"
  >
    <!-- 2026-12-09: the fold is a height clamp, not a cut string. The full
         text always renders, so expanding costs no re-render and a fenced
         code block is never sliced; the toggle only appears when the
         rendered block would actually take more vertical space than the
         budget, which is what the clamp is for. -->
    <div
      v-if="userText"
      ref="contentRef"
      class="plain-content"
      :class="{
        'plain-content--rendered': markdownEnabled,
        'plain-content--clamped': clamped,
      }"
      :style="
        clamped ? { maxHeight: `${USER_MESSAGE_COLLAPSE_MAX_HEIGHT}px` } : undefined
      "
    >
      <div ref="contentInnerRef" class="plain-content-inner">
        <MarkdownMessagePart
          v-if="markdownEnabled"
          :content="userText"
          :refs="refs"
          :is-dark="isDark"
          :custom-html-tags="customHtmlTags"
        />
        <template v-else>{{ userText }}</template>
      </div>
    </div>
    <FileReviewCommentsCard v-if="review" :review="review" />
    <FileReferencesCard v-if="references" :block="references" />
    <SkillRequestCard v-if="skillRequest" :block="skillRequest" />
    <!-- 2026-12-09: the raw/rendered switch is an icon in the bubble's top
         right, mirroring the composer's markdown button, so it reads as a
         display mode instead of a second sentence next to the message. -->
    <button
      v-if="showModeButton"
      type="button"
      class="user-plain-mode"
      :title="markdownEnabled ? tm('message.viewRaw') : tm('message.viewRendered')"
      :aria-label="markdownEnabled ? tm('message.viewRaw') : tm('message.viewRendered')"
      :aria-pressed="markdownEnabled"
      @click.stop="rawMode = !rawMode"
      @mouseup.stop
    >
      <span
        class="mdi"
        :class="
          markdownEnabled ? 'mdi-language-markdown' : 'mdi-language-markdown-outline'
        "
        aria-hidden="true"
      />
    </button>
    <div v-if="collapsible" class="user-plain-actions">
      <button
        type="button"
        class="user-plain-action user-plain-action--expand"
        :aria-expanded="expanded"
        @click.stop="expanded = !expanded"
        @mouseup.stop
      >
        {{ expanded ? tm("message.collapse") : tm("message.expand") }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { parseFileReviewComments } from "@/utils/parseFileReviewComments";
import { parseFileReferences } from "@/utils/parseFileReferences";
import { parseSkillRequests } from "@/utils/parseSkillRequests";
import FileReviewCommentsCard from "./FileReviewCommentsCard.vue";
import FileReferencesCard from "./FileReferencesCard.vue";
import SkillRequestCard from "./SkillRequestCard.vue";
import MarkdownMessagePart from "./MarkdownMessagePart.vue";

const props = withDefaults(
  defineProps<{
    text: string;
    /** Theme flag forwarded to the markdown renderer. */
    isDark?: boolean;
    /** Custom html tags the markdown renderer may turn into components. */
    customHtmlTags?: string[];
    /** Web-search refs of the message (kept for parity with the bot bubble). */
    refs?: { used?: Array<Record<string, unknown>> } | null;
    /**
     * Remote transcripts keep the plain-text bubble: their markdown pipeline
     * is sandboxed and the bubble must not expose local controls.
     */
    remote?: boolean;
  }>(),
  {
    isDark: false,
    customHtmlTags: () => [],
    refs: null,
    remote: false,
  },
);

const { tm } = useModuleI18n("features/chat");

// 2026-12-09: a long user message is folded by HEIGHT, not by character
// count. What matters is how much of the transcript it pushes off screen —
// 400 characters of a poem fill half a page while 400 characters of a path
// list stay two lines — so the budget is the rendered height itself.
const USER_MESSAGE_COLLAPSE_MAX_HEIGHT = 400;
// Rounding and sub-pixel line heights can exceed the budget by a pixel or
// two without the clamp actually hiding a line; below this the toggle would
// appear for nothing.
const COLLAPSE_HEIGHT_TOLERANCE = 4;

// computeds cache on props.text, so each parse runs once per text change
// rather than on every re-render of the (potentially long) message list.
// Every parser scans the FULL text: a later block's marker sits after the
// earlier blocks, so feeding an earlier parser's userText here would make
// the later card silently vanish (2026-08-13 combined-block fix).
const review = computed(() => parseFileReviewComments(props.text));
const references = computed(() => parseFileReferences(props.text));
const skillRequest = computed(() => parseSkillRequests(props.text));
// The free-form text above the cards: block order is fixed
// (comments → references → skills) and each parser's userText is
// everything before its own marker, so the EARLIEST present block holds
// the clean prefix; later parsers' userText still contains the earlier
// raw blocks and must not be re-rendered as plain text.
const displayText = computed(() => {
  if (review.value) return review.value.userText;
  if (references.value) return references.value.userText;
  return skillRequest.value?.userText ?? "";
});

// What the user actually typed: the block-free prefix when a parsed card is
// present, otherwise the whole message.
const userText = computed(() =>
  review.value || references.value || skillRequest.value
    ? displayText.value
    : props.text,
);

// Fold / raw-rendered state is per component instance, i.e. per message.
const expanded = ref(false);
const rawMode = ref(false);

const markdownEnabled = computed(() => !props.remote && !rawMode.value);

// Measured height of the rendered block. The clip is a CSS max-height, so the
// inner element keeps its natural height and stays readable to the observer
// even while the visible box is clamped.
const contentRef = ref<HTMLElement | null>(null);
const contentInnerRef = ref<HTMLElement | null>(null);
const contentHeight = ref(0);
let contentObserver: ResizeObserver | null = null;

function measureContent(): void {
  contentHeight.value = contentRef.value?.scrollHeight ?? 0;
}

function observeContent(): void {
  if (typeof ResizeObserver === "undefined") return;
  contentObserver?.disconnect();
  contentObserver = null;
  if (!contentRef.value) return;
  // Late layout changes (an image decoding, a late font, a markdown block
  // growing) must re-decide whether the clamp applies at all.
  contentObserver = new ResizeObserver(() => measureContent());
  contentObserver.observe(contentRef.value);
  // The clamped outer box keeps its max-height when the chat text size
  // changes, so watch the natural inner height as well.
  if (contentInnerRef.value) contentObserver.observe(contentInnerRef.value);
}

onMounted(() => {
  measureContent();
  observeContent();
});

onBeforeUnmount(() => {
  contentObserver?.disconnect();
  contentObserver = null;
});

watch(
  [() => userText.value, markdownEnabled],
  () => {
    void nextTick(() => {
      measureContent();
      observeContent();
    });
  },
);

// Remote transcripts are never folded: they expose no expand control, so a
// clamp would hide content with no way to reveal it again.
const collapsible = computed(
  () =>
    !props.remote &&
    contentHeight.value >
      USER_MESSAGE_COLLAPSE_MAX_HEIGHT + COLLAPSE_HEIGHT_TOLERANCE,
);
const clamped = computed(
  () => collapsible.value && !expanded.value && Boolean(userText.value),
);
// Remote transcripts expose no display switch: their markdown pipeline is
// sandboxed, so a rendered view there is not the same document.
const showModeButton = computed(
  () => !props.remote && Boolean(userText.value),
);
</script>

<style scoped>
/* Mirrors ChatMessageList's .plain-content (the parent's scoped rule does
   not reach into this child, so it is re-declared here). */
.plain-content {
  white-space: pre-wrap;
}

/* 2026-12-09: the fold is a max-height clamp on the rendered block, so the
   full text stays in the DOM (a clamped element still reports the full
   scrollHeight) and expanding is instant. The mask fades the last lines
   instead of covering them with a colour, which stays correct on the user
   bubble in both themes. */
.plain-content--clamped {
  overflow: hidden;
  -webkit-mask-image: linear-gradient(
    to bottom,
    #000 calc(100% - 40px),
    transparent
  );
  mask-image: linear-gradient(to bottom, #000 calc(100% - 40px), transparent);
}

/* The markdown renderer lays out its own blocks, so the raw-text
   white-space rule must not leak into it. */
.plain-content--rendered {
  white-space: normal;
}

/* 2026-12-09: the rendered draft uses the bubble's own text size. The chat
   markdown root sets the agent body step (0.875rem) for a 15px user bubble,
   so a rendered message would otherwise change size when the display mode
   toggles. 1em resolves against the bubble instead of the chat body. */
.plain-content--rendered :deep(.chat-markdown.markstream-vue) {
  --ms-text-body: 1em;
  font-size: 1em;
}

/* 2026-12-09: the raw/rendered switch sits in the bubble's top-right corner
   as an icon, mirroring the composer's markdown button. It stays quiet until
   the bubble is hovered or the button is focused. */
.user-plain-part {
  position: relative;
}

/* Reserve the icon's width so a long first line never runs under it. */
.user-plain-part--with-mode .plain-content {
  padding-right: 22px;
}

.user-plain-mode {
  position: absolute;
  top: 0;
  right: -2px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  padding: 0;
  border: none;
  border-radius: 5px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  opacity: 0.5;
  transition: opacity 0.15s ease, background-color 0.15s ease;
}

.user-plain-mode:hover,
.user-plain-mode:focus-visible {
  opacity: 1;
  background: rgba(var(--v-theme-on-surface), 0.08);
  outline: none;
}

.user-plain-mode .mdi {
  font-size: 15px;
  line-height: 1;
}

/* Compact action row under the user text: only the fold toggle now; the
   display switch moved to the corner. */
.user-plain-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 4px;
}

.user-plain-action {
  border: none;
  background: transparent;
  padding: 0;
  font: inherit;
  font-size: 12px;
  line-height: 1.6;
  color: inherit;
  opacity: 0.7;
  cursor: pointer;
  border-radius: 4px;
}

.user-plain-action:hover {
  opacity: 1;
  text-decoration: underline;
}

.user-plain-action:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 2px;
  opacity: 1;
}
</style>
