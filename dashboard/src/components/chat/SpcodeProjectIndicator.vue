<!--
  Author: elecvoid243, 2026-07-09
  Spec: docs/superpowers/specs/2026-07-09-chat-input-chips-beautify-design.md §5.1, §5.2
  Updated: elecvoid243, 2026-10-03 — single-capsule redesign.

  Native workspace and worktree selection share a single menu.
  Optional developer services appear only when SPCode is enabled.
  The active worktree renders directly on the capsule label
  ("project · ⎇ branch") so the pinned state is visible without opening
  anything.

  Visual states:
    - Not loaded → hollow dot ring + folder icon; the dropdown shows the
      "加载项目…" entry plus the services section (codegraph MCP can run
      without a loaded project, so it must stay reachable)
    - Loaded     → success dot + project basename (+ active worktree)
    - Loading    → spinning icon, capsule disabled
    - Failed     → red, dropdown shows the failure log + retry entry

  Event contract (unchanged):
    - Emits `open-load-dialog` / `open-codegraph-dialog`
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { useSpcodeProjectStatus } from "@/composables/useSpcodeProjectStatus";
import { useSpcodeOperationProgress } from "@/composables/useSpcodeOperationProgress";
import { useSpcodeCodegraphStatus } from "@/composables/useSpcodeCodegraphStatus";
import { useTcMemoryStatus } from "@/composables/useTcMemoryStatus";
import { useSpcodeVivadoStatus } from "@/composables/useSpcodeVivadoStatus";
import { useSpcodeWorktrees, type WorktreeAddParams } from "@/composables/useSpcodeWorktrees";
import { classifyWorktreeReason } from "@/composables/parseSpcodeWorktreeManagement";
import WorktreeCreateDialog from "./message_list_comps/WorktreeCreateDialog.vue";
import type { SpcodeGitWorktree } from "@/composables/parseSpcodeWorktrees";

const props = withDefaults(defineProps<{ consumerOnly?: boolean; pluginEnabled?: boolean }>(), { consumerOnly: false, pluginEnabled: true });

const { status } = useSpcodeProjectStatus();
const { tm } = useModuleI18n("features/chat");
const { progress } = useSpcodeOperationProgress();

const emit = defineEmits<{
  (e: "open-load-dialog"): void;
  (e: "open-codegraph-dialog"): void;
  (e: "work-without-project"): void;
}>();

// Only project load/unload operations drive THIS chip. codegraph_set
// progress had a dedicated badge on the removed SpcodeCodegraphChip; the
// services section now reflects codegraph state reactively instead.
const isProjectOp = computed(
  () =>
    progress.value.operation === "project_load" ||
    progress.value.operation === "project_unload",
);
const isLoading = computed(
  () => isProjectOp.value && progress.value.status === "running",
);
const isFailed = computed(
  () => isProjectOp.value && progress.value.status === "failed",
);

/**
 * Show only the basename of a loaded path so the capsule stays compact;
 * the full path is available via the hover tooltip / dropdown.
 */
function pathBasename(path: string): string {
  const trimmed = path.replace(/[\\/]+$/, "");
  const idx = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  return idx >= 0 ? trimmed.slice(idx + 1) : trimmed;
}

const displayPath = computed(() =>
  status.value.loaded && status.value.directory
    ? pathBasename(status.value.directory)
    : "",
);

const loadedAtDisplay = computed(() => {
  if (!status.value.loadedAt) return "";
  const ts = status.value.loadedAt;
  const ms = ts > 1e12 ? ts : ts * 1000;
  try {
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleString();
  } catch {
    return "";
  }
});

const icon = computed(() => {
  if (isLoading.value) return "mdi-loading";
  if (isFailed.value) return "mdi-alert-circle-outline";
  return status.value.loaded ? "mdi-folder-check-outline" : "mdi-folder-outline";
});

const label = computed(() => {
  // 加载中一律显示统一定位文案(2026-08-15):不再实时打印 yield 的
  // current_step——细节交给状态气泡;加载失败时 yield 信息仍可在下拉中查看。
  if (isLoading.value) {
    return tm("spcodeProjectLoad.indicator.loading");
  }
  if (isFailed.value) return tm("spcodeProjectLoad.indicator.failed");
  return status.value.loaded
    ? tm("spcodeProjectLoad.indicator.loadedLabel")
    : tm("spcodeProjectLoad.indicator.noProject");
});

// Capsule main text: the project basename when loaded (the status dot
// already says "loaded"), status text otherwise.
const capsuleLabel = computed(() =>
  status.value.loaded && !isLoading.value && !isFailed.value
    ? displayPath.value || label.value
    : label.value,
);

const tooltipText = computed(() => {
  if (isLoading.value) return label.value;
  if (isFailed.value) {
    return progress.value.messages.at(-1) ?? label.value;
  }
  if (status.value.loaded) {
    const parts: string[] = [];
    if (status.value.directory) {
      parts.push(
        `${tm("spcodeProjectLoad.indicator.loadedLabel")} ${status.value.directory}`,
      );
    }
    if (loadedAtDisplay.value) {
      parts.push(
        `${tm("spcodeProjectLoad.indicator.loadedAtPrefix")}: ${loadedAtDisplay.value}`,
      );
    }
    if (activeWorktreeLabel.value) {
      parts.push(
        tm("spcodeProjectLoad.indicator.worktreeBtnTooltipActive", {
          branch: activeWorktreeLabel.value,
        }),
      );
    }
    return parts.join(" · ");
  }
  return tm("spcodeProjectLoad.indicator.noProject");
});

