<template>
  <v-card variant="outlined" class="human-todo" :class="workspace ? 'human-workspace' : 'my-3'" data-testid="human-todo" :data-todo-id="todo.todo_id">
    <v-card-text>
      <div v-if="dynamic && todo.choice_spec?.title" class="text-overline">
        {{ todo.choice_spec.title }}
      </div>
      <header v-if="workspace" class="human-review-heading">
        <v-icon :icon="workspaceApproval ? 'mdi-text-box-check-outline' : 'mdi-comment-question'" color="primary" size="24" aria-hidden="true" />
        <div>
          <h3>{{ todo.task_name || todo.question }}</h3>
          <p v-if="todo.task_name">{{ todo.question }}</p>
        </div>
        <v-chip size="small" variant="tonal" :class="{ 'human-review-pending': todo.status === 'pending' }" :color="todo.status === 'approved' ? 'success' : undefined">
          {{ tm(`human.status.${todo.status}`) }}
        </v-chip>
      </header>
      <strong v-else>{{ todo.question }}</strong>
      <MarkdownView
        v-if="dynamic && todo.choice_spec?.extra_content"
        class="mt-3"
        :source="todo.choice_spec.extra_content"
      />
      <p
        v-if="!workspace && !restricted && (todo.run_name || todo.task_name)"
        class="text-body-2 mt-2"
        data-testid="human-origin"
      >
        {{ tm("human.run") }}: {{ todo.run_name }} · {{ tm("human.task") }}:
        {{ todo.task_name }}
      </p>
      <p v-if="!workspace" class="text-caption mt-2">
        {{ tm(`human.status.${todo.status}`) }}
      </p>
      <details v-if="!restricted" class="text-caption mt-2">
        <summary>{{ tm('workbench.identifiers') }}</summary>
        <p v-if="workspace && (todo.run_name || todo.task_name)" class="mt-2" data-testid="human-origin">
          {{ tm("human.run") }}: {{ todo.run_name }} · {{ tm("human.task") }}: {{ todo.task_name }}
        </p>
        <p class="human-content">{{ todo.root_run_id }} / {{ todo.task_run_id }}</p>
        <p class="human-content">{{ tm("human.requestId") }}: {{ todo.todo_id }}</p>
        <p v-if="todo.artifact_ref" class="human-content">{{ todo.artifact_ref.artifact_id }} · v{{ todo.artifact_ref.version }}</p>
      </details>
      <div class="text-caption mt-2" data-testid="human-deadline">
        <p>
          {{ tm("humanWait.deadline") }}:
          {{
            todo.deadline == null
              ? tm("humanWait.unlimited")
              : new Date(todo.deadline * 1000).toLocaleString()
          }}
        </p>
        <p>
          {{ tm("humanWait.action") }}:
          {{
            tm(
              todo.human_wait?.timeout_action === "use_recommendation"
                ? "humanWait.recommendation"
                : "humanWait.wait",
            )
          }}
        </p>
        <p v-if="todo.timeout_reason">
          {{ tm(`humanWait.${todo.timeout_reason}`) }}
        </p>
        <p v-if="todo.decision_source?.type">
          {{
            tm(
              todo.decision_source.type === "recommendation"
                ? "humanWait.decisionRecommendation"
                : "humanWait.decisionHuman",
            )
          }}
        </p>
      </div>
      <div
        v-if="todo.recommendation"
        class="human-recommendation mt-2"
        data-testid="human-recommendation"
      >
        <strong
          >{{
            tm(
              todo.kind === "approval"
                ? "human.recommendedAction"
                : "human.recommendation",
            )
          }}:
          {{
            todo.kind === "approval" && todo.recommendation.value === "approve"
              ? tm("human.approve")
              : todo.kind === "approval" &&
                todo.recommendation.value === "reject"
              ? tm("human.returnForRevision")
              : dynamic
              ? todo.choice_spec?.options?.find(
                  (option: any) => option.id === todo.recommendation.value,
                )?.label ?? todo.recommendation.value
              : todo.recommendation.value
          }}</strong
        >
        <p>{{ todo.recommendation.reason }}</p>
      </div>
      <p v-else-if="todo.recommendation_error" class="text-caption mt-2">
        {{ tm("human.recommendationMissing") }}
      </p>
      <p v-if="!restricted && todo.recommendation_ref" class="text-caption">
        {{ tm("human.recommendationSource") }}:
        {{ todo.recommendation_source_name }} ·
        {{ todo.recommendation_ref.artifact_id }} · v{{
          todo.recommendation_ref.version
        }}
        · {{ todo.recommendation_fields?.value }} /
        {{ todo.recommendation_fields?.reason }}
      </p>
      <p v-if="paused && todo.status === 'pending' && !cancelled" class="mt-2">
        {{ tm("human.canSavePaused") }}
      </p>
      <p v-if="paused && todo.status === 'answered'" class="mt-2">
        {{ tm("human.savedWaiting") }}
      </p>
      <v-alert
        v-if="error"
        type="error"
        variant="tonal"
        class="my-2"
        role="alert"
        >{{ error }}</v-alert
      >
      <template v-if="todo.artifact_ref">
        <p v-if="!workspaceApproval || todo.status !== 'pending' || cancelled" class="human-artifact-version mt-3">
          {{ tm("artifactReader.reviewVersion", { version: todo.artifact_ref.version }) }}
        </p>
        <v-btn
          v-if="!workspace || !preview"
          variant="text"
          :loading="reading"
          data-testid="human-preview"
          @click="readPreview"
          >{{ tm("human.preview") }}</v-btn
        >
        <WorkflowArtifactView
          v-if="preview"
          :content="preview.content"
          :files="preview.files"
          :sections="workspace"
          :can-download="todo.status === 'approved' && !restricted"
          @file="readFile"
        >
          <template #file-preview>
            <WorkflowArtifactFile
              v-if="workspace && fileBlob"
              :blob="fileBlob"
              :filename="fileName"
              content-test-id="human-file-content"
            />
          </template>
        </WorkflowArtifactView>
        <template v-if="todo.status === 'approved' && !restricted">
          <v-btn
            variant="tonal"
            :loading="exporting"
            data-testid="human-export"
            @click="exportVersion"
            >{{ tm("human.export") }} · v{{ todo.artifact_ref.version }}</v-btn
          >
        </template>
      </template>
      <template v-if="todo.status === 'pending' && !cancelled && !workspaceApproval">
        <template v-if="dynamic">
          <fieldset class="choice-list mt-4" :disabled="busy">
            <legend class="text-body-2">{{ tm("human.answer") }}</legend>
            <label
              v-for="option in todo.choice_spec?.options ?? []"
              :key="option.id"
              class="choice-option"
              :class="{ selected: answer === option.id }"
            >
              <input
                v-model="answer"
                type="radio"
                :value="option.id"
                :name="`choice-${todo.todo_id}`"
              />
              <span
                ><strong>{{ option.label }}</strong
                ><span v-if="option.description" class="choice-description">{{
                  option.description
                }}</span></span
              >
            </label>
            <label
              class="choice-option"
              :class="{ selected: answer === '__free_text__' }"
            >
              <input
                v-model="answer"
                type="radio"
                value="__free_text__"
                :name="`choice-${todo.todo_id}`"
              />
              <span>{{ tm("human.freeChoice") }}</span>
            </label>
          </fieldset>
          <v-textarea
            v-model="feedback"
            :maxlength="10000"
            :counter="10000"
            :label="
              tm(
                answer === '__free_text__'
                  ? 'human.freeChoice'
                  : 'human.optionalNote',
              )
            "
            :placeholder="todo.choice_spec?.input_placeholder"
            data-testid="human-choice-text"
          />
        </template>
        <template v-else-if="todo.kind === 'question'">
          <v-select
            v-if="todo.constraints.choices.length"
            v-model="answer"
            :items="todo.constraints.choices"
            :label="tm('human.answer')"
            data-testid="human-answer"
          />
          <v-textarea
            v-else
            v-model="answer"
            :maxlength="todo.constraints.max_length"
            :counter="todo.constraints.max_length"
            :label="tm('human.answer')"
            data-testid="human-answer"
          />
        </template>
        <v-textarea
          v-if="!dynamic"
          v-model="feedback"
          :label="
            tm(
              todo.kind === 'approval'
                ? 'human.reworkFeedback'
                : 'human.feedback',
            )
          "
          data-testid="human-feedback"
        />
        <div class="d-flex flex-wrap ga-2">
          <v-btn
            variant="tonal"
            :disabled="
              busy ||
              (dynamic
                ? !answer || (answer === '__free_text__' && !feedback.trim())
                : todo.kind === 'question'
                ? !answer.trim()
                : !preview)
            "
            class="human-submit"
            data-testid="human-submit"
            @click="submit(todo.kind === 'question' ? 'answer' : 'approve')"
            >{{
              tm(todo.kind === "question" ? "human.submit" : "human.approve")
            }}</v-btn
          >
          <v-btn
            v-if="!dynamic"
            variant="text"
            :disabled="
              busy || !feedback.trim() || (todo.kind === 'approval' && !preview)
            "
            data-testid="human-reject"
            @click="submit('reject')"
            >{{
              tm(
                todo.kind === "approval"
                  ? "human.returnForRevision"
                  : "human.reject",
              )
            }}</v-btn
          >
        </div>
      </template>
      <div
        v-if="dynamic && todo.response"
        class="human-content"
        data-testid="human-choice-response"
      >
        <strong>{{
          todo.response.choice_id === "__free_text__"
            ? tm("human.freeChoice")
            : todo.choice_spec?.options?.find(
                (option: any) => option.id === todo.response.choice_id,
              )?.label ?? todo.response.choice_id
        }}</strong>
        <p v-if="todo.response.free_text">{{ todo.response.free_text }}</p>
      </div>
      <p v-else-if="todo.response" class="human-content">{{
        todo.response.answer ?? todo.response.feedback ?? tm("human.approve")
      }}</p>
    </v-card-text>
    <footer v-if="workspaceApproval && todo.status === 'pending' && !cancelled" class="human-approval-bar">
      <div class="d-flex align-center ga-2">
        <v-icon icon="mdi-shield-check-outline" color="primary" />
        <strong>{{ tm("artifactReader.reviewVersion", { version: todo.artifact_ref.version }) }}</strong>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn variant="text" :disabled="busy || !preview" data-testid="human-reject" @click="decision = 'reject'">{{ tm("human.returnForRevision") }}</v-btn>
        <v-btn variant="flat" color="primary" :disabled="busy || !preview" data-testid="human-submit" @click="decision = 'approve'">
          {{ tm("artifactReader.approveVersion", { version: todo.artifact_ref.version }) }}
        </v-btn>
      </div>
    </footer>
    <v-dialog v-if="workspaceApproval" :model-value="!!decision" max-width="520" @update:model-value="!$event && (decision = null)">
      <v-card v-if="decision">
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{ tm(decision === "reject" ? "human.returnForRevision" : "human.approve") }}</v-card-title>
        <v-card-text>
          <p class="mb-3">{{ tm("artifactReader.reviewVersion", { version: todo.artifact_ref.version }) }} · {{ todo.question }}</p>
          <v-textarea
            v-model="feedback"
            :label="tm(decision === 'reject' ? 'human.reworkFeedback' : 'human.optionalNote')"
            :required="decision === 'reject'"
            data-testid="human-feedback"
          />
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="decision = null">{{ tm("v2.close") }}</v-btn>
          <v-btn
            variant="tonal"
            color="primary"
            :disabled="busy || (decision === 'reject' && !feedback.trim())"
            data-testid="human-confirm-decision"
            @click="submit(decision); decision = null"
          >{{ tm(decision === "reject" ? "human.returnForRevision" : "human.approve") }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog v-if="!workspace" v-model="previewingFile" max-width="900" scrollable>
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{
          tm("v2.previewFile")
        }}</v-card-title>
        <v-card-text>
          <WorkflowArtifactFile v-if="fileBlob" :blob="fileBlob" :filename="fileName" content-test-id="human-file-content" />
        </v-card-text>
        <v-card-actions
          ><v-btn variant="text" @click="previewingFile = false">{{
            tm("v2.close")
          }}</v-btn></v-card-actions
        >
      </v-card>
    </v-dialog>
  </v-card>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue";
