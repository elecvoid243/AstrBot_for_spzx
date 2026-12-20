<template>
  <section class="sidebar-section project-list-shell">
    <div class="sidebar-section-header">
      <span>{{ tm("project.title") }}</span>
      <v-btn
        icon
        size="x-small"
        variant="text"
        class="section-action-btn"
        :title="tm('project.create')"
        @click="$emit('createProject')"
      >
        <Plus :size="18" />
      </v-btn>
    </div>

    <div class="project-list-wrap">
      <div v-for="project in projects" :key="project.project_id">
        <div
          class="project-row project-item"
          :class="{
            active: selectedProjectId === project.project_id,
            'drag-over': dragOverProjectId === project.project_id,
          }"
          role="button"
          tabindex="0"
          @click="handleProjectClick(project)"
          @keydown.enter="handleProjectClick(project)"
          @keydown.space.prevent="handleProjectClick(project)"
          @dragover.prevent="emit('dragOverProject', project.project_id)"
          @dragleave="onProjectRowDragLeave(project.project_id, $event)"
          @drop.prevent="emit('dropOnProject', project.project_id)"
        >
          <span class="project-emoji">{{ project.emoji || "📁" }}</span>
          <span class="project-title-wrap">
            <span class="project-title">{{ project.title }}</span>
            <span
              v-if="!isProjectExpanded(project.project_id) && fileApprovals.projects.has(project.project_id)"
              class="project-session-choice-dot"
              role="img"
              :aria-label="tm('fileApproval.pending')"
              :title="tm('fileApproval.pending')"
            />
            <ChevronDown
              v-if="isProjectExpanded(project.project_id)"
              :size="16"
              class="project-chevron"
            />
            <ChevronRight v-else :size="16" class="project-chevron" />
          </span>
          <span class="project-board-slot" @click.stop>
            <v-btn
              icon
              size="x-small"
              variant="text"
              class="project-action-btn project-board-btn"
              :class="{
                'has-todo': boardBadges[project.project_id]?.tone === 'todo',
                'has-doing': boardBadges[project.project_id]?.tone === 'doing',
              }"
              :title="boardTitle(project.project_id)"
              :aria-label="boardTitle(project.project_id)"
              @keydown.stop
              @click.stop="$emit('openBoard', project.project_id)"
            >
              <Columns3 :size="15" />
              <span
                v-if="boardBadges[project.project_id]"
                class="project-board-count"
                aria-hidden="true"
                >{{ boardBadges[project.project_id].count }}</span
              >
            </v-btn>
          </span>
          <span class="project-actions" @click.stop>
            <!-- 2026-09-15 (elecvoid243): quick-create shortcut — runs the
                 same flow as the "create new session" button on the project
                 page, so a session can be started inside a project without
                 opening it first. -->
            <v-btn
              icon
              size="x-small"
              variant="text"
              class="project-action-btn"
              :title="tm('project.createSession')"
              @click="handleCreateSession(project.project_id)"
            >
              <CirclePlus :size="15" />
            </v-btn>
            <v-btn
              icon
              size="x-small"
              variant="text"
              class="project-action-btn"
              :title="tm('project.edit')"
              @click="$emit('editProject', project)"
            >
              <Pencil :size="15" />
            </v-btn>
            <v-btn
              icon
              size="x-small"
              variant="text"
              class="project-action-btn"
              :title="tm('actions.deleteChat')"
              @click="handleDeleteProject(project)"
            >
              <Trash2 :size="15" />
            </v-btn>
          </span>
        </div>

        <Transition name="project-session-fade">
          <div
            v-if="isProjectExpanded(project.project_id)"
            class="project-session-list"
          >
            <div
              v-if="loadingProjectIds.includes(project.project_id)"
              class="project-session-empty"
            >
              {{ tm("project.loadingSessions") }}
            </div>
            <template v-else-if="projectSessionList(project.project_id).length">
              <div
                v-for="session in projectSessionList(project.project_id)"
                :key="session.session_id"
                class="project-session-row"
                :style="projectIndentStyle(project.project_id, session)"
                :class="{
                  active: activeSessionId === session.session_id,
                  selection: selectionMode,
                  checked:
                    selectionMode && checkedSessionIds.has(session.session_id),
                  'needs-choice': projectChoiceCount(
                    project.project_id,
                    session,
                  ) > 0,
                  'has-finished-run':
                    projectChoiceCount(project.project_id, session) === 0 &&
                    projectUnreadCount(project.project_id, session) > 0,
                  'is-tree-child': projectDepth(project.project_id, session) > 0,
                  'has-branch-meta':
                    !selectionMode &&
                    (Boolean(session.branches?.length) ||
                      Boolean(session.branch_source)),
                  'drag-over': dragOverSessionId === session.session_id,
                  'drag-before':
                    dragOverSessionId === session.session_id &&
                    dragInsertBefore,
                  'drag-after':
                    dragOverSessionId === session.session_id &&
                    !dragInsertBefore,
                }"
                role="button"
                tabindex="0"
                :draggable="!selectionMode"
                @click="handleSessionRowClick(session.session_id)"
                @contextmenu.prevent="
                  openSessionContextMenu(project.project_id, session, $event)
                "
                @keydown.enter="handleSessionRowClick(session.session_id)"
                @keydown.space.prevent="
                  handleSessionRowClick(session.session_id)
                "
                @dragstart="
                  onProjectSessionDragStart(
                    project.project_id,
                    session.session_id,
                    $event,
                  )
                "
                @dragend="emit('dragSessionEnd')"
                @dragover.prevent="
                  onSessionRowDragOver(
                    project.project_id,
                    session.session_id,
                    $event,
                  )
                "
                @dragleave="onSessionRowDragLeave(project.project_id, $event)"
                @drop.prevent="
                  onSessionRowDrop(
                    project.project_id,
                    session.session_id,
                    $event,
                  )
                "
              >
                <v-checkbox-btn
                  v-if="selectionMode"
                  :model-value="checkedSessionIds.has(session.session_id)"
                  density="compact"
                  class="project-session-select-checkbox"
                  @click.stop
                  @update:model-value="
                    emit('toggleSessionChecked', session.session_id)
                  "
                />
                <!-- 2026-12-09 "parents only" mode also folds inside a project. -->
                <button
                  v-if="
                    parentSessionsOnly &&
                    projectChildCount(project.project_id, session) > 0
                  "
                  type="button"
                  class="project-session-tree-toggle"
                  :aria-expanded="projectExpanded(project.project_id, session)"
                  :aria-label="
                    tm(
                      projectExpanded(project.project_id, session)
                        ? 'conversation.tree.collapse'
                        : 'conversation.tree.expand',
                    )
                  "
                  @click.stop="
                    toggleProjectBranch(project.project_id, session)
                  "
                  @keydown.enter.stop
                >
                  <ChevronDown
                    v-if="projectExpanded(project.project_id, session)"
                    :size="13"
                  />
                  <ChevronRight v-else :size="13" />
                </button>
                <span
                  v-if="projectChoiceCount(project.project_id, session) > 0"
                  class="project-session-choice-dot"
                  :title="fileApprovals.sessions.has(session.session_id) ? tm('fileApproval.pending') : undefined"
                  aria-hidden="true"
                />
                <span
                  v-else-if="projectUnreadCount(project.project_id, session) > 0"
                  class="project-session-finished-dot"
                  aria-hidden="true"
                />
                <span
                  v-if="
                    Math.max(
                      projectChoiceCount(project.project_id, session),
                      projectUnreadCount(project.project_id, session),
                    ) > 1
                  "
                  class="project-session-status-count"
                  >{{
                    Math.max(
                      projectChoiceCount(project.project_id, session),
                      projectUnreadCount(project.project_id, session),
                    )
                  }}</span
                >
                <!-- 2026-09-18 (elecvoid243): persisted star marker, mirroring
                   the flat session list in Chat.vue.
                   2026-12-09: the marker carries the color picked in the
                   row context menu. -->
                <Star
                  v-if="session.starred"
                  :size="13"
                  class="project-session-star-badge"
                  :style="
                    {
                      color:
                        sessionStarDisplayColor(
                          sessionStarColorHex(
                            session.starred,
                            session.star_color,
                          ),
                          isDark,
                        ) ?? undefined,
                    }
                  "
                  :aria-label="tm('conversation.starred')"
                />
                <span class="project-session-title">
                  {{ sessionTitle(session) }}
                </span>
                <div
                  v-if="
                    !selectionMode &&
                    (session.branches?.length || session.branch_source)
                  "
                  class="project-session-branch-meta"
                  @click.stop
                >
                  <StyledMenu
                    v-if="session.branches?.length"
                    location="bottom start"
                    transition="none"
                    no-border
                  >
                    <template #activator="{ props: branchMenuProps }">
                      <button
                        v-bind="branchMenuProps"
                        class="project-session-branch-badge"
                        type="button"
                        :title="tm('branch.branches')"
                      >
                        <GitBranch :size="12" />
                        <span>{{ session.branches.length }}</span>
                      </button>
                    </template>
                    <v-list-item
                      v-for="branch in session.branches"
                      :key="branch.session_id"
                      class="styled-menu-item"
                      rounded="md"
                      @click="$emit('selectSession', branch.session_id)"
                    >
                      <template #prepend>
                        <GitBranch :size="14" />
                      </template>
                      <v-list-item-title>
                        {{
                          branch.display_name?.trim() ||
                          tm("conversation.newConversation")
                        }}
                      </v-list-item-title>
                    </v-list-item>
                  </StyledMenu>
                  <v-btn
                    v-if="session.branch_source"
                    icon
                    size="x-small"
                    variant="text"
                    class="project-session-action-btn"
                    :title="tm('branch.jumpToSource')"
                    @click="
                      $emit('selectSession', session.branch_source!.session_id)
                    "
                  >
                    <CornerUpLeft :size="14" />
                  </v-btn>
                </div>
                <!-- 2026-10-04 (elecvoid243): same two-action row as the flat
                   session list in Chat.vue — rename plus an overflow that
                   reopens the shared session menu (star / export / archive /
                   delete / mark-unread). -->
                <span
                  v-if="!selectionMode"
                  class="project-session-actions"
                  @click.stop
                >
                  <v-btn
                    icon
                    size="x-small"
                    variant="text"
                    class="project-action-btn"
                    :title="tm('conversation.editDisplayName')"
                    @click="
                      $emit(
                        'editSessionTitle',
                        session.session_id,
                        session.display_name || '',
                      )
                    "
                  >
                    <Pencil :size="15" />
                  </v-btn>
                  <v-btn
                    icon
                    size="x-small"
                    variant="text"
                    class="project-action-btn"
                    :title="tm('conversation.moreActions')"
                    @click="
                      openSessionContextMenu(
                        project.project_id,
                        session,
                        $event,
                      )
                    "
                  >
                    <MoreHorizontal :size="16" />
                  </v-btn>
                </span>
                <v-progress-circular
                  v-if="projectRunning(project.project_id, session)"
                  class="project-session-progress"
                  indeterminate
                  size="14"
                  width="2"
                />
              </div>
            </template>
            <div v-else class="project-session-empty">
              {{ tm("project.noSessions") }}
            </div>
          </div>
        </Transition>
      </div>
    </div>

    <!-- 2026-09-14 (elecvoid243): right-click menu on a project session
       row; opened with pointer coordinates from openSessionContextMenu(). -->
    <StyledMenu
      v-if="sessionContextMenu.session"
      v-model="sessionContextMenu.show"
      :target="sessionContextMenu.target"
      location="end"
    >
      <v-list-item
        class="styled-menu-item"
        rounded="md"
        @click="
          $emit(
            'editSessionTitle',
            sessionContextMenu.session!.session_id,
            sessionContextMenu.session!.display_name || '',
          )
        "
      >
        <template #prepend>
          <Pencil :size="16" />
        </template>
        <v-list-item-title>
          {{ tm("conversation.editDisplayName") }}
        </v-list-item-title>
      </v-list-item>
      <!-- 2026-10-04 (elecvoid243): mirrors the flat session list menu in
         Chat.vue — lifetime actions first, markers after the divider. -->
      <!-- 2026-10-04 (elecvoid243): export moved off the row into this menu
         together with the other rare actions. -->
      <SessionExportButton
        :session-id="sessionContextMenu.session!.session_id"
        variant="menu-item"
        :size="16"
        @export="(id: string) => $emit('exportSession', id)"
      />
      <v-list-item
        class="styled-menu-item"
        rounded="md"
        @click="
          $emit(
            'archiveSession',
            sessionContextMenu.session!.session_id,
            sessionContextMenu.projectId,
          )
        "
      >
        <template #prepend>
          <Archive :size="16" />
        </template>
        <v-list-item-title>
          {{ tm("conversation.archive") }}
        </v-list-item-title>
      </v-list-item>
      <v-list-item
        class="styled-menu-item text-error"
        rounded="md"
        @click="
          handleDeleteSession(
            sessionContextMenu.projectId,
            sessionContextMenu.session!,
          )
        "
      >
        <template #prepend>
          <Trash2 :size="16" />
        </template>
        <v-list-item-title>
          {{ tm("actions.deleteChat") }}
        </v-list-item-title>
      </v-list-item>
      <v-divider class="my-1" />
      <!-- 2026-09-18 (elecvoid243): mark toggle, mirroring the flat session
         list in Chat.vue; the mark is persisted server-side.
         2026-10-04: grouped with "mark unread" below the divider.
         2026-12-09: the mark became a color — the swatch row below picks
         it, and the last swatch removes the mark. -->
      <v-list-item class="styled-menu-item" rounded="md">
        <template #prepend>
          <Star
            :size="16"
            :style="
              {
                color:
                  sessionStarDisplayColor(
                    sessionStarColorHex(
                      sessionContextMenu.session!.starred,
                      sessionContextMenu.session!.star_color,
                    ),
                    isDark,
                  ) ?? undefined,
              }
            "
          />
        </template>
        <v-list-item-title>
          {{ tm("conversation.starColor.pick") }}
        </v-list-item-title>
      </v-list-item>
      <SessionStarColorSwatches
        :is-dark="isDark"
        :model-value="
          sessionStarColorHex(
            sessionContextMenu.session!.starred,
            sessionContextMenu.session!.star_color,
          )
        "
        @select="
          (color) =>
            $emit('toggleSessionStar', sessionContextMenu.session!, color)
        "
      />
      <v-list-item
        class="styled-menu-item"
        rounded="md"
        @click="toggleSessionUnread(sessionContextMenu.session!.session_id)"
      >
        <template #prepend>
          <MailOpen
            v-if="
              sessionHasUnreadMarker(sessionContextMenu.session!.session_id)
            "
            :size="16"
          />
          <Mail v-else :size="16" />
        </template>
        <v-list-item-title>
          {{
            sessionHasUnreadMarker(sessionContextMenu.session!.session_id)
              ? tm("conversation.markRead")
              : tm("conversation.markUnread")
          }}
        </v-list-item-title>
      </v-list-item>
    </StyledMenu>
  </section>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import {
  Archive,
  ChevronDown,
  ChevronRight,
  CirclePlus,
  Columns3,
  CornerUpLeft,
  GitBranch,
  Mail,
  MailOpen,
  MoreHorizontal,
  Pencil,
  Plus,
  Star,
  StarOff,
  Trash2,
} from "@lucide/vue";
import { useModuleI18n } from "@/i18n/composables";
import { askForConfirmation, useConfirmDialog } from "@/utils/confirmDialog";
import StyledMenu from "@/components/shared/StyledMenu.vue";
import SessionStarColorSwatches from "@/components/chat/SessionStarColorSwatches.vue";
import {
  buildSessionTreeRows,
  filterSessionTree,
  sessionBranchExpanded,
  sessionTreeDescendantIds,
  sessionTreeIndentStyle,
  type SessionTreeRow,
} from "@/components/chat/sessionTree";
import { useParentSessionsOnly } from "@/components/chat/sessionTreeMode";
import {
  sessionStarColorHex,
  sessionStarDisplayColor,
} from "@/components/chat/sessionStarColors";
import SessionExportButton from "@/components/chat/SessionExportButton.vue";
import { useInteractiveChoiceAttentionStore } from "@/stores/interactiveChoiceAttention";
import { useFileApprovalStore } from "@/stores/fileApproval";
import { useRunFinishedAttentionStore } from "@/stores/runFinishedAttention";
import { useSessionUnreadStore } from "@/stores/sessionUnread";

