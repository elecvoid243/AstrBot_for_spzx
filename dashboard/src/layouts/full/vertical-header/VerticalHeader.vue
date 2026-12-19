<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted } from "vue";
import { useChatHeaderStore } from "@/stores/chatHeader";
import { useCustomizerStore } from "@/stores/customizer";
import axios from "axios";
import Logo from "@/components/shared/Logo.vue";
import { useAuthStore } from "@/stores/auth";
import { useCommonStore } from "@/stores/common";
import { MarkdownRender, enableKatex, enableMermaid } from "markstream-vue";
import "markstream-vue/index.css";
import "katex/dist/katex.min.css";
import "highlight.js/styles/github.css";
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { useAnnouncement } from "@/composables/useAnnouncement";
import { router } from "@/router";
import { useRoute } from "vue-router";
import { useDisplay, useTheme } from "vuetify";
import StyledMenu from "@/components/shared/StyledMenu.vue";
import DesktopUpdateProgress from "@/components/shared/DesktopUpdateProgress.vue";
import { useLanguageSwitcher } from "@/i18n/composables";
import type { Locale } from "@/i18n/types";
import AboutPage from "@/views/AboutPage.vue";
import FeedbackDialog from "@/components/shared/FeedbackDialog.vue";
import { authApi, isLegacyFallbackError, statsApi, updatesApi } from "@/api/v1";
import { getDesktopRuntimeInfo } from "@/utils/desktopRuntime";
import ProviderModelMenu from "@/components/chat/ProviderModelMenu.vue";
import TodoListPanel from "@/components/chat/message_list_comps/spcode_tools/TodoListPanel.vue";

enableKatex();
enableMermaid();

const customizer = useCustomizerStore();
const commonStore = useCommonStore();
const authStore = useAuthStore();
const isAdmin = computed(() => authStore.role === "admin");
const chatHeader = useChatHeaderStore();
const theme = useTheme();
const { lgAndUp } = useDisplay();
const { t } = useI18n();
const { tm } = useModuleI18n("features/chat");
const { tm: tmWelcome } = useModuleI18n("features/welcome");
// Shared announcement state: when the top bar is collapsed, a small bullhorn
// toggle is rendered in the app bar (next to the mode switch) to bring it
// back. Applies to both bot and chat pages.
const { data: announcementData, collapsed: announcementCollapsed } =
  useAnnouncement();
const route = useRoute();
const LAST_BOT_ROUTE_KEY = "astrbot:last_bot_route";
const LAST_CHAT_ROUTE_KEY = "astrbot:last_chat_route";
const SHOW_PRE_RELEASES_KEY = "astrbot:updateDialog:showPreReleases";
let dialog = ref(false);
let accountWarning = ref(false);
let accountWarningMd5 = ref(false);
let accountWarningUpgrade = ref(false);
let updateStatusDialog = ref(false);
let aboutDialog = ref(false);
// 使用教程入口：由更新源的核心版本检查地址推导，和 Skill 商店同一来源。
const guideUrl = ref("");
const feedbackDialogRef = ref<InstanceType<typeof FeedbackDialog> | null>(null);
const username = localStorage.getItem("user");
let password = ref("");
let newPassword = ref("");
let confirmPassword = ref("");
let newUsername = ref("");
let status = ref("");
let updateStatus = ref("");
let releaseMessage = ref("");
let hasNewVersion = ref(false);
let botCurrVersion = ref("");
let dashboardHasNewVersion = ref(false);
let dashboardCurrentVersion = ref("");
let releases = ref<any[]>([]);
let releasesLoading = ref(false);
const showPreReleases = ref(
  typeof window === "undefined"
    ? false
    : localStorage.getItem(SHOW_PRE_RELEASES_KEY) === "true",
);
let updatingDashboardLoading = ref(false);
let installLoading = ref(false);
let showAdvancedUpdateSettings = ref(false);
let restartWaiting = ref(false);
let restartStartTime = ref<number | string | null>(null);
let restartPollTimer: ReturnType<typeof setInterval> | null = null;
let restartCompleted = ref(false);
let restartReloadCountdown = ref(3);
let restartReloadTimer: ReturnType<typeof setInterval> | null = null;
const RESTART_FEEDBACK_DELAY_SECONDS = 3;
const RESTART_START_TIME_POLL_INTERVAL_MS = 2000;
type DownloadStageStatus = "pending" | "running" | "done" | "error";
type DownloadStage = {
  status: DownloadStageStatus;
  downloaded: number;
  total: number;
  percent: number;
  speed: number;
};
type UpdateProgress = {
  id: string;
  status: "idle" | "running" | "success" | "error";
  stage: string;
  version: string;
  message: string;
  overall_percent: number;
  stages: Record<string, DownloadStage>;
};
const createEmptyDownloadStage = (
  status: DownloadStageStatus = "pending",
): DownloadStage => ({
  status,
  downloaded: 0,
  total: 0,
  percent: 0,
  speed: 0,
});
const createEmptyUpdateProgress = (): UpdateProgress => ({
  id: "",
  status: "idle",
  stage: "preparing",
  version: "",
  message: "",
  overall_percent: 0,
  stages: {
    dashboard: createEmptyDownloadStage(),
    core: createEmptyDownloadStage(),
  },
});
let updateProgress = ref<UpdateProgress>(createEmptyUpdateProgress());
let updateProgressTimer: ReturnType<typeof setInterval> | null = null;
const isDesktopReleaseMode = ref(
  typeof window !== "undefined" && !!window.astrbotDesktop?.isDesktop,
);
const desktopUpdateDialog = ref(false);
const desktopUpdateChecking = ref(false);
const desktopUpdateInstalling = ref(false);
const desktopUpdateHasNewVersion = ref(false);
const desktopUpdateCurrentVersion = ref("-");
const desktopUpdateLatestVersion = ref("-");
const desktopUpdateStatus = ref("");
const desktopDownloadProgress = ref<AstrBotDesktopAppUpdateProgress | null>(
  null,
);
const isChatPath = computed(
  () => route.path === "/chat" || route.path.startsWith("/chat/"),
);
const isDarkTheme = computed(
  () => theme.global.current.value.dark || customizer.uiTheme.includes("Dark"),
);
const isRunConversation = computed(() => route.name === "ChatRunConversation");
const chatHeaderStyle = computed(() => {
  if (!isChatPath.value) return undefined;
  // 2026-07-21 chatui toolbar align (elecvoid243): previously this
  // hard-coded 280 here, which desynced from the resizable sidebar
  // (customizer.chatSidebarWidth). Read the same source of truth as
  // Chat.vue's chatSidebarStyle so the toolbar follows the user
  // drag live instead of overlapping the sidebar.
  const sidebarWidth = lgAndUp.value
    ? customizer.chatSidebarCollapsed
      ? 56
      : customizer.chatSidebarWidth
    : 0;
  return {
    left: `${sidebarWidth}px`,
    width: `calc(100% - ${sidebarWidth}px)`,
  };
});
const chatHeaderSubtitleText = computed(() => {
  const title = chatHeader.title.trim();
  const subtitle = chatHeader.subtitle.trim();
  if (title && subtitle) return `${subtitle}/${title}`;
  return title || subtitle;
});

// Goal button icon color follows the loop status: active=primary,
// paused=warning, done=success.
const goalStatusColor = computed(() => {
  const status = chatHeader.goalBadge?.status;
  if (status === "paused") return "warning";
  if (status === "done") return "success";
  return "primary";
});

// Todo entry: Chat.vue mirrors the active session's snapshot into the store,
// so the toolbar only formats what is already there. The list itself belongs
// to the menu — the button stays a compact count, like the goal badge.
const todoMenuOpen = computed({
  get: () => chatHeader.todoMenuOpen,
  set: (open: boolean) => chatHeader.SET_TODO_MENU_OPEN(open),
});
const todoDone = computed(() => chatHeader.todoSnapshot?.stats?.done ?? 0);
const todoTotal = computed(
  () => chatHeader.todoSnapshot?.stats?.effective_total ?? 0,
);
const todoAttentionCount = computed(
  () => chatHeader.todoSnapshot?.attentionItems?.length ?? 0,
);
const todoSummaryLabel = computed(() => {
  const stats = chatHeader.todoSnapshot?.stats;
  if (!stats) return tm("todo.summary");
  const line = tm("todo.statsLine", {
    done: stats.done ?? 0,
    total: stats.effective_total ?? 0,
    pct: stats.progress_pct ?? 0,
  });
  const progress = stats.in_progress
    ? ` ${tm("todo.statsInProgress", { count: stats.in_progress })}`
    : "";
  return `${tm("todo.summary")} · ${line}${progress}`;
});

/** Render list.updated_at ISO string as a compact time label
 *  ("HH:MM" same day, "MM-DD HH:MM" otherwise) for the menu footer. */