// ── Unified dropdown (2026-10-03) ─────────────────────────────────────
// One menu hosts three sections: project / LLM worktree / services. The
// data sources are the same module-level singleton composables as before
// (ChatInput's polling/foreground refresh keeps driving them).
const menuOpen = ref(false);
const showMissingGit = ref(false);
const gitNoticeKey = "astrbot.workspace.gitMissingShown";
watch(
  () => status.value.loaded ? status.value.gitStatus : null,
  (state) => {
    if (state !== "missing") {
      showMissingGit.value = false;
      return;
    }
    try {
      if (sessionStorage.getItem(gitNoticeKey)) return;
      sessionStorage.setItem(gitNoticeKey, "1");
    } catch {
      // Keep project controls usable when browser storage is disabled.
    }
    showMissingGit.value = true;
  },
  { immediate: true },
);

const codegraph = useSpcodeCodegraphStatus();
const vivado = useSpcodeVivadoStatus();

// codegraph 状态只保留 2 态(mcpRunning 单一维度)。
// 2026-09-08: MCP 在跑即视为"已加载"——不再把"未设置默认项目"当作未加载
// 态(system_prompt 已要求每次 codegraph_explore 显式传 projectPath,默认
// 目录缺失不影响 codegraph 可用性);默认目录改在 detail 行提示。
const codegraphState = computed(() => {
  const s = codegraph.status.value;
  const hasProject = s.activeProject.length > 0;
  if (s.mcpRunning) {
    return {
      dot: "success",
      icon: hasProject ? "mdi-database-check" : "mdi-database-outline",
      label: "Codegraph 已加载",
      detail: hasProject
        ? s.activeProject
        : "未设置默认项目(查询时需显式指定目录)",
    };
  }
  return {
    dot: "neutral",
    icon: "mdi-database-off-outline",
    label: "Codegraph 未启动",
    detail: "MCP 未运行, codegraph 不可用",
  };
});

const vivadoState = computed(() => {
  const s = vivado.status.value;
  switch (s.overall) {
    case "ok":
      return {
        dot: "success",
        icon: "mdi-chip",
        label: "Vivado 已就绪",
        detail: s.message,
      };
    case "degraded":
      return {
        dot: "warning",
        icon: "mdi-alert-circle-outline",
        label: "会话数据暂不可用",
        detail: s.message,
      };
    case "not_installed":
      return {
        dot: "error",
        icon: "mdi-package-variant-closed",
        label: "vivado-mcp 未安装",
        detail: s.message,
      };
    case "toolchain_missing":
      return {
        dot: "error",
        icon: "mdi-tools",
        label: "找不到Vivado",
        detail: s.message,
      };
    case "not_running":
      return {
        dot: "neutral",
        icon: "mdi-server-off",
        label: "Vivado 未启动",
        detail: s.message,
      };
    default:
      return {
        dot: "neutral",
        icon: "mdi-server-off-outline",
        label: "Vivado 未启用",
        detail: s.message,
      };
  }
});

// ── Agent Memory（tc_memory 插件）状态条目（2026-10-02 elecvoid243） ──
// 数据源：插件扩展路由 GET /plugins/extensions/astrbot_plugin_tc_memory/status。
// 三态：运行中（绿，detail 带 endpoint/pid）/ 未运行（灰，按 mode 给提示）/
// 未安装（插件未加载或路由不可达）。
const tcMemory = useTcMemoryStatus();

const tcMemoryState = computed(() => {
  const s = tcMemory.status.value;
  if (!s.reachable) {
    return {
      dot: "neutral",
      icon: "mdi-brain-off-outline",
      label: "Agent Memory 未安装",
      detail: "插件未加载或未安装",
    };
  }
  if (s.running) {
    const pidPart = s.pid ? ` · pid ${s.pid}` : "";
    const verPart = s.version ? ` v${s.version}` : "";
    return {
      dot: "success",
      icon: "mdi-brain",
      label: "Agent Memory 运行中",
      detail: `${s.endpoint}${verPart}${pidPart}`,
    };
  }
  return {
    dot: "neutral",
    icon: "mdi-brain-off-outline",
    label: "Agent Memory 未运行",
    detail:
      s.mode === "local" ? "将在插件加载时自动启动" : "无法连接远端服务",
  };
});

/**
 * Codegraph 管理入口:关闭下拉并委托给 ChatInput 打开
 * ``ProjectLoadDialog command-mode="codegraph"``。
 */
function openCodegraphManager(): void {
  menuOpen.value = false;
  if (!props.consumerOnly) emit("open-codegraph-dialog");
}

// Native worktree controls remain available without the developer plugin.
const canListWorktrees = computed(() =>
  !props.consumerOnly && status.value.loaded && status.value.gitStatus === "repository",
);
const worktrees = useSpcodeWorktrees(() => canListWorktrees.value);
const isSelectingWorktree = ref(false);