export interface Project {
  project_id: string;
  title: string;
  emoji?: string;
  description?: string;
  workspace_type?: "project" | "custom";
  workspace_path?: string | null;
  resolved_workspace_path?: string | null;
  created_at: string;
  updated_at: string;
}

export interface ProjectSession {
  session_id: string;
  display_name?: string | null;
  updated_at: string;
  /** 2026-08-13: branch relations mirroring the flat Session type, so
   * project rows can render the branch badge / jump-to-source. */
  branch_source?: { session_id: string; message_id: number } | null;
  branches?: Array<{ session_id: string; display_name: string | null }>;
  /** 2026-09-18 (elecvoid243): persisted star marker, mirroring the flat
   * Session type in useSessions.ts. */
  starred?: boolean;
  /** 2026-12-09: color of the persisted marker. */
  star_color?: string | null;
  /** 2026-12-09: the session this one was derived from. */
  parent_session?: { session_id: string; kind?: "branch" | "agent" } | null;
}

interface Props {
  projects: Project[];
  projectSessions: Record<string, ProjectSession[]>;
  loadingProjectIds: string[];
  selectedProjectId?: string | null;
  activeSessionId?: string | null;
  isSessionRunning?: (sessionId: string) => boolean;
  /** 2026-08-09 sidebar batch delete (elecvoid243): when true, session
   * rows render checkboxes and toggle selection instead of opening. */
  selectionMode?: boolean;
  checkedSessionIds?: Set<string>;
  /** 2026-08-13 session drag: id of the session currently being dragged
   * (used to keep drop affordances visible), or null. */
  draggingSessionId?: string | null;
  /** 2026-08-13 session drag: id of the project row currently hovered
   * by a session drag (highlight), or null. */
  dragOverProjectId?: string | null;
  /** 2026-08-14 session drag: id of the project session row currently
   * hovered by a session drag (drop-position indicator), or null. */
  dragOverSessionId?: string | null;
  /** 2026-08-14 session drag: when true the pending drop inserts before
   * the hovered session row, otherwise after it. */
  dragInsertBefore?: boolean;
  /** 2026-12-09: when set, only sessions carrying this mark color are
   * listed (the sidebar mark filter). */
  markFilter?: string | null;
  /** Dark themes draw the black mark as off-white (see sessionStarColors). */
  isDark?: boolean;
  /** 2026-12-12: open board cards per project, used by the task board button
   * badge. Unfinished cards win over in-progress ones. */
  boardCounts?: Record<string, { todo: number; doing: number }>;
}