function formatTodoUpdatedAt(value: string | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  const hm = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  if (sameDay) return hm;
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hm}`;
}

function toggleChatSidebarFromHeader() {
  customizer.TOGGLE_CHAT_SIDEBAR();
}

const getAppUpdaterBridge = (): AstrBotAppUpdaterBridge | null => {
  if (typeof window === "undefined") {
    return null;
  }
  const bridge = window.astrbotAppUpdater;
  if (
    bridge &&
    typeof bridge.checkForAppUpdate === "function" &&
    typeof bridge.installAppUpdate === "function"
  ) {
    return bridge;
  }
  return null;
};

const getSelectedGitHubProxy = () => {
  if (typeof window === "undefined" || !window.localStorage) return "";
  return localStorage.getItem("githubProxyRadioValue") === "1"
    ? localStorage.getItem("selectedGitHubProxy") || ""
    : "";
};

// Release Notes Modal
let releaseNotesDialog = ref(false);
let selectedReleaseNotes = ref("");
let selectedReleaseTag = ref("");

const releasesHeader = computed(() => [
  { title: t("core.header.updateDialog.table.tag"), key: "tag_name" },
  {
    title: t("core.header.updateDialog.table.publishDate"),
    key: "published_at",
  },
  { title: t("core.header.updateDialog.table.content"), key: "body" },
  { title: t("core.header.updateDialog.table.actions"), key: "switch" },
]);
const visibleReleases = computed(() =>
  showPreReleases.value
    ? releases.value
    : releases.value.filter((item: any) => !isPreRelease(item.tag_name)),
);
const firstReleasePageItems = computed(() => visibleReleases.value.slice(0, 6));
const firstReleasePageHasPreRelease = computed(() =>
  firstReleasePageItems.value.some((item: any) => isPreRelease(item.tag_name)),
);
const updateStageItems = computed(() => [
  {
    key: "dashboard",
    title: t("core.header.updateDialog.progress.dashboard"),
    progress:
      updateProgress.value.stages.dashboard || createEmptyDownloadStage(),
  },
  {
    key: "core",
    title: t("core.header.updateDialog.progress.core"),
    progress: updateProgress.value.stages.core || createEmptyDownloadStage(),
  },
]);
const updateProgressMessage = computed(() => {
  if (updateProgress.value.status === "error") {
    return (
      updateProgress.value.message ||
      t("core.header.updateDialog.progress.failed")
    );
  }
  if (updateProgress.value.status === "success") {
    return (
      updateProgress.value.message ||
      t("core.header.updateDialog.progress.completed")
    );
  }
  if (updateProgress.value.stage === "dependencies") {
    return t("core.header.updateDialog.progress.dependencies");
  }
  if (updateProgress.value.stage === "restart") {
    return t("core.header.updateDialog.progress.restart");
  }
  return (
    updateProgress.value.message ||
    t("core.header.updateDialog.progress.preparing")
  );
});
// Form validation
const formValid = ref(true);
const passwordRules = computed(() => [
  (v: string) =>
    !!v || t("core.header.accountDialog.validation.passwordRequired"),
  (v: string) =>
    v.length >= 8 ||
    t("core.header.accountDialog.validation.passwordMinLength"),
  (v: string) =>
    /[A-Z]/.test(v) ||
    t("core.header.accountDialog.validation.passwordUppercase"),
  (v: string) =>
    /[a-z]/.test(v) ||
    t("core.header.accountDialog.validation.passwordLowercase"),
  (v: string) =>
    /\d/.test(v) || t("core.header.accountDialog.validation.passwordDigit"),
]);
const confirmPasswordRules = computed(() => [
  (v: string) =>
    !newPassword.value ||
    !!v ||
    t("core.header.accountDialog.validation.passwordRequired"),
  (v: string) =>
    !newPassword.value ||
    v === newPassword.value ||
    t("core.header.accountDialog.validation.passwordMatch"),
]);
const usernameRules = computed(() => [
  (v: string) =>
    !v ||
    v.length >= 3 ||
    t("core.header.accountDialog.validation.usernameMinLength"),
]);

// 显示密码相关
const showPassword = ref(false);
const showNewPassword = ref(false);
const showConfirmPassword = ref(false);
const currentPasswordInput = ref();
const newPasswordInput = ref();
const confirmPasswordInput = ref();
const newUsernameInput = ref();

// 账户修改状态
const accountEditStatus = ref({
  loading: false,
  success: false,
  error: false,
  message: "",
});

function cancelDesktopUpdate() {
  if (desktopUpdateInstalling.value) {
    return;
  }
  desktopUpdateDialog.value = false;
}

async function openDesktopUpdateDialog() {
  if (desktopUpdateInstalling.value) return;
  desktopDownloadProgress.value = null;
  desktopUpdateDialog.value = true;
  desktopUpdateChecking.value = true;
  desktopUpdateInstalling.value = false;
  desktopUpdateHasNewVersion.value = false;
  desktopUpdateCurrentVersion.value = "-";
  desktopUpdateLatestVersion.value = "-";
  desktopUpdateStatus.value = t("core.header.updateDialog.desktopApp.checking");

  const bridge = getAppUpdaterBridge();
  if (!bridge) {
    desktopUpdateChecking.value = false;
    desktopUpdateStatus.value = t(
      "core.header.updateDialog.desktopApp.checkFailed",
    );
    return;
  }

  try {
    const result = await bridge.checkForAppUpdate();
    if (!result?.ok) {
      desktopUpdateCurrentVersion.value = result?.currentVersion || "-";
      desktopUpdateLatestVersion.value =
        result?.latestVersion || result?.currentVersion || "-";
      desktopUpdateStatus.value =
        result?.reason || t("core.header.updateDialog.desktopApp.checkFailed");
      return;
    }

    desktopUpdateCurrentVersion.value = result.currentVersion || "-";
    desktopUpdateLatestVersion.value =
      result.latestVersion || result.currentVersion || "-";
    desktopUpdateHasNewVersion.value = !!result.hasUpdate;
    desktopUpdateStatus.value = result.hasUpdate
      ? t("core.header.updateDialog.desktopApp.hasNewVersion")
      : t("core.header.updateDialog.desktopApp.isLatest");
  } catch (error) {
    console.error(error);
    desktopUpdateStatus.value = t(
      "core.header.updateDialog.desktopApp.checkFailed",
    );
  } finally {
    desktopUpdateChecking.value = false;
  }
}

async function confirmDesktopUpdate() {
  if (!desktopUpdateHasNewVersion.value || desktopUpdateInstalling.value) {
    return;
  }

  const bridge = getAppUpdaterBridge();
  if (!bridge) {
    desktopUpdateStatus.value = t(
      "core.header.updateDialog.desktopApp.installFailed",
    );
    return;
  }

  desktopUpdateInstalling.value = true;
  desktopDownloadProgress.value = null;
  desktopUpdateStatus.value = t(
    "core.header.updateDialog.desktopApp.installing",
  );

  try {
    const result = await bridge.installAppUpdate((progress) => {
      if (
        desktopUpdateInstalling.value &&
        ["downloading", "verifying", "installing"].includes(progress?.phase)
      ) {
        desktopDownloadProgress.value = progress;
      }
    });
    if (result?.ok) {
      desktopUpdateDialog.value = false;
      return;
    }
    desktopUpdateStatus.value =
      result?.reason || t("core.header.updateDialog.desktopApp.installFailed");
  } catch (error) {
    console.error(error);
    desktopUpdateStatus.value = t(
      "core.header.updateDialog.desktopApp.installFailed",
    );
  } finally {
    desktopUpdateInstalling.value = false;
  }
}

function handleUpdateClick() {
  if (isDesktopReleaseMode.value) {
    void openDesktopUpdateDialog();
    return;
  }
  checkUpdate();
  getReleases();
  updateStatusDialog.value = true;
}

// 检测是否为预发布版本
const isPreRelease = (version: string) => {
  const preReleaseKeywords = ["alpha", "beta", "rc", "pre", "preview", "dev"];
  const lowerVersion = version.toLowerCase();
  return preReleaseKeywords.some((keyword) => lowerVersion.includes(keyword));
};

// 账户修改
function accountEdit() {
  accountEditStatus.value.loading = true;
  accountEditStatus.value.error = false;
  accountEditStatus.value.success = false;

  const currentPasswordValue = password.value ? password.value : "";
  const newPasswordValue = newPassword.value ? newPassword.value : "";
  const confirmPasswordValue = confirmPassword.value
    ? confirmPassword.value
    : "";

  authApi
    .updateAccount({
      password: currentPasswordValue,
      new_password: newPasswordValue,
      confirm_password: confirmPasswordValue,
      new_username: newUsername.value || username || undefined,
    })
    .then((res) => {
      if (res.data.status == "error") {
        accountEditStatus.value.error = true;
        accountEditStatus.value.message = res.data.message || "";
        password.value = "";
        newPassword.value = "";
        confirmPassword.value = "";
        return;
      }
      accountEditStatus.value.success = true;
      accountEditStatus.value.message = res.data.message || "";
      setTimeout(() => {
        dialog.value = !dialog.value;
        authStore.logout();
      }, 2000);
    })
    .catch((err) => {
      console.log(err);
      accountEditStatus.value.error = true;
      accountEditStatus.value.message =
        typeof err === "string"
          ? err
          : t("core.header.accountDialog.messages.updateFailed");
      password.value = "";
      newPassword.value = "";
      confirmPassword.value = "";
    })
    .finally(() => {
      accountEditStatus.value.loading = false;
    });
}

function getVersion() {
  statsApi
    .version()
    .then((res) => {
      botCurrVersion.value = "v" + (res.data.data.version || "");
      dashboardCurrentVersion.value = res.data.data?.dashboard_version || "";
      commonStore.setAstrBotVersion(
        res.data.data.version || "",
        res.data.data?.dashboard_version || undefined,
      );
      const change_pwd_hint = res.data.data?.change_pwd_hint;
      const md5_pwd_hint = res.data.data?.md5_pwd_hint;
      const password_upgrade_required =
        res.data.data?.password_upgrade_required;
      if (change_pwd_hint || md5_pwd_hint || password_upgrade_required) {
        dialog.value = true;
        accountWarning.value = true;
        accountWarningUpgrade.value = !!password_upgrade_required;
        accountWarningMd5.value = !!md5_pwd_hint && !password_upgrade_required;
        if (change_pwd_hint || (md5_pwd_hint && !password_upgrade_required)) {
          localStorage.setItem("change_pwd_hint", "true");
        } else {
          localStorage.removeItem("change_pwd_hint");
        }
        if (md5_pwd_hint && !password_upgrade_required) {
          localStorage.setItem("md5_pwd_hint", "true");
        } else {
          localStorage.removeItem("md5_pwd_hint");
        }
        if (password_upgrade_required) {
          localStorage.setItem("password_upgrade_required", "true");
        } else {
          localStorage.removeItem("password_upgrade_required");
        }
      } else {
        accountWarningMd5.value = false;
        accountWarningUpgrade.value = false;
        localStorage.removeItem("change_pwd_hint");
        localStorage.removeItem("md5_pwd_hint");
        localStorage.removeItem("password_upgrade_required");
      }
    })
    .catch((err) => {
      console.log(err);
    });
}

function initPasswordWarningFromStorage() {
  const hasChangePwdHint = localStorage.getItem("change_pwd_hint") === "true";
  const hasMd5PwdHint = localStorage.getItem("md5_pwd_hint") === "true";
  const hasPasswordUpgradeRequired =
    localStorage.getItem("password_upgrade_required") === "true";
  if (hasChangePwdHint || hasMd5PwdHint || hasPasswordUpgradeRequired) {
    dialog.value = true;
    accountWarning.value = true;
    accountWarningUpgrade.value = hasPasswordUpgradeRequired;
    accountWarningMd5.value = hasMd5PwdHint && !hasPasswordUpgradeRequired;
  }
}

function checkUpdate() {
  updateStatus.value = t("core.header.updateDialog.status.checking");
  updatesApi
    .check()
    .then((res) => {
      hasNewVersion.value = res.data.data.has_new_version;

      if (res.data.data.has_new_version) {
        releaseMessage.value = res.data.message || "";
        updateStatus.value = t("core.header.version.hasNewVersion");
      } else {
        updateStatus.value = res.data.message || "";
      }
      dashboardHasNewVersion.value = isDesktopReleaseMode.value
        ? false
        : res.data.data.dashboard_has_new_version;
    })
    .catch((err) => {
      if (isLegacyFallbackError(err)) {
        console.log(err);
        return;
      }
      if (err.response && err.response.status == 401) {
        console.log("401");
        authStore.logout();
        return;
      }
      console.log(err);
      updateStatus.value = err;
    });
}

function getReleases() {
  releasesLoading.value = true;
  return updatesApi
    .releases()
    .then((res) => {
      releases.value = res.data.data.map((item: any) => {
        item.published_at = new Date(item.published_at).toLocaleString();
        return item;
      });
    })
    .catch((err) => {
      console.log(err);
    })
    .finally(() => {
      releasesLoading.value = false;
    });
}

function formatDownloadSize(value: number) {
  if (!value || value <= 0) {
    return "-";
  }
  if (value < 1024 * 1024) {
    return `${(value / 1024).toFixed(1)} KB`;
  }
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

function formatDownloadSpeed(value: number) {
  if (!value || value <= 0) {
    return "-";
  }
  if (value < 1024) {
    return `${value.toFixed(1)} KB/s`;
  }
  return `${(value / 1024).toFixed(1)} MB/s`;
}

function getStageStatusColor(status: DownloadStageStatus) {
  if (status === "done") {
    return "success";
  }
  if (status === "running") {
    return "primary";
  }
  if (status === "error") {
    return "error";
  }
  return "grey";
}

function getStageStatusIcon(status: DownloadStageStatus) {
  if (status === "done") {
    return "mdi-check-circle";
  }
  if (status === "running") {
    return "mdi-progress-download";
  }
  if (status === "error") {
    return "mdi-alert-circle";
  }
  return "mdi-circle-outline";
}

function stopUpdateProgressPolling() {
  if (updateProgressTimer) {
    clearInterval(updateProgressTimer);
    updateProgressTimer = null;
  }
}

function stopRestartPolling() {
  if (restartPollTimer) {
    clearInterval(restartPollTimer);
    restartPollTimer = null;
  }
}

function stopRestartReloadTimer() {
  if (restartReloadTimer) {
    clearInterval(restartReloadTimer);
    restartReloadTimer = null;
  }
}

function resetRestartFeedbackState() {
  stopRestartReloadTimer();
  stopRestartPolling();
  restartCompleted.value = false;
  restartReloadCountdown.value = RESTART_FEEDBACK_DELAY_SECONDS;
  restartWaiting.value = false;
}

async function fetchAstrBotStartTime() {
  const res = await statsApi.startTime();
  const rawStartTime = res.data?.data?.start_time;
  const parsedStartTime =
    typeof rawStartTime === "number" ? rawStartTime : Number(rawStartTime || 0);
  const startTime = Number.isFinite(parsedStartTime) ? parsedStartTime : 0;
  commonStore.startTime = startTime;
  return startTime;
}

function reloadAfterUpdate() {
  stopRestartReloadTimer();
  reloadWithCacheBuster();
}

function reloadWithCacheBuster() {
  const url = new URL(window.location.href);
  url.searchParams.set("_r", Date.now().toString());
  window.location.replace(url.toString());
}

function showRestartCompleted() {
  if (restartCompleted.value) {
    return;
  }
  stopUpdateProgressPolling();
  stopRestartReloadTimer();
  restartWaiting.value = false;
  restartCompleted.value = true;
  restartReloadCountdown.value = RESTART_FEEDBACK_DELAY_SECONDS;
  updateProgress.value = {
    ...updateProgress.value,
    status: "success",
    stage: "done",
    message: t("core.header.updateDialog.progress.successReady"),
    overall_percent: 100,
  };
  restartReloadTimer = setInterval(() => {
    if (restartReloadCountdown.value <= 1) {
      reloadAfterUpdate();
      return;
    }
    restartReloadCountdown.value -= 1;
  }, 1000);
}

function waitForAstrBotRestart(
  initialStartTime: number | string | null,
  showWaiting = true,
) {
  if (restartCompleted.value) {
    return;
  }
  if (showWaiting && !restartWaiting.value) {
    restartWaiting.value = true;
    restartStartTime.value = initialStartTime;
    updateProgress.value = {
      ...updateProgress.value,
      stage: "restart",
      status: "success",
      message: t("core.header.updateDialog.progress.restarting"),
      overall_percent: 100,
    };
  }
  if (restartPollTimer) {
    return;
  }

  restartStartTime.value = initialStartTime;

  const poll = async () => {
    try {
      const currentStartTime = await fetchAstrBotStartTime();
      if (
        initialStartTime !== null &&
        currentStartTime !== null &&
        currentStartTime !== initialStartTime
      ) {
        stopRestartPolling();
        showRestartCompleted();
      }
    } catch (_error) {
      // Backend may be unavailable while the process is restarting.
    }
  };

  void poll();
  restartPollTimer = setInterval(() => {
    void poll();
  }, RESTART_START_TIME_POLL_INTERVAL_MS);
}

function applyUpdateProgress(payload: UpdateProgress) {
  if (
    payload.status === "idle" &&
    payload.id === updateProgress.value.id &&
    updateProgress.value.status !== "idle"
  ) {
    return;
  }
  updateProgress.value = {
    ...createEmptyUpdateProgress(),
    ...payload,
    stages: {
      ...createEmptyUpdateProgress().stages,
      ...(payload.stages || {}),
    },
  };
  if (payload.stage === "restart") {
    stopUpdateProgressPolling();
    waitForAstrBotRestart(restartStartTime.value);
    return;
  }
  if (payload.status === "success" || payload.status === "error") {
    stopUpdateProgressPolling();
  }
  if (payload.status === "error") {
    stopRestartPolling();
  }
  if (payload.status === "success") {
    waitForAstrBotRestart(restartStartTime.value);
  }
}

function startUpdateProgressPolling(progressId: string) {
  stopUpdateProgressPolling();
  const poll = () => {
    updatesApi
      .progress(progressId)
      .then((res) => {
        if (res.data?.data) {
          applyUpdateProgress(res.data.data);
        }
      })
      .catch((err) => {
        console.log(err);
      });
  };
  poll();
  updateProgressTimer = setInterval(poll, 800);
}

async function switchVersion(targetVersion: string) {
  const progressId =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  let initialStartTime: number | string | null = commonStore.getStartTime();
  if (initialStartTime === -1) {
    initialStartTime = null;
  }
  updateProgress.value = {
    ...createEmptyUpdateProgress(),
    id: progressId,
    status: "running",
    version: targetVersion,
    message: t("core.header.updateDialog.progress.preparing"),
  } as UpdateProgress;
  resetRestartFeedbackState();
  updateStatus.value = t("core.header.updateDialog.status.switching");
  installLoading.value = true;

  if (initialStartTime === null) {
    try {
      initialStartTime = await fetchAstrBotStartTime();
    } catch (_error) {
      initialStartTime = null;
    }
  }
  restartStartTime.value = initialStartTime;
  waitForAstrBotRestart(initialStartTime, false);
  startUpdateProgressPolling(progressId);

  updatesApi
    .core({
      version: targetVersion,
      proxy: getSelectedGitHubProxy(),
      progress_id: progressId,
    })
    .then((res) => {
      updateStatus.value = res.data.message || "";
      if (res.data.status === "error") {
        stopUpdateProgressPolling();
        stopRestartPolling();
        updateProgress.value = {
          ...updateProgress.value,
          status: "error",
          message:
            res.data.message || t("core.header.updateDialog.progress.failed"),
        };
      }
    })
    .catch((err) => {
      console.log(err);
      stopUpdateProgressPolling();
      if (!err?.response && restartPollTimer) {
        waitForAstrBotRestart(restartStartTime.value);
        updateStatus.value = t("core.header.updateDialog.progress.restarting");
        return;
      }
      stopRestartPolling();
      updateStatus.value = err;
      updateProgress.value = {
        ...updateProgress.value,
        status: "error",
        message:
          err?.response?.data?.message ||
          err?.message ||
          t("core.header.updateDialog.progress.failed"),
      };
    })
    .finally(() => {
      installLoading.value = false;
    });
}

function updateDashboard() {
  updatingDashboardLoading.value = true;
  updateStatus.value = t("core.header.updateDialog.status.updating");
  updatesApi
    .dashboard()
    .then((res) => {
      updateStatus.value = res.data.message || "";
      if (res.data.status == "ok") {
        setTimeout(() => {
          reloadWithCacheBuster();
        }, 1000);
      }
    })
    .catch((err) => {
      console.log(err);
      updateStatus.value = err;
    })
    .finally(() => {
      updatingDashboardLoading.value = false;
    });
}

// 主题选项配置
const themeOptions = [
  {
    mode: "light" as const,
    icon: "mdi-white-balance-sunny",
    labelKey: "core.header.buttons.theme.light",
  },
  {
    mode: "dark" as const,
    icon: "mdi-weather-night",
    labelKey: "core.header.buttons.theme.dark",
  },
  {
    mode: "system" as const,
    icon: "mdi-sync",
    labelKey: "core.header.buttons.theme.system",
  },
] as const;

function setThemeMode(mode: "light" | "dark" | "system") {
  customizer.SET_THEME_MODE(mode);
  theme.global.name.value = customizer.uiTheme;
}

function openReleaseNotesDialog(body: string, tag: string) {
  selectedReleaseNotes.value = body;
  selectedReleaseTag.value = tag;
  releaseNotesDialog.value = true;
}

function handleLogoClick() {
  if (isChatPath.value) {
    aboutDialog.value = true;
  } else {
    router.push("/about");
  }
}

if (isAdmin.value) {
  getVersion();
  checkUpdate();
  initPasswordWarningFromStorage();
  commonStore.createEventSource();
  commonStore.getStartTime();
}

onUnmounted(() => {
  if (isAdmin.value) commonStore.closeEventSourcet();
  stopUpdateProgressPolling();
  stopRestartPolling();
  stopRestartReloadTimer();
});

// 视图模式切换
onMounted(() => {
  // 初次加載時保存當前路由
  if (typeof window !== "undefined") {
    if (isChatPath.value) {
      // 保存 chat ID
      const parts = route.fullPath.split("/");
      const sessionId = parts[2];
      if (sessionId) {
        sessionStorage.setItem(LAST_CHAT_ROUTE_KEY, sessionId);
        console.log("Initial save chat ID:", sessionId);
      }
    } else {
      // 保存 bot 路由（非 chat 頁面）
      sessionStorage.setItem(LAST_BOT_ROUTE_KEY, route.fullPath);
      console.log("Initial save bot route:", route.fullPath);
    }
  }
});

// 监听 viewMode 变化，切换到 bot 模式时跳转到首页
// 保存 bot 模式的最後路由
// 監聽 route 變化，保存最後一次 bot 路由
watch(showPreReleases, (value) => {
  if (typeof window === "undefined") return;
  localStorage.setItem(SHOW_PRE_RELEASES_KEY, value ? "true" : "false");
});

watch(
  () => route.fullPath,
  (newPath) => {
    if (typeof window === "undefined") return;
    console.log("Route changed:", {
      newPath,
      isChat: isChatPath.value,
      currentChatId: route.params.id,
    });
    try {
      // 使用現有的 isChatPath 計算屬性來避免名稱衝突
      const isChat = isChatPath.value; // 這裡使用已經計算好的 isChatPath

      // ✅ bot：只存「非 chat 頁」
      if (!isChat) {
        sessionStorage.setItem(LAST_BOT_ROUTE_KEY, newPath);
      }

      // ✅ chat：只存 sessionId
      if (isChat) {
        const parts = newPath.split("/");
        const sessionId = parts[2];

        if (sessionId) {
          sessionStorage.setItem(LAST_CHAT_ROUTE_KEY, sessionId);
        }
      }
    } catch (e) {
      console.error("Failed to save route:", e);
    }
  },
);

const currentMode = computed({
  get: () => (isChatPath.value ? "chat" : "bot"),
  set: (val: "chat" | "bot") => {
    try {
      // 檢查 window 和 sessionStorage 是否存在
      if (
        typeof window === "undefined" ||
        typeof sessionStorage === "undefined"
      ) {
        // 如果在非瀏覽器環境中，不做任何 sessionStorage 操作
        console.warn("sessionStorage is not available in this environment");
        return;
      }

      if (val === "chat") {
        const lastSessionId = sessionStorage.getItem(LAST_CHAT_ROUTE_KEY);
        router.push(lastSessionId ? `/chat/${lastSessionId}` : "/chat");
      } else {
        let lastBotRoute = sessionStorage.getItem(LAST_BOT_ROUTE_KEY) || "/";
        if (lastBotRoute.startsWith("/chat")) {
          lastBotRoute = "/";
        }
        router.push(lastBotRoute);
      }
    } catch (e) {
      // 在受限隱私模式等環境中，sessionStorage 操作可能會拋出 SecurityError
      console.warn("Failed to access sessionStorage in currentMode setter:", e);
    }
  },
});

const mainMenuOpen = ref(false);
const nextMode = computed<"chat" | "bot">(() =>
  isChatPath.value ? "bot" : "chat",
);

function switchMode() {
  currentMode.value = nextMode.value;
  mainMenuOpen.value = false;
}

// Merry Christmas! 🎄
const isChristmas = computed(() => {
  const today = new Date();
  const month = today.getMonth() + 1; // getMonth() 返回 0-11
  const day = today.getDate();
  return month === 12 && day === 25;
});

// 语言切换相关
const { languageOptions, currentLanguage, switchLanguage, locale } =
  useLanguageSwitcher();
const languages = computed(() =>
  languageOptions.value.map((lang) => ({
    code: lang.value,
    name: lang.label,
    flag: lang.flag,
  })),
);
const currentLocale = computed(() => locale.value);
const changeLanguage = async (langCode: string) => {
  await switchLanguage(langCode as Locale);
  mainMenuOpen.value = false;
};

onMounted(async () => {
  if (!isAdmin.value) return;
  const runtimeInfo = await getDesktopRuntimeInfo();
  isDesktopReleaseMode.value = runtimeInfo.isDesktopRuntime;
  if (isDesktopReleaseMode.value) {
    dashboardHasNewVersion.value = false;
  }
  // 使用教程链接与 Skill 商店同源：取核心版本检查地址的父路径再拼 /guide/，
  // 例如 http://host:11000/releases -> http://host:11000/guide/。
  try {
    const res = await updatesApi.sources();
    const releaseApiUrl =
      res.data?.data?.sources?.core_release_api_url?.value || "";
    const source = new URL(releaseApiUrl);
    if (source.host) {
      const parent = source.pathname
        .replace(/\/+$/, "")
        .replace(/\/[^/]*$/, "");
      guideUrl.value = `${source.origin}${parent}/guide/`;
    }
  } catch {
    guideUrl.value = "";
  }
});
</script>

<template>
  <v-app-bar
    elevation="0"
    height="50"
    class="top-header"
    :class="{
      'chat-mode-header': isChatPath,
      'chat-mode-header--dark': isChatPath && isDarkTheme,
      'chat-header--resizing': isChatPath && customizer.chatSidebarResizing,
    }"
    :absolute="isChatPath"
    :style="chatHeaderStyle"
  >
    <!-- 桌面端 menu 按钮 - 仅在 bot 模式下显示 -->
    <v-btn
      v-if="!isChatPath && route.name !== 'AgentWorkflowEditor'"
      style="margin-left: 16px"
      class="hidden-md-and-down"
      icon
      rounded="sm"
      variant="flat"
      @click.stop="customizer.SET_MINI_SIDEBAR(!customizer.mini_sidebar)"
    >
      <v-icon>mdi-menu</v-icon>
    </v-btn>

    <!-- 移动端 menu 按钮 -->
    <v-btn
      v-if="!isChatPath && route.name !== 'AgentWorkflowEditor'"
      class="hidden-lg-and-up ms-3"
      icon
      rounded="sm"
      variant="flat"
      @click.stop="customizer.SET_SIDEBAR_DRAWER"
    >
      <v-icon>mdi-menu</v-icon>
    </v-btn>

    <div
      v-if="!isChatPath"
      class="logo-container"
      :class="{
        'mobile-logo': $vuetify.display.xs,
      }"
      @click="handleLogoClick"
    >
      <span class="logo-text Outfit"
        >Astr<span class="logo-text bot-text-wrapper"
          >Bot
          <img
            v-if="isChristmas"
            src="@/assets/images/xmas-hat.png"
            alt="Christmas hat"
            class="xmas-hat"
          /> </span
      ></span>
      <span class="version-text hidden-xs">{{ botCurrVersion }}</span>
    </div>

    <!-- Keep the chat drawer accessible whenever it is not permanent. -->
    <v-btn
      v-if="isChatPath && !lgAndUp"
      class="chat-mobile-sidebar-toggle"
      icon
      size="small"
      rounded="lg"
      variant="text"
      @click.stop="toggleChatSidebarFromHeader"
    >
      <v-icon size="20">
        {{
          customizer.chatSidebarOpen ? "mdi-chevron-left" : "mdi-chevron-right"
        }}
      </v-icon>
    </v-btn>

    <div v-if="isChatPath" class="chat-header-context">
      <div class="chat-header-main-row">
        <div
          v-if="chatHeader.chatModeAvailable"
          class="chat-mode-switch"
          role="tablist"
          :aria-label="tm('draft.mode.switchLabel')"
        >
          <button
            type="button"
            role="tab"
            class="chat-mode-switch__item"
            :class="{ 'is-active': chatHeader.chatMode === 'chat' }"
            :aria-selected="chatHeader.chatMode === 'chat'"
            :title="tm('draft.mode.chatDescription')"
            @click="chatHeader.SET_CHAT_MODE('chat')"
          >
            {{ tm("draft.mode.chat") }}
          </button>
          <button
            type="button"
            role="tab"
            class="chat-mode-switch__item"
            :class="{ 'is-active': chatHeader.chatMode === 'draft' }"
            :aria-selected="chatHeader.chatMode === 'draft'"
            :title="tm('draft.mode.draftDescription')"
            @click="chatHeader.SET_CHAT_MODE('draft')"
          >
            {{ tm("draft.mode.draft") }}
          </button>
        </div>
        <ProviderModelMenu
          v-if="
            !(
              chatHeader.chatModeAvailable &&
              chatHeader.chatMode === 'draft'
            ) &&
            !route.query.remoteConnection &&
            !isRunConversation
          "
          variant="header"
        />
      </div>
      <div v-if="chatHeaderSubtitleText" class="chat-header-subtitle">
        {{ chatHeaderSubtitleText }}
      </div>
    </div>

    <div
      v-show="isChatPath"
      id="chat-session-navigation"
      class="chat-session-navigation"
    />

    <v-spacer />

    <!-- 版本提示信息 - 在手机上隐藏；点击直接打开更新对话框。
         Chat 页与 Bot 页共用顶栏，提示在两种模式下都显示。 -->
    <div class="mr-4 hidden-xs">
      <button
        v-if="hasNewVersion"
        type="button"
        class="version-hint"
        @click="handleUpdateClick()"
      >
        {{ t("core.header.version.hasNewVersion") }}
      </button>
      <button
        v-else-if="dashboardHasNewVersion && !isDesktopReleaseMode"
        type="button"
        class="version-hint"
        @click="handleUpdateClick()"
      >
        {{ t("core.header.version.dashboardHasNewVersion") }}
      </button>
    </div>

    <div class="header-actions" :class="{ 'chat-header-actions': isChatPath }">
      <!-- 2026-11-16 (elecvoid243): admin-only developer-mode entry. The
           inspector itself lives in Chat.vue; this chip only owns the
           store flag so the header does not import the panel. 2026-11-17:
           opt-in — the chip exists only while the flag is on, and the flag is
           switched from ChatSidebar → 设置. -->
      <button
        v-if="
          isChatPath && !isRunConversation && chatHeader.devModeCanEdit && chatHeader.devModeEnabled
        "
        type="button"
        class="chat-action-btn dev-mode-chip"
        :title="tm('devMode.title')"
        :aria-label="tm('devMode.title')"
        @click.stop="chatHeader.OPEN_DEV_MODE()"
      >
        <span class="dev-mode-dot" aria-hidden="true" />
        DEV
      </button>
      <!-- 2026-11-07: goal entry. The goal itself now lives in the composer
           bar; this badge keeps the live status + turn budget visible and
           opens the bar's edit dialog through the shared store flag. -->
      <v-btn
        v-if="isChatPath && chatHeader.goalBadge"
        class="chat-action-btn goal-sidebar-trigger"
        :class="{
          'goal-sidebar-trigger--active': chatHeader.goalEditOpen,
          'goal-sidebar-trigger--done': chatHeader.goalBadge.status === 'done',
        }"
        variant="text"
        size="small"
        rounded="sm"
        :title="
          chatHeader.informationOnly
            ? tm(`goal.status_${chatHeader.goalBadge.status}`)
            : `${tm('goal.editTitle')} · ${tm(
                `goal.status_${chatHeader.goalBadge.status}`,
              )}`
        "
        :aria-label="
          chatHeader.informationOnly
            ? tm(`goal.status_${chatHeader.goalBadge.status}`)
            : `${tm('goal.editTitle')} · ${tm(
                `goal.status_${chatHeader.goalBadge.status}`,
              )}`
        "
        @click="
          !chatHeader.informationOnly && chatHeader.SET_GOAL_EDIT_OPEN(true)
        "
      >
        <v-icon size="18" :color="goalStatusColor">{{
          chatHeader.goalBadge.status === "done"
            ? "mdi-check-circle-outline"
            : "mdi-target"
        }}</v-icon>
        <span class="goal-trigger-count">
          {{ chatHeader.goalBadge.turnsUsed }}/{{ chatHeader.goalBadge.maxTurns }}
        </span>
      </v-btn>

      <!-- 2026-11-07 (elecvoid243): todo progress entry. The old floating pill
           lived inside the message panel; it now sits next to the goal entry so
           the work trail has one home in the toolbar. Same push pattern as the
           goal badge: Chat.vue mirrors the active session's snapshot into the
           chatHeader store, and the expandable list hangs off this button. -->
      <v-menu
        v-if="isChatPath"
        v-model="todoMenuOpen"
        :close-on-content-click="false"
        location="bottom end"
        offset="8"
      >
        <template #activator="{ props: menuProps }">
          <v-btn
            v-if="chatHeader.todoSnapshot"
            v-bind="menuProps"
            class="chat-action-btn todo-summary-trigger"
            :class="{ 'todo-summary-trigger--active': chatHeader.todoMenuOpen }"
            variant="text"
            size="small"
            rounded="sm"
            :title="todoSummaryLabel"
            :aria-label="todoSummaryLabel"
            :aria-expanded="chatHeader.todoMenuOpen"
          >
            <v-icon size="18" class="todo-trigger-icon"
              >mdi-format-list-checks</v-icon
            >
            <span class="todo-trigger-count">{{ todoDone }}/{{ todoTotal }}</span>
            <v-icon
              v-if="todoAttentionCount"
              size="10"
              color="warning"
              class="todo-trigger-attention"
              >mdi-circle-medium</v-icon
            >
          </v-btn>
        </template>

        <v-card class="todo-menu-card" elevation="8">
          <div class="todo-menu-body">
            <TodoListPanel
              v-if="chatHeader.todoSnapshot"
              :list="chatHeader.todoSnapshot.list"
              :stats="chatHeader.todoSnapshot.stats"
              :attention-items="chatHeader.todoSnapshot.attentionItems || []"
              collapsible
              :show-header="false"
            />
          </div>
          <div
            v-if="chatHeader.todoSnapshot?.list?.updated_at"
            class="todo-menu-footer"
          >
            <v-icon size="12" class="todo-menu-footer-icon"
              >mdi-clock-outline</v-icon
            >
            {{
              tm("todo.updatedAt", {
                time: formatTodoUpdatedAt(
                  chatHeader.todoSnapshot.list.updated_at,
                ),
              })
            }}
          </div>
        </v-card>
      </v-menu>

      <StyledMenu
        v-if="isChatPath && chatHeader.creationRelations"
        v-model="chatHeader.creationRelationsOpen"
        location="bottom end"
        :offset="8"
        content-class="creation-relations-menu"
      >
        <template #activator="{ props: menuProps }">
          <v-btn
            v-bind="menuProps"
            class="chat-action-btn creation-relations-trigger"
            :class="{
              'creation-relations-trigger--active': chatHeader.creationRelationsOpen,
            }"
            variant="text"
            size="small"
            rounded="sm"
            :title="tm('creationRelations.title')"
            :aria-label="tm('creationRelations.title')"
          >
            <v-icon size="17">mdi-forum-outline</v-icon>
            <span
              v-if="chatHeader.creationRelations.created.length"
              class="creation-relations-count"
            >
              {{ chatHeader.creationRelations.created.length }}
            </span>
          </v-btn>
        </template>
        <template v-if="chatHeader.creationRelations.source">
          <v-list-subheader>
            {{ tm("creationRelations.source") }}
          </v-list-subheader>
          <v-list-item
            v-if="chatHeader.creationRelations.source.target"
            class="creation-relations-item styled-menu-item"
            prepend-icon="mdi-chat-outline"
            :title="chatHeader.creationRelations.source.target.displayName || tm('creationRelations.untitled')"
            :subtitle="chatHeader.creationRelations.source.target.available ? tm('creationRelations.local_agent') : tm('creationRelations.unavailable')"
            :disabled="!chatHeader.creationRelations.source.target.available"
            :aria-disabled="!chatHeader.creationRelations.source.target.available || undefined"
            :append-icon="chatHeader.creationRelations.source.target.available ? 'mdi-arrow-top-right' : undefined"
            @click="chatHeader.creationRelationSelection = chatHeader.creationRelations.source.target"
          />
          <v-list-item
            v-else
            class="creation-relations-item"
            prepend-icon="mdi-link-variant"
            :title="tm(`creationRelations.${chatHeader.creationRelations.source.kind}`)"
            :subtitle="chatHeader.creationRelations.source.credentialName || undefined"
          />
        </template>
        <template v-if="chatHeader.creationRelations.created.length">
          <v-list-subheader>
            {{ tm("creationRelations.created") }}
          </v-list-subheader>
          <v-list-item
            v-for="target in chatHeader.creationRelations.created"
            :key="JSON.stringify([target.connectionId, target.revision, target.sessionId])"
            class="creation-relations-item styled-menu-item"
            prepend-icon="mdi-chat-outline"
            :title="target.displayName || tm('creationRelations.untitled')"
            :subtitle="[
              target.connectionName,
              target.available ? null : tm('creationRelations.unavailable'),
            ].filter(Boolean).join(' · ') || undefined"
            :disabled="!target.available"
            :aria-disabled="!target.available || undefined"
            :append-icon="target.available ? 'mdi-arrow-top-right' : undefined"
            @click="chatHeader.creationRelationSelection = target"
          />
        </template>
      </StyledMenu>

      <!--
        Workspace files panel toggle button - HIDDEN on this branch.
        Reason: GitDiffSidebar (spcode-backed workspace preview) supersedes
        upstream's WorkspaceFilesPanel for workspace inspection (#9432).
        Kept here, reachable via the imported WorkspaceFilesPanel still
        mounted in Chat.vue, so future upstream rebases can re-enable it
        by reverting this v-if back to "isChatPath && chatHeader.projectId".
        See commit "merge: integrate upstream/master v4.26.8 into all"
        (e3c6c381c) on the all branch for context.
      -->
      <v-btn
        v-if="false"
        class="chat-action-btn workspace-files-trigger"
        :class="{
          'workspace-files-trigger--active': chatHeader.workspaceFilesOpen,
        }"
        variant="text"
        size="small"
        rounded="sm"
        icon
        :title="tm('workspaceFiles.open')"
        @click="chatHeader.TOGGLE_WORKSPACE_FILES"
      >
        <v-icon size="20">
          {{
            chatHeader.workspaceFilesOpen
              ? "mdi-folder-open-outline"
              : "mdi-folder-outline"
          }}
        </v-icon>
      </v-btn>

      <!-- Collapsed announcement toggle: re-expands the top announcement bar.
           Rendered on both bot and chat pages, next to the Bot/Chat mode
           switch (AnnouncementBar no longer renders a floating toggle). -->
      <v-btn
        v-if="announcementData && announcementCollapsed"
        class="announcement-toggle-btn mr-1"
        variant="tonal"
        color="warning"
        size="small"
        rounded="sm"
        icon
        :title="tmWelcome('announcementBar.expandAriaLabel')"
        :aria-label="tmWelcome('announcementBar.expandAriaLabel')"
        @click="announcementCollapsed = false"
      >
        <v-icon size="16">mdi-bullhorn-variant</v-icon>
      </v-btn>

      <!-- Bot/Chat mode switch - single button, hidden in chat mobile menu -->
      <v-btn
        v-if="isAdmin && (!isChatPath || !$vuetify.display.smAndDown)"
        class="mode-switch-btn"
        :class="{ 'mr-4 hidden-xs': !isChatPath }"
        variant="text"
        size="small"
        rounded="sm"
        @click="switchMode"
      >
        <v-icon start>{{
          nextMode === "bot" ? "mdi-robot" : "mdi-chat"
        }}</v-icon>
        {{ nextMode === "bot" ? "Bot" : "Chat" }}
      </v-btn>

      <!-- 功能菜单 -->
      <div v-if="!isAdmin" class="chat-account-actions">
        <span class="chat-account-name" :title="authStore.username">{{
          authStore.username
        }}</span>
        <v-btn
          variant="text"
          size="small"
          prepend-icon="mdi-logout"
          @click="authStore.logout()"
        >
          {{ t("core.header.buttons.logout") }}
        </v-btn>
      </div>
      <StyledMenu
        v-if="isAdmin"
        v-model="mainMenuOpen"
        offset="12"
        location="bottom end"
      >
        <template v-slot:activator="{ props: activatorProps }">
          <v-btn
            v-bind="activatorProps"
            size="small"
            :class="['action-btn', isChatPath ? 'chat-action-btn' : 'mr-4']"
            :color="isChatPath ? undefined : 'var(--v-theme-surface)'"
            :variant="isChatPath ? 'text' : 'flat'"
            rounded="sm"
            icon
          >
            <v-icon>mdi-dots-vertical</v-icon>
          </v-btn>
        </template>

        <!-- Bot/Chat 模式切换 - 仅在手机端显示 -->
        <template
          v-if="
            (isChatPath && $vuetify.display.smAndDown) ||
            (!isChatPath && $vuetify.display.xs)
          "
        >
          <div class="mobile-mode-switch-wrapper">
            <v-btn
              class="mobile-mode-switch-btn"
              variant="text"
              block
              @click="switchMode"
            >
              <v-icon start>{{
                nextMode === "bot" ? "mdi-robot" : "mdi-chat"
              }}</v-icon>
              {{ nextMode === "bot" ? "Bot" : "Chat" }}
            </v-btn>
          </div>
          <v-divider class="my-1" />
        </template>

        <!-- 语言切换分组 -->
        <v-menu
          open-on-click
          :open-on-hover="!$vuetify.display.xs"
          :open-delay="!$vuetify.display.xs ? 60 : 0"
          :close-delay="!$vuetify.display.xs ? 120 : 0"
          :location="$vuetify.display.xs ? 'bottom' : 'start center'"
          offset="8"
        >
          <template v-slot:activator="{ props: languageMenuProps }">
            <v-list-item
              v-bind="languageMenuProps"
              @click.stop
              class="styled-menu-item language-group-trigger"
              rounded="md"
            >
              <template v-slot:prepend>
                <v-icon>mdi-translate</v-icon>
              </template>
              <v-list-item-title>{{
                t("core.common.language")
              }}</v-list-item-title>
              <template v-slot:append>
                <span class="language-group-current">{{
                  currentLanguage?.flag
                }}</span>
                <v-icon size="18" class="language-group-arrow"
                  >mdi-chevron-right</v-icon
                >
              </template>
            </v-list-item>
          </template>

          <v-card
            class="styled-menu-card"
            style="min-width: 180px"
            elevation="8"
            rounded="lg"
          >
            <v-list density="compact" class="styled-menu-list pa-1">
              <v-list-item
                v-for="lang in languages"
                :key="lang.code"
                :value="lang.code"
                @click="changeLanguage(lang.code)"
                :class="{
                  'styled-menu-item-active': currentLocale === lang.code,
                }"
                class="styled-menu-item"
                rounded="md"
              >
                <template v-slot:prepend>
                  <span class="language-flag">{{ lang.flag }}</span>
                </template>
                <v-list-item-title>{{ lang.name }}</v-list-item-title>
              </v-list-item>
            </v-list>
          </v-card>
        </v-menu>

        <!-- 主题切换分组 -->
        <v-menu
          open-on-click
          :open-on-hover="!$vuetify.display.xs"
          :open-delay="!$vuetify.display.xs ? 60 : 0"
          :close-delay="!$vuetify.display.xs ? 120 : 0"
          :location="$vuetify.display.xs ? 'bottom' : 'start center'"
          offset="8"
        >
          <template v-slot:activator="{ props: themeMenuProps }">
            <v-list-item
              v-bind="themeMenuProps"
              @click.stop
              class="styled-menu-item theme-group-trigger"
              rounded="md"
            >
              <template v-slot:prepend>
                <v-icon>mdi-brightness-6</v-icon>
              </template>
              <v-list-item-title>{{
                t("core.header.buttons.theme.title")
              }}</v-list-item-title>
              <template v-slot:append>
                <span class="theme-group-current">
                  <v-icon size="16">{{
                    customizer.themeMode === "dark"
                      ? "mdi-weather-night"
                      : customizer.themeMode === "system"
                      ? "mdi-theme-light-dark"
                      : "mdi-white-balance-sunny"
                  }}</v-icon>
                </span>
                <v-icon size="18" class="language-group-arrow"
                  >mdi-chevron-right</v-icon
                >
              </template>
            </v-list-item>
          </template>

          <v-card
            class="styled-menu-card"
            style="min-width: 170px"
            elevation="8"
            rounded="lg"
          >
            <v-list density="compact" class="styled-menu-list pa-1">
              <v-list-item
                v-for="option in themeOptions"
                :key="option.mode"
                @click="setThemeMode(option.mode)"
                :class="{
                  'styled-menu-item-active':
                    customizer.themeMode === option.mode,
                }"
                class="styled-menu-item"
                rounded="md"
              >
                <template v-slot:prepend>
                  <v-icon size="18" class="theme-option-icon">{{
                    option.icon
                  }}</v-icon>
                </template>
                <v-list-item-title>{{ t(option.labelKey) }}</v-list-item-title>
              </v-list-item>
            </v-list>
          </v-card>
        </v-menu>

        <!-- 更新按钮 -->
        <v-list-item
          @click="handleUpdateClick"
          class="styled-menu-item"
          rounded="md"
        >
          <template v-slot:prepend>
            <v-icon>mdi-arrow-up-circle</v-icon>
          </template>
          <v-list-item-title>{{
            t("core.header.updateDialog.title")
          }}</v-list-item-title>
          <template
            v-slot:append
            v-if="
              hasNewVersion || (dashboardHasNewVersion && !isDesktopReleaseMode)
            "
          >
            <v-chip size="x-small" color="primary" variant="tonal" class="ml-2"
              >!</v-chip
            >
          </template>
        </v-list-item>

        <!-- 账户按钮 -->
        <v-list-item
          @click="dialog = true"
          class="styled-menu-item"
          rounded="md"
        >
          <template v-slot:prepend>
            <v-icon>mdi-account</v-icon>
          </template>
          <v-list-item-title>{{
            t("core.header.accountDialog.title")
          }}</v-list-item-title>
        </v-list-item>

        <!-- 使用教程：跳转到更新源推导出的 guide 页面 -->
        <v-list-item
          v-if="guideUrl"
          :href="guideUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="styled-menu-item"
          rounded="md"
        >
          <template v-slot:prepend>
            <v-icon>mdi-book-open-variant</v-icon>
          </template>
          <v-list-item-title>{{
            t("core.navigation.guide")
          }}</v-list-item-title>
          <template v-slot:append>
            <v-icon size="16" class="ml-2">mdi-open-in-new</v-icon>
          </template>
        </v-list-item>

        <!-- 问题反馈 -->
        <v-list-item
          @click="feedbackDialogRef?.open()"
          class="styled-menu-item"
          rounded="md"
        >
          <template v-slot:prepend>
            <v-icon>mdi-message-alert</v-icon>
          </template>
          <v-list-item-title>{{
            t("core.navigation.feedback.button")
          }}</v-list-item-title>
        </v-list-item>

        <v-divider class="my-1" />

        <v-list-item
          @click="authStore.logout()"
          class="styled-menu-item text-error"
          prepend-icon="mdi-logout"
          rounded="md"
        >
          <v-list-item-title>
            {{ t("core.header.buttons.logout") }}
          </v-list-item-title>
        </v-list-item>
      </StyledMenu>
      <FeedbackDialog ref="feedbackDialogRef" />
    </div>

    <!-- 更新对话框 -->
    <v-dialog
      v-model="updateStatusDialog"
      :width="$vuetify.display.smAndDown ? '100%' : '920'"
      :fullscreen="$vuetify.display.xs"
    >
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6 mobile-card-title">
          <span>{{ t("core.header.updateDialog.title") }}</span>
          <v-btn
            v-if="$vuetify.display.xs"
            icon
            variant="text"
            @click="updateStatusDialog = false"
          >
            <v-icon>mdi-close</v-icon>
          </v-btn>
        </v-card-title>
        <v-card-text>
          <v-container>
            <div class="update-summary">
              <div>
                <div class="text-caption text-medium-emphasis">
                  {{ t("core.header.updateDialog.currentVersion") }}
                </div>
                <div class="text-h2 font-weight-bold">{{ botCurrVersion }}</div>
              </div>
              <v-chip
                :color="hasNewVersion ? 'primary' : 'success'"
                variant="tonal"
                size="small"
              >
                {{
                  hasNewVersion
                    ? t("core.header.version.hasNewVersion")
                    : updateStatus
                }}
              </v-chip>
            </div>

            <div
              v-if="installLoading || updateProgress.status !== 'idle'"
              class="update-progress-panel mt-5"
              :class="{ 'update-progress-panel--success': restartCompleted }"
            >
              <div
                v-if="restartCompleted"
                class="update-feedback-panel update-feedback-panel--success"
              >
                <v-icon
                  icon="mdi-check-circle"
                  color="success"
                  size="46"
                ></v-icon>
                <div class="text-subtitle-1 font-weight-medium">
                  {{ t("core.header.updateDialog.progress.successReady") }}
                </div>
                <div class="text-caption text-medium-emphasis">
                  {{
                    t("core.header.updateDialog.progress.autoReloadIn", {
                      seconds: restartReloadCountdown,
                    })
                  }}
                </div>
                <v-btn
                  color="success"
                  variant="tonal"
                  size="small"
                  @click="reloadAfterUpdate"
                >
                  <v-icon class="mr-1" size="18">mdi-refresh</v-icon>
                  {{ t("core.header.updateDialog.progress.reloadNow") }}
                </v-btn>
              </div>

              <div v-else-if="restartWaiting" class="update-feedback-panel">
                <v-progress-circular
                  indeterminate
                  color="primary"
                  size="42"
                  width="4"
                ></v-progress-circular>
                <div class="text-subtitle-1 font-weight-medium">
                  {{ t("core.header.updateDialog.progress.restarting") }}
                </div>
              </div>

              <template v-else>
                <div class="d-flex align-center justify-space-between mb-2">
                  <div>
                    <div class="text-subtitle-1 font-weight-medium">
                      {{ updateProgressMessage }}
                    </div>
                    <div class="text-caption text-medium-emphasis">
                      {{ t("core.header.updateDialog.progress.target") }}
                      {{ updateProgress.version || "latest" }}
                    </div>
                  </div>
                  <div class="text-h6 font-weight-bold">
                    {{ updateProgress.overall_percent }}%
                  </div>
                </div>
                <v-progress-linear
                  :model-value="updateProgress.overall_percent"
                  height="8"
                  rounded
                  color="primary"
                ></v-progress-linear>

                <div class="update-stage-list mt-4">
                  <div
                    v-for="stage in updateStageItems"
                    :key="stage.key"
                    class="update-stage-row"
                  >
                    <v-icon
                      :icon="getStageStatusIcon(stage.progress.status)"
                      :color="getStageStatusColor(stage.progress.status)"
                      size="22"
                    ></v-icon>
                    <div class="update-stage-content">
                      <div class="d-flex align-center justify-space-between">
                        <span class="font-weight-medium">{{
                          stage.title
                        }}</span>
                        <span class="text-caption">
                          {{ stage.progress.percent }}%
                        </span>
                      </div>
                      <v-progress-linear
                        :model-value="stage.progress.percent"
                        height="5"
                        rounded
                        :color="getStageStatusColor(stage.progress.status)"
                        class="mt-2"
                      ></v-progress-linear>
                      <div class="update-stage-meta">
                        <span>
                          {{ formatDownloadSize(stage.progress.downloaded) }} /
                          {{ formatDownloadSize(stage.progress.total) }}
                        </span>
                        <span>{{
                          formatDownloadSpeed(stage.progress.speed)
                        }}</span>
                      </div>
                    </div>
                  </div>
                </div>
              </template>
            </div>

            <div v-if="releaseMessage && !installLoading" class="mt-5">
              <div class="d-flex align-center justify-space-between mb-2">
                <h3 class="text-subtitle-1 font-weight-medium">
                  {{ t("core.header.updateDialog.releaseNotes.title") }}
                </h3>
                <v-btn
                  variant="text"
                  size="small"
                  @click="
                    openReleaseNotesDialog(
                      releaseMessage,
                      t('core.header.updateDialog.releaseNotes.latestLabel'),
                    )
                  "
                >
                  {{ t("core.header.updateDialog.table.view") }}
                </v-btn>
              </div>
              <div class="release-message-preview">
                <MarkdownRender
                  :content="releaseMessage"
                  :typewriter="false"
                  class="markdown-content"
                />
              </div>
            </div>

            <!-- 发行版 -->
            <div class="mt-5">
              <div class="release-table-toolbar mb-3">
                <div class="text-subtitle-1 font-weight-medium">
                  {{ t("core.header.updateDialog.releases") }}
                </div>
                <v-switch
                  v-model="showPreReleases"
                  class="release-prerelease-switch"
                  color="warning"
                  density="compact"
                  hide-details
                  inset
                  :label="t('core.header.updateDialog.showPreReleases')"
                ></v-switch>
              </div>

              <v-alert
                v-if="!installLoading && firstReleasePageHasPreRelease"
                type="warning"
                variant="tonal"
                border="start"
                density="compact"
                class="mb-4"
              >
                <template v-slot:prepend>
                  <v-icon>mdi-alert-circle-outline</v-icon>
                </template>
                <div class="text-body-2">
                  <strong>{{
                    t("core.header.updateDialog.preReleaseWarning.title")
                  }}</strong>
                  <br />
                  {{
                    t("core.header.updateDialog.preReleaseWarning.description")
                  }}
                  <a
                    href="https://github.com/AstrBotDevs/AstrBot/issues"
                    target="_blank"
                    class="text-decoration-none"
                  >
                    {{
                      t("core.header.updateDialog.preReleaseWarning.issueLink")
                    }}
                  </a>
                </div>
              </v-alert>

              <v-data-table
                :headers="releasesHeader"
                :items="visibleReleases"
                item-key="name"
                :items-per-page="6"
                density="comfortable"
                :loading="releasesLoading"
              >
                <template v-slot:item.tag_name="{ item }: { item: any }">
                  <div class="d-flex align-center">
                    <span>{{ item.tag_name }}</span>
                    <v-chip
                      v-if="isPreRelease(item.tag_name)"
                      size="x-small"
                      color="warning"
                      variant="tonal"
                      class="ml-2"
                    >
                      {{ t("core.header.updateDialog.preRelease") }}
                    </v-chip>
                  </div>
                </template>
                <template
                  v-slot:item.body="{
                    item,
                  }: {
                    item: { body: string; tag_name: string };
                  }"
                >
                  <v-btn
                    @click="openReleaseNotesDialog(item.body, item.tag_name)"
                    rounded="xl"
                    variant="tonal"
                    color="primary"
                    size="x-small"
                    >{{ t("core.header.updateDialog.table.view") }}</v-btn
                  >
                </template>
                <template
                  v-slot:item.switch="{ item }: { item: { tag_name: string } }"
                >
                  <v-btn
                    @click="switchVersion(item.tag_name)"
                    variant="tonal"
                    color="primary"
                    size="small"
                    :disabled="installLoading"
                  >
                    {{ t("core.header.updateDialog.table.switch") }}
                  </v-btn>
                </template>
              </v-data-table>
            </div>

            <div v-if="!installLoading" class="advanced-update-settings mt-5">
              <button
                class="advanced-settings-toggle"
                type="button"
                @click="
                  showAdvancedUpdateSettings = !showAdvancedUpdateSettings
                "
              >
                <span>{{
                  t("core.header.updateDialog.advancedSettings")
                }}</span>
                <v-icon
                  :icon="
                    showAdvancedUpdateSettings
                      ? 'mdi-chevron-down'
                      : 'mdi-chevron-right'
                  "
                  size="20"
                ></v-icon>
              </button>

              <div
                v-if="showAdvancedUpdateSettings"
                class="dashboard-update-banner mt-3"
              >
                <div>
                  <div class="font-weight-medium">
                    {{ t("core.header.updateDialog.dashboardUpdate.title") }}
                  </div>
                  <div class="text-caption text-medium-emphasis">
                    {{
                      t(
                        "core.header.updateDialog.dashboardUpdate.currentVersion",
                      )
                    }}
                    {{ dashboardCurrentVersion }}
                  </div>
                  <div class="text-caption text-medium-emphasis">
                    {{
                      dashboardHasNewVersion
                        ? t(
                            "core.header.updateDialog.dashboardUpdate.hasNewVersion",
                          )
                        : t("core.header.updateDialog.dashboardUpdate.fallback")
                    }}
                  </div>
                </div>
                <v-btn
                  color="primary"
                  variant="tonal"
                  @click="updateDashboard()"
                  :loading="updatingDashboardLoading"
                >
                  {{
                    t(
                      "core.header.updateDialog.dashboardUpdate.downloadAndUpdate",
                    )
                  }}
                </v-btn>
              </div>
            </div>
          </v-container>
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn
            color="blue-darken-1"
            variant="text"
            @click="updateStatusDialog = false"
          >
            {{ t("core.common.close") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- Release Notes Modal -->
    <v-dialog v-model="releaseNotesDialog" max-width="800">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ t("core.header.updateDialog.releaseNotes.title") }}:
          {{ selectedReleaseTag }}
        </v-card-title>
        <v-card-text
          style="font-size: 14px; max-height: 400px; overflow-y: auto"
        >
          <MarkdownRender
            :content="selectedReleaseNotes"
            :typewriter="false"
            class="markdown-content"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn
            color="blue-darken-1"
            variant="text"
            @click="releaseNotesDialog = false"
          >
            {{ t("core.common.close") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog
      v-model="desktopUpdateDialog"
      :persistent="desktopUpdateInstalling"
      max-width="460"
    >
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">
          {{ t("core.header.updateDialog.desktopApp.title") }}
        </v-card-title>
        <v-card-text>
          <div class="mb-3">
            {{ t("core.header.updateDialog.desktopApp.message") }}
          </div>
          <v-alert type="info" variant="tonal" density="compact">
            <div>
              {{ t("core.header.updateDialog.desktopApp.currentVersion") }}
              <strong>{{ desktopUpdateCurrentVersion }}</strong>
            </div>
            <div>
              {{ t("core.header.updateDialog.desktopApp.latestVersion") }}
              <strong v-if="!desktopUpdateChecking">{{
                desktopUpdateLatestVersion
              }}</strong>
              <v-progress-circular
                v-else
                indeterminate
                size="16"
                width="2"
                class="ml-1"
              />
            </div>
          </v-alert>
          <DesktopUpdateProgress
            v-if="desktopUpdateInstalling"
            :progress="desktopDownloadProgress"
          />
          <div v-else class="text-caption mt-3" role="status">
            {{ desktopUpdateStatus }}
          </div>
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn
            color="grey"
            variant="text"
            @click="cancelDesktopUpdate"
            :disabled="desktopUpdateInstalling"
          >
            {{ t("core.common.dialog.cancelButton") }}
          </v-btn>
          <v-btn
            color="primary"
            variant="tonal"
            @click="confirmDesktopUpdate"
            :loading="desktopUpdateInstalling"
            :disabled="
              desktopUpdateChecking ||
              desktopUpdateInstalling ||
              !desktopUpdateHasNewVersion
            "
          >
            {{ t("core.common.dialog.confirmButton") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- 账户对话框 -->
    <v-dialog
      v-model="dialog"
      persistent
      :max-width="$vuetify.display.xs ? '90%' : '500'"
    >
      <v-card class="account-dialog">
        <v-card-text class="py-6">
          <div class="d-flex flex-column align-start mb-6">
            <logo
              :title="t('core.header.logoTitle')"
              :subtitle="t('core.header.accountDialog.title')"
            ></logo>
          </div>
          <v-alert
            v-if="accountWarning"
            type="warning"
            variant="tonal"
            border="start"
            class="mb-4"
          >
            <strong>{{
              t(
                accountWarningUpgrade
                  ? "core.header.accountDialog.securityWarningUpgrade"
                  : accountWarningMd5
                  ? "core.header.accountDialog.securityWarningMd5"
                  : "core.header.accountDialog.securityWarning",
              )
            }}</strong>
          </v-alert>

          <v-alert
            v-if="accountEditStatus.success"
            type="success"
            variant="tonal"
            border="start"
            class="mb-4"
          >
            {{ accountEditStatus.message }}
          </v-alert>

          <v-alert
            v-if="accountEditStatus.error"
            type="error"
            variant="tonal"
            border="start"
            class="mb-4"
          >
            {{ accountEditStatus.message }}
          </v-alert>

          <v-form v-model="formValid" @submit.prevent="accountEdit">
            <v-text-field
              ref="currentPasswordInput"
              v-model="password"
              :append-inner-icon="showPassword ? 'mdi-eye-off' : 'mdi-eye'"
              :type="showPassword ? 'text' : 'password'"
              :label="t('core.header.accountDialog.form.currentPassword')"
              variant="outlined"
              required
              clearable
              @click:append-inner="showPassword = !showPassword"
              @keydown.tab.exact.prevent="newPasswordInput?.focus()"
              prepend-inner-icon="mdi-lock-outline"
              hide-details="auto"
              class="mb-4"
            ></v-text-field>

            <v-text-field
              ref="newPasswordInput"
              v-model="newPassword"
              :append-inner-icon="showNewPassword ? 'mdi-eye-off' : 'mdi-eye'"
              :type="showNewPassword ? 'text' : 'password'"
              :rules="passwordRules"
              :label="t('core.header.accountDialog.form.newPassword')"
              variant="outlined"
              clearable
              @click:append-inner="showNewPassword = !showNewPassword"
              @keydown.tab.shift.prevent="currentPasswordInput?.focus()"
              @keydown.tab.exact.prevent="confirmPasswordInput?.focus()"
              prepend-inner-icon="mdi-lock-plus-outline"
              :hint="t('core.header.accountDialog.form.passwordHint')"
              persistent-hint
              class="mb-4"
            ></v-text-field>

            <v-text-field
              ref="confirmPasswordInput"
              v-model="confirmPassword"
              :append-inner-icon="
                showConfirmPassword ? 'mdi-eye-off' : 'mdi-eye'
              "
              :type="showConfirmPassword ? 'text' : 'password'"
              :rules="confirmPasswordRules"
              :label="t('core.header.accountDialog.form.confirmPassword')"
              variant="outlined"
              clearable
              @click:append-inner="showConfirmPassword = !showConfirmPassword"
              @keydown.tab.shift.prevent="newPasswordInput?.focus()"
              @keydown.tab.exact.prevent="newUsernameInput?.focus()"
              prepend-inner-icon="mdi-lock-check-outline"
              :hint="t('core.header.accountDialog.form.confirmPasswordHint')"
              persistent-hint
              class="mb-4"
            ></v-text-field>

            <v-text-field
              ref="newUsernameInput"
              v-model="newUsername"
              :rules="usernameRules"
              :label="t('core.header.accountDialog.form.newUsername')"
              variant="outlined"
              clearable
              @keydown.tab.shift.prevent="confirmPasswordInput?.focus()"
              prepend-inner-icon="mdi-account-edit-outline"
              :hint="t('core.header.accountDialog.form.usernameHint')"
              persistent-hint
              class="mb-3"
            ></v-text-field>
          </v-form>

          <div class="text-caption text-medium-emphasis mt-2">
            {{ t("core.header.accountDialog.form.defaultCredentials") }}
          </div>
        </v-card-text>

        <v-card-actions class="pa-4">
          <v-spacer></v-spacer>
          <v-btn
            v-if="!accountWarning"
            variant="tonal"
            color="secondary"
            @click="dialog = false"
            :disabled="accountEditStatus.loading"
          >
            {{ t("core.header.accountDialog.actions.cancel") }}
          </v-btn>
          <v-btn
            color="primary"
            variant="tonal"
            @click="accountEdit"
            :loading="accountEditStatus.loading"
            :disabled="!formValid"
            prepend-icon="mdi-content-save"
          >
            {{ t("core.header.accountDialog.actions.save") }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- About 对话框 - 仅在 chat mode 下使用 -->
    <v-dialog v-model="aboutDialog" width="600">
      <v-card>
        <v-card-text style="overflow-y: auto">
          <AboutPage />
        </v-card-text>
      </v-card>
    </v-dialog>
  </v-app-bar>
</template>

<style>
.markdown-content h1 {
  font-size: 1.3em;
}

.markdown-content ol {
  padding-left: 24px;
  /* Adds indentation to ordered lists */
  margin-top: 8px;
  margin-bottom: 8px;
}

.markdown-content ul {
  padding-left: 24px;
  /* Adds indentation to unordered lists */
  margin-top: 8px;
  margin-bottom: 8px;
}

.account-dialog .v-card-text {
  padding-top: 24px;
  padding-bottom: 24px;
}

.account-dialog .v-alert {
  margin-bottom: 20px;
}

.account-dialog .v-btn {
  text-transform: none;
  font-weight: 500;
  border-radius: 8px;
}

.account-dialog .v-avatar {
  transition: transform 0.3s ease;
}

.account-dialog .v-avatar:hover {
  transform: scale(1.05);
}

.account-dialog-header {
  .theme-toggle-btn {
    opacity: 0.85;

    &:hover {
      opacity: 1;
    }
  }
}

.theme-toggle-btn {
  margin-left: 0;
}

.release-table-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.release-prerelease-switch {
  flex: 0 1 auto;
}

.top-header.chat-mode-header {
  background: #fdfcfc !important;
  border-bottom: 0;
  box-shadow: none !important;
  /* Vuetify's .v-toolbar eases left/width over .2s with its own curve; the
     sidebar's width transition is .18s ease. Match them so collapse/expand
     move both edges in step instead of one arriving first. */
  transition-duration: 0.18s;
  transition-timing-function: ease;
}

.top-header.chat-mode-header.chat-mode-header--dark {
  background: rgb(var(--v-theme-background)) !important;
}

/* 2026-11-07 (elecvoid243): while the sidebar splitter is dragged it drops its
   own width transition (.chat-sidebar.is-resizing). The header must drop its
   left/width transition in the same gesture, otherwise it trails the sidebar
   by up to one transition duration and briefly overlaps its edge. */
.top-header.chat-header--resizing {
  transition: none;
}

.top-header.chat-mode-header .v-toolbar__content {
  padding: 0 16px 0 20px;
  background: transparent !important;
}

.chat-mobile-sidebar-toggle {
  width: 32px !important;
  height: 32px !important;
  min-width: 32px !important;
  flex: 0 0 32px;
  margin-right: 10px;
  padding: 0 !important;
  color: rgb(var(--v-theme-on-surface));
  border-radius: 8px !important;
  background: transparent !important;
}

.chat-mobile-sidebar-toggle .v-btn__content {
  height: 32px;
  align-items: center;
}

.chat-mobile-sidebar-toggle .v-btn__overlay {
  opacity: 0;
}

.chat-header-context {
  min-width: 0;
  max-width: clamp(180px, calc(100vw - 600px), 460px);
  align-self: stretch;
  display: flex;
  flex-direction: column;
  justify-content: center;
  /* The app bar is 50px tall with a 1px bottom border, so this column gets
     49px. Title row (24px + 2px) and subtitle (14px + 2px) leave 7px of
     padding: 3px top and bottom. Do not grow it past that — a column flex
     item with `overflow: hidden` loses its automatic minimum height and gets
     shrunk below one line, which clips the subtitle's descenders. */
  padding: 3px 18px 3px 0;
  overflow: hidden;
}

.chat-header-main-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.chat-mode-switch {
  display: inline-flex;
  align-items: center;
  flex: 0 0 auto;
  padding: 2px;
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.07);
}

.chat-mode-switch__item {
  border: 0;
  border-radius: 6px;
  padding: 2px 9px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  font-weight: 500;
  line-height: 20px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.chat-mode-switch__item:hover {
  color: rgb(var(--v-theme-on-surface));
}

.chat-mode-switch__item.is-active {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-primary));
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12);
}

.chat-session-navigation {
  flex: 0 1 auto;
  min-width: 0;
  margin-right: 12px;
}

.chat-header-context .provider-trigger--header {
  max-width: 100%;
}

.chat-header-context .provider-trigger-copy {
  max-width: 100%;
}

.chat-header-context .provider-trigger-title {
  min-width: 0;
  max-width: min(300px, 52vw);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-header-context .provider-trigger-meta {
  max-width: 150px;
}

.chat-header-subtitle {
  min-width: 0;
  margin-top: 2px;
  flex-shrink: 0;
  overflow: hidden;
  color: rgba(var(--v-theme-on-surface), 0.5);
  font-size: 11px;
  font-weight: 500;
  line-height: 14px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.header-actions {
  display: flex;
  align-items: center;
}

.chat-header-actions {
  gap: 4px;
  margin-right: 0;
}

.dev-mode-chip.chat-action-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  min-width: 0;
  padding: 0 8px;
  border: 1px solid rgba(var(--v-theme-primary), 0.42);
  border-radius: 3px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
  font-family: var(--mono, ui-monospace, monospace);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: none;
}

.dev-mode-chip:hover {
  border-color: rgba(var(--v-theme-on-surface), 0.34);
}

.dev-mode-dot {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: currentColor;
}

.chat-account-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  padding-right: 8px;
}

.chat-account-name {
  max-width: clamp(48px, 12vw, 160px);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.workspace-files-trigger {
  color: rgb(var(--v-theme-on-surface));
}

.workspace-files-trigger--active {
  background: rgba(var(--v-theme-on-surface), 0.08) !important;
}

/* 2026-11-07: goal badge entry (see template comment). */
.goal-sidebar-trigger {
  color: rgb(var(--v-theme-on-surface));
}

.goal-sidebar-trigger--active {
  background: rgba(var(--v-theme-on-surface), 0.08) !important;
}

.goal-sidebar-trigger--done {
  background: rgba(var(--v-theme-success), 0.12) !important;
  color: rgb(var(--v-theme-success));
}

.goal-trigger-count {
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  margin-left: 2px;
  letter-spacing: 0;
}

/* 2026-11-07: todo progress entry (see template comment). Counts mirror the
   goal badge's density so the two toolbar entries read as one group. */
.todo-summary-trigger {
  color: rgb(var(--v-theme-on-surface));
}

.todo-summary-trigger--active {
  background: rgba(var(--v-theme-on-surface), 0.08) !important;
}

.todo-trigger-icon {
  color: rgba(var(--v-theme-primary), 0.85);
}

.todo-trigger-count,
.creation-relations-count {
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  margin-left: 2px;
  letter-spacing: 0;
}

.todo-trigger-attention {
  margin-left: 1px;
}

/* The menu is teleported to the overlay layer, so its box is styled here while
   the panel inside keeps its own scoped styles. */
.todo-menu-card {
  width: 340px;
  max-width: calc(100vw - 24px);
  max-height: min(62vh, 520px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border-radius: 12px;
}

.todo-menu-body {
  padding: 10px 12px 4px;
  min-height: 0;
  overflow-y: auto;
}

.v-btn.creation-relations-trigger {
  min-width: 32px;
  padding-inline: 8px;
}

.creation-relations-trigger .v-icon {
  color: rgba(var(--v-theme-primary), 0.85);
}

.v-btn.creation-relations-trigger--active {
  background: rgba(var(--v-theme-primary), 0.09);
  color: rgb(var(--v-theme-primary));
}

.creation-relations-menu .styled-menu-card {
  width: min(280px, calc(100vw - 24px));
  max-height: min(380px, 62vh);
  overflow-y: auto;
  border-radius: 12px;
}

.creation-relations-menu .styled-menu-list {
  padding: 6px !important;
}

.creation-relations-menu .v-list-subheader {
  min-height: 25px;
  padding: 0 9px;
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-size: 0.75rem;
  font-weight: 600;
}

.creation-relations-menu .v-list-item + .v-list-subheader {
  margin-top: 4px;
  padding-top: 3px;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}

.creation-relations-menu .creation-relations-item {
  min-height: 32px;
  padding: 5px 9px;
  border-radius: 8px;
  color: rgba(var(--v-theme-on-surface), 0.87);
}

.creation-relations-menu .creation-relations-item.v-list-item--disabled {
  color: rgba(var(--v-theme-on-surface), 0.62);
  opacity: 1;
}

.creation-relations-menu .creation-relations-item:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.65);
  outline-offset: -2px;
}

.creation-relations-menu .v-list-item-title {
  font-size: 0.8125rem;
  line-height: 1.35;
  letter-spacing: 0;
}

.creation-relations-menu .v-list-item-subtitle {
  margin-top: 2px;
  color: rgba(var(--v-theme-on-surface), 0.65);
  font-size: 0.6875rem;
  line-height: 1.35;
  letter-spacing: 0;
  opacity: 1;
}

.creation-relations-menu .creation-relations-item .v-icon {
  color: rgba(var(--v-theme-on-surface), 0.63);
  font-size: 14px;
  opacity: 1;
}

.creation-relations-menu .creation-relations-item .v-list-item__spacer {
  width: 8px;
}

.todo-menu-footer {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
  padding: 6px 12px 8px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.45);
}

.todo-menu-footer-icon {
  color: rgba(var(--v-theme-on-surface), 0.35);
}

@media (max-width: 760px) {
  /* Toolbar space is scarce on phones: the icon and the warning dot still
     carry the state, and the exact counts live inside the menu. */
  .todo-trigger-count,
  .creation-relations-count {
    display: none;
  }
}

.mode-switch-btn {
  margin: 0;
  border: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  font-weight: 500;
  letter-spacing: 0;
  text-transform: none;
  box-shadow: none;
}

.mode-switch-btn {
  min-width: 62px;
  background: transparent !important;
  padding: 0 6px;
}

.mode-switch-btn .v-btn__overlay {
  opacity: 0 !important;
}

.mode-switch-btn .v-icon {
  font-size: 19px;
}

.chat-action-btn {
  margin-right: 0;
  color: rgb(var(--v-theme-on-surface));
}

/* 响应式布局样式 */
.logo-container {
  margin-left: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
}

.mobile-logo {
  margin-left: 8px;
  gap: 4px;
}

.logo-text {
  font-size: 24px;
  font-weight: 1000;
}

.logo-text-light {
  font-weight: normal;
}

.bot-text-wrapper {
  position: relative;
  display: inline-block;
}

.xmas-hat {
  position: absolute;
  top: -3px;
  right: -14px;
  width: 24px;
  height: 24px;
  z-index: 1;
}

.version-text {
  font-size: 12px;
  color: gray;
  margin-left: 4px;
}

.action-btn {
  margin-right: 6px;
}

.language-flag {
  font-size: 16px;
  margin-right: 8px;
}

.language-group-trigger :deep(.v-list-item__append) {
  display: flex;
  align-items: center;
  gap: 6px;
}

.language-group-current {
  font-size: 16px;
  line-height: 1;
}

.language-group-arrow {
  opacity: 0.7;
}

.language-submenu-card {
  min-width: 180px;
}

.theme-group-trigger :deep(.v-list-item__append) {
  display: flex;
  align-items: center;
  gap: 6px;
}

.theme-group-current {
  display: flex;
  align-items: center;
  opacity: 0.75;
}

.theme-option-icon {
  margin-right: 8px;
  opacity: 0.85;
}

.mobile-mode-switch-wrapper {
  display: flex;
  justify-content: center;
  padding: 8px 12px 4px;
}

.mobile-mode-switch-btn {
  width: 100%;
  justify-content: flex-start;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  font-weight: 500;
  letter-spacing: 0;
  text-transform: none;
}

.mobile-mode-switch-btn .v-icon {
  font-size: 19px;
}

.mobile-mode-switch-btn .v-btn__overlay {
  opacity: 0 !important;
}

/* 移动端对话框标题样式 */
.mobile-card-title {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.update-summary {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
}

.update-progress-panel,
.dashboard-update-banner,
.release-message-preview {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  padding: 16px;
}

.update-progress-panel {
  overflow: hidden;
  position: relative;
  transition:
    border-color 0.9s ease,
    box-shadow 0.9s ease;
}

.update-progress-panel::before {
  content: "";
  position: absolute;
  inset: 0;
  background: linear-gradient(
    135deg,
    rgba(var(--v-theme-success), 0.16),
    rgba(var(--v-theme-success), 0.07)
  );
  opacity: 0;
  pointer-events: none;
  transition: opacity 1.1s ease;
}

.update-progress-panel > * {
  position: relative;
  z-index: 1;
}

.release-message-preview {
  max-height: 220px;
  overflow: hidden;
  position: relative;
}

.release-message-preview::after {
  content: "";
  position: absolute;
  right: 0;
  bottom: 0;
  left: 0;
  height: 56px;
  background: linear-gradient(
    to bottom,
    rgba(var(--v-theme-surface), 0),
    rgb(var(--v-theme-surface))
  );
  pointer-events: none;
}

.dashboard-update-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.update-progress-panel--success {
  border-color: rgba(var(--v-theme-success), 0.48);
  box-shadow: inset 0 0 0 1px rgba(var(--v-theme-success), 0.08);
}

.update-progress-panel--success::before {
  animation: update-success-green-in 1.2s ease-out;
  opacity: 1;
}

.update-feedback-panel {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 150px;
  padding: 18px 0 22px;
  text-align: center;
}

.update-feedback-panel--success {
  animation: update-success-content-in 0.45s ease-out both;
}

@keyframes update-success-green-in {
  from {
    opacity: 0;
    transform: scale(1.04);
  }
  to {
    opacity: 1;
    transform: scale(1);
  }
}

@keyframes update-success-content-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.version-hint {
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  font: inherit;
  font-size: 0.8rem;
  padding: 4px 2px;
}

.version-hint:hover {
  color: rgb(var(--v-theme-primary));
  text-decoration: underline;
}

.advanced-settings-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  font: inherit;
  font-weight: 500;
  padding: 8px 0;
  text-align: left;
}

.advanced-settings-toggle:hover {
  color: rgb(var(--v-theme-primary));
}

.update-stage-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.update-stage-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}

.update-stage-content {
  flex: 1;
  min-width: 0;
}

.update-stage-meta {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 6px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}

/* 移动端样式优化 */
@media (max-width: 600px) {
  .logo-text {
    font-size: 20px;
  }

  .action-btn {
    margin-right: 4px;
    min-width: 32px !important;
    width: 32px;
  }

  .v-card-title {
    padding: 12px 16px;
  }

  .v-card-text {
    padding: 16px;
  }

  .v-tabs .v-tab {
    padding: 0 10px;
    font-size: 0.9rem;
  }

  /* 移动端模式切换按钮样式 */
  .v-btn-toggle {
    margin-right: 8px;
  }

  .v-btn-toggle .v-btn {
    font-size: 0.75rem;
    padding: 0 8px;
  }

  .v-btn-toggle .v-icon {
    font-size: 16px;
  }

  .chat-header-actions .chat-action-btn,
  .chat-header-actions .mode-switch-btn {
    margin-right: 0;
  }

  .top-header.chat-mode-header .v-toolbar__content {
    padding: 0 12px 0 14px;
  }

  .chat-header-context {
    flex: 1 1 0;
    max-width: calc(100vw - 92px);
    padding-right: 8px;
  }

  .chat-session-navigation {
    flex: 0 1 auto;
    max-width: 58%;
    margin-right: 4px;
  }

  .update-summary,
  .dashboard-update-banner {
    align-items: stretch;
    flex-direction: column;
  }
}
</style>