const worktreeList = computed(() => {
  const s = worktrees.state.value;
  return s.kind === "ok" ? s.snapshot.worktrees : [];
});
const mainCheckout = computed(() => worktreeList.value.find(wt => wt.isMain));
const createOpen = ref(false);
const createError = ref("");
const morePath = ref("");
const removing = ref<SpcodeGitWorktree | null>(null);
const management = "spcodeProjectLoad.diffSidebar.worktreeMgmt";
watch([() => status.value.umo, () => status.value.directory], () => {
  createOpen.value = false;
  morePath.value = "";
  removing.value = null;
});

async function manageWorktree(
  action: "add" | "lock" | "unlock" | "remove",
  params: WorktreeAddParams,
): Promise<void> {
  if (isSelectingWorktree.value || !canListWorktrees.value) return;
  isSelectingWorktree.value = true;
  createError.value = "";
  morePath.value = "";
  const branch = params.branch ?? pathBasename(params.path);
  const result = await worktrees[action](params);
  isSelectingWorktree.value = false;
  removing.value = null;
  if (!result.ok) {
    if (result.reason === "aborted") return;
    const meta = classifyWorktreeReason(result.reason, action);
    const message = tm(`spcodeProjectLoad.diffSidebar.${meta.i18nKey}`, { reason: result.reason });
    if (action === "add") createError.value = message;
    else showBubble(message);
    return;
  }
  createOpen.value = false;
  showBubble(tm(`${management}.${action === "add" ? "create" : action}.success`, { branch }));
}

const activeWorktree = computed(() => {
  const s = worktrees.state.value;
  if (status.value.activeWorktree !== undefined) return status.value.activeWorktree;
  return s.kind === "ok" ? s.snapshot.meta.activeWorktree : null;
});
// idle counts as loading so the menu never flashes its empty hint before
// the first refresh resolves.
const worktreesLoading = computed(() => {
  const kind = worktrees.state.value.kind;
  return kind === "loading" || kind === "idle";
});
const worktreesFailed = computed(() => worktrees.state.value.kind === "error");

// 打开下拉时刷新列表(worktree 增删多发生在 GitDiffSidebar/外部,这里不轮询;
// 项目加载/切换由 useSpcodeWorktrees 内部的 umo/directory watcher 自动刷新)。
watch(menuOpen, (open) => {
  if (!open) morePath.value = "";
  if (open && canListWorktrees.value) void worktrees.refresh();
});

function worktreeLabel(wt: SpcodeGitWorktree): string {
  return wt.branch ?? (wt.isMain
    ? tm("spcodeProjectLoad.indicator.worktreeMainBadge")
    : wt.headSha.slice(0, 7));
}

/** Branch/label of the activated worktree, rendered on the capsule. */
const activeWorktreeLabel = computed(() => {
  if (!canListWorktrees.value) return "";
  const path = activeWorktree.value;
  if (!path) return "";
  const wt = worktreeList.value.find((w) => w.path === path);
  return wt ? worktreeLabel(wt) : pathBasename(path);
});

/**
 * 选中菜单项:null = 未指定(取消激活,LLM 跟随项目路径);
 * 否则激活对应 worktree。成功后关菜单并弹气泡反馈。
 */
async function selectWorktree(path: string | null): Promise<void> {
  if (isSelectingWorktree.value) return;
  isSelectingWorktree.value = true;
  const result = await worktrees.activate({ path });
  isSelectingWorktree.value = false;
  if (!result.ok && result.reason === "aborted") return;
  if (result.ok) {
    menuOpen.value = false;
    const wt = path ? worktreeList.value.find((w) => w.path === path) : null;
    showBubble(
      path === null
        ? tm("spcodeProjectLoad.indicator.worktreeDeactivated")
        : tm("spcodeProjectLoad.indicator.worktreeActivated", {
            branch: wt ? worktreeLabel(wt) : (path ?? ""),
          }),
    );
  } else {
    showBubble(
      tm("spcodeProjectLoad.indicator.worktreeActivateFailed", {
        reason: result.stderr || result.reason,
      }),
    );
  }
}

// ── 状态气泡 (2026-08-15) ─────────────────────────────────────────────
// 原 codegraph chip 移除后,初始化/重启等过程状态失去常驻显示。这里在
// codegraph 状态变更(或 codegraph 相关操作进行中)时,于胶囊旁弹一个
// 漫画式气泡实时提示,3s 后消失;显示期间状态再次更新则重置计时。
const BUBBLE_DURATION_MS = 3000;

const bubbleText = ref("");
const bubbleVisible = ref(false);
let bubbleTimer: number | undefined;

function showBubble(text: string): void {
  bubbleText.value = text;
  bubbleVisible.value = true;
  if (bubbleTimer !== undefined) {
    window.clearTimeout(bubbleTimer);
  }
  bubbleTimer = window.setTimeout(() => {
    bubbleVisible.value = false;
    bubbleTimer = undefined;
  }, BUBBLE_DURATION_MS);
}

/** 立即关闭气泡(✕ 按钮 / 卸载时)。 */
function closeBubble(): void {
  if (bubbleTimer !== undefined) {
    window.clearTimeout(bubbleTimer);
    bubbleTimer = undefined;
  }
  bubbleVisible.value = false;
}

// 挂载后的首次观察只建立基线,不弹气泡——避免打开页面时把
// "已经连接/未连接" 的既有状态误当作变更(否则每次刷新都会弹)。
let bubbleBaselineSet = false;