const props = withDefaults(defineProps<Props>(), {
  selectedProjectId: null,
  activeSessionId: null,
  selectionMode: false,
  checkedSessionIds: () => new Set<string>(),
  draggingSessionId: null,
  dragOverProjectId: null,
  dragOverSessionId: null,
  dragInsertBefore: true,
  isDark: false,
  boardCounts: () => ({}),
});

const emit = defineEmits<{
  selectProject: [projectId: string];
  createProject: [];
  /** 2026-09-15 (elecvoid243): quick-create from a project row — Chat.vue
   * creates a fresh session already linked to this project. */
  createSession: [projectId: string];
  openBoard: [projectId: string];
  editProject: [project: Project];
  deleteProject: [projectId: string];
  toggleProject: [projectId: string, expanded: boolean];
  selectSession: [sessionId: string];
  editSessionTitle: [sessionId: string, title: string];
  /** 2026-09-17 session export: a project session row asked to export. */
  exportSession: [sessionId: string];
  requestSessionDeletion: [sessionId: string, title: string, projectId: string];
  toggleSessionChecked: [sessionId: string];
  /** 2026-08-13 session archive: a project session row asked to archive. */
  archiveSession: [sessionId: string, projectId: string];
  /** 2026-09-18 (elecvoid243): star toggle asked from a project row; the
   * session object is passed so Chat.vue can mirror the flag on the row.
   * 2026-12-09: the color argument is the picked mark color, or null to
   * remove the mark. */
  toggleSessionStar: [session: ProjectSession, color: string | null];
  /** 2026-08-13 session drag events (bubbled to Chat.vue, the owner of
   * sessions/projects and the move logic). */
  dragSessionStart: [sessionId: string, projectId: string];
  dragSessionEnd: [];
  dragOverProject: [projectId: string];
  dragLeaveProject: [projectId: string];
  dropOnProject: [projectId: string];
  /** 2026-08-14 session drag: dropping onto a project session row inserts
   * the dragged session into that project at the hovered position. */
  dragOverSession: [projectId: string, sessionId: string, before: boolean];
  dragLeaveSession: [projectId: string];
  dropOnSession: [projectId: string, sessionId: string, before: boolean];
}>();

