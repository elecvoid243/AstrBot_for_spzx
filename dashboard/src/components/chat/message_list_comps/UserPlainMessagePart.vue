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
  <div class="user-plain-part">
    <div
      v-if="userText"
      class="plain-content"
      :class="{ 'plain-content--rendered': markdownEnabled }"
    >
      <MarkdownMessagePart
        v-if="markdownEnabled"
        :content="visibleText"
        :refs="refs"
        :is-dark="isDark"
        :custom-html-tags="customHtmlTags"
      />
      <template v-else>{{ visibleText }}</template>
    </div>
    <FileReviewCommentsCard v-if="review" :review="review" />
    <FileReferencesCard v-if="references" :block="references" />
    <SkillRequestCard v-if="skillRequest" :block="skillRequest" />
    <div v-if="showActions" class="user-plain-actions">
      <button
        v-if="collapsible"
        type="button"
        class="user-plain-action user-plain-action--expand"
        :aria-expanded="expanded"
        @click.stop="expanded = !expanded"
        @mouseup.stop
      >
        {{ expanded ? tm("message.collapse") : tm("message.expand") }}
      </button>
      <button
        type="button"
        class="user-plain-action user-plain-action--mode"
        @click.stop="rawMode = !rawMode"
        @mouseup.stop
      >
        {{ markdownEnabled ? tm("message.viewRaw") : tm("message.viewRendered") }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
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

// Long user messages are folded to this many characters. The preview cuts on
// a paragraph/line boundary near the end of the window so a fenced code
// block is not sliced in half.
const USER_MESSAGE_COLLAPSE_THRESHOLD = 400;
const COLLAPSE_BOUNDARY_SEARCH_RATIO = 0.4;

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
const collapsible = computed(
  () => !props.remote && userText.value.length > USER_MESSAGE_COLLAPSE_THRESHOLD,
);
// Remote transcripts are never folded: they have no expand control, so a cut
// preview would hide content with no way to reveal it again.
const visibleText = computed(() =>
  expanded.value || props.remote
    ? userText.value
    : cutForPreview(userText.value),
);
const showActions = computed(
  () => !props.remote && Boolean(userText.value),
);

/**
 * Cut a long user message down to a preview.
 *
 * The cut prefers a paragraph break, then a line break, and only accepts a
 * boundary found in the last 40% of the window so the preview stays close
 * to the threshold. Cutting on a boundary keeps a fenced code block from
 * being sliced in half.
 *
 * Args:
 *   text: Full user text of the message.
 *
 * Returns:
 *   The preview text (ellipsis appended) when the text is longer than the
 *   collapse threshold, otherwise the text unchanged.
 */
function cutForPreview(text: string): string {
  if (text.length <= USER_MESSAGE_COLLAPSE_THRESHOLD) return text;
  const window = text.slice(0, USER_MESSAGE_COLLAPSE_THRESHOLD);
  const searchFrom = Math.floor(
    USER_MESSAGE_COLLAPSE_THRESHOLD * (1 - COLLAPSE_BOUNDARY_SEARCH_RATIO),
  );
  const paragraphBreak = window.lastIndexOf("\n\n");
  const lineBreak = window.lastIndexOf("\n");
  let cut = -1;
  if (paragraphBreak >= searchFrom) cut = paragraphBreak;
  else if (lineBreak >= searchFrom) cut = lineBreak;
  const head = cut > 0 ? window.slice(0, cut) : window;
  return `${head.trimEnd()}…`;
}
</script>

<style scoped>
/* Mirrors ChatMessageList's .plain-content (the parent's scoped rule does
   not reach into this child, so it is re-declared here). */
.plain-content {
  white-space: pre-wrap;
}

/* The markdown renderer lays out its own blocks, so the raw-text
   white-space rule must not leak into it. */
.plain-content--rendered {
  white-space: normal;
}

/* Compact action row under the user text: the fold toggle and the
   raw/rendered switch of a single bubble. */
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
