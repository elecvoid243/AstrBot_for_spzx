<!-- Author: elecvoid243 @ 2026-08-01
     Spec: docs/superpowers/specs/2026-08-01-git-merge-cherrypick-conflict-frontend-design.md §4.3
     Conflict banner + resolution panel. Renders only while the polled
     conflict-status snapshot reports inConflict. Mutations go through the
     useSpcodeGitConflict handle passed as a prop (same pattern as
     GitLogView receiving the gitShow handle).

     2026-12-08 visual refresh + polling fix: the panel is a card stack
     (banner with progress bar, per-file cards, per-hunk choice toggles,
     sticky action bar) and its per-file UI state now survives the 30 s
     status poll - see conflictIdentity below. -->
<template>
  <!-- The computed below already filters to inConflict-only snapshots, so
       a bare `v-if="snapshot"` is the full guard (also keeps vue-tsc
       narrowing happy for the children). -->
  <div
    v-if="snapshot"
    class="git-conflict-panel"
    :class="{ 'is-expanded': expanded }"
  >
    <!-- Banner: operation + subject + progress; click toggles the panel. -->
    <button
      type="button"
      class="git-conflict-banner"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      <span class="git-conflict-banner-icon">
        <v-icon size="16" color="warning">mdi-alert-outline</v-icon>
      </span>
      <span class="git-conflict-banner-text">
        <span class="git-conflict-banner-title">
          {{
            tm(
              `spcodeProjectLoad.diffSidebar.conflict.banner.${
                snapshot.operation ?? "merge"
              }`,
            )
          }}
        </span>
        <span
          v-if="snapshot.operationSubject"
          class="git-conflict-banner-subject"
        >
          {{ snapshot.operationSubject }}
        </span>
      </span>
      <span class="git-conflict-banner-progress">
        {{
          tm("spcodeProjectLoad.diffSidebar.conflict.banner.progress", {
            resolved: snapshot.totalResolved,
            total: snapshot.totalResolved + snapshot.totalConflicted,
          })
        }}
      </span>
      <v-icon class="git-conflict-banner-chevron" size="16">{{
        expanded ? "mdi-chevron-up" : "mdi-chevron-down"
      }}</v-icon>
      <span class="git-conflict-banner-bar">
        <span
          class="git-conflict-banner-bar-fill"
          :style="{ width: `${progressPercent}%` }"
        ></span>
      </span>
    </button>

    <div v-if="expanded" class="git-conflict-body">
      <!-- Unresolved files -->
      <template v-if="snapshot.conflictedFiles.length > 0">
        <div class="git-conflict-group-label">
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.file.unresolvedGroup", {
              count: snapshot.totalConflicted,
            })
          }}
        </div>
        <div
          v-for="f in snapshot.conflictedFiles"
          :key="f.path"
          class="git-conflict-file"
          :class="{ 'is-open': openFile === f.path }"
        >
          <button
            type="button"
            class="git-conflict-file-head"
            :title="f.path"
            @click="toggleFile(f.path)"
          >
            <v-icon size="16" color="warning">mdi-file-alert-outline</v-icon>
            <span class="git-conflict-file-path">{{ f.path }}</span>
            <span v-if="chosenCount(f) > 0" class="git-conflict-file-picked">
              {{ chosenCount(f) }}/{{ f.hunks.length }}
            </span>
            <span class="git-conflict-file-status">{{ f.status }}</span>
            <v-icon class="git-conflict-file-chevron" size="16">{{
              openFile === f.path ? "mdi-chevron-up" : "mdi-chevron-down"
            }}</v-icon>
          </button>

          <div v-if="openFile === f.path" class="git-conflict-file-body">
            <!-- Binary / oversized: whole-file only -->
            <div v-if="f.binary || f.truncated" class="git-conflict-note">
              <v-icon size="14">mdi-information-outline</v-icon>
              <span>
                {{
                  tm(
                    f.binary
                      ? "spcodeProjectLoad.diffSidebar.conflict.file.binary"
                      : "spcodeProjectLoad.diffSidebar.conflict.file.truncated",
                  )
                }}
              </span>
            </div>

            <!-- Hunk list -->
            <template v-else>
              <div
                v-for="h in f.hunks"
                :key="h.index"
                class="git-conflict-hunk"
              >
                <div class="git-conflict-hunk-head">
                  <span class="git-conflict-hunk-range"
                    >L{{ h.startLine }}&ndash;{{ h.endLine }}</span
                  >
                  <v-btn-toggle
                    :model-value="choices[f.path]?.[h.index]"
                    mandatory
                    density="compact"
                    variant="outlined"
                    color="primary"
                    class="git-conflict-hunk-choice"
                    @update:model-value="setChoice(f.path, h.index, $event)"
                  >
                    <v-btn size="x-small" value="ours">
                      {{
                        tm(
                          "spcodeProjectLoad.diffSidebar.conflict.file.hunkChoiceOurs",
                        )
                      }}
                    </v-btn>
                    <v-btn size="x-small" value="theirs">
                      {{
                        tm(
                          "spcodeProjectLoad.diffSidebar.conflict.file.hunkChoiceTheirs",
                        )
                      }}
                    </v-btn>
                    <v-btn v-if="h.base !== null" size="x-small" value="base">
                      {{
                        tm(
                          "spcodeProjectLoad.diffSidebar.conflict.file.hunkChoiceBase",
                        )
                      }}
                    </v-btn>
                  </v-btn-toggle>
                </div>
                <div class="git-conflict-hunk-cols">
                  <div
                    class="git-conflict-hunk-col"
                    :class="{
                      'is-chosen': choices[f.path]?.[h.index] === 'ours',
                      'is-dimmed':
                        !!choices[f.path]?.[h.index] &&
                        choices[f.path]?.[h.index] !== 'ours',
                    }"
                  >
                    <div class="git-conflict-hunk-label">
                      {{
                        tm(
                          "spcodeProjectLoad.diffSidebar.conflict.file.oursLabel",
                          { label: h.oursLabel },
                        )
                      }}
                    </div>
                    <div
                      class="git-conflict-hunk-code"
                      v-html="hunkHtml(f, h, 'ours')"
                    ></div>
                  </div>
                  <div
                    class="git-conflict-hunk-col"
                    :class="{
                      'is-chosen': choices[f.path]?.[h.index] === 'theirs',
                      'is-dimmed':
                        !!choices[f.path]?.[h.index] &&
                        choices[f.path]?.[h.index] !== 'theirs',
                    }"
                  >
                    <div class="git-conflict-hunk-label">
                      {{
                        tm(
                          "spcodeProjectLoad.diffSidebar.conflict.file.theirsLabel",
                          { label: h.theirsLabel },
                        )
                      }}
                    </div>
                    <div
                      class="git-conflict-hunk-code"
                      v-html="hunkHtml(f, h, 'theirs')"
                    ></div>
                  </div>
                </div>
              </div>
            </template>

            <!-- Custom editor (prefilled with the full ours content) -->
            <div v-if="customEditing === f.path" class="git-conflict-custom">
              <CodeMirrorEditor
                v-model="customContent"
                :file-path="f.path"
                class="git-conflict-custom-editor"
              />
              <div class="git-conflict-actions">
                <v-btn
                  size="x-small"
                  variant="text"
                  @click="customEditing = null"
                >
                  {{
                    tm(
                      "spcodeProjectLoad.diffSidebar.conflict.file.customCancel",
                    )
                  }}
                </v-btn>
                <v-spacer />
                <v-btn
                  size="x-small"
                  variant="tonal"
                  color="primary"
                  :disabled="!customContent"
                  @click="applyCustom(f.path)"
                >
                  {{
                    tm(
                      "spcodeProjectLoad.diffSidebar.conflict.file.customApply",
                    )
                  }}
                </v-btn>
              </div>
            </div>

            <!-- File-level actions -->
            <div v-else class="git-conflict-actions">
              <v-btn
                v-if="!f.binary && !f.truncated && f.hunks.length > 0"
                size="x-small"
                variant="tonal"
                color="primary"
                :disabled="chosenCount(f) < f.hunks.length"
                @click="applyHunks(f)"
              >
                {{
                  tm("spcodeProjectLoad.diffSidebar.conflict.file.applyHunks", {
                    chosen: chosenCount(f),
                    total: f.hunks.length,
                  })
                }}
              </v-btn>
              <v-btn
                size="x-small"
                variant="text"
                @click="applyWhole(f.path, 'ours')"
              >
                {{ tm("spcodeProjectLoad.diffSidebar.conflict.file.useOurs") }}
              </v-btn>
              <v-btn
                size="x-small"
                variant="text"
                @click="applyWhole(f.path, 'theirs')"
              >
                {{
                  tm("spcodeProjectLoad.diffSidebar.conflict.file.useTheirs")
                }}
              </v-btn>
              <v-spacer />
              <v-btn
                v-if="!f.binary"
                size="x-small"
                variant="text"
                prepend-icon="mdi-pencil-outline"
                @click="startCustom(f)"
              >
                {{
                  tm("spcodeProjectLoad.diffSidebar.conflict.file.customEdit")
                }}
              </v-btn>
            </div>
          </div>
        </div>
      </template>

      <!-- Resolved files -->
      <template v-if="snapshot.resolvedFiles.length > 0">
        <div class="git-conflict-group-label">
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.file.resolvedGroup", {
              count: snapshot.totalResolved,
            })
          }}
        </div>
        <div
          v-for="p in snapshot.resolvedFiles"
          :key="p"
          class="git-conflict-resolved-file"
        >
          <v-icon size="14" color="success">mdi-check-circle-outline</v-icon>
          <span class="git-conflict-file-path">{{ p }}</span>
        </div>
      </template>

      <!-- Footer: batch / abort / continue -->
      <div class="git-conflict-footer">
        <v-btn size="x-small" variant="tonal" @click="confirmAll('ours')">
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.footer.resolveAllOurs")
          }}
        </v-btn>
        <v-btn size="x-small" variant="tonal" @click="confirmAll('theirs')">
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.footer.resolveAllTheirs")
          }}
        </v-btn>
        <v-spacer />
        <v-btn
          size="x-small"
          variant="text"
          color="error"
          @click="abortOpen = true"
        >
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.footer.abort", {
              operation: opLabel,
            })
          }}
        </v-btn>
        <v-btn
          size="x-small"
          variant="tonal"
          color="primary"
          :disabled="!snapshot.allResolved"
          :title="
            snapshot.allResolved
              ? ''
              : tm(
                  'spcodeProjectLoad.diffSidebar.conflict.footer.continueBlocked',
                )
          "
          @click="continueOpen = true"
        >
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.footer.continue", {
              operation: opLabel,
            })
          }}
        </v-btn>
      </div>
    </div>

    <!-- Continue confirm (message field only for merge) -->
    <v-dialog v-model="continueOpen" persistent max-width="440">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{
            tm("spcodeProjectLoad.diffSidebar.conflict.footer.continue", {
              operation: opLabel,
            })
          }}
        </v-card-title>
        <v-card-text class="pt-4">
          <v-textarea
            v-if="snapshot.operation === 'merge'"
            v-model="continueMessage"
            :label="
              tm(
                'spcodeProjectLoad.diffSidebar.conflict.footer.continueMessageLabel',
              )
            "
            rows="2"
            auto-grow
            density="compact"
            variant="outlined"
            name="conflict-continue-message"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="continueOpen = false">
            {{ tm("spcodeProjectLoad.diffSidebar.conflict.footer.cancel") }}
          </v-btn>
          <v-btn variant="tonal" color="primary" @click="doContinue">
            {{
              tm("spcodeProjectLoad.diffSidebar.conflict.footer.continue", {
                operation: opLabel,
              })
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- Abort confirm -->
    <v-dialog v-model="abortOpen" persistent max-width="440">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{
            tm(
              "spcodeProjectLoad.diffSidebar.conflict.footer.abortConfirmTitle",
              {
                operation: opLabel,
              },
            )
          }}
        </v-card-title>
        <v-card-text class="pt-4">
          {{
            tm(
              "spcodeProjectLoad.diffSidebar.conflict.footer.abortConfirmMessage",
              { operation: opLabel },
            )
          }}
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="abortOpen = false">
            {{ tm("spcodeProjectLoad.diffSidebar.conflict.footer.cancel") }}
          </v-btn>
          <v-btn variant="tonal" color="error" @click="doAbort">
            {{
              tm(
                "spcodeProjectLoad.diffSidebar.conflict.footer.abortConfirmAction",
              )
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- Resolve-all confirm -->
    <v-dialog v-model="allOpen" persistent max-width="440">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{
            tm(
              "spcodeProjectLoad.diffSidebar.conflict.footer.resolveAllConfirmTitle",
            )
          }}
        </v-card-title>
        <v-card-text class="pt-4">
          {{
            tm(
              "spcodeProjectLoad.diffSidebar.conflict.footer.resolveAllConfirm",
              { count: snapshot.totalConflicted, side: allSide },
            )
          }}
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="allOpen = false">
            {{ tm("spcodeProjectLoad.diffSidebar.conflict.footer.cancel") }}
          </v-btn>
          <v-btn variant="tonal" color="primary" @click="doResolveAll">
            {{
              tm(
                "spcodeProjectLoad.diffSidebar.conflict.footer.resolveAllAction",
              )
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>
<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import CodeMirrorEditor from "@/components/chat/message_list_comps/CodeMirrorEditor.vue";
import type { UseSpcodeGitConflict } from "@/composables/useSpcodeGitConflict";
import type {
  ConflictedFile,
  ConflictHunk,
  ConflictSnapshot,
  SpcodeResolveResult,
  SpcodeConflictActionResult,
} from "@/composables/parseSpcodeGitConflict";
import {
  ensureShikiLanguages,
  renderShikiCode,
  detectLanguage,
  escapeHtml,
} from "@/utils/shiki";

const props = defineProps<{ conflict: UseSpcodeGitConflict }>();

const emit = defineEmits<{
  (e: "resolved"): void;
  (e: "completed"): void;
  (
    e: "failed",
    payload: { reason: string; stderr?: string; count?: number },
  ): void;
  (e: "expand-change", open: boolean): void;
}>();

const { tm } = useModuleI18n("features/chat");

// 2026-12-08: every poll hands the panel a brand-new snapshot object, and a
// poll that fails leaves the composable in an error / loading state that
// carries no snapshot at all. Keeping the last in-conflict snapshot around
// means a poll hiccup no longer unmounts the panel, which would throw away
// the open file card, the hunk choices and the manual editor.
const lastConflictSnapshot = ref<ConflictSnapshot | null>(null);
watch(
  () => props.conflict.state.value,
  (s) => {
    if (s.kind !== "ok") return;
    lastConflictSnapshot.value = s.snapshot.inConflict ? s.snapshot : null;
  },
  // Seeds from the snapshot the panel mounted with, so the very first
  // failed poll already has something to keep on screen.
  { immediate: true },
);

const snapshot = computed<ConflictSnapshot | null>(() => {
  const s = props.conflict.state.value;
  if (s.kind === "ok") {
    return s.snapshot.inConflict ? s.snapshot : null;
  }
  return lastConflictSnapshot.value;
});

const progressPercent = computed(() => {
  const s = snapshot.value;
  if (!s) return 0;
  const total = s.totalResolved + s.totalConflicted;
  return total === 0 ? 0 : Math.round((s.totalResolved / total) * 100);
});

const opLabel = computed(() =>
  tm(
    `spcodeProjectLoad.diffSidebar.conflict.op.${
      snapshot.value?.operation ?? "merge"
    }`,
  ),
);

// 2026-08-16 syntax highlighting: same Shiki pipeline as the file
// browser (FileBrowserFilePreview.vue) - one shared highlighter for
// the whole panel, initialized lazily once mounted.
const shikiHighlighter = ref<any>(null);
const shikiReady = ref(false);

onMounted(async () => {
  try {
    shikiHighlighter.value = await ensureShikiLanguages();
    shikiReady.value = true;
  } catch (err) {
    console.error("Shiki init failed:", err);
  }
});

/** Render one conflict side (ours/theirs) as highlighted HTML.
 *  Falls back to escaped plain text while Shiki is loading or when
 *  rendering fails, so the hunk stays readable either way. */
function hunkHtml(
  f: ConflictedFile,
  h: ConflictHunk,
  side: "ours" | "theirs",
): string {
  const code = side === "ours" ? h.ours : h.theirs;
  if (!shikiReady.value || !shikiHighlighter.value) {
    return `<pre><code>${escapeHtml(code)}</code></pre>`;
  }
  try {
    return renderShikiCode(
      shikiHighlighter.value,
      code,
      detectLanguage(f.path),
      "auto",
    );
  } catch (err) {
    console.error("Shiki render failed:", err);
    return `<pre><code>${escapeHtml(code)}</code></pre>`;
  }
}

const expanded = ref(false);
const openFile = ref<string | null>(null);

// 2026-08-16: when expanded, the panel takes over the whole sidebar
// (the sidebar hides its own body via the expand-change event); tell
// the parent so it can swap the layout.
watch(expanded, (open) => {
  emit("expand-change", open);
});
const choices = ref<Record<string, Record<number, "ours" | "theirs" | "base">>>(
  {},
);
const customEditing = ref<string | null>(null);
const customContent = ref("");
const continueOpen = ref(false);
const continueMessage = ref("");
const abortOpen = ref(false);
const allOpen = ref(false);
const allSide = ref<"ours" | "theirs">("ours");

// Reset per-file UI state when a NEW conflict operation starts (identity
// = operation + ref). The watcher is keyed on a plain identity string on
// purpose: watching the snapshot - or an array built from it - yields a
// fresh value on every poll tick, which used to wipe the open file card,
// the hunk choices and the manual editor while the user was working on
// them. A conflict that ends (identity -> null) also resets, so the next
// operation never inherits the previous one.
const conflictIdentity = computed(() =>
  snapshot.value
    ? `${snapshot.value.operation ?? ""}|${snapshot.value.operationRef ?? ""}`
    : null,
);
watch(conflictIdentity, () => {
  choices.value = {};
  openFile.value = null;
  customEditing.value = null;
  expanded.value = false;
});

function toggleFile(path: string): void {
  openFile.value = openFile.value === path ? null : path;
}

function setChoice(path: string, index: number, choice: unknown): void {
  if (choice !== "ours" && choice !== "theirs" && choice !== "base") return;
  const c = choice as "ours" | "theirs" | "base";
  const fileChoices: Record<number, "ours" | "theirs" | "base"> = {
    ...(choices.value[path] ?? {}),
    [index]: c,
  };
  choices.value = { ...choices.value, [path]: fileChoices };
}

function chosenCount(f: ConflictedFile): number {
  return Object.keys(choices.value[f.path] ?? {}).length;
}

// Shared result fan-out: ok -> tell the parent which refresh tier to run;
// failure -> parent surfaces the reason via the snackbar.
function handleResult(
  r: SpcodeResolveResult | SpcodeConflictActionResult,
  kind: "resolve" | "complete",
): void {
  if (r.ok) {
    if (kind === "resolve") {
      emit("resolved");
    } else {
      emit("completed");
    }
    return;
  }
  const remaining =
    "remainingConflicts" in r ? r.remainingConflicts : undefined;
  emit("failed", {
    reason: r.reason,
    stderr: r.stderr,
    count: remaining?.length,
  });
}

async function applyHunks(f: ConflictedFile): Promise<void> {
  const fileChoices = choices.value[f.path] ?? {};
  const hunks = Object.entries(fileChoices).map(([idx, choice]) => ({
    index: Number(idx),
    choice,
  }));
  const r = await props.conflict.resolve({
    mode: "hunks",
    file: f.path,
    hunks,
  });
  if (r.ok && !r.partial) {
    const next = { ...choices.value };
    delete next[f.path];
    choices.value = next;
  }
  handleResult(r, "resolve");
}

async function applyWhole(
  path: string,
  side: "ours" | "theirs",
): Promise<void> {
  handleResult(
    await props.conflict.resolve({
      mode: "whole",
      file: path,
      resolution: side,
    }),
    "resolve",
  );
}

function startCustom(f: ConflictedFile): void {
  // Prefill with the full ours-side stage content from the status payload
  // (/spcode/git-file reads blobs at a ref, not the working tree).
  customContent.value = f.threeWay.ours ?? "";
  customEditing.value = f.path;
}

async function applyCustom(path: string): Promise<void> {
  const r = await props.conflict.resolve({
    mode: "custom",
    file: path,
    content: customContent.value,
  });
  if (r.ok) customEditing.value = null;
  handleResult(r, "resolve");
}

function confirmAll(side: "ours" | "theirs"): void {
  allSide.value = side;
  allOpen.value = true;
}

async function doResolveAll(): Promise<void> {
  allOpen.value = false;
  handleResult(
    await props.conflict.resolve({ mode: "all", resolution: allSide.value }),
    "resolve",
  );
}

async function doContinue(): Promise<void> {
  continueOpen.value = false;
  const msg = continueMessage.value.trim();
  continueMessage.value = "";
  handleResult(await props.conflict.continueOp(msg || undefined), "complete");
}

async function doAbort(): Promise<void> {
  abortOpen.value = false;
  handleResult(await props.conflict.abort(), "complete");
}
</script>

<style scoped>
.git-conflict-panel {
  border-bottom: 1px solid
    var(--chat-border, rgba(var(--v-theme-on-surface), 0.1));
  /* The panel lives OUTSIDE the sidebar's scroll container
     (.git-diff-sidebar-body), so it needs its own bounded flex
     column with an internally scrolling body. */
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex-shrink: 0;
  /* Lets the hunk columns stack in the narrow sidebar and sit side by
     side once the sidebar goes fullscreen. */
  container-type: inline-size;
}
/* 2026-08-16: expanded panels take over the whole sidebar - the
   sidebar hides its own body while the panel is open, so flex:1
   here fills all remaining space. Collapsing the banner releases
   it back. */
.git-conflict-panel.is-expanded {
  flex: 1 1 0%;
}

/* ── Banner ─────────────────────────────────────────────────── */

.git-conflict-banner {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 10px 12px 12px;
  border: none;
  cursor: pointer;
  text-align: left;
  font-size: 12px;
  color: rgb(var(--v-theme-on-surface));
  background: linear-gradient(
    135deg,
    rgba(var(--v-theme-warning), 0.18) 0%,
    rgba(var(--v-theme-warning), 0.06) 100%
  );
  transition: background 0.15s ease;
}
.git-conflict-banner:hover {
  background: linear-gradient(
    135deg,
    rgba(var(--v-theme-warning), 0.24) 0%,
    rgba(var(--v-theme-warning), 0.1) 100%
  );
}
.git-conflict-banner-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  background: rgba(var(--v-theme-warning), 0.2);
}
.git-conflict-banner-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.git-conflict-banner-title {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.3;
}
.git-conflict-banner-subject {
  font-size: 11px;
  line-height: 1.3;
  color: rgba(var(--v-theme-on-surface), 0.65);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.git-conflict-banner-progress {
  flex-shrink: 0;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  background: rgba(var(--v-theme-on-surface), 0.07);
}
.git-conflict-banner-chevron {
  flex-shrink: 0;
  opacity: 0.7;
}
.git-conflict-banner-bar {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 2px;
  background: rgba(var(--v-theme-on-surface), 0.08);
}
.git-conflict-banner-bar-fill {
  display: block;
  height: 100%;
  background: rgb(var(--v-theme-success));
  transition: width 0.25s ease;
}

/* ── Body ───────────────────────────────────────────────────── */

.git-conflict-body {
  flex: 1 1 0%;
  min-height: 0;
  overflow-y: auto;
  /* No bottom padding: the sticky footer bleeds to the panel edges. */
  padding: 12px 12px 0;
  font-size: 12px;
}
.git-conflict-group-label {
  margin: 2px 0 6px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

/* ── File card ──────────────────────────────────────────────── */

.git-conflict-file {
  margin-bottom: 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: 10px;
  background: rgba(var(--v-theme-on-surface), 0.02);
  overflow: hidden;
  transition:
    border-color 0.15s ease,
    box-shadow 0.15s ease;
}
.git-conflict-file.is-open {
  border-color: rgba(var(--v-theme-primary), 0.45);
  box-shadow: 0 1px 8px rgba(var(--v-theme-on-surface), 0.06);
}
.git-conflict-file-head {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  background: none;
  border: none;
  cursor: pointer;
  font-size: 12px;
  color: inherit;
  text-align: left;
}
.git-conflict-file-head:hover {
  background: rgba(var(--v-theme-on-surface), 0.04);
}
.git-conflict-file-path {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: monospace;
}
.git-conflict-file-picked {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}
.git-conflict-file-status {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: 4px;
  font-family: monospace;
  font-size: 11px;
  background: rgba(var(--v-theme-warning), 0.18);
}
.git-conflict-file-chevron {
  flex-shrink: 0;
  opacity: 0.6;
}
.git-conflict-file-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}

/* ── Hunk ───────────────────────────────────────────────────── */

.git-conflict-hunk {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}
.git-conflict-hunk-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 8px;
  background: rgba(var(--v-theme-on-surface), 0.03);
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.06);
}
.git-conflict-hunk-range {
  padding: 1px 6px;
  border-radius: 4px;
  font-family: monospace;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.75);
  background: rgba(var(--v-theme-on-surface), 0.07);
}
/* Compact ours/theirs switch: deliberately smaller than the file-level
   action buttons so the hunk header stays a one-line control.
   v-btn-group pins its own height per density (compact = 36px) and stamps
   an inline `height: auto` on the buttons, so both need an explicit
   override to shrink the switch. */
.git-conflict-hunk-choice.v-btn-group {
  height: 22px;
}
.git-conflict-hunk-choice :deep(.v-btn) {
  min-width: 0;
  height: 22px !important;
  padding-inline: 6px;
  font-size: 10px;
  letter-spacing: 0;
  text-transform: none;
}
.git-conflict-hunk-choice :deep(.v-btn__content) {
  line-height: 1;
}
.git-conflict-hunk-cols {
  display: grid;
  grid-template-columns: 1fr 1fr;
  /* 1px gap over a tinted grid background draws the divider. */
  gap: 1px;
  background: rgba(var(--v-theme-on-surface), 0.08);
}
@container (max-width: 560px) {
  .git-conflict-hunk-cols {
    grid-template-columns: 1fr;
  }
}
.git-conflict-hunk-col {
  min-width: 0;
  padding: 8px;
  background: rgb(var(--v-theme-surface));
  transition:
    background 0.15s ease,
    opacity 0.15s ease;
}
/* The picked side is tinted and ringed; the other one recedes so the
   current choice reads at a glance. */
.git-conflict-hunk-col.is-chosen {
  background: rgba(var(--v-theme-primary), 0.07);
  box-shadow: inset 0 0 0 1px rgba(var(--v-theme-primary), 0.35);
}
.git-conflict-hunk-col.is-dimmed {
  opacity: 0.72;
}
.git-conflict-hunk-label {
  margin-bottom: 4px;
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}
/* :deep() - the <pre> is injected via v-html, so it carries no scoped
   attribute and plain `.git-conflict-hunk-col pre` would not match. */
.git-conflict-hunk-code :deep(pre) {
  margin: 0;
  padding: 6px 8px;
  font-size: 11px;
  line-height: 1.5;
  font-family: monospace;
  background: rgba(var(--v-theme-on-surface), 0.04);
  border-radius: 6px;
  overflow: auto;
  max-height: 180px;
  white-space: pre-wrap;
  word-break: break-all;
}

/* ── Actions / editor / resolved list ───────────────────────── */

.git-conflict-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}
.git-conflict-custom {
  display: flex;
  flex-direction: column;
  height: 280px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 8px;
  overflow: hidden;
}
.git-conflict-custom-editor {
  flex: 1;
  min-height: 0;
}
.git-conflict-custom .git-conflict-actions {
  padding: 6px 8px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}
.git-conflict-resolved-file {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border-radius: 6px;
  color: rgba(var(--v-theme-on-surface), 0.7);
}
.git-conflict-resolved-file + .git-conflict-resolved-file {
  margin-top: 2px;
}
.git-conflict-note {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.75);
  background: rgba(var(--v-theme-info), 0.1);
}

/* ── Sticky action bar ──────────────────────────────────────── */

.git-conflict-footer {
  position: sticky;
  bottom: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  /* Negative inline margins bleed the bar past the body's padding. */
  margin: 4px -12px 0;
  padding: 8px 12px;
  background: rgb(var(--v-theme-surface));
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  box-shadow: 0 -4px 12px rgba(var(--v-theme-on-surface), 0.05);
}
</style>