const { tm } = useModuleI18n("features/chat");
const confirmDialog = useConfirmDialog();

/** 2026-12-12: badge state of the task board button. Unfinished cards win
 * over in-progress ones, so a project that still has to-do work shows the
 * to-do count; a project with only in-progress work shows that count. A
 * project whose board is empty or fully done keeps the plain button. */
const boardBadges = computed(() => {
  const badges: Record<
    string,
    { count: number; tone: "todo" | "doing" }
  > = {};
  for (const [projectId, counts] of Object.entries(props.boardCounts ?? {})) {
    if (counts.todo > 0) badges[projectId] = { count: counts.todo, tone: "todo" };
    else if (counts.doing > 0)
      badges[projectId] = { count: counts.doing, tone: "doing" };
  }
  return badges;
});

/** Accessible name of the board button: the plain label plus the open card
 * count when the project has one. */
function boardTitle(projectId: string): string {
  const badge = boardBadges.value[projectId];
  if (!badge) return tm("board.label");
  const count = tm(
    badge.tone === "todo" ? "board.todoCount" : "board.doingCount",
    { count: badge.count },
  );
  return `${tm("board.label")} · ${count}`;
}

// 2026-09-01 (elecvoid243): read the ask_user_choice attention store
// directly instead of prop-drilling it — the flat session list excludes
// project sessions, so this component is their only sidebar renderer and
// must mirror Chat.vue's `needs-choice` highlight on its own.
const choiceAttention = useInteractiveChoiceAttentionStore();
const fileApprovals = useFileApprovalStore();
// Same story for the calmer run-finished marker: project sessions would
// never show it unless this component consumes the store itself.
const finishedAttention = useRunFinishedAttentionStore();
// Manual "mark as unread" from the context menu shares the finished
// marker's visual state, so it is consumed here too.
const unreadAttention = useSessionUnreadStore();