interface BubbleSnapshot {
  mcp: boolean;
  proj: string;
  op: string | null;
  st: string;
  step: string;
}

/**
 * 由 (codegraph 状态, 操作进度) 推导气泡文案;无值得展示的变化返回 null。
 * 优先级: 进行中的 codegraph 操作 > MCP 状态转变。
 *
 * 2026-11-07: project_load 不再产生任何气泡。项目加载现在只登记目录并
 * 读取已存在的 AGENTS.md,耗时在毫秒级;"正在加载/加载完成"的即时反馈
 * 改由胶囊本身与下拉中的 AGENTS.md 状态承担。
 */
function deriveBubbleMessage(now: BubbleSnapshot, prev: BubbleSnapshot): string | null {
  // Polling replaces the progress object even when nothing changed. Only a
  // semantic change may replace the bubble; repeated polls must not extend
  // the 3s lifetime of the current stage.
  const unchanged =
    now.mcp === prev.mcp &&
    now.proj === prev.proj &&
    now.op === prev.op &&
    now.st === prev.st &&
    now.step === prev.step;
  if (unchanged) return null;

  if (now.st === "running") {
    const stageChanged =
      now.op !== prev.op || now.st !== prev.st || now.step !== prev.step;
    if (!stageChanged) return null;
    if (now.op === "codegraph_set") {
      return tm("spcodeProjectLoad.indicator.codegraphRestarting");
    }
    if (now.op === "codegraph_init") {
      return tm("spcodeProjectLoad.indicator.codegraphIndexing");
    }
  }
  // MCP state transitions.
  if (now.mcp && !prev.mcp) {
    return tm("spcodeProjectLoad.indicator.codegraphConnected");
  }
  if (!now.mcp && prev.mcp) {
    // Running -> stopped. Any active operation state is handled above, so
    // reaching this branch means the service was closed or disconnected.
    return tm("spcodeProjectLoad.indicator.codegraphDisconnected");
  }
  // A project switch while MCP remains running is observable via proj.
  if (now.mcp && now.proj !== prev.proj) {
    return tm("spcodeProjectLoad.indicator.codegraphConnected");
  }
  return null;
}

watch(
  () => ({
    mcp: codegraph.status.value.mcpRunning,
    proj: codegraph.status.value.activeProject,
    op: progress.value.operation,
    st: progress.value.status,
    step: progress.value.currentStep,
  }),
  (now, prev) => {
    if (!bubbleBaselineSet) {
      bubbleBaselineSet = true;
      return;
    }
    const msg = deriveBubbleMessage(now, prev);
    if (msg) showBubble(msg);
  },
  { flush: "post" },
);

onBeforeUnmount(() => {
  if (bubbleTimer !== undefined) {
    window.clearTimeout(bubbleTimer);
    bubbleTimer = undefined;
  }
  worktrees.dispose();
});

function openLoadDialog(): void {
  if (isLoading.value) return; // one silent operation at a time
  if (!props.consumerOnly) emit("open-load-dialog");
}

/** Dropdown "切换或重新加载项目…" entry: close the menu first. */
function handleManageProject(): void {
  menuOpen.value = false;
  openLoadDialog();
}
</script>

