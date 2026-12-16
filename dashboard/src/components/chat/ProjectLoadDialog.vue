<script lang="ts">
export type ProjectLoadSubmitPayload =
  | { mode: "project"; path: string }
  | { mode: "unload" }
  | { mode: "codegraph" | "codegraph-init"; path: string; legacyText: string };
</script>

<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { useProjectPathHistory } from "@/composables/useProjectPathHistory";
import { useSpcodeSession } from "@/composables/useSpcodeSession";
import ProjectDirectoryBrowser from "./ProjectDirectoryBrowser.vue";
import SpSegmentedControl from "./SpSegmentedControl.vue";

interface Props {
  wakePrefixes: string[];
  commandMode?: "project" | "codegraph";
  relocate?: boolean;
}

const props = withDefaults(defineProps<Props>(), {
  wakePrefixes: () => ["/"],
  commandMode: "project",
});

const emit = defineEmits<{
  submit: [payload: ProjectLoadSubmitPayload];
}>();

// ── i18n / shared singletons ────────────────────────────────────────────
const { tm } = useModuleI18n("features/chat");

// ── Derived ─────────────────────────────────────────────────────────────
const dialogTitle = computed(() =>
  props.commandMode === "codegraph"
    ? tm("spcodeProjectLoad.dialog.codegraphTitle")
    : props.relocate ? tm("project.recovery.relocate") : tm("spcodeProjectLoad.dialog.title"),
);

// ── Codegraph 管理双子页(2026-09-08) ───────────────────────────────────
// "初始化 / 更新" → POST /spcode/codegraph-init（codegraph init，已初始化
// 时后端自动 --force 重建）；"设置默认目录" → POST /spcode/codegraph-set
// （原有行为）。两页共用下方的路径输入 + 历史列表。
const codegraphTab = ref<string>("init");
const codegraphSegments = computed(() => [
  { value: "init", label: tm("spcodeProjectLoad.dialog.codegraphTabInit") },
  { value: "set", label: tm("spcodeProjectLoad.dialog.codegraphTabSet") },
]);
const codegraphHint = computed(() =>
  codegraphTab.value === "init"
    ? tm("spcodeProjectLoad.dialog.codegraphInitHint")
    : tm("spcodeProjectLoad.dialog.codegraphSetHint"),
);
const submitLabel = computed(() => {
  if (props.relocate) return tm("project.recovery.relocate");
  if (props.commandMode !== "codegraph") {
    return tm("spcodeProjectLoad.dialog.submit");
  }
  return codegraphTab.value === "init"
    ? tm("spcodeProjectLoad.dialog.codegraphInitSubmit")
    : tm("spcodeProjectLoad.dialog.codegraphSetSubmit");
});

// ── Reactive state ──────────────────────────────────────────────────────
const dialogOpen = ref(false);
const path = ref("");
// 应用内目录选择器开关(2026-08-15):"浏览…"按钮打开它,选中绝对路径回填 path。
const canBrowse = localStorage.getItem("role") === "admin";
const browserOpen = ref(false);

// Shared recent-path history (localStorage-backed singleton); also fed
// by ProjectDialog so both entry points see the same recents.
const { recentPaths, addToPathHistory, removeFromPathHistory } =
  useProjectPathHistory();
const canSubmit = computed(() => path.value.trim().length > 0);

// 2026-12-09: the codegraph sub-pages can act on the directory this session
// already has loaded, so nobody has to retype a path they are sitting in.
// The fallback in `useSpcodeSession` keeps this readable outside a session
// (e.g. a bare dialog mount), where no directory is known and the shortcut
// is not rendered at all.
const { directory: sessionDirectory } = useSpcodeSession();
const currentProjectPath = computed(() => (sessionDirectory.value ?? "").trim());
const canUseCurrentProject = computed(() => currentProjectPath.value.length > 0);

// Reset transient input when the dialog opens (restore every option to its
// default; preserve the history dropdown). The path is cleared explicitly in
// `openLoadDialog()` so the "浏览…" picker can pre-fill it when opened from
// within the dialog (2026-08-15).
watch(dialogOpen, (open) => {
  if (open) {
    codegraphTab.value = "init";
  }
});

// ── Public API (exposed) ───────────────────────────────────────────────
/**
 * Open the dialog. Exposed via ``defineExpose`` so external triggers
 * (the spcode "currently loaded project" chip, or the ``+`` menu
 * entry's slim trigger) can summon the same dialog from anywhere in
 * the app.
 */
function openLoadDialog(): void {
  path.value = "";
  dialogOpen.value = true;
}

function closeLoadDialog(): void {
  dialogOpen.value = false;
}

defineExpose({ openLoadDialog, closeLoadDialog });

// ── Handlers ────────────────────────────────────────────────────────────
/**
 * Handle a directory chosen in the in-app file browser: fill the path
 * field. The selected absolute path comes straight from the backend
 * (ProjectDirectoryBrowser only ever emits backend-returned paths), so it
 * flows into the exact same submit chain as a manually typed path — text
 * input remains fully available (2026-08-15).
 */
function onBrowserSelect(selectedPath: string): void {
  path.value = selectedPath;
}

/**
 * Run the active codegraph sub-page against the session’s loaded project.
 *
 * The shortcut only fills the same path field the user would type into, so
 * it flows through ``onConfirm`` unchanged: no second submit path, and the
 * recent-path history is updated exactly as a manual entry would.
 */