/** A session shows the green unread marker when its run finished unseen
 * or the user marked it unread — both share one visual state. */
function sessionHasUnreadMarker(sessionId: string): boolean {
  return (
    finishedAttention.hasFinished(sessionId) ||
    unreadAttention.isUnread(sessionId)
  );
}

/** Context-menu read/unread toggle: follows the visible marker, so
 * "mark read" also acknowledges an unseen run-finished flag. */
function toggleSessionUnread(sessionId: string) {
  if (sessionHasUnreadMarker(sessionId)) {
    unreadAttention.markRead(sessionId);
    finishedAttention.clear(sessionId);
  } else {
    unreadAttention.markUnread(sessionId);
  }
}

// 2026-09-14 (elecvoid243): right-click context menu on project session
// rows, mirroring the flat session list menu in Chat.vue.
const sessionContextMenu = reactive({
  show: false,
  target: [0, 0] as [number, number],
  projectId: "",
  session: null as ProjectSession | null,
});

function openSessionContextMenu(
  projectId: string,
  session: ProjectSession,
  event: MouseEvent,
) {
  // Keyboard activation reports (0, 0), which would pin the menu to the
  // viewport corner; anchor to the activator box instead.
  const hasPointerCoords = event.clientX !== 0 || event.clientY !== 0;
  const anchor = event.currentTarget as HTMLElement | null;
  if (hasPointerCoords || !anchor) {
    sessionContextMenu.target = [event.clientX, event.clientY];
  } else {
    const rect = anchor.getBoundingClientRect();
    sessionContextMenu.target = [rect.right, rect.top + rect.height];
  }
  sessionContextMenu.projectId = projectId;
  sessionContextMenu.session = session;
  sessionContextMenu.show = true;
}

const expandedProjectIds = ref<Set<string>>(readExpandedProjectIds());

watch(
  () => props.selectedProjectId,
  (projectId) => {
    if (projectId) {
      setProjectExpanded(projectId, true);
    }
  },
);

watch(
  () => props.projects.map((project) => project.project_id).join(","),
  () => {
    const validProjectIds = new Set(
      props.projects.map((project) => project.project_id),
    );
    expandedProjectIds.value.forEach((projectId) => {
      if (validProjectIds.has(projectId)) {
        emit("toggleProject", projectId, true);
      }
    });
  },
  { immediate: true },
);

function readExpandedProjectIds() {
  try {
    const raw = localStorage.getItem("chat.projectExpandedIds");
    const parsed = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? parsed.filter(Boolean) : []);
  } catch {
    return new Set<string>();
  }
}

function persistExpandedProjectIds() {
  localStorage.setItem(
    "chat.projectExpandedIds",
    JSON.stringify([...expandedProjectIds.value]),
  );
}

function isProjectExpanded(projectId: string) {
  return expandedProjectIds.value.has(projectId);
}

function setProjectExpanded(projectId: string, expanded: boolean) {
  const next = new Set(expandedProjectIds.value);
  if (expanded) {
    next.add(projectId);
  } else {
    next.delete(projectId);
  }
  expandedProjectIds.value = next;
  persistExpandedProjectIds();
  emit("toggleProject", projectId, expanded);
}

defineExpose({ setProjectExpanded });

function handleProjectClick(project: Project) {
  const nextExpanded = !isProjectExpanded(project.project_id);
  setProjectExpanded(project.project_id, nextExpanded);
  emit("selectProject", project.project_id);
}

/** 2026-09-15 (elecvoid243): expand the project before handing the request
 * to Chat.vue so the newly linked session is visible in the sidebar right
 * away — entering a project expands its row too, and the project page
 * create button only ever runs with the row already expanded. */
function handleCreateSession(projectId: string) {
  setProjectExpanded(projectId, true);
  emit("createSession", projectId);
}

/** 2026-12-09: the "parents only" tree shares its state with the flat list. */
const {
  parentSessionsOnly,
  filterCollapsedIds,
  isParentExpanded,
  toggleParentExpanded,
  toggleFilterCollapsed,
} = useParentSessionsOnly();

/** Sessions of one project after the mark filter, plus forced-open ancestors. */
const projectTreeState = computed(() => {
  const byProject = new Map<
    string,
    { sessions: ProjectSession[]; autoExpanded: Set<string> }
  >();
  const color = props.markFilter;
  for (const project of props.projects) {
    const sessions = props.projectSessions[project.project_id] || [];
    byProject.set(
      project.project_id,
      color
        ? filterSessionTree(
            sessions,
            (session) =>
              sessionStarColorHex(session.starred, session.star_color) ===
              color,
          )
        : { sessions, autoExpanded: new Set<string>() },
    );
  }
  return byProject;
});