import MarkdownView from "@/components/shared/MarkdownView.vue";
import WorkflowArtifactView from "./WorkflowArtifactView.vue";
import WorkflowArtifactFile from "./WorkflowArtifactFile.vue";
import { workflowAssetsApi } from "@/api/workflowAssets";
import type { HumanAnswerRequest } from "@/api/generated/openapi-v1";
import { useModuleI18n } from "@/i18n/composables";
import { extractApiError } from "@/utils/extractApiError";

const props = defineProps<{
  todo: any;
  paused: boolean;
  cancelled: boolean;
  busy: boolean;
  workspace?: boolean;
  active?: boolean;
  restricted?: boolean;
  previewLoader?: (todoId: string) => Promise<any>;
  fileLoader?: (todoId: string, fileId: string) => Promise<{ data: Blob }>;
}>();
const emit = defineEmits<{
  (event: "submit", todoId: string, payload: HumanAnswerRequest): void;
}>();
const { tm } = useModuleI18n("features/agent-teams");
const dynamic = computed(
  () =>
    props.todo.source_kind === "tool_call" && props.todo.kind === "question",
);
const workspaceApproval = computed(() => props.workspace && props.todo.kind === "approval" && !!props.todo.artifact_ref);
const answer = ref("");
const feedback = ref("");
const decision = ref<"approve" | "reject" | null>(null);
const preview = ref<any>(null);
const reading = ref(false);
const exporting = ref(false);
const error = ref("");
const previewingFile = ref(false);
const fileBlob = ref<Blob | null>(null);
const fileName = ref("");
const requests = new Map<string, string>();
let disposed = false;
let fileRead = 0;
let previewRead = 0;
watch(
  [
    () => props.todo.todo_id,
    () => props.todo.artifact_ref?.artifact_id,
    () => props.todo.artifact_ref?.version,
  ],
  () => {
    previewRead++;
    fileRead++;
    preview.value = null;
    fileBlob.value = null;
    previewingFile.value = false;
    decision.value = null;
    error.value = "";
    reading.value = false;
    feedback.value = "";
    answer.value = "";
  },
);
watch([() => props.active, () => props.todo.artifact_ref?.artifact_id, () => props.todo.artifact_ref?.version], () => {
  if (props.workspace && props.active && props.todo.artifact_ref && !preview.value) void readPreview();
}, { immediate: true });
watch([() => props.todo.status, () => props.cancelled], ([status, cancelled]) => {
  if (cancelled || status !== "pending") decision.value = null;
});
const urls: string[] = [];