<template>
  <div class="sp-chip-wrap">
    <WorktreeCreateDialog
      v-if="canListWorktrees"
      v-model="createOpen"
      :main-worktree-path="mainCheckout?.path"
      :is-submitting="isSelectingWorktree"
      :error="createError"
      @submit="manageWorktree('add', $event)"
    />
    <v-dialog v-if="removing" :model-value="true" persistent max-width="470">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm(`${management}.remove.confirmTitle`) }}
        </v-card-title>
        <v-card-text class="text-break">
          {{ tm(`${management}.remove.confirmMessageWithPath`, { path: removing.path, branch: worktreeLabel(removing) }) }}
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="isSelectingWorktree" @click="removing = null">
            {{ tm(`${management}.remove.cancel`) }}
          </v-btn>
          <v-btn class="sp-wt-confirm" variant="tonal" color="error" :loading="isSelectingWorktree"
            @click="manageWorktree('remove', { path: removing.path, branch: worktreeLabel(removing) })">
            {{ tm(`${management}.remove.confirm`) }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog v-if="showMissingGit" v-model="showMissingGit" max-width="480">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ tm("spcodeProjectLoad.indicator.gitStatus.missing") }}
        </v-card-title>
        <v-card-text>{{ tm("spcodeProjectLoad.indicator.gitMissingHelp") }}</v-card-text>
        <v-card-actions>
          <v-btn variant="text" @click="showMissingGit = false">
            {{ tm("spcodeProjectLoad.indicator.gitDismiss") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <!--
      ONE capsule with the unified dropdown in every state (the services
      section stays reachable even when no project is loaded — codegraph
      MCP can run without one). Only while a load/unload operation is
      running is the capsule disabled. The capsule label is the live
      state — project basename plus the activated LLM worktree branch
      (green) when one is pinned.
    -->
    <v-menu v-model="menuOpen" location="bottom start" transition="none">
      <template #activator="{ props: menuProps }">
        <v-tooltip location="bottom" :open-delay="200">
          <template #activator="{ props: tipProps }">
            <button
              v-bind="{ ...tipProps, ...menuProps }"
              type="button"
              class="sp-capsule"
              :class="{
                'sp-capsule--open': menuOpen,
                'sp-capsule--failed': isFailed,
                'sp-capsule--empty': !status.loaded && !isLoading && !isFailed,
              }"
              :disabled="isLoading"
              :aria-label="tooltipText"
            >
              <span
                class="sp-capsule__dot"
                :class="{
                  'sp-capsule__dot--success':
                    status.loaded && !isLoading && !isFailed,
                  'sp-capsule__dot--warning': isFailed,
                  'sp-capsule__dot--hollow':
                    !status.loaded && !isLoading && !isFailed,
                }"
                aria-hidden="true"
              />
              <v-icon
                v-if="isLoading || isFailed || !status.loaded"
                size="14"
                class="sp-capsule__icon"
                >{{ icon }}</v-icon
              >
              <!-- Narrow-screen face: the label is hidden by the composer's
                   380px container query, so the state icon has to carry the
                   project meaning on its own. -->
              <v-icon size="14" class="sp-capsule__compact-icon">{{
                icon
              }}</v-icon>
              <span class="sp-capsule__label">{{ capsuleLabel }}</span>
              <template v-if="activeWorktreeLabel && !isLoading && !isFailed">
                <span class="sp-capsule__wt-sep" aria-hidden="true">·</span>
                <v-icon size="12" class="sp-capsule__wt-icon">
                  mdi-source-branch
                </v-icon>
                <span class="sp-capsule__wt">{{ activeWorktreeLabel }}</span>
              </template>
              <v-icon size="12" class="sp-capsule__chevron">
                mdi-chevron-down
              </v-icon>
            </button>
          </template>
          <span>{{ tooltipText }}</span>
        </v-tooltip>
      </template>

      <v-card min-width="280" max-width="420">
        <v-card-text>
          <!-- Failed: the dropdown IS the failure log + retry entry. -->
          <template v-if="isFailed">
            <div class="sp-menu-title">
              {{ tm("spcodeProjectLoad.indicator.failedDetailTitle") }}
            </div>
            <pre class="sp-chip-popover-messages">{{
              progress.messages.join("\n")
            }}</pre>
            <div class="sp-menu-divider"></div>
            <button v-if="!props.consumerOnly" type="button" class="sp-menu-row" @click="handleManageProject">
              <v-icon size="14" class="sp-menu-row__icon">mdi-refresh</v-icon>
              <span class="sp-menu-row__label">{{
                tm("spcodeProjectLoad.indicator.manageProject")
              }}</span>
            </button>
          </template>

          <template v-else>
            <!-- ── 项目 ── -->
            <div class="sp-menu-title">
              {{ tm("spcodeProjectLoad.indicator.projectMenuTitle") }}
            </div>
            <div v-if="status.loaded" class="sp-menu-static">
              <v-icon size="14" class="sp-menu-row__icon">
                mdi-folder-check-outline
              </v-icon>
              <span class="sp-menu-row__label">{{ displayPath }}</span>
              <span
                v-if="status.directory"
                class="sp-menu-row__sub"
                :title="status.directory"
                >{{ status.directory }}</span
              >
            </div>
            <!--
              Silent load feedback (2026-11-07): no popup bubble any more.
              The dropdown states whether the project's AGENTS.md was
              injected, which is the only user-visible side effect of a
              project load besides the working directory itself.
            -->
            <div
              v-if="status.loaded"
              class="sp-menu-detail"
              :title="status.directory ?? ''"
            >
              <v-icon size="12" class="sp-menu-detail__icon">
                {{
                  status.agentsMd
                    ? "mdi-file-document-check-outline"
                    : "mdi-file-document-outline"
                }}
              </v-icon>
              <span>
                {{
                  status.agentsMd
                    ? tm("spcodeProjectLoad.indicator.agentsMdInjected")
                    : tm("spcodeProjectLoad.indicator.agentsMdNotInjected")
                }}
              </span>
            </div>
            <button v-if="!props.consumerOnly" type="button" class="sp-menu-row" @click="handleManageProject">
              <v-icon size="14" class="sp-menu-row__icon">
                {{ status.loaded ? "mdi-folder-sync-outline" : "mdi-folder-plus-outline" }}
              </v-icon>
              <span class="sp-menu-row__label">{{
                status.loaded
                  ? tm("spcodeProjectLoad.indicator.manageProject")
                  : tm("spcodeProjectLoad.indicator.loadProject")
              }}</span>
            </button>

            <button v-if="status.loaded" type="button" class="sp-menu-row" @click="menuOpen = false; emit('work-without-project')">
              <v-icon size="14" class="sp-menu-row__icon">mdi-close</v-icon>
              <span class="sp-menu-row__label">{{ tm("spcodeProjectLoad.indicator.workWithoutProject") }}</span>
            </button>

            <!-- ── LLM 工作树（仅已加载项目时） ── -->
            <div v-if="status.loaded && status.gitStatus" class="sp-menu-detail">
              <v-icon size="12" class="sp-menu-detail__icon">mdi-git</v-icon>
              <span>{{ tm(`spcodeProjectLoad.indicator.gitStatus.${status.gitStatus}`) }}</span>
            </div>
            <template v-if="canListWorktrees">
              <div class="sp-menu-divider"></div>
              <div class="sp-menu-title d-flex align-center justify-space-between">
                {{ tm("spcodeProjectLoad.indicator.worktreeMenuTitle") }}
                <button class="sp-wt-create" type="button"
                  :disabled="isSelectingWorktree || !mainCheckout"
                  @click.stop="createError = ''; createOpen = true">
                  <v-icon size="13">mdi-plus</v-icon>
                  {{ tm(`${management}.addButton`) }}
                </button>
              </div>
              <div class="sp-wt-hint">
                {{ tm("spcodeProjectLoad.indicator.worktreeMenuHint") }}
              </div>
              <!-- Null restores the bound project directory on the next run. -->
              <button
                type="button"
                class="sp-wt-row"
                :class="{ 'sp-wt-row--selected': !activeWorktree }"
                :disabled="isSelectingWorktree"
                @click="selectWorktree(null)"
              >
                <v-icon size="14" class="sp-wt-row__icon">
                  mdi-folder-outline
                </v-icon>
                <span class="sp-wt-row__label">{{
                  tm("spcodeProjectLoad.indicator.worktreeNone")
                }}</span>
                <v-icon
                  v-if="!activeWorktree"
                  size="14"
                  class="sp-wt-row__check"
                >
                  mdi-check
                </v-icon>
              </button>
              <div v-if="worktreesLoading" class="sp-wt-hint">
                {{ tm("spcodeProjectLoad.indicator.worktreeLoading") }}
              </div>
              <template v-else-if="worktreeList.length">
                <div v-for="wt in worktreeList" :key="wt.path">
                  <div class="d-flex align-center">
                    <button
                      type="button"
                      class="sp-wt-row"
                      :class="{
                        'sp-wt-row--selected': activeWorktree === wt.path,
                      }"
                      :title="wt.path"
                      :disabled="isSelectingWorktree || wt.prunable"
                      @click="selectWorktree(wt.path)"
                    >
                      <v-icon size="14" class="sp-wt-row__icon">{{
                        wt.isMain
                          ? "mdi-home"
                          : wt.locked
                            ? "mdi-lock"
                            : "mdi-source-branch"
                      }}</v-icon>
                      <span class="sp-wt-row__label">{{ worktreeLabel(wt) }}</span>
                      <span v-if="wt.isMain" class="sp-wt-row__badge">{{
                        tm("spcodeProjectLoad.indicator.worktreeMainBadge")
                      }}</span>
                      <span v-else-if="!wt.branch" class="sp-wt-row__badge">{{
                        tm("spcodeProjectLoad.indicator.worktreeDetachedBadge")
                      }}</span>
                      <v-icon
                        v-if="activeWorktree === wt.path"
                        size="14"
                        class="sp-wt-row__check"
                      >
                        mdi-check
                      </v-icon>
                    </button>
                    <button v-if="!wt.isMain && !wt.prunable" class="sp-wt-more"
                      type="button" :disabled="isSelectingWorktree"
                      :aria-label="tm(`${management}.contextMenu.ariaLabel`)"
                      :aria-expanded="morePath === wt.path"
                      @click.stop="morePath = morePath === wt.path ? '' : wt.path">
                      <v-icon size="16">mdi-dots-horizontal</v-icon>
                    </button>
                  </div>
                  <div v-if="morePath === wt.path" class="d-flex justify-end ga-2">
                    <button type="button" :class="wt.locked ? 'sp-wt-unlock' : 'sp-wt-lock'"
                      @click.stop="manageWorktree(wt.locked ? 'unlock' : 'lock', { path: wt.path, branch: worktreeLabel(wt) })">
                      {{ tm(`${management}.contextMenu.${wt.locked ? 'unlock' : 'lock'}`) }}
                    </button>
                    <button type="button" class="sp-wt-remove"
                      :disabled="!!wt.locked || wt.path === activeWorktree"
                      @click.stop="removing = wt; morePath = ''">
                      {{ tm(`${management}.contextMenu.remove`) }}
                    </button>
                  </div>
                </div>
              </template>
              <div
                v-else-if="worktreesFailed"
                class="sp-wt-hint sp-wt-hint--error"
              >
                {{ tm("spcodeProjectLoad.indicator.worktreeLoadFailed") }}
              </div>
              <div v-else class="sp-wt-hint">
                {{ tm("spcodeProjectLoad.indicator.worktreeEmpty") }}
              </div>
            </template>

            <template v-if="!props.consumerOnly && props.pluginEnabled">
            <!-- ── 服务 ── -->
            <div class="sp-menu-divider"></div>
            <div class="sp-menu-title">
              {{ tm("spcodeProjectLoad.indicator.servicesTitle") }}
            </div>
            <!-- Codegraph -->
            <div class="sp-svc-row">
              <span
                class="sp-svc-row__dot"
                :class="`sp-svc-row__dot--${codegraphState.dot}`"
                aria-hidden="true"
              />
              <v-icon size="14" class="sp-svc-row__icon">
                {{ codegraphState.icon }}
              </v-icon>
              <span class="sp-svc-row__label">{{ codegraphState.label }}</span>
              <button
                type="button"
                class="sp-svc-row__action"
                @click="openCodegraphManager"
              >
                {{ tm("spcodeProjectLoad.indicator.manageCodegraph") }}
              </button>
            </div>
            <div
              class="sp-svc-row__detail"
              :title="`${tm('spcodeProjectLoad.indicator.defaultProjectPrefix')}: ${codegraphState.detail}`"
            >
              {{ tm("spcodeProjectLoad.indicator.defaultProjectPrefix") }}:
              {{ codegraphState.detail }}
            </div>
            <!-- Vivado -->
            <div class="sp-svc-row">
              <span
                class="sp-svc-row__dot"
                :class="`sp-svc-row__dot--${vivadoState.dot}`"
                aria-hidden="true"
              />
              <v-icon size="14" class="sp-svc-row__icon">
                {{ vivadoState.icon }}
              </v-icon>
              <span class="sp-svc-row__label">{{ vivadoState.label }}</span>
            </div>
            <div class="sp-svc-row__detail" :title="vivadoState.detail">
              {{ vivadoState.detail }}
            </div>
            <!-- Agent Memory（tc_memory 插件） -->
            <div class="sp-svc-row">
              <span
                class="sp-svc-row__dot"
                :class="`sp-svc-row__dot--${tcMemoryState.dot}`"
                aria-hidden="true"
              />
              <v-icon size="14" class="sp-svc-row__icon">
                {{ tcMemoryState.icon }}
              </v-icon>
              <span class="sp-svc-row__label">{{ tcMemoryState.label }}</span>
            </div>
            <div class="sp-svc-row__detail" :title="tcMemoryState.detail">
              {{ tcMemoryState.detail }}
            </div>
            </template>
          </template>
        </v-card-text>
      </v-card>
    </v-menu>

    <!--
      Comic-style status bubble (2026-08-15): pops next to the capsule
      when codegraph state changes (initializing / restarting /
      connected / disconnected). Auto-hides after 3 s; a state update
      while visible resets the timer.
    -->
    <Transition name="sp-bubble">
      <div
        v-if="bubbleVisible"
        class="sp-bubble"
        role="status"
        :aria-label="bubbleText"
      >
        <span class="sp-bubble__text">{{ bubbleText }}</span>
        <button
          type="button"
          class="sp-bubble__close"
          :aria-label="tm('spcodeProjectLoad.indicator.dismissBubble')"
          @click="closeBubble"
        >
          <v-icon size="12">mdi-close</v-icon>
        </button>
        <span class="sp-bubble__tail" aria-hidden="true" />
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.sp-chip-wrap {
  display: inline-flex;
  align-items: center;
  min-width: 0;
  position: relative; /* anchor for the status bubble */
}