async function onUseCurrentProject(): Promise<void> {
  if (!canUseCurrentProject.value) return;
  path.value = currentProjectPath.value;
  await onConfirm();
}

async function onConfirm(): Promise<void> {
  const trimmed = path.value.trim();
  if (!trimmed) return;
  addToPathHistory(trimmed);
  if (props.commandMode === "codegraph") {
    const isInit = codegraphTab.value === "init";
    const quoted = /\s/.test(trimmed) && !trimmed.startsWith('"') ? `"${trimmed}"` : trimmed;
    emit("submit", {
      mode: isInit ? "codegraph-init" : "codegraph",
      path: trimmed,
      legacyText: `${props.wakePrefixes[0] || "/"}codegraph ${isInit ? "init" : "set"} ${quoted}`,
    });
  } else {
    emit("submit", { mode: "project", path: trimmed });
  }
  dialogOpen.value = false;
}

</script>

<template>
  <v-dialog v-model="dialogOpen" max-width="540">
    <v-card>
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">
        {{ dialogTitle }}
      </v-card-title>
      <v-card-text>
        <p v-if="props.relocate" class="mb-3">{{ tm("project.recovery.scope") }}</p>
        <v-form @submit.prevent="onConfirm">
          <!--
            Codegraph 管理双子页(2026-09-08):"初始化 / 更新" 对指定目录
            执行 codegraph init(已初始化时后端自动 --force 重建索引);
            "设置默认目录" 执行 codegraph set(会重启 MCP)。两页共用下方
            路径输入 + 历史列表。
          -->
          <template v-if="props.commandMode === 'codegraph'">
            <SpSegmentedControl
              v-model="codegraphTab"
              :segments="codegraphSegments"
            />
            <div class="codegraph-hint-row mt-2 mb-3">
              <div class="text-caption text-medium-emphasis">
                {{ codegraphHint }}
              </div>
              <!-- 2026-12-09: run the active sub-page on the directory the
                   session already has loaded, instead of retyping a path.
                   Hidden when nothing is loaded: there would be nothing to
                   shortcut, and a dead control only invites a click. -->
              <v-btn
                v-if="canUseCurrentProject"
                size="small"
                variant="text"
                class="codegraph-current-project"
                prepend-icon="mdi-folder-check-outline"
                data-testid="codegraph-use-current-project"
                :title="currentProjectPath"
                @click="onUseCurrentProject"
              >
                {{ tm("spcodeProjectLoad.dialog.useCurrentProject") }}
              </v-btn>
            </div>
          </template>
          <v-text-field
            v-model="path"
            :label="tm('spcodeProjectLoad.dialog.pathLabel')"
            :placeholder="tm('spcodeProjectLoad.dialog.pathPlaceholder')"
            variant="outlined"
            autofocus
            clearable
            @keydown.esc="dialogOpen = false"
          >
            <template #append-inner>
              <v-btn
                v-if="canBrowse"
                icon="mdi-folder-search-outline"
                variant="text"
                size="small"
                data-testid="browse-directory"
                :title="tm('spcodeProjectLoad.dialog.browse')"
                :aria-label="tm('spcodeProjectLoad.dialog.browse')"
                @click="browserOpen = true"
              />
            </template>
          </v-text-field>

          <ProjectDirectoryBrowser
            v-model="browserOpen"
            @select="onBrowserSelect"
          />

          <div v-if="recentPaths.length" class="mt-2">
            <div class="text-caption text-medium-emphasis mb-1">
              {{ tm("spcodeProjectLoad.dialog.historyLabel") }}
            </div>
            <v-list density="compact" class="history-list pa-0">
              <v-list-item
                v-for="item in recentPaths"
                :key="item"
                class="history-item"
                rounded="md"
                @click="path = item"
              >
                <template #prepend>
                  <v-icon icon="mdi-history" size="x-small" />
                </template>
                <v-list-item-title class="text-body-2">
                  {{ item }}
                </v-list-item-title>
                <template #append>
                  <!--
                    `@click.stop` prevents the parent v-list-item click
                    (`path = item`) from firing when the user intends to
                    remove the entry.
                  -->
                  <v-btn
                    icon="mdi-close"
                    variant="text"
                    size="x-small"
                    density="compact"
                    :aria-label="tm('spcodeProjectLoad.dialog.removeFromHistory')"
                    @click.stop="removeFromPathHistory(item)"
                  />
                </template>
              </v-list-item>
            </v-list>
          </div>
          <div v-else class="mt-2 text-caption text-medium-emphasis">
            {{ tm("spcodeProjectLoad.dialog.historyEmpty") }}
          </div>
        </v-form>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" @click="dialogOpen = false">
          {{ tm("spcodeProjectLoad.dialog.cancel") }}
        </v-btn>
        <v-btn
          color="primary"
          variant="tonal"
          :disabled="!canSubmit"
          @click="onConfirm"
        >
          {{ submitLabel }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
/* Hint text keeps the row, the shortcut sits at its trailing edge. */
.codegraph-hint-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.codegraph-hint-row > .text-caption {
  flex: 1;
  min-width: 0;
}

.codegraph-current-project {
  flex: 0 0 auto;
  text-transform: none;
}

.history-list {
  max-height: 160px;
  overflow-y: auto;
  background: transparent;
}

.history-item :deep(.v-list-item-title) {
  font-family: "Fira Code", "Consolas", monospace;
  font-size: 12px;
  word-break: break-all;
  white-space: normal;
}

</style>