const projectTreeRows = computed(() => {
  const byProject = new Map<string, SessionTreeRow<ProjectSession>[]>();
  for (const [projectId, state] of projectTreeState.value) {
    if (!parentSessionsOnly.value) {
      byProject.set(
        projectId,
        state.sessions.map((session) => ({
          session,
          depth: 0,
          childCount: 0,
          expanded: false,
        })),
      );
      continue;
    }
    byProject.set(
      projectId,
      buildSessionTreeRows(
        state.sessions,
        sessionBranchExpanded(
          state.autoExpanded,
          filterCollapsedIds.value,
          isParentExpanded,
        ),
      ),
    );
  }
  return byProject;
});

function projectSessionList(projectId: string) {
  return (projectTreeRows.value.get(projectId) ?? []).map((row) => row.session);
}

function projectRow(projectId: string, sessionId: string) {
  return (projectTreeRows.value.get(projectId) ?? []).find(
    (row) => row.session.session_id === sessionId,
  );
}

function projectDepth(projectId: string, session: ProjectSession): number {
  return projectRow(projectId, session.session_id)?.depth ?? 0;
}

function projectChildCount(
  projectId: string,
  session: ProjectSession,
): number {
  return projectRow(projectId, session.session_id)?.childCount ?? 0;
}

function projectExpanded(
  projectId: string,
  session: ProjectSession,
): boolean {
  return projectRow(projectId, session.session_id)?.expanded ?? false;
}

function projectIndentStyle(projectId: string, session: ProjectSession) {
  return sessionTreeIndentStyle(projectDepth(projectId, session));
}

function toggleProjectBranch(projectId: string, session: ProjectSession) {
  const sessionId = session.session_id;
  const forced =
    projectTreeState.value.get(projectId)?.autoExpanded.has(sessionId) ?? false;
  if (forced || filterCollapsedIds.value.has(sessionId)) {
    toggleFilterCollapsed(sessionId);
    return;
  }
  toggleParentExpanded(sessionId);
}

/** Descendants per project, so a folded child still reports its state. */
const projectDescendants = computed(() => {
  const byProject = new Map<string, Map<string, string[]>>();
  for (const [projectId, state] of projectTreeState.value) {
    byProject.set(projectId, sessionTreeDescendantIds(state.sessions));
  }
  return byProject;
});

function projectDescendantIds(projectId: string, sessionId: string) {
  return projectDescendants.value.get(projectId)?.get(sessionId) ?? [];
}

/** True while the row hides children: only then does it stand in for them. */
function projectFoldsChildren(
  projectId: string,
  session: ProjectSession,
): boolean {
  return (
    projectChildCount(projectId, session) > 0 &&
    !projectExpanded(projectId, session)
  );
}

function projectChoiceCount(
  projectId: string,
  session: ProjectSession,
): number {
  const own = choiceAttention.hasAttention(session.session_id) || fileApprovals.sessions.has(session.session_id) ? 1 : 0;
  if (!projectFoldsChildren(projectId, session)) return own;
  let count = own;
  for (const id of projectDescendantIds(projectId, session.session_id)) {
    if (choiceAttention.hasAttention(id) || fileApprovals.sessions.has(id)) count += 1;
  }
  return count;
}

function projectUnreadCount(
  projectId: string,
  session: ProjectSession,
): number {
  const own = sessionHasUnreadMarker(session.session_id) ? 1 : 0;
  if (!projectFoldsChildren(projectId, session)) return own;
  let count = own;
  for (const id of projectDescendantIds(projectId, session.session_id)) {
    if (sessionHasUnreadMarker(id)) count += 1;
  }
  return count;
}

function projectRunning(
  projectId: string,
  session: ProjectSession,
): boolean {
  if (sessionRunning(session.session_id)) return true;
  if (!projectFoldsChildren(projectId, session)) return false;
  return projectDescendantIds(projectId, session.session_id).some((id) =>
    sessionRunning(id),
  );
}

function sessionRunning(sessionId: string) {
  return props.isSessionRunning?.(sessionId) || false;
}

function sessionTitle(session: ProjectSession) {
  return session.display_name?.trim() || tm("conversation.newConversation");
}

/** Row click dispatcher: in selection mode a click toggles the checkbox
 * instead of opening the session. */
function handleSessionRowClick(sessionId: string) {
  if (props.selectionMode) {
    emit("toggleSessionChecked", sessionId);
    return;
  }
  emit("selectSession", sessionId);
}

async function handleDeleteProject(project: Project) {
  const message = tm("project.confirmDelete", { title: project.title });
  if (await askForConfirmation(message, confirmDialog)) {
    emit("deleteProject", project.project_id);
  }
}

function handleDeleteSession(projectId: string, session: ProjectSession) {
  emit("requestSessionDeletion", session.session_id, sessionTitle(session), projectId);
}

/** 2026-08-13 session drag: only clear the row highlight once the pointer
 * actually left the row — dragleave fires when moving between child
 * elements, which would flicker the highlight. */
function onProjectRowDragLeave(projectId: string, event: DragEvent) {
  const related = event.relatedTarget as Node | null;
  const el = event.currentTarget as HTMLElement | null;
  if (el && related && el.contains(related)) return;
  emit("dragLeaveProject", projectId);
}

/** 2026-08-13 session drag: set the dataTransfer here (Firefox refuses to
 * start a drag without setData) and bubble the session id + owning project
 * to Chat.vue so it can tell an in-project reorder from a flat-session move. */