function submit(action: HumanAnswerRequest["action"]) {
  if (props.busy || props.cancelled || props.todo.status !== "pending") return;
  if (props.todo.kind === "approval" && !preview.value) return;
  if (
    dynamic.value &&
    (action !== "answer" ||
      !answer.value ||
      (answer.value === "__free_text__" && !feedback.value.trim()))
  )
    return;
  const values: Omit<HumanAnswerRequest, "request_id"> = dynamic.value
    ? {
        action: "answer",
        choice_id: answer.value,
        free_text: feedback.value.trim() || null,
      }
    : {
        action,
        answer: action === "answer" ? answer.value.trim() : null,
        feedback: feedback.value.trim() || null,
        artifact_ref:
          props.todo.kind === "approval" ? props.todo.artifact_ref : null,
      };
  if (
    (action === "reject" && !values.feedback) ||
    (!dynamic.value && action === "answer" && !values.answer)
  )
    return;
  const key = JSON.stringify([props.todo.todo_id, values]);
  if (!requests.has(key))
    requests.set(
      key,
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`,
    );
  emit("submit", props.todo.todo_id, {
    request_id: requests.get(key)!,
    ...values,
  });
}

async function readPreview() {
  if (reading.value) return;
  reading.value = true;
  error.value = "";
  const read = ++previewRead;
  try {
    const artifact = props.previewLoader
      ? await props.previewLoader(props.todo.todo_id)
      : await workflowAssetsApi.artifact(
          props.todo.artifact_ref.artifact_id,
          props.todo.artifact_ref.version,
        );
    if (!disposed && read === previewRead) preview.value = artifact;
  } catch (err) {
    if (!disposed && read === previewRead)
      error.value = extractApiError(err, tm("errors.operationFailed")).message;
  } finally {
    if (read === previewRead) reading.value = false;
  }
}

async function exportVersion() {
  if (exporting.value) return;
  exporting.value = true;
  try {
    const artifact = await workflowAssetsApi.export(
      props.todo.artifact_ref.artifact_id,
      props.todo.artifact_ref.version,
    );
    if (disposed) return;
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(artifact, null, 2)], {
        type: "application/json",
      }),
    );
    urls.push(url);
    const link = document.createElement("a");
    link.href = url;
    link.download = `approved-${artifact.artifact_id}-v${artifact.version}.json`;
    link.click();
  } catch (err) {
    if (!disposed)
      error.value = extractApiError(err, tm("errors.operationFailed")).message;
  } finally {
    exporting.value = false;
  }
}

async function readFile(fileId: string, download: boolean) {
  const read = download ? null : ++fileRead;
  const artifact = props.todo.artifact_ref;
  const filename = preview.value?.files.find((file: any) => file.file_id === fileId)?.filename ?? fileId;
  try {
    const response = props.fileLoader
      ? await props.fileLoader(props.todo.todo_id, fileId)
      : await workflowAssetsApi.file(
          artifact.artifact_id,
          artifact.version,
          fileId,
          download,
        );
    if (disposed || (!download && read !== fileRead)) return;
    if (download) {
      const url = URL.createObjectURL(response.data);
      urls.push(url);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      link.click();
    } else {
      fileName.value = filename;
      fileBlob.value = response.data;
      previewingFile.value = !props.workspace;
    }
  } catch (err) {
    if (!disposed && (download || read === fileRead))
      error.value = extractApiError(err, tm("errors.operationFailed")).message;
  }
}

onUnmounted(() => {
  disposed = true;
  urls.forEach((url) => URL.revokeObjectURL(url));
});
</script>

<style scoped>
.choice-list {
  border: 0;
  padding: 0;
}
.choice-option {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  padding: 12px;
  margin: 8px 0;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  cursor: pointer;
}
.choice-option.selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.06);
}
.choice-option input {
  margin-top: 4px;
  accent-color: rgb(var(--v-theme-primary));
}
.choice-description {
  display: block;
  opacity: 0.75;
  margin-top: 3px;
}
.human-content {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 300px;
  overflow: auto;
  margin: 12px 0;
}

.human-todo { min-width: 0; border-color: var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity))); border-radius: var(--at-radius, 12px); background: var(--at-surface, rgb(var(--v-theme-surface))); color: var(--at-ink, rgb(var(--v-theme-on-surface))); }
.human-todo :deep(.v-card-text) { padding: 18px; overflow-wrap: anywhere; }
.human-workspace { overflow: visible; }
.human-workspace :deep(.v-card-text) { font-size: 0.94rem; line-height: 1.6; }
.human-review-heading { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: flex-start; margin-bottom: 12px; }
.human-review-heading > div { flex: 1 1 180px; min-width: 0; }
.human-review-heading h3 { font-size: 1.25rem; font-weight: 650; line-height: 1.4; }
.human-review-heading p { color: var(--at-muted, rgba(var(--v-theme-on-surface), 0.72)); margin-top: 2px; }
.human-review-pending { color: var(--at-ink, rgb(var(--v-theme-on-surface))); background: rgba(var(--v-theme-warning), 0.16); }
.human-workspace .artifact-reader { margin-top: 12px; }
.human-artifact-version { color: var(--at-muted, rgba(var(--v-theme-on-surface), 0.72)); font-size: 0.86rem; }
.human-approval-bar {
  position: sticky;
  bottom: 0;
  z-index: 1;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 16px;
  border-top: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity)));
  border-radius: 0 0 var(--at-radius, 12px) var(--at-radius, 12px);
  background: var(--at-surface, rgb(var(--v-theme-surface)));
}
.human-recommendation { padding: 12px; border: 1px solid var(--at-line, rgba(var(--v-border-color), var(--v-border-opacity))); border-radius: 8px; background: var(--at-accent-soft, rgba(var(--v-theme-primary), .06)); }
.human-recommendation strong { color: var(--at-accent, #287fad); }
.human-recommendation p { margin-top: 5px; }
.choice-option.selected { border-color: var(--at-accent, #287fad); background: var(--at-accent-soft, rgba(var(--v-theme-primary), .06)); }
.choice-option input { accent-color: var(--at-accent, #287fad); }
.human-submit { background: var(--at-accent, #287fad); color: var(--at-surface, white); }
.human-todo :deep(.v-btn) { max-width: 100%; min-height: 40px; height: auto; }
.human-todo :deep(.v-btn__content) { white-space: normal; overflow-wrap: anywhere; }
.human-todo summary { cursor: pointer; }
.human-todo summary:focus-visible, .choice-option:focus-within { outline: 2px solid var(--at-accent, #287fad); outline-offset: 2px; }

</style>