/* ── Ghost capsule (2026-10-03) ──
   Resting state carries a faint 1px border so the affordance reads as a
   clickable control (status row sits alone above the composer, so it may
   not rely on the toolbar's ghost vocabulary); hover/open strengthen the
   border and reveal a wash. The status dot and the green worktree suffix
   carry the semantics. */
.sp-capsule {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-sizing: border-box;
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--sp-chip-border);
  border-radius: 8px;
  /* Solid chip surface so the capsule stays legible on the page background
     in dark mode (the ghost look used to be indistinguishable from it). */
  background: var(--sp-chip-bg-on-page);
  color: var(--sp-text-muted);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 150ms ease,
    border-color 150ms ease,
    color 150ms ease;
  max-width: min(320px, 100%);
  min-width: 0;
}

.sp-capsule:hover {
  background: var(--sp-ghost-hover-bg);
  border-color: var(--sp-chip-border-strong);
  color: var(--sp-text-primary);
}

.sp-capsule--open {
  background: var(--sp-ghost-open-bg);
  border-color: var(--sp-chip-border-strong);
  color: var(--sp-text-primary);
}

.sp-capsule:disabled {
  cursor: default;
}

.sp-capsule:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 1px;
}

.sp-capsule__dot {
  flex: 0 0 6px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--sp-status-dot-neutral);
  transition: background-color 200ms ease;
}