function onProjectSessionDragStart(
  projectId: string,
  sessionId: string,
  event: DragEvent,
) {
  if (event.dataTransfer) {
    event.dataTransfer.setData("text/plain", sessionId);
    event.dataTransfer.effectAllowed = "move";
  }
  emit("dragSessionStart", sessionId, projectId);
}

/** 2026-08-14 session drag: whether the pointer is over the top half of the
 * hovered row (insert before it) rather than the bottom half (after). */
function insertBeforeRow(event: MouseEvent | DragEvent) {
  const el = event.currentTarget as HTMLElement | null;
  if (!el) return true;
  const rect = el.getBoundingClientRect();
  return event.clientY < rect.top + rect.height / 2;
}

/** 2026-08-14 session drag: project session rows are now drop targets too,
 * so sessions can join a project at a specific position without having to
 * reach the (possibly scrolled-out) project row. */
function onSessionRowDragOver(
  projectId: string,
  sessionId: string,
  event: DragEvent,
) {
  if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
  emit("dragOverSession", projectId, sessionId, insertBeforeRow(event));
}

function onSessionRowDragLeave(projectId: string, event: DragEvent) {
  const related = event.relatedTarget as Node | null;
  const el = event.currentTarget as HTMLElement | null;
  if (el && related && el.contains(related)) return;
  emit("dragLeaveSession", projectId);
}

function onSessionRowDrop(
  projectId: string,
  sessionId: string,
  event: DragEvent,
) {
  emit("dropOnSession", projectId, sessionId, insertBeforeRow(event));
}
</script>

<style scoped>
.project-list-shell {
  margin-top: 2px;
}

.sidebar-section-header {
  min-height: 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 10px 4px;
  color: var(--chat-section-label);
  font-size: 12px;
  font-weight: 500;
}

.section-action-btn,
.project-action-btn {
  color: var(--chat-muted);
}

.section-action-btn :deep(svg),
.project-action-btn :deep(svg),
.project-chevron {
  flex: 0 0 auto;
  stroke-width: 2;
}

.section-action-btn {
  width: 36px;
  height: 36px;
  min-width: 36px;
}

.section-action-btn:hover,
.project-action-btn:hover {
  color: rgb(var(--v-theme-on-surface));
}

/* 2026-10-04 (elecvoid243): square 26px hit boxes for the two session-row
   actions and the branch jump button beside them; the project row keeps its
   original three-button sizing. */
.project-session-actions .project-action-btn,
.project-session-action-btn {
  width: 26px;
  height: 26px;
  min-width: 26px;
  border-radius: 8px;
}

.project-list-wrap,
.project-session-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.project-row,
.project-session-row {
  width: 100%;
  min-height: 30px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 120px 4px 10px;
  position: relative;
  box-sizing: border-box;
  cursor: pointer;
  text-align: left;
}

/* 2026-08-13: project session rows gained an archive action (3 hover
   buttons), so they need more right padding than project rows.
   2026-09-15 (elecvoid243): project rows gained a quick-create action and
   now carry 3 buttons as well, so both share the same inset.
   2026-10-04 (elecvoid243): session rows dropped to two actions (rename +
   overflow = 56px plus a 6px edge inset), so their inset shrinks with it.
   2026-12-12: project rows also reserve room for the always-visible task
   board button and its badge. */
.project-session-row {
  padding-right: 62px;
}

.project-row:hover,
.project-row.active,
.project-session-row:hover,
.project-session-row.active {
  background: var(--chat-session-active-bg);
}

/* 2026-08-13 session drag: project row as a drop target for sessions. */
.project-row.drag-over {
  background: rgba(var(--v-theme-primary), 0.12);
  outline: 1.5px dashed rgba(var(--v-theme-primary), 0.6);
  outline-offset: -1px;
}

/* 2026-08-14 session drag: project session rows are drop targets too; the
   accent line marks the exact insertion point (before / after the row). */
.project-session-row.drag-over {
  background: rgba(var(--v-theme-primary), 0.12);
}

.project-session-row.drag-before::before,
.project-session-row.drag-after::after {
  content: "";
  position: absolute;
  left: 8px;
  right: 8px;
  height: 2px;
  border-radius: 1px;
  background: rgb(var(--v-theme-primary));
  pointer-events: none;
}

.project-session-row.drag-before::before {
  top: -1px;
}

.project-session-row.drag-after::after {
  bottom: -1px;
}

.project-emoji {
  width: 18px;
  flex: 0 0 18px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
}

.project-title-wrap {
  min-width: 0;
  flex: 1;
  display: inline-flex;
  align-items: center;
  gap: 3px;
}

.project-title,
.project-session-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
}

.project-title {
  flex: 0 1 auto;
}

.project-session-title {
  flex: 1;
}

.project-chevron {
  flex: 0 0 auto;
  color: var(--chat-muted);
}

.project-actions,
.project-session-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  opacity: 0;
  pointer-events: none;
  position: absolute;
  right: 0;
  top: 50%;
  transform: translateY(-50%);
  visibility: hidden;
}

/* 2026-12-12: the task board button stays visible for every project so its
   open-card badge can be read without hovering the row. */
.project-board-slot {
  position: absolute;
  right: 0;
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  align-items: center;
  z-index: 1;
}

.project-board-btn {
  position: relative;
}

.project-board-btn.has-todo {
  color: #f59e0b;
}

.project-board-btn.has-doing {
  color: rgb(var(--v-theme-primary));
}

.project-board-count {
  position: absolute;
  top: -3px;
  right: -4px;
  min-width: 15px;
  height: 15px;
  padding: 0 3px;
  border-radius: 8px;
  font-size: 10px;
  line-height: 15px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  text-align: center;
  color: #fff;
  pointer-events: none;
}