.sp-capsule__dot--success {
  background: var(--sp-status-dot-success);
}

.sp-capsule__dot--warning {
  background: var(--sp-status-dot-warning);
}

.sp-capsule__dot--hollow {
  background: transparent;
  box-shadow: inset 0 0 0 1.5px var(--sp-status-dot-neutral);
}

.sp-capsule__icon {
  flex: 0 0 14px;
  color: rgb(var(--v-theme-primary));
}

.sp-capsule__compact-icon {
  display: none;
  flex: 0 0 14px;
  color: rgb(var(--v-theme-primary));
}

.sp-capsule--failed,
.sp-capsule--failed .sp-capsule__icon,
.sp-capsule--failed .sp-capsule__compact-icon {
  color: rgb(var(--v-theme-error));
}

.sp-capsule .mdi-loading {
  animation: sp-rotate 1s linear infinite;
}

@keyframes sp-rotate {
  to {
    transform: rotate(360deg);
  }
}

.sp-capsule__label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sp-capsule__wt-sep {
  flex: 0 0 auto;
  color: var(--sp-status-dot-neutral);
}

.sp-capsule__wt-icon {
  flex: 0 0 12px;
  /* Worktree branch renders in the theme's primary blue (2026-10-03) so
     it reads as a contextual hint rather than a success state; the green
     status dot keeps the loaded/success semantics. */
  color: rgb(var(--v-theme-primary));
}

.sp-capsule__wt {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: rgb(var(--v-theme-primary));
}

.sp-capsule__chevron {
  flex: 0 0 auto;
  opacity: 0.5;
}

/* ── Unified dropdown sections ── */
.sp-menu-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--sp-text-path);
  margin: 8px 0 2px;
}

.sp-menu-title:first-child {
  margin-top: 0;
}

.sp-menu-divider {
  height: 1px;
  margin: 6px 2px;
  background: var(--sp-chip-divider);
}

.sp-menu-row,
.sp-menu-static {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 5px 6px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--sp-text-primary);
  font-size: 12.5px;
  text-align: left;
}

.sp-menu-row {
  cursor: pointer;
}

.sp-menu-row:hover {
  background: var(--sp-ghost-hover-bg);
}

.sp-menu-row__icon {
  flex: 0 0 14px;
  opacity: 0.7;
}

.sp-menu-row__label {
  min-width: 0;
  flex-shrink: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.sp-menu-row__sub {
  margin-left: auto;
  flex-shrink: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  color: var(--sp-text-path);
  direction: ltr;
}

.sp-menu-detail {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 2px 0 4px 20px;
  font-size: 11px;
  color: var(--sp-text-path);
}

.sp-menu-detail__icon {
  flex: 0 0 12px;
  opacity: 0.75;
}

.sp-chip-popover-messages {
  margin: 0;
  white-space: pre-wrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.5;
  max-height: 240px;
  overflow-y: auto;
}

/* ── Worktree rows ── */
.sp-wt-create, .sp-wt-more, .sp-wt-lock, .sp-wt-unlock, .sp-wt-remove {
  flex: none;
  padding: 5px 7px;
  border-radius: 7px;
  color: rgb(var(--v-theme-primary));
  font-size: 12px;
}
.sp-wt-remove { color: rgb(var(--v-theme-error)); }
.sp-wt-create:hover, .sp-wt-more:hover, .sp-wt-lock:hover,
.sp-wt-unlock:hover, .sp-wt-remove:hover { background: var(--sp-ghost-hover-bg); }
.sp-chip-wrap button:disabled { opacity: 0.5; }

.sp-wt-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  margin-top: 4px;
  padding: 4px 6px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--sp-text-primary);
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}

.sp-wt-row:hover:not(:disabled) {
  background: var(--sp-ghost-hover-bg);
}

.sp-wt-row:disabled {
  opacity: 0.55;
  cursor: default;
}

.sp-wt-row__icon {
  flex: 0 0 14px;
  color: rgb(var(--v-theme-primary));
}

.sp-wt-row__label {
  min-width: 0;
  flex-shrink: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.sp-wt-row__badge {
  flex-shrink: 0;
  font-size: 10px;
  padding: 0 4px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: var(--sp-text-path);
}

.sp-wt-row__check {
  margin-left: auto;
  flex-shrink: 0;
  color: rgb(var(--v-theme-success));
}

.sp-wt-hint {
  margin-top: 6px;
  font-size: 11px;
  color: var(--sp-text-path);
}

.sp-wt-hint--error {
  color: rgb(var(--v-theme-error));
}

/* ── Services section ── */
.sp-svc-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
}

.sp-svc-row__dot {
  flex: 0 0 6px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
}

.sp-svc-row__dot--success {
  background: var(--sp-status-dot-success);
}
.sp-svc-row__dot--warning {
  background: var(--sp-status-dot-warning);
}
.sp-svc-row__dot--error {
  background: var(--sp-status-dot-error);
}
.sp-svc-row__dot--neutral {
  background: var(--sp-status-dot-neutral);
}

.sp-svc-row__icon {
  flex: 0 0 14px;
  color: rgb(var(--v-theme-primary));
}

.sp-svc-row__label {
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sp-svc-row__action {
  margin-left: auto;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-primary));
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 6px;
  flex-shrink: 0;
}

.sp-svc-row__action:hover {
  background: var(--sp-ghost-hover-bg);
}

.sp-svc-row__detail {
  margin: 2px 0 0 20px;
  font-size: 11px;
  color: var(--sp-text-path);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%;
}

/* ── Status bubble (2026-08-15) ── */
.sp-bubble {
  position: absolute;
  /* Anchor to the capsule's left edge. (elecvoid243, 2026-10-02) */
  left: 0;
  bottom: calc(100% + 10px);
  z-index: 30;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 280px;
  padding: 6px 6px 6px 12px;
  font-size: 12px;
  font-weight: 500;
  color: var(--sp-text-primary);
  background: var(--sp-chip-bg);
  border: 1px solid var(--sp-chip-border);
  border-radius: 12px;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18);
}

.sp-bubble__text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.sp-bubble__close {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--sp-text-path);
  cursor: pointer;
}

.sp-bubble__close:hover {
  background: var(--sp-ghost-hover-bg);
  color: var(--sp-text-primary);
}

.sp-bubble__tail {
  position: absolute;
  top: 100%;
  left: 16px;
  width: 0;
  height: 0;
  border-left: 6px solid transparent;
  border-right: 6px solid transparent;
  border-top: 8px solid var(--sp-chip-bg);
  filter: drop-shadow(0 1px 0 var(--sp-chip-border));
}

.sp-bubble-enter-active,
.sp-bubble-leave-active {
  transition:
    opacity 150ms ease,
    transform 150ms ease;
}

.sp-bubble-enter-from,
.sp-bubble-leave-to {
  opacity: 0;
  transform: translateY(4px);
}
</style>