.project-board-btn.has-todo .project-board-count {
  background: #f59e0b;
}

.project-board-btn.has-doing .project-board-count {
  background: rgb(var(--v-theme-primary));
}

.project-row:hover .project-actions,
.project-row:focus-within .project-actions,
.project-session-row:hover .project-session-actions,
.project-session-row:focus-within .project-session-actions {
  opacity: 1;
  pointer-events: auto;
  visibility: visible;
}

/* 2026-10-04 (elecvoid243): session-row actions sit in from the row edge and
   breathe wider than the project row's three compact buttons. */
.project-session-actions {
  right: 6px;
  gap: 4px;
}

/* 2026-12-12: the always-visible task board button owns the row edge, so
   the hover actions shift left to make room for it. The hover cluster may
   overlap the tail of the project title, exactly as it did before the board
   button became permanent. */
.project-actions {
  right: 36px;
}
@media (hover: none) {
  .project-row .project-actions {opacity:1;pointer-events:auto;visibility:visible}
  /* Touch devices keep every action visible, so the title reserves their
     width as well. */
  .project-row {padding-right:140px}
}

.project-session-list {
  padding: 2px 0 4px 26px;
}

/* 2026-08-13: branch badge / jump-to-source on project session rows,
   mirroring the flat session list styles in Chat.vue. The 132px inset covers
   the branch cluster (66 + 62) and the hover actions (6 + 56) in front of it. */
.project-session-row.has-branch-meta {
  padding-right: 132px;
}

.project-session-branch-meta {
  position: absolute;
  right: 66px;
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  align-items: center;
  gap: 2px;
}

.project-session-branch-badge {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 16px;
  color: var(--chat-muted);
  cursor: pointer;
  white-space: nowrap;
}

.project-session-branch-badge:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgb(var(--v-theme-on-surface));
}

/* 2026-08-09 sidebar batch delete (elecvoid243): selection mode styles. */
.project-session-row.selection {
  padding-right: 10px;
}

.project-session-row.checked {
  background: var(--chat-session-active-bg);
}

/* 2026-09-01 (elecvoid243): ask_user_choice highlight for project session
   rows, mirroring the flat session list styles in Chat.vue. Declared after
   hover/active/checked so the amber tint wins when they coincide. */
.project-session-row.needs-choice {
  background: rgba(245, 158, 11, 0.14);
}

.project-session-choice-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #f59e0b;
  flex-shrink: 0;
  animation: project-session-choice-pulse 1.2s ease-in-out infinite;
}

/* 2026-12-09 "parents only" mode inside a project: the chevron owns the
   expand toggle, the row body keeps opening the session. */
.project-session-tree-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  flex-shrink: 0;
  padding: 0;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.45);
  cursor: pointer;
}

.project-session-tree-toggle:hover {
  color: rgba(var(--v-theme-on-surface), 0.85);
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.project-session-status-count {
  min-width: 14px;
  height: 14px;
  padding: 0 3px;
  border-radius: 7px;
  background: rgba(var(--v-theme-on-surface), 0.14);
  color: rgba(var(--v-theme-on-surface), 0.8);
  font-size: 10px;
  line-height: 14px;
  text-align: center;
  flex-shrink: 0;
}

.project-session-row.is-tree-child::before {
  content: "";
  position: absolute;
  left: 2px;
  top: 8px;
  bottom: 8px;
  width: 1px;
  background: rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 1px;
}

@keyframes project-session-choice-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

/* 2026-09-01 (elecvoid243): run-finished marker for project session rows,
   mirroring the flat session list in Chat.vue — steady green dot + faint
   tint, distinct from the pulsing amber pending-choice highlight. Since
   2026-09-14 it also covers sessions manually marked unread from the
   sidebar context menu. */
.project-session-row.has-finished-run {
  background: rgba(16, 185, 129, 0.1);
}

.project-session-finished-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #10b981;
  flex-shrink: 0;
}

/* 2026-09-18 (elecvoid243): persisted star marker for project session rows,
   mirroring the flat session list in Chat.vue (theme primary, filled, no
   fourth status colour). */
.project-session-star-badge {
  flex-shrink: 0;
  color: rgb(var(--v-theme-primary));
  fill: currentColor;
}

.project-session-select-checkbox {
  flex: 0 0 auto;
}

.project-session-select-checkbox :deep(.v-selection-control) {
  min-height: 24px;
}

/* 2026-08-09 (elecvoid243): smaller per-row checkboxes. */
.project-session-select-checkbox :deep(.v-selection-control__input) {
  width: 16px;
  height: 16px;
}

.project-session-select-checkbox :deep(.v-icon) {
  font-size: 16px;
}

.project-session-fade-enter-active {
  transition: opacity 0.1s ease-out;
}

.project-session-fade-leave-active {
  transition: opacity 0.08s ease-in;
}

.project-session-fade-enter-from,
.project-session-fade-leave-to {
  opacity: 0;
}

.project-session-progress {
  position: absolute;
  /* Shares the overflow-button slot (right 6px + 26px box) so the running
     spinner and the actions swap without moving. */
  right: 11px;
  top: 50%;
  transform: translateY(-50%);
  flex-shrink: 0;
  transition:
    opacity 0.14s ease,
    visibility 0.14s ease;
}

.project-session-row:hover .project-session-progress,
.project-session-row:focus-within .project-session-progress {
  opacity: 0;
  visibility: hidden;
}

.project-session-empty {
  padding: 5px 10px;
  color: var(--chat-muted);
  font-size: 13px;
}
</style>
