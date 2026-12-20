<template>
  <div
    ref="listRoot"
    class="chat-message-list"
    :class="[`variant-${variant}`, { 'is-dark': isDark }]"
  >
    <div class="messages-list">
      <div v-if="historyHasMore" class="history-load-more">
        <span v-if="historyError" class="history-load-error" role="alert">
          {{ tm("history.loadFailed") }}
        </span>
        <button
          type="button"
          class="history-load-more-btn"
          :class="{ 'is-error': Boolean(historyError) }"
          :disabled="historyLoadingOlder"
          @click="emit('loadOlder')"
        >
          <v-progress-circular
            v-if="historyLoadingOlder"
            indeterminate
            size="16"
            width="2"
          />
          <span v-else-if="historyError">{{ tm("history.retry") }}</span>
          <span v-else>{{ tm("history.loadOlder") }}</span>
        </button>
      </div>
      <MessageRow
        v-for="(msg, msgIndex) in messages"
        :key="msg.id || `${msgIndex}-${msg.created_at || ''}`"
        :message="msg"
        :index="msgIndex"
        v-slot="{
          comments,
          rowRefs,
          activity,
          collaborationCount,
          collaborationDefaultOpen,
          outcome,
          sourceLabel,
          remoteSource,
          boundSource,
        }"
      >
      <div
        v-show="
          !isCollapsedInherited(msgIndex) && !foldedRowIndexes.has(msgIndex)
        "
        class="message-row"
        :data-message-index="historyOffset + msgIndex"
        :data-message-id="msg.id"
        :class="[
          isUserMessage(msg) ? 'from-user' : 'from-bot',
          {
            'branch-divider-row': isBranchDivider(msg),
            'inherited-row': isInheritedMessage(msgIndex),
            'editing-row': isEditingMessage(msg),
          },
        ]"
      >
        <!-- 2026-10-08 (elecvoid243): LLM request injection trail. Fixed-width
             rail so the marker never shifts the message layout; it stays empty
             for turns without injections and hides on narrow screens.
             2026-10-17: the same rail hosts the turn-activity mark, so the
             waiting/streaming spinner needs no extra column either.
             2026-10-18: the injection marker moved into the bubble header. The
             rail now holds ONLY the activity mark, so the marker can never
             push the thinking ring onto the next line. -->
        <div
          v-if="!isUserMessage(msg) && !isBranchDivider(msg)"
          class="message-rail"
        >
          <GenerationIndicator :state="generationState(msg, msgIndex)" />
        </div>

        <div class="message-stack">
          <div v-if="isBranchDivider(msg)" class="branch-divider">
            <button
              type="button"
              class="branch-divider-toggle"
              @click="toggleBranchCollapsed"
            >
              <v-icon size="14">{{
                branchCollapsed ? "mdi-chevron-right" : "mdi-chevron-down"
              }}</v-icon>
              <span>{{
                tm("branch.inherited", {
                  count: branchDividerInfo(msg).inherited_count,
                })
              }}</span>
            </button>
          </div>
          <template v-else>
            <button
              v-if="remoteSource"
              type="button"
              class="agent-message-source"
              @click="remoteSource.open()"
            >
              <span class="agent-message-source-copy">
                <span class="agent-message-source-title">{{ remoteSource.name }} ↗</span>
                <span class="agent-message-source-meta">{{ sourceLabel }} · {{ tm("delivery.remote") }} · {{ remoteSource.connection }}</span>
              </span>
            </button>
            <div v-else-if="boundSource" class="agent-message-source">
              <span class="agent-message-source-meta">
                {{ sourceLabel }} · {{ tm("delivery.remote_unavailable") }}
              </span>
            </div>
            <div
              v-else-if="messageContent(msg).agent_source && (remoteHistory || messageContent(msg).agent_source?.remote)"
              class="agent-message-source"
            >
              <span class="agent-message-source-copy">
                <span class="agent-message-source-title">{{
                  messageContent(msg).agent_source!.display_name ||
                  messageContent(msg).agent_source!.session_id
                }}</span>
                <span class="agent-message-source-meta"
                  >{{ sourceLabel }} · {{ tm("delivery.remote") }} ·
                  {{
                    messageContent(msg).agent_source!.connection_name ||
                    messageContent(msg).agent_source!.login_name
                  }}
                  <span v-if="!messageContent(msg).agent_source!.message_id">
                    · {{ messageContent(msg).agent_source!.session_id }}
                  </span></span
                >
              </span>
            </div>
            <RouterLink
              v-else-if="messageContent(msg).agent_source"
              class="agent-message-source"
              :to="{
                name: 'ChatDetail',
                params: {
                  conversationId: messageContent(msg).agent_source!.session_id,
                },
              }"
              :aria-label="`${sourceLabel} · ${
                messageContent(msg).agent_source!.login_name ||
                messageContent(msg).agent_source!.account_id
              } · ${
                messageContent(msg).agent_source!.display_name?.trim() ||
                messageContent(msg).agent_source!.session_id
              }`"
              :title="`${sourceLabel} · ${
                messageContent(msg).agent_source!.login_name ||
                messageContent(msg).agent_source!.account_id
              } · ${
                messageContent(msg).agent_source!.display_name?.trim() ||
                messageContent(msg).agent_source!.session_id
              }`"
            >
              <span class="agent-message-source-icon" aria-hidden="true">
                <svg viewBox="0 0 24 24" fill="none" focusable="false">
                  <path
                    d="M7 8h10M7 12h6M5 3h14a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H9l-6 4V5a2 2 0 0 1 2-2Z"
                  />
                </svg>
              </span>
              <span class="agent-message-source-copy">
                <span class="agent-message-source-title">{{
                  messageContent(msg).agent_source!.display_name?.trim() ||
                  messageContent(msg).agent_source!.session_id
                }}</span>
                <span class="agent-message-source-meta">
                  <span>{{ sourceLabel }}</span>
                  <span aria-hidden="true">·</span>
                  <span class="agent-message-source-account">{{
                    messageContent(msg).agent_source!.login_name ||
                    messageContent(msg).agent_source!.account_id
                  }}</span>
                </span>
              </span>
              <svg
                class="agent-message-source-arrow"
                viewBox="0 0 24 24"
                fill="none"
                aria-hidden="true"
                focusable="false"
              >
                <path d="M7 17 17 7M7 7h10v10" />
              </svg>
            </RouterLink>
            <!-- 2026-10-08 (elecvoid243): the injection panel opens at the
                 message's head, above the reply, so a long reply never
                 separates the disclosure from the message it describes.
                 2026-10-18: the trigger is the bubble's top-right marker. -->
            <LlmRequestInjectionsPanel
              v-if="injectionTrailOpen(msg, msgIndex)"
              :items="injectionItems(msg)"
            />

            <div
              v-if="
                (!remoteHistory || remoteScope) &&
                isUserMessage(msg) &&
                userAttachmentParts(msg).length
              "
              class="sent-attachments"
              :class="{
                'images-only': hasImageOnlyAttachments(msg),
                'has-media': userAttachmentParts(msg).some(
                  (part) => ['record', 'audio', 'video'].includes(part.type),
                ),
              }"
            >
              <div class="sent-item"
                v-for="(part, attachmentIndex) in userAttachmentParts(msg)"
                :key="`attachment-${attachmentIndex}-${part.type}`"
              >
                <RemoteMessageResource
                  v-if="remoteHistory && remoteScope"
                  :scope="remoteScope"
                  :part="part"
                  :enabled="remoteReady === true"
                  sent
                  @preview="openImage($event)"
                />
                <MessageAttachment
                  v-else
                  :part="part"
                  :src="partUrl(part)"
                  sent
                  :busy="downloadingFiles.has(part.attachment_id || part.stored_filename || part.filename || '')"
                  @preview="openImage($event)"
                  @download="downloadPart(part)"
                />
                <details v-if="commentsFor(msg, part).length" class="image-comments">
                  <summary>
                    <v-icon size="15" color="primary">mdi-comment-text-outline</v-icon>
                    {{ tm('annotation.count', { count: commentsFor(msg, part).length }) }}
                    <v-icon size="15">mdi-chevron-down</v-icon>
                  </summary>
                  <div v-for="(text, i) in commentsFor(msg, part)" :key="i">
                    <b>{{ i + 1 }}</b><span>{{ text }}</span>
                  </div>
                </details>
              </div>
            </div>

            <div
              v-if="shouldShowMessageBubble(msg)"
              class="message-bubble"
              :class="{
                user: isUserMessage(msg),
                bot: !isUserMessage(msg),
                'has-injection':
                  !isUserMessage(msg) && injectionItems(msg).length > 0,
              }"
              @mouseup="handleMouseUp($event, msg)"
            >
              <div v-if="messageContent(msg).isLoading" class="loading-message">
                <!-- The rail is hidden below 560 px: keep the wait spinner
                     next to its label there so the phone layout still shows
                     that a reply is coming. -->
                <GenerationIndicator class="loading-marker" state="waiting" />
                <ThinkingIndicator>{{
                  tm("message.loading")
                }}</ThinkingIndicator>
              </div>

              <div v-else-if="outcome" class="session-outcome">
                <strong>{{ tm(`delivery.${outcome.processing_status}`) }}</strong>
                <span v-if="outcome.result_message_id && !remoteHistory && (!messageContent(msg).agent_source?.remote || remoteSource)">
                  · {{ tm("delivery.history", { id: outcome.result_message_id }) }}
                </span>
                <div>{{ tm("delivery.outcomeHint") }}</div>
              </div>

              <template v-else-if="isEditingMessage(msg)">
                <div class="inline-message-editor">
                  <textarea
                    :ref="setEditTextarea"
                    :value="editDraft"
                    class="inline-message-editor-input"
                    rows="2"
                    @input="handleEditInput"
                    @keydown.esc="emit('cancelEdit')"
                  ></textarea>
                  <div class="inline-message-editor-actions">
                    <v-btn
                      class="inline-message-editor-action"
                      size="small"
                      variant="text"
                      @click="emit('cancelEdit')"
                    >
                      {{ t("core.common.cancel") }}
                    </v-btn>
                    <v-btn
                      class="inline-message-editor-action"
                      size="small"
                      color="primary"
                      variant="tonal"
                      :loading="savingEdit"
                      @click="emit('saveEdit')"
                    >
                      {{ t("core.common.save") }}
                    </v-btn>
                  </div>
                </div>
              </template>

              <template v-else>
                <div
                  v-if="agentWorkLayout.splits.has(msgIndex) || activity.length"
                  class="agent-work-row"
                >
                  <button
                    v-if="agentWorkLayout.splits.has(msgIndex)"
                    class="agent-work-pill"
                    :class="{
                      'agent-work-pill--expanded': agentWorkExpanded(
                        msg,
                        msgIndex,
                      ),
                    }"
                    type="button"
                    :aria-expanded="agentWorkExpanded(msg, msgIndex)"
                    @click="toggleAgentWork(msg, msgIndex)"
                  >
                    <Check
                      class="agent-work-pill-icon"
                      :size="14"
                      :stroke-width="1.8"
                      aria-hidden="true"
                    />
                    <span class="agent-work-pill-label">
                      <template
                        v-for="(label, index) in agentWorkLabel(msg)"
                        :key="index"
                      >
                        <span v-if="index" class="agent-work-pill-duration">{{
                          agentDuration(messageContent(msg).agentStats)
                        }}</span
                        >{{ label }}
                      </template>
                    </span>
                    <ChevronDown
                      class="agent-work-pill-chevron"
                      :size="13"
                      :stroke-width="1.8"
                      aria-hidden="true"
                    />
                  </button>
                  <button
                    v-if="activity.length"
                    class="agent-work-pill agent-work-collab-pill"
                    :class="{
                      'agent-work-pill--expanded': collaborationExpanded(
                        msg,
                        msgIndex,
                        collaborationDefaultOpen,
                      ),
                    }"
                    type="button"
                    :aria-expanded="
                      collaborationExpanded(
                        msg,
                        msgIndex,
                        collaborationDefaultOpen,
                      )
                    "
                    @click="
                      toggleCollaboration(
                        msg,
                        msgIndex,
                        collaborationDefaultOpen,
                      )
                    "
                  >
                    <MessagesSquare
                      class="agent-work-pill-icon"
                      :size="14"
                      :stroke-width="1.8"
                      aria-hidden="true"
                    />
                    <span class="agent-work-pill-label">
                      {{
                        tm("delivery.collaborationCount", {
                          count: collaborationCount,
                        })
                      }}
                    </span>
                    <ChevronDown
                      class="agent-work-pill-chevron"
                      :size="13"
                      :stroke-width="1.8"
                      aria-hidden="true"
                    />
                  </button>
                </div>
                <div
                  v-if="agentWorkLayout.splits.has(msgIndex)"
                  class="agent-work-divider"
                  aria-hidden="true"
                ></div>
                <SessionActivity
                  v-if="activity.length"
                  :tools="activity"
                  rows-only
                  :open="
                    collaborationExpanded(
                      msg,
                      msgIndex,
                      collaborationDefaultOpen,
                    )
                  "
                  @toggle="
                    sessionDisclosure.set(
                      sessionTurnKey(msg, msgIndex),
                      $event,
                    )
                  "
                  :inert="remoteHistory"
                />
                <template
                  v-for="entry in visibleBlocks(msg, msgIndex)"
                  :key="`block-${entry.index}-${entry.block.kind}`"
                >
                  <ReasoningBlock
                    v-if="entry.block.kind === 'thinking'"
                    :message-id="msg.id"
                    :parts="entry.block.parts"
                    :is-dark="isDark"
                    :initial-expanded="false"
                    :is-streaming="isMessageStreaming(msg, msgIndex)"
                    :has-non-reasoning-content="entry.hasFollowingContent"
                    :open-in-sidebar="
                      variant === 'main' &&
                      (!remoteHistory || Boolean(remoteScope))
                    "
                    :inert="remoteHistory"
                    @open="
                      (openPayload) =>
                        emit('openReasoning', {
                          message: msg,
                          // Full-list index: the sidebar resolves the block
                          // it shows against the message's block list.
                          blockIndex: entry.index,
                          callId: openPayload?.callId,
                        })
                    "
                  />

                  <template v-else>
                    <template
                      v-for="(part, partIndex) in entry.block.parts"
                      :key="`${entry.index}-${partIndex}-${part.type}`"
                    >
                      <RemoteMessageResource
                        v-if="
                          remoteHistory &&
                          remoteScope &&
                          (([
                            'image',
                            'file',
                            'record',
                            'audio',
                            'video',
                          ].includes(part.type) &&
                            part.attachment_id) ||
                            validateInteractiveChoice(part))
                        "
                        :key="
                          JSON.stringify(remoteScope) + entry.index + partIndex
                        "
                        :scope="remoteScope"
                        :part="part"
                        :enabled="remoteReady === true"
                        :is-dark="isDark"
                        :is-ignored="isInteractiveChoiceIgnored(msg, msgIndex)"
                        @preview="openImage($event)"
                      />
                      <button
                        v-else-if="part.type === 'reply'"
                        class="reply-quote"
                        type="button"
                        @click="scrollToMessage(part.message_id)"
                      >
                        <v-icon size="15">mdi-reply</v-icon>
                        <span>{{
                          replyPreview(part.message_id, part.selected_text)
                        }}</span>
                      </button>

                      <!-- 2026-12-09: the user bubble renders markdown by default
                           and folds long messages; the renderer props mirror the
                           assistant bubble so both sides share one pipeline. Remote
                           transcripts stay plain text (sandboxed pipeline, no local
                           controls). -->
                      <UserPlainMessagePart
                        v-else-if="part.type === 'plain' && isUserMessage(msg)"
                        :text="part.text || ''"
                        :is-dark="isDark"
                        :custom-html-tags="customMarkdownTags"
                        :refs="rowRefs"
                        :remote="remoteHistory"
                      />

                      <div
                        v-else-if="
                          !remoteHistory && part.type === 'plain' && messageThreads(msg).length
                        "
                        class="threaded-message-content"
                      >
                        <ThreadedMarkdownMessagePart
                          :text="part.text || ''"
                          :threads="messageThreads(msg)"
                          :refs="rowRefs"
                          :is-dark="isDark"
                          :custom-html-tags="customMarkdownTags"
                          :is-streaming="isMessageStreaming(msg, msgIndex)"
                          @open-thread="emit('openThread', $event)"
                        />
                      </div>

                      <MarkdownMessagePart
                        v-else-if="part.type === 'plain'"
                        :content="part.text || ''"
                        :refs="rowRefs"
                        :is-dark="isDark"
                        :custom-html-tags="customMarkdownTags"
                        :is-streaming="isMessageStreaming(msg, msgIndex)"
                        :inert="remoteHistory"
                      />

                      <div
                        v-else-if="part.type === 'reasoning_loop'"
                        class="reasoning-loop-notice d-flex align-center ga-2 text-body-2 my-1"
                        :class="
                          part.status === 'failed' ? 'text-error' : 'text-warning'
                        "
                        :role="part.status === 'failed' ? 'alert' : 'status'"
                      >
                        <v-icon size="16" aria-hidden="true">
                          {{
                            part.status === "failed"
                              ? "mdi-alert-circle-outline"
                              : "mdi-refresh"
                          }}
                        </v-icon>
                        <span>{{
                          tm(
                            part.status === "failed"
                              ? "reasoningLoop.failed"
                              : "reasoningLoop.retry",
                            {
                              retry: Number(part.retry),
                              maxRetries: Number(part.max_retries),
                            },
                          )
                        }}</span>
                      </div>

                      <SubAgentRunBlock
                        v-else-if="
                          remoteHistory &&
                          part.type === 'subagent_run' &&
                          remoteScope
                        "
                        :part="part"
                        :is-dark="isDark"
                        :session-id="remoteScope.sessionId"
                      />
                      <MessageAttachment
                        v-else-if="!remoteHistory && isAttachmentPart(part)"
                        :part="part"
                        :src="partUrl(part)"
                        :busy="downloadingFiles.has(part.attachment_id || part.stored_filename || part.filename || '')"
                        @preview="openImage($event)"
                        @download="downloadPart(part)"
                      />

                      <div
                        v-else-if="part.type === 'tool_call'"
                        class="tool-call-block"
                      >
                        <template
                          v-for="tool in part.tool_calls || []"
                          :key="tool.id || tool.name"
                        >
                          <ToolCallItem
                            v-if="isIPythonToolCall(tool)"
                            :is-dark="isDark"
                          >
                            <template #label>
                              <v-icon size="16">mdi-code-json</v-icon>
                              <span>{{ tool.name || "python" }}</span>
                              <span class="tool-call-inline-status">
                                {{ toolCallStatusText(tool) }}
                              </span>
                            </template>
                            <template #details>
                              <IPythonToolBlock
                                :tool-call="normalizeToolCall(tool)"
                                :message-id="msg.id"
                                :is-dark="isDark"
                                :show-header="false"
                                :force-expanded="true"
                              />
                            </template>
                          </ToolCallItem>
                          <ToolCallCard
                            v-else
                            :tool-call="normalizeToolCall(tool)"
                            :message-id="msg.id"
                            :is-dark="isDark"
                            :is-active="isMessageStreaming(msg, msgIndex)"
                            :inert="remoteHistory"
                          />
                        </template>
                      </div>

                      <InteractiveChoiceBox
                        v-else-if="validateInteractiveChoice(part)"
                        :key="(part as InteractiveChoicePart).request_id"
                        :part="part as unknown as InteractiveChoicePart"
                        :umo="props.currentUmo"
                        :is-dark="isDark"
                        :is-ignored="isInteractiveChoiceIgnored(msg, msgIndex)"
                        @submit="onInteractiveChoiceSubmit"
                        @cancel="onInteractiveChoiceCancel"
                      />

                      <SubAgentRunBlock
                        v-else-if="!remoteHistory && part.type === 'subagent_run'"
                        :part="part"
                        :is-dark="isDark"
                        :session-id="sessionId"
                      />

                      <div v-else class="unknown-part">
                        {{ formatJson(part) }}
                      </div>
                    </template>
                  </template>
                </template>

                <template v-if="!remoteHistory && sessionId && messageContent(msg).type === 'bot'">
                  <FileApprovalCard
                    v-for="card in fileApprovals.forMessage(sessionId, msg.id, messageContent(msg).approvalRunId)"
                    :key="card.request_id"
                    :card="card"
                  />
                </template>
                <AssistantFileCommentsCard
                  v-if="comments.length"
                  :comments="comments"
                  :read-only="remoteHistory || messageContent(msg).fileChangeSourceUnavailable"
                />
                <FileChangeSummaryCard
                  v-if="messageContent(msg).fileChangeSummary?.length"
                  :files="messageContent(msg).fileChangeSummary || []"
                  :remote-scope="remoteScope"
                  :read-only="remoteHistory"
                  :session-id="remoteScope?.sessionId || sessionId"
                  :message-id="msg.id"
                  :run-id="messageContent(msg).fileChangeRunId"
                  :source-unavailable="
                    messageContent(msg).fileChangeSourceUnavailable
                  "
                  :is-dark="isDark"
                />
              </template>

              <!-- 2026-10-18 (elecvoid243): the injection marker now sits at
                   the top-right of the bubble instead of the activity rail.
                   Keeping it out of the rail means the generation mark always
                   owns the first line; the bubble reserves right padding for
                   this control so the first line never runs underneath it.
                   It is rendered last so the first content block keeps its
                   `:first-child` margin reset. -->
              <v-tooltip
                v-if="!isUserMessage(msg) && injectionItems(msg).length"
                location="top end"
                max-width="240"
              >
                <template #activator="{ props: injectionTipProps }">
                  <button
                    v-bind="injectionTipProps"
                    type="button"
                    class="injection-marker"
                    :class="{ 'is-open': injectionTrailOpen(msg, msgIndex) }"
                    :aria-expanded="injectionTrailOpen(msg, msgIndex)"
                    :aria-label="injectionTooltip(msg)"
                    @mouseup.stop
                    @click="toggleInjectionTrail(msg, msgIndex)"
                  >
                    <svg
                      class="injection-marker-icon"
                      viewBox="0 0 16 16"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.2"
                      stroke-linecap="round"
                      aria-hidden="true"
                    >
                      <rect
                        x="2.6"
                        y="3.4"
                        width="10.8"
                        height="9.2"
                        rx="2.2"
                      />
                      <path d="M8 6.4v3.2M6.4 8h3.2" />
                    </svg>
                  </button>
                </template>
                <span>{{ injectionTooltip(msg) }}</span>
              </v-tooltip>
            </div>

            <div v-if="showMessageMeta(msg, msgIndex)" class="message-meta">
              <button
                v-if="devSnapshotItems(msg).length"
                type="button"
                class="dev-mode-marker"
                :title="
                  tm('devMode.markerTooltip', {
                    count: devSnapshotItems(msg).length,
                  })
                "
                :aria-label="
                  tm('devMode.markerTooltip', {
                    count: devSnapshotItems(msg).length,
                  })
                "
                @click="emit('openDevSnapshots', msg)"
              >
                {{ tm("devMode.marker", { count: devSnapshotItems(msg).length }) }}
              </button>
              <span v-if="msg.created_at">{{
                formatTime(msg.created_at)
              }}</span>
              <v-btn
                v-if="canEditMessage(msg, msgIndex)"
                icon="mdi-pencil-outline"
                size="x-small"
                variant="text"
                @click="emit('openEdit', msg)"
              />
              <RegenerateMenu
                v-if="canRegenerateMessage(msg, msgIndex)"
                @retry="emit('regenerate', msg)"
                @retry-with-model="emit('regenerateWithModel', msg, $event)"
              />
              <v-btn
                v-if="canBranchMessage(msg, msgIndex)"
                icon="mdi-source-branch"
                size="x-small"
                variant="text"
                color="grey"
                @click="emit('branch', msg)"
              >
                <v-icon size="14">mdi-source-branch</v-icon>
                <v-tooltip activator="parent" location="top">{{
                  tm("branch.action")
                }}</v-tooltip>
              </v-btn>
              <v-btn
                v-if="enableCopy && !isUserMessage(msg)"
                icon="mdi-content-copy"
                size="x-small"
                variant="text"
                @click="copyMessage(msg)"
              />
              <v-menu
                v-if="messageContent(msg).agentStats"
                location="bottom"
                transition="none"
              >
                <template #activator="{ props: statsProps }">
                  <v-btn
                    v-bind="statsProps"
                    icon="mdi-information-outline"
                    size="x-small"
                    variant="text"
                  />
                </template>
                <v-card class="stats-card" elevation="4">
                  <div
                    v-if="cachedInputTokens(messageContent(msg).agentStats) > 0"
                    class="stats-row"
                  >
                    <span>{{ tm("stats.cachedTokens") }}</span>
                    <strong>{{
                      cachedInputTokens(messageContent(msg).agentStats)
                    }}</strong>
                  </div>
                  <div class="stats-row">
                    <span>{{ tm("stats.inputTokens") }}</span>
                    <strong>{{
                      inputTokens(messageContent(msg).agentStats)
                    }}</strong>
                  </div>
                  <div class="stats-row">
                    <span>{{ tm("stats.outputTokens") }}</span>
                    <strong>{{
                      outputTokens(messageContent(msg).agentStats)
                    }}</strong>
                  </div>
                  <div
                    v-if="agentTtft(messageContent(msg).agentStats)"
                    class="stats-row"
                  >
                    <span>{{ tm("stats.ttft") }}</span>
                    <strong>{{
                      agentTtft(messageContent(msg).agentStats)
                    }}</strong>
                  </div>
                  <div class="stats-row">
                    <span>{{ tm("stats.duration") }}</span>
                    <strong>{{
                      agentDuration(messageContent(msg).agentStats)
                    }}</strong>
                  </div>
                </v-card>
              </v-menu>
              <StyledMenu
                v-if="!remoteHistory && messageThreads(msg).length"
                location="bottom"
                transition="none"
                no-border
              >
                <template #activator="{ props: threadMenuProps }">
                  <button
                    v-bind="threadMenuProps"
                    class="message-thread-meta"
                    type="button"
                  >
                    <v-icon size="14">mdi-source-branch</v-icon>
                    <span>{{
                      threadCountLabel(messageThreads(msg).length)
                    }}</span>
                  </button>
                </template>
                <v-list-item
                  v-for="thread in messageThreads(msg)"
                  :key="thread.thread_id"
                  class="styled-menu-item thread-menu-item"
                  rounded="md"
                  @click="emit('openThread', thread)"
                >
                  <template #prepend>
                    <v-icon size="16">mdi-source-branch</v-icon>
                  </template>
                  <v-list-item-title class="thread-menu-title">
                    {{ threadPreview(thread) }}
                  </v-list-item-title>
                </v-list-item>
              </StyledMenu>
              <div
                v-if="rowRefs.used.length"
                class="message-meta-refs"
              >
                <ActionRef
                  :refs="rowRefs"
                  @open-refs="handleOpenRefs"
                />
              </div>
            </div>
          </template>
          <div
            v-if="showRunTimer && msgIndex === messages.length - 1"
            class="run-timer-row"
            role="status"
            aria-live="off"
          >
            <span class="run-timer-label">
              <span class="run-timer-label-text">{{
                tm("agentWork.running")
              }}</span>
              <span class="run-timer-ellipsis" aria-hidden="true">
                <svg
                  v-for="dot in 3"
                  :key="dot"
                  class="run-timer-ellipsis-dot"
                  viewBox="0 0 4 4"
                >
                  <circle cx="2" cy="2" r="2" />
                </svg>
              </span>
            </span>
            <span class="run-timer-duration">{{ runElapsedLabel }}</span>
          </div>
        </div>
      </div>
      </MessageRow>
    </div>

    <RefsSidebar
      v-if="manageRefsSidebar"
      v-model="refsSidebarOpen"
      :refs="selectedRefs" :inert="remoteHistory"
    />

    <v-overlay
      v-if="!remoteHistory || Boolean(remoteScope)"
      v-model="imagePreview.visible"
      class="image-preview-overlay"
      scrim="rgba(0, 0, 0, 0.86)"
      @click="closeImage"
    >
      <img
        :src="imagePreview.url"
        class="preview-image"
        alt="preview"
        @click.stop
      />
    </v-overlay>
  </div>
</template>

<script lang="ts">
// Module scope so switching sessions (and remounting the list) does not
// restart the live run clock; each session keeps its own start timestamp.
const runStartedAtBySession = new Map<string, number>();
</script>

<script setup lang="ts">
import {
  computed,
  defineComponent,
  inject,
  nextTick,
  provide,
  onBeforeUnmount,
  onMounted,
  reactive,
  ref,
  type PropType,
  type SlotsType,
  watch,
} from "vue";
import { RouterLink } from "vue-router";
import { Check, ChevronDown, MessagesSquare } from "@lucide/vue";
import axios from "axios";
import { fileApi } from "@/api/v1";
import RegenerateMenu, {
  type RegenerateModelSelection,
} from "@/components/chat/RegenerateMenu.vue";
import MessageAttachment from "./MessageAttachment.vue";
import GenerationIndicator from "@/components/chat/GenerationIndicator.vue";
import ThinkingIndicator from "@/components/chat/ThinkingIndicator.vue";
import ThreadedMarkdownMessagePart from "@/components/chat/ThreadedMarkdownMessagePart.vue";
import ReasoningBlock from "@/components/chat/message_list_comps/ReasoningBlock.vue";
import AssistantFileCommentsCard from "@/components/chat/message_list_comps/AssistantFileCommentsCard.vue";
import FileChangeSummaryCard from "@/components/chat/message_list_comps/FileChangeSummaryCard.vue";
import ToolCallCard from "@/components/chat/message_list_comps/ToolCallCard.vue";
import SessionActivity from "./message_list_comps/SessionActivity.vue";
import {
  deliveryUpdates,
  latestDeliveries,
  sessionDestinations,
  sessionTools,
  sessionTurn,
  sessionTurnNeedsAttention,
  type SessionDestination,
} from "./sessionActivity";
import SubAgentRunBlock from "@/components/chat/message_list_comps/SubAgentRunBlock.vue";
import ToolCallItem from "@/components/chat/message_list_comps/ToolCallItem.vue";
import IPythonToolBlock from "@/components/chat/message_list_comps/IPythonToolBlock.vue";
import RefsSidebar from "@/components/chat/message_list_comps/RefsSidebar.vue";
import ActionRef from "@/components/chat/message_list_comps/ActionRef.vue";
import MarkdownMessagePart from "@/components/chat/message_list_comps/MarkdownMessagePart.vue";
import { parseImageComments } from "@/utils/imageAnnotations";
import UserPlainMessagePart from "@/components/chat/message_list_comps/UserPlainMessagePart.vue";
import RemoteMessageResource from "./RemoteMessageResource.vue";
import type { RemoteResourceScope } from "@/api/remoteConnections";
import type { ChatSessionCompletion } from "@/api/generated/openapi-v1/types.gen";
import FileApprovalCard from "@/components/chat/message_list_comps/FileApprovalCard.vue";
import { useFileApprovalStore } from "@/stores/fileApproval";
import InteractiveChoiceBox from "@/components/chat/message_list_comps/InteractiveChoiceBox.vue";
import LlmRequestInjectionsPanel from "@/components/chat/LlmRequestInjectionsPanel.vue";
import {
  validateInteractiveChoice,
  isInteractiveChoicePayload,
  truncateInteractiveChoice,
  tryRecoverInteractiveChoiceFromPlainText,
  type InteractiveChoicePart,
} from "@/composables/parseInteractiveChoice";
import { useInteractiveChoiceStore } from "@/stores/interactiveChoice";
import { useInteractiveChoiceAttentionStore } from "@/stores/interactiveChoiceAttention";
import StyledMenu from "@/components/shared/StyledMenu.vue";
import {
  CHAT_MARKDOWN_CUSTOM_TAGS,
  registerChatMarkdownComponents,
} from "@/components/chat/chatMarkdownComponents";
import {
  displayParts as displayMessageParts,
  messageBlocks as buildMessageBlocks,
  splitAgentWork,
  type AgentWorkSplit,
  type MessageDisplayBlock,
} from "@/composables/useMessages";
import type {
  ChatContent,
  ChatRecord,
  ChatThread,
  ToolCall,
  MessagePart,
} from "@/composables/useMessages";
import { useI18n, useModuleI18n } from "@/i18n/composables";
import { copyToClipboard } from "@/utils/clipboard";
import { assistantFileComments, type AssistantFileComment } from "@/utils/assistantFileComments";

// Invoke the slot inside its own render effect so a streamed token only
// invalidates the row reading it. Keep the original DOM and template refs.
const MessageRow = defineComponent({
  name: "MessageRow",
  props: {
    message: { type: Object as PropType<ChatRecord>, required: true },
    index: { type: Number, required: true },
  },
  slots: Object as SlotsType<{
    default: {
      comments: AssistantFileComment[];
      activity: ToolCall[];
      collaborationCount: number;
      collaborationDefaultOpen: boolean;
      sourceLabel: string;
      remoteSource?: SessionDestination;
      boundSource: boolean;
      outcome?: ChatSessionCompletion | null;
      rowRefs: ReturnType<typeof normalizeRefs>;
    };
  }>,
  setup(row, { slots }) {
    const destinations = inject(sessionDestinations, null);
    const deliveries = inject(latestDeliveries, null);
    const comments = computed(() =>
      isUserMessage(row.message)
        ? []
        : assistantFileComments(messageParts(row.message)),
    );
    const rowRefs = computed(() => normalizeRefs(messageContent(row.message).refs));
    const activity = computed(() => {
      if (isUserMessage(row.message)) return [];
      const segments = agentWorkLayout.value.segments.get(row.message) ?? [row.message];
      return segments.flatMap((segment) => messageParts(segment).flatMap((part) =>
        part.type === "tool_call" && Array.isArray(part.tool_calls)
          ? part.tool_calls.filter((tool) => {
              if (!sessionTools.has(tool.name || "")) return false;
              if (tool.name === "list_chat_sessions" || tool.name === "read_chat_session") return false;
              return tool.name !== "wait_for_chat_message" ||
                (isMessageStreaming(row.message, row.index) && !tool.result &&
                  !tool.result_ref && !tool.finished_ts && tool.status !== "interrupted");
            })
          : [],
      ));
    });
    const sessionTurnData = computed(() =>
      sessionTurn(activity.value, deliveries?.value),
    );
    const collaborationCount = computed(
      () => sessionTurnData.value.groups.flat().length || activity.value.length,
    );
    const collaborationDefaultOpen = computed(() =>
      sessionTurnNeedsAttention(sessionTurnData.value),
    );
    // The slot has exactly one root, the original .message-row element.
    return () => {
      const content = messageContent(row.message);
      const source = content.agent_source;
      const remoteTarget = source?.remote && "target_id" in source &&
        typeof source.target_id === "string" && source.target_id.startsWith("remote:")
        ? source.target_id : "";
      const remoteSource = !props.remoteHistory && remoteTarget
        ? destinations?.value.get(remoteTarget) : undefined;
      const outcome = source?.kind === "completion" ? source.completion : null;
      const sourceLabel = outcome ? tm("delivery.system")
        : tm("message.agentSource") + (source?.message_id
          ? " · " + tm(content.delivery_mode === "queue" ? "delivery.silent" : "delivery.accepted")
          : "");
      return slots.default({
        comments: comments.value, rowRefs: rowRefs.value, activity: activity.value,
        collaborationCount: collaborationCount.value,
        collaborationDefaultOpen: collaborationDefaultOpen.value,
        sourceLabel, outcome, remoteSource, boundSource: Boolean(remoteTarget),
      })[0];
    };
  },
});

const props = withDefaults(
  defineProps<{
    messages: ChatRecord[];
    /** Remote transcript: render content without local resource capabilities. */
    remoteHistory?: boolean;
    remoteScope?: RemoteResourceScope;
    remoteReady?: boolean;
    isDark?: boolean;
    isStreaming?: boolean;
    streamingBotRecords?: ReadonlySet<ChatRecord>;
    variant?: "main" | "thread";
    enableEdit?: boolean;
    enableRegenerate?: boolean;
    enableBranch?: boolean;
    enableThreadSelection?: boolean;
    enableCopy?: boolean;
    manageRefsSidebar?: boolean;
    editingMessageId?: string | number | null;
    editDraft?: string;
    savingEdit?: boolean;
    /**
     * Current conversation unified_msg_origin. Optional — when supplied,
     * ChatMessageList will call `store.reconcile(umo)` on mount and whenever
     * the value changes, so a tab-switch picks up server-side pending
     * interactive choices without depending on a fresh SSE event.
     * Without it, choices are read-only history and never access session state.
     */
    currentUmo?: string;
    /**
     * Live webchat session id. Forwarded to SubAgentRunBlock so a running
     * subagent run offers a follow-up input; absent in transcript views.
     */
    sessionId?: string;
    /**
     * History windowing: whether older history exists and how many records
     * are still unloaded at the top (absolute index of the first row).
     */
    historyHasMore?: boolean;
    historyLoadingOlder?: boolean;
    /** Last "load older" failure; turns the button into an explicit retry. */
    historyError?: string | null;
    historyOffset?: number;
    /**
     * Absolute history index whose message must arrive with its agent-work
     * capsule opened. A message-search jump sets it because the matched text
     * often sits in the work trail the capsule hides (thinking / tool calls /
     * intermediate output), which leaves the user unable to tell which
     * message matched. Null = nothing to reveal.
     */
    revealWorkIndex?: number | null;
    /**
     * Keyword the reveal came from. When it matches the thinking text of the
     * revealed message, the reasoning sidebar is asked to open on that block
     * and land on the matched thought — the main list keeps reasoning out of
     * the message flow, so the text is otherwise unreadable.
     */
    revealWorkQuery?: string;
    /**
     * History row id of the revealed message. The id identifies the matched
     * record exactly, so a reveal that arrives while another session is still
     * on screen cannot latch onto a row of that session. Null falls back to
     * the absolute index.
     */
    revealWorkMessageId?: number | null;
  }>(),
  {
    isDark: false,
    isStreaming: false,
    variant: "main",
    enableEdit: false,
    enableRegenerate: false,
    enableBranch: false,
    enableThreadSelection: false,
    enableCopy: true,
    manageRefsSidebar: true,
    editingMessageId: null,
    editDraft: "",
    savingEdit: false,
    currentUmo: "",
    historyHasMore: false,
    historyLoadingOlder: false,
    historyError: null,
    historyOffset: 0,
    revealWorkIndex: null,
    revealWorkMessageId: null,
    revealWorkQuery: "",
  },
);

const emit = defineEmits<{
  "update:editDraft": [value: string];
  openEdit: [message: ChatRecord];
  cancelEdit: [];
  saveEdit: [];
  regenerate: [message: ChatRecord];
  regenerateWithModel: [
    message: ChatRecord,
    selection: RegenerateModelSelection,
  ];
  branch: [message: ChatRecord];
  /** Payload: the new collapsed state after the toggle, so the parent can
   * sync the scroll strip (inherited markers hidden while collapsed). */
  branchToggle: [collapsed: boolean];
  selectBotText: [event: MouseEvent, message: ChatRecord];
  openThread: [thread: ChatThread];
  openReasoning: [
    payload: {
      message: ChatRecord;
      blockIndex: number;
      callId?: string;
      /** Keyword to land on inside the sidebar's timeline (search reveal). */
      query?: string;
    },
  ];
  openRefs: [refs: unknown];
  openDevSnapshots: [message: ChatRecord];
  submitChoice: [
    requestId: string,
    payload: { choice_id: string; free_text: string },
  ];
  loadOlder: [];
}>();

registerChatMarkdownComponents();

const { t } = useI18n();
const { tm } = useModuleI18n("features/chat");
const customMarkdownTags = CHAT_MARKDOWN_CUSTOM_TAGS;
provide("remoteChatScope", computed(() => props.remoteScope));
provide("remoteChatReady", computed(() => props.remoteReady === true));
provide("openMessageImage", openImage);
const downloadingFiles = ref(new Set<string>());
const imagePreview = reactive({ visible: false, url: "" });
const refsSidebarOpen = ref(false);
watch(() => [props.remoteReady, props.remoteScope], () => {
  if (props.remoteHistory) {
    refsSidebarOpen.value = false;
    selectedRefs.value = null;
    closeImage();
  }
}, { deep: true });

const selectedRefs = ref<Record<string, unknown> | null>(null);
const listRoot = ref<HTMLElement | null>(null);

// ── Pinia store: blocking InteractiveChoice (Task 13/15) ────────────────
// Spec §5.2: store mirrors any `interactive_choice` parts surfaced into
// `props.messages` so a tab-switch / refresh keeps the choice box visible
// until the user actually submits. Submit is handled in-place (Task 15):
// parent no longer needs to receive a bubbled submit event — the store
// action does the actual POST to /api/chat/interactive-choice/{request_id}.
const fileApprovals = useFileApprovalStore();
const interactiveChoiceStore = useInteractiveChoiceStore();
// Clears the sidebar highlight once a pending choice is resolved locally.
const choiceAttention = useInteractiveChoiceAttentionStore();

// How many `interactive_choice` parts the last follow-up reconcile saw in
// `props.messages`. Reset on a session switch, where the new conversation's
// boxes have to be checked from scratch. See the messages watcher.
const reconciledChoiceCount = ref(0);

function isUserMessage(message: ChatRecord) {
  return messageContent(message).type === "user";
}

/**
 * Task 15 — submit handler now consumes the v1.0 (requestId, payload)
 * signature emitted by `InteractiveChoiceBox` (Task 14). The store action
 * removes the entry optimistically on success; failures keep the local
 * copy so the UI can be retried by the user.
 */
async function onInteractiveChoiceSubmit(
  requestId: string,
  payload: { choice_id: string; free_text: string },
): Promise<void> {
  if (!props.currentUmo) return;
  // Bug Y1 fix: carry the current UMO into the store so the
  // removeChoice() cleanup targets this session's bucket only.
  try {
    await interactiveChoiceStore.submitChoice(
      props.currentUmo,
      requestId,
      payload,
    );
    // Only on success — a failed submit keeps the choice pending, so
    // the sidebar highlight stays until it is retried or cancelled.
    choiceAttention.clearByUmo(props.currentUmo);
  } catch (e) {
    console.error("[interactiveChoice] submit failed:", e);
  }
}

/**
 * 2026-07-23: 用户点击右上角「取消」按钮的事件转交。store.cancelChoice()
 * 做乐观 markCancelled(立即把框切到「已取消」视觉)+ POST DELETE
 * 通知后端取消 awaiting Future。网络错误时 UI 仍保持「已取消」,
 * 后续 reconcile(umo) 会基于 backend pending 列表兜底重对账。
 */
async function onInteractiveChoiceCancel(requestId: string): Promise<void> {
  if (!props.currentUmo) return;
  try {
    await interactiveChoiceStore.cancelChoice(props.currentUmo, requestId);
  } catch (e) {
    console.error("[interactiveChoice] cancel failed:", e);
  } finally {
    // The cancel is optimistic — the local box already flipped to
    // "cancelled" even on network failure, so drop the highlight too.
    choiceAttention.clearByUmo(props.currentUmo);
  }
}

/**
 * One-time migration for OLD chat_service history: any plain-text
 * part whose text accidentally contains the pre-fix plugin wire
 * format JSON is replaced *in place* with a recovered
 * `interactive_choice` part.
 *
 * Why this is needed: the round-1 fix changed the plugin to emit
 * `type: "plain" + chain_type: "interactive_choice"` and added the
 * matching `BotMessageAccumulator._store_interactive_choice` branch.
 * Conversations started before *both* pieces are deployed still have
 * the JSON dumped into a plain-text part. A hard refresh would then
 * show JSON text *and* dump every box at the page tail via the
 * `injectOrphans` fallback.
 *
 * Idempotent — running it twice is a no-op. Safe to call on every
 * messages change (live messages from the upgraded chat_service
 * already contain proper `interactive_choice` parts, so this loop
 * short-circuits on the first non-plain check).
 *
 * Returns the number of parts recovered (for debug logging only).
 */
function migrateOldInteractiveChoiceText(records: ChatRecord[]): number {
  let count = 0;
  for (const m of records) {
    if (isUserMessage(m)) continue;
    const parts = m?.content?.message;
    if (!Array.isArray(parts)) continue;
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i] as { type?: string; text?: unknown };
      if (part && part.type === "plain" && typeof part.text === "string") {
        const recovered = tryRecoverInteractiveChoiceFromPlainText(
          part.text as string,
        );
        if (recovered) {
          (parts as unknown[])[i] = recovered;
          count += 1;
        }
      }
    }
  }
  return count;
}

/**
 * Mirror any `interactive_choice` parts present in `props.messages` into
 * the Pinia store. This is the "SSE → store" wiring for the chat-history
 * path: a part appearing in messages (whether from an initial load, from
 * `useMessages.ts` pushing a streamed part, or from a tab-switch back to a
 * session with a still-pending choice) becomes a keyed entry in
 * `activeChoices`, ensuring the box survives render passes.
 *
 * Defensive dedup by request_id avoids re-mirroring the same part on
 * every reactive update.
 */
function mirrorInteractiveChoiceParts(records: ChatRecord[]): void {
  if (!props.currentUmo) return;
  for (const message of records) {
    for (const part of messageParts(message)) {
      if (!isInteractiveChoicePayload(part)) continue;
      if (typeof part.request_id !== "string" || !part.request_id) continue;
      // 2026-10-04 (elecvoid243): a terminal box must not re-enter
      // activeChoices. Mirroring a resolved part persists it to
      // localStorage, and once the conversation outgrows the loaded
      // history window, injectOrphans can no longer find the part's own
      // record and appends the stale box to the LAST bot message — an
      // answered box resurfacing at the conversation tail.
      if (part.answer || part.resolved) continue;
      if (
        interactiveChoiceStore.getSubmissionState(
          props.currentUmo,
          part.request_id,
        ) ||
        interactiveChoiceStore.isCancelled(props.currentUmo, part.request_id) ||
        interactiveChoiceStore.isIgnored(props.currentUmo, part.request_id)
      )
        continue;
      // Bug Y1 fix: dedup against the per-UMO bucket, not a flat
      // global map, so a part belonging to another session cannot
      // block re-mirroring here.
      if (
        interactiveChoiceStore.activeChoices[props.currentUmo]?.[
          part.request_id
        ]
      )
        continue;
      interactiveChoiceStore.addChoice(
        props.currentUmo,
        truncateInteractiveChoice(part),
      );
    }
  }
}

onMounted(() => {
  // Spec §5.2: hydrate from localStorage so a hard refresh during a
  // pending choice does not lose the prompt.
  //
  // Bug Y1 / Y2 fix: hydrate is scoped to a single UMO so a refresh
  // on session B cannot drag in session A's pending boxes. Thread
  // transcripts have no live UMO and must leave the active store alone.
  if (props.remoteHistory) return;
  if (props.currentUmo) interactiveChoiceStore.hydrate(props.currentUmo);
  // Round-2 defensive migration: turn OLD plain-text wire-format
  // JSON (round-1 pre-fix) into proper `interactive_choice` parts
  // in place. Must run *before* `injectOrphans` so its
  // `alreadyAttached` check sees the recovered parts and skips
  // dumping them at the page tail.
  const recovered = migrateOldInteractiveChoiceText(props.messages);
  if (recovered > 0) {
    // eslint-disable-next-line no-console
    console.log(
      `[interactiveChoice] migrated ${recovered} old plain-text wire-format part(s) into interactive_choice`,
    );
  }
  if (!props.currentUmo) return;
  // Bug X1 / X2 fix: re-attach orphan store parts (those restored
  // from localStorage but absent from chat history) to the nearest
  // bot message so <InteractiveChoiceBox> has a render source after
  // a hard refresh. Must run *before* `mirrorInteractiveChoiceParts`
  // so the mirror's dedup check (`if (activeChoices[id]) continue`)
  // sees the injected parts and skips re-mirroring — preventing a
  // reactive-update loop.
  //
  // Bug Y1: scope the scan to the current UMO so injected orphan
  // parts come only from this session's bucket — not every session's.
  const injected = interactiveChoiceStore.injectOrphans(
    props.currentUmo,
    props.messages as unknown as Parameters<
      typeof interactiveChoiceStore.injectOrphans
    >[1],
  );
  if (injected > 0) {
    // eslint-disable-next-line no-console
    console.log(
      `[interactiveChoice] injected ${injected} orphan part(s) from store`,
    );
  }
  // Mirror whatever interactive_choice parts the parent already loaded.
  mirrorInteractiveChoiceParts(props.messages);
  // Refresh-safe ignored-set: scan messages so any choice box that
  // already had a later user message in history is marked ignored
  // now, even if hydrate came back empty (e.g. fresh tab).
  recomputeIgnored(props.messages);
  // Spec §5.2: reconcile against the backend's view of pending requests
  // for this conversation so a tab-switch catches up.
  if (props.currentUmo) {
    void interactiveChoiceStore.reconcile(props.currentUmo);
  }
});

// React to (a) new parts streamed in via the chat SSE pipeline and
// (b) conversation switches that change the current umo.
//
// Bug 3 fix: `recomputeIgnored` is no longer called here. Earlier
// runs reverse-walked `props.messages` on every SSE mutation to
// derive the "已忽略" set, but that algorithm is order-sensitive:
// when the user types a chat-input reply to Q1, the LLM's response
// may carry Q2 in the same bot record as the answer text, and the
// runtime walk would briefly mis-classify Q2 as ignored because
// its `hasUserAfter` reset was satisfied by the typed-input user
// message — not by any user activity that followed Q2. Driving
// "已忽略" from an explicit event in
// `useMessages.createLocalExchange` (the chat-input send path)
// replaces the derivation with a deterministic, race-free trigger.
// `recomputeIgnored` is still called once from `onMounted` below
// so a fresh tab back-fills ignored state from chat history.
// Streaming text mutates nested parts in place, so a deep watch on the whole
// message array re-scans every row on every token. Only structure (row ids)
// and interactive-choice state need this block; both are derived as cheap
// signatures that ignore plain-text deltas.
const structureRevision = computed(() =>
  props.messages.map((message) => String(message.id ?? "")).join("|"),
);
const choiceRevision = computed(() => {
  let signature = "";
  for (const message of props.messages) {
    for (const part of messageParts(message)) {
      if (!isInteractiveChoicePayload(part)) continue;
      signature += `${String(part.request_id ?? "")}:${part.answer ? 1 : 0}:${part.resolved ? 1 : 0}:${part.cancelled ? 1 : 0};`;
    }
  }
  return signature;
});

watch(
  [structureRevision, choiceRevision],
  ([structure, choice], [previousStructure, previousChoice]) => {
    if (props.remoteHistory) return;
    if (structure !== previousStructure) {
      // Round-2 defensive migration runs first so a freshly arrived
      // old-history batch (e.g. paginated load) is upgraded before
      // the store mirror sees it.
      migrateOldInteractiveChoiceText(props.messages);
    }
    if (structure === previousStructure && choice === previousChoice) return;
    mirrorInteractiveChoiceParts(props.messages);
    // 2026-09-29: history arrives after mount, so the reconcile in
    // `onMounted` usually ran against an empty list — the boxes it just
    // mirrored were never checked against the backend's pending list, and a
    // box the server no longer knows about (timed out, cancelled, or lost to
    // a restart) stayed clickable forever. Re-check whenever the number of
    // choice parts changes; the count keeps this off the per-chunk path of a
    // streaming run.
    if (props.currentUmo) {
      let choiceCount = 0;
      for (const message of props.messages) {
        for (const part of messageParts(message)) {
          if (isInteractiveChoicePayload(part)) choiceCount += 1;
        }
      }
      if (choiceCount !== reconciledChoiceCount.value) {
        reconciledChoiceCount.value = choiceCount;
        void interactiveChoiceStore.reconcile(props.currentUmo);
      }
    }
  },
);

watch(
  () => props.currentUmo,
  (nextUmo) => {
    if (!nextUmo) return;
    // New conversation: its boxes must be checked against the backend from
    // scratch, so forget how many the previous one had.
    reconciledChoiceCount.value = 0;
    // Bug Y1 fix: re-hydrate under the new UMO *first* so the store
    // drops the previous session's bucket, otherwise `reconcile`
    // would still leak the old parts into messages on the next
    // render. `hydrate` is the documented single entry point for
    // switching sessions.
    interactiveChoiceStore.hydrate(nextUmo);
    // Round-2: also migrate before orphan-injection on a UMO switch
    // so a tab-switch into an old session still recovers its parts.
    migrateOldInteractiveChoiceText(props.messages);
    const injected = interactiveChoiceStore.injectOrphans(
      nextUmo,
      props.messages as unknown as Parameters<
        typeof interactiveChoiceStore.injectOrphans
      >[1],
    );
    if (injected > 0) {
      // eslint-disable-next-line no-console
      console.log(
        `[interactiveChoice] umo-switch injected ${injected} orphan part(s)`,
      );
    }
    void interactiveChoiceStore.reconcile(nextUmo);
  },
);

/**
 * Check persisted choice state before falling back to history order.
 *
 * Args:
 *   message: Bot record containing the choice.
 *   messageIndex: Position in the displayed history.
 *
 * Returns:
 *   True if the store marked a choice ignored or a human replied later.
 */
function isInteractiveChoiceIgnored(
  message: ChatRecord,
  messageIndex: number,
): boolean {
  if (!props.currentUmo && !props.remoteHistory) return false;
  // 1) Persisted wins: if any interactive_choice request_id on this
  //    bot message was already marked "passed over by a user message"
  //    by a previous render pass, treat the whole box as ignored —
  //    even if history reload has not yet caught up to the user_msg
  //    that flipped it.
  const parts = messageParts(message);
  for (const part of parts) {
    if (
      isInteractiveChoicePayload(part) &&
      typeof part.request_id === "string" &&
      !props.remoteHistory && props.currentUmo &&
      interactiveChoiceStore.isIgnored(props.currentUmo, part.request_id)
    ) {
      return true;
    }
  }
  // 2) Fallback: any user message later in the messages array means
  //    this box is past tense — derived purely from in-memory state.
  return messageIndex < lastHumanIndex.value;
}

const lastHumanIndex = computed(() => {
  for (let i = props.messages.length - 1; i >= 0; i -= 1) {
    const row = props.messages[i];
    if (isUserMessage(row) && !messageContent(row).agent_source) return i;
  }
  return -1;
});

/**
 * Walk `messages` backwards and mark every interactive_choice
 * `request_id` that sits *before* a user message as ignored in the
 * store. Cheap (O(n) since the merge happens in a single pass), and
 * `markIgnored` is itself idempotent so it's safe to call on every
 * messages update.
 *
 * Called from `onMounted` and the messages watcher. The watcher
 * already invokes `mirrorInteractiveChoiceParts` so a new bot chunk
 * carrying an interactive_choice part gets this scan right behind
 * it.
 */
function recomputeIgnored(records: ChatRecord[]): void {
  if (!props.currentUmo) return;
  const toIgnore: string[] = [];
  let hasUserAfter = false;
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const m = records[i];
    if (isUserMessage(m) && !messageContent(m).agent_source) {
      hasUserAfter = true;
      continue;
    }
    if (!hasUserAfter) continue;
    for (const part of messageParts(m)) {
      if (
        isInteractiveChoicePayload(part) &&
        typeof part.request_id === "string" &&
        part.request_id
      ) {
        toIgnore.push(part.request_id);
      }
    }
  }
  if (toIgnore.length > 0) {
    interactiveChoiceStore.markIgnored(props.currentUmo, toIgnore);
  }
}

function messageContent(message: ChatRecord): ChatContent {
  return message.content || { type: "bot", message: [] };
}

function messageParts(message: ChatRecord): MessagePart[] {
  const parts = messageContent(message).message;
  if (Array.isArray(parts)) return parts;
  if (typeof parts === "string") return [{ type: "plain", text: parts }];
  return [];
}

function isAttachmentPart(part: MessagePart) {
  return ["image", "record", "audio", "video", "file"].includes(part.type);
}

function userAttachmentParts(message: ChatRecord) {
  if (!isUserMessage(message)) return [];
  return messageParts(message).filter(
    (part) => isAttachmentPart(part) && (!props.remoteHistory || Boolean(part.attachment_id)),
  );
}

function hasImageOnlyAttachments(message: ChatRecord) {
  const attachments = userAttachmentParts(message);
  return (
    attachments.length > 0 && attachments.every((part) => part.type === "image")
  );
}

function commentsFor(message: ChatRecord, part: MessagePart) {
  if (part.type !== "image") return [];
  const parts = messageParts(message);
  const images = parts.filter(p => p.type === "image");
  const index = images.indexOf(part) + 1;
  const plain = parts.find(p => p.type === "plain");
  const { groups } = parseImageComments(plain?.text || "");
  if (groups.some(group => group.image > images.length)) return [];
  return groups.find(group => group.image === index)?.comments || [];
}

function bubbleParts(message: ChatRecord) {
  const parts = messageParts(message);
  if (!isUserMessage(message))
    return props.remoteHistory ? parts : displayMessageParts(messageContent(message));
  if (props.remoteHistory && !props.remoteScope) return parts;
  const images = parts.filter(part => part.type === "image");
  return parts.flatMap(part => {
    if (isAttachmentPart(part) && (!props.remoteHistory || part.attachment_id)) return [];
    if (part.type !== "plain" || !images.length) return [part];
    const { body, groups } = parseImageComments(part.text || "");
    if (!groups.length || groups.some(group => group.image > images.length)) return [part];
    return body ? [{ ...part, text: body }] : [];
  });
}

function shouldShowMessageBubble(message: ChatRecord) {
  return (
    !isUserMessage(message) ||
    isEditingMessage(message) ||
    messageContent(message).isLoading ||
    bubbleParts(message).length > 0
  );
}

// Lists that only track session-level liveness use the last assistant row.
const lastNonUserIndex = computed(() => {
  for (let index = props.messages.length - 1; index >= 0; index -= 1) {
    if (!isUserMessage(props.messages[index])) return index;
  }
  return -1;
});

function isMessageStreaming(message: ChatRecord, messageIndex: number) {
  if (props.streamingBotRecords) {
    return props.streamingBotRecords.has(message);
  }
  if (props.remoteHistory) {
    return (
      props.isStreaming &&
      !isUserMessage(message) &&
      Boolean(message.isStreaming)
    );
  }
  return (
    props.isStreaming &&
    !isUserMessage(message) &&
    // An optimistic follow-up can sit after the assistant while its tool waits.
    messageIndex === lastNonUserIndex.value
  );
}

/**
 * Activity state of one assistant turn, consumed by the rail mark.
 *
 * Waiting is the pre-token gap (the row exists with only its loading line);
 * streaming is the live last row once text arrives. Everything else — history,
 * user rows, a finished turn — is idle, which renders the mark invisible while
 * keeping its rail slot.
 *
 * @param message: Row being rendered.
 * @param messageIndex: Index inside the loaded window.
 * @returns `waiting`, `streaming`, or `done`.
 */
function generationState(
  message: ChatRecord,
  messageIndex: number,
): "waiting" | "streaming" | "done" {
  if (isUserMessage(message)) return "done";
  if (messageContent(message).isLoading) return "waiting";
  return isMessageStreaming(message, messageIndex) ? "streaming" : "done";
}

const runStartedAt = ref<number | null>(null);
const runClockNow = ref(Date.now());
let runClockTimer: ReturnType<typeof setInterval> | null = null;

function stopRunClock() {
  if (runClockTimer !== null) {
    clearInterval(runClockTimer);
    runClockTimer = null;
  }
}

watch(
  () => [props.sessionId, props.isStreaming] as const,
  ([sessionId, streaming]) => {
    stopRunClock();
    if (!streaming) {
      if (sessionId) runStartedAtBySession.delete(sessionId);
      runStartedAt.value = null;
      return;
    }
    const now = Date.now();
    let startedAt = now;
    if (sessionId) {
      startedAt = runStartedAtBySession.get(sessionId) ?? now;
      runStartedAtBySession.set(sessionId, startedAt);
    }
    runStartedAt.value = startedAt;
    runClockNow.value = now;
    runClockTimer = setInterval(() => {
      runClockNow.value = Date.now();
    }, 100);
  },
  { immediate: true },
);

onBeforeUnmount(stopRunClock);

const showRunTimer = computed(
  () => props.isStreaming && props.messages.length > 0,
);

const runElapsedLabel = computed(() => {
  if (runStartedAt.value === null) return "";
  const seconds = Math.max(0, (runClockNow.value - runStartedAt.value) / 1000);
  return formatRunClock(seconds);
});

function formatRunClock(seconds: number) {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const restSeconds = Math.floor(seconds % 60);
  return `${minutes}m ${restSeconds}s`;
}

function isEditingMessage(message: ChatRecord) {
  return (
    props.editingMessageId != null &&
    message.id != null &&
    String(props.editingMessageId) === String(message.id)
  );
}

// 2026-11-07 (elecvoid243): the inline editor now behaves like the composer —
// its height follows the draft instead of a fixed `rows`. Only one message can
// be edited at a time, so one element handle is enough; a function ref keeps
// that handle unambiguous inside the v-for row.
const editTextarea = ref<HTMLTextAreaElement | null>(null);

function setEditTextarea(el: unknown) {
  editTextarea.value = (el as HTMLTextAreaElement | null) ?? null;
}

/**
 * Pin the textarea height to its content.
 *
 * The floor (default height showing a few lines) and the ceiling (a very long
 * draft scrolls instead of eating the viewport) live in CSS `min-height` /
 * `max-height`, so a viewport resize re-clamps the box without a JS listener.
 */
function resizeEditTextarea() {
  const el = editTextarea.value;
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${el.scrollHeight}px`;
}

function handleEditInput(event: Event) {
  emit("update:editDraft", (event.target as HTMLTextAreaElement).value);
  // Resize from the input itself instead of waiting for the parent to echo the
  // draft back: a keystroke must never render a clipped line for one frame.
  resizeEditTextarea();
}

watch(
  () => props.editingMessageId,
  (id) => {
    if (id == null) return;
    nextTick(() => {
      const el = editTextarea.value;
      if (!el) return;
      // preventScroll: the parent scrolls the row into view itself, and the
      // browser's focus scroll would fight that landing position.
      el.focus({ preventScroll: true });
      el.setSelectionRange(el.value.length, el.value.length);
      resizeEditTextarea();
    });
  },
);

watch(
  () => props.editDraft,
  () => nextTick(resizeEditTextarea),
);

function canEditMessage(message: ChatRecord, messageIndex: number) {
  return (
    props.enableEdit &&
    isUserMessage(message) &&
    !messageContent(message).agent_source &&
    messageIndex === lastSavedUserIndex.value &&
    message.id != null &&
    !String(message.id).startsWith("local-")
  );
}

const lastSavedUserIndex = computed(() => {
  for (let index = props.messages.length - 1; index >= 0; index -= 1) {
    const message = props.messages[index];
    if (
      isUserMessage(message) &&
      message.id != null &&
      !String(message.id).startsWith("local-")
    ) {
      return index;
    }
  }
  return -1;
});

const lastUserIsAgent = computed(() => {
  for (let i = props.messages.length - 1; i >= 0; i -= 1) {
    const row = props.messages[i];
    if (isUserMessage(row)) return Boolean(messageContent(row).agent_source);
  }
  return false;
});

function canRegenerateMessage(message: ChatRecord, messageIndex: number) {
  return (
    props.enableRegenerate &&
    messageIndex === props.messages.length - 1 &&
    !isUserMessage(message) &&
    !isMessageStreaming(message, messageIndex) &&
    Boolean(message.llm_checkpoint_id) &&
    !lastUserIsAgent.value
  );
}

function isBranchDivider(message: ChatRecord) {
  return messageContent(message).type === "branch_info";
}

function canBranchMessage(message: ChatRecord, messageIndex: number) {
  return (
    props.enableBranch &&
    !isUserMessage(message) &&
    !isBranchDivider(message) &&
    !messageContent(message).isLoading &&
    !isMessageStreaming(message, messageIndex) &&
    Boolean(message.llm_checkpoint_id) &&
    message.id != null &&
    !String(message.id).startsWith("local-")
  );
}

// Collapsible divider for history inherited from a branched session.
const branchCollapsed = ref(true);

function toggleBranchCollapsed() {
  // Keep the clicked divider stable by correcting its actual displacement,
  // excluding unrelated content changes elsewhere in the list.
  let scroller = listRoot.value?.parentElement ?? null;
  while (
    scroller &&
    !/(auto|scroll)/.test(getComputedStyle(scroller).overflowY)
  ) {
    scroller = scroller.parentElement;
  }
  const divider = listRoot.value?.querySelector<HTMLElement>(
    ".branch-divider-row",
  );
  const previousTop = divider?.getBoundingClientRect().top;
  branchCollapsed.value = !branchCollapsed.value;
  const scrollEl = scroller;
  if (scrollEl && divider && previousTop != null) {
    nextTick(() => {
      if (divider.isConnected) {
        const delta = divider.getBoundingClientRect().top - previousTop;
        if (Math.abs(delta) > 1) scrollEl.scrollTop += delta;
      }
    });
  }
  // Notify the parent so scroll markers can be recomputed against the new
  // row geometry and collapsed state (the toggle only changes v-show, not
  // `props.messages`).
  emit("branchToggle", branchCollapsed.value);
}

const branchDividerIndex = computed(() =>
  props.messages.findIndex((message) => isBranchDivider(message)),
);

function isInheritedMessage(messageIndex: number) {
  return (
    branchDividerIndex.value >= 0 && messageIndex < branchDividerIndex.value
  );
}

function isCollapsedInherited(messageIndex: number) {
  return branchCollapsed.value && isInheritedMessage(messageIndex);
}

function branchDividerInfo(message: ChatRecord) {
  const content = messageContent(message) as unknown as Record<string, unknown>;
  return {
    source_session_id: String(content.source_session_id || ""),
    source_message_id: Number(content.source_message_id || 0),
    inherited_count: Number(content.inherited_count || 0),
  };
}

function showMessageMeta(message: ChatRecord, messageIndex: number) {
  return (
    !messageContent(message).isLoading &&
    !isMessageStreaming(message, messageIndex)
  );
}

function renderBlocks(message: ChatRecord): MessageDisplayBlock[] {
  if (isUserMessage(message)) {
    const parts = bubbleParts(message);
    return parts.length ? [{ kind: "content", parts }] : [];
  }
  return buildMessageBlocks(messageContent(message));
}

// --- Agent work collapse -------------------------------------------------
// While the agent is still working (streaming, no final reply yet) every
// block renders live. Once the turn finishes, the work produced before the
// final reply (thinking / tool calls / intermediate outputs) collapses into
// a single "worked for ..." pill; the user can expand it again.

const expandedAgentWork = ref(new Set<string>());
const sessionDisclosure = reactive(new Map<string, boolean>());

function sessionTurnKey(message: ChatRecord, index: number) {
  return message.llm_checkpoint_id || agentWorkKey(message, index);
}

function collaborationExpanded(
  message: ChatRecord,
  index: number,
  defaultOpen: boolean,
): boolean {
  const stored = sessionDisclosure.get(sessionTurnKey(message, index));
  return stored ?? defaultOpen;
}

function toggleCollaboration(
  message: ChatRecord,
  index: number,
  defaultOpen: boolean,
): void {
  sessionDisclosure.set(
    sessionTurnKey(message, index),
    !collaborationExpanded(message, index, defaultOpen),
  );
}

watch(() => props.sessionId, () => sessionDisclosure.clear());

function agentWorkKey(message: ChatRecord, messageIndex: number) {
  return message.id != null ? String(message.id) : `idx-${messageIndex}`;
}

/**
 * Check whether this message still has a choice the user can answer.
 *
 * Args:
 *   message: Bot record being rendered.
 *   messageIndex: Position in the displayed history.
 *
 * Returns:
 *   True when collapsing would hide an unanswered choice.
 */
function hasPendingChoice(message: ChatRecord, messageIndex: number) {
  // Terminal boxes need no live render; the box itself decides with the same
  // three flags (see `InteractiveChoiceBox`'s state machine).
  if (
    props.remoteHistory &&
    messageParts(message).some(
      (part) =>
        isInteractiveChoicePayload(part) &&
        !part.answer &&
        !part.resolved &&
        !part.cancelled,
    )
  ) return true;
  if (!props.currentUmo || isInteractiveChoiceIgnored(message, messageIndex)) {
    return false;
  }
  for (const part of messageParts(message)) {
    if (!isInteractiveChoicePayload(part)) continue;
    const requestId =
      typeof part.request_id === "string" ? part.request_id : "";
    if (!requestId) continue;
    if (
      interactiveChoiceStore.getSubmissionState(props.currentUmo, requestId) ||
      interactiveChoiceStore.isCancelled(props.currentUmo, requestId)
    ) {
      continue;
    }
    return true;
  }
  return false;
}

function agentWorkExpanded(message: ChatRecord, messageIndex: number) {
  return expandedAgentWork.value.has(agentWorkKey(message, messageIndex));
}

// A checkpoint ties reply segments together across live output and history.
// Only a confirmed follow-up joins that checkpoint as a user row.
const agentWorkLayout = computed(() => {
  const rows = props.messages;
  const groups = new Map<string | number, number[]>();
  const emptyRows = new Set<number>();
  const splits = new Map<number, AgentWorkSplit>();
  const ownerByRow = new Map<number, number>();
  const segments = new Map<ChatRecord, ChatRecord[]>();
  let branchStart = 0;

  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    if (isBranchDivider(row)) {
      branchStart = index + 1;
      continue;
    }
    const content = messageContent(row);
    const user = isUserMessage(row);
    const checkpoint = user
      ? content.follow_up_checkpoint_id
      : row.llm_checkpoint_id;
    if (user && (!checkpoint || content.agent_source)) continue;
    if (
      !user &&
      !content.isLoading &&
      !isMessageStreaming(row, index) &&
      renderBlocks(row).length === 0 &&
      !messageParts(row).some(isInteractiveChoicePayload)
    ) {
      emptyRows.add(index);
      continue;
    }
    const key = checkpoint ? `${branchStart}:${checkpoint}` : index;
    const members = groups.get(key);
    if (members) members.push(index);
    else groups.set(key, [index]);
  }

  for (const members of groups.values()) {
    const botIndexes = members.filter((index) => !isUserMessage(rows[index]));
    const finalIndex = botIndexes[botIndexes.length - 1];
    // The visible owner can move to a new segment while a reply is streaming.
    if (botIndexes.length > 1) {
      for (const index of botIndexes) segments.set(rows[index], []);
      segments.set(rows[finalIndex], botIndexes.map((index) => rows[index]));
    }
    if (
      finalIndex === undefined ||
      botIndexes.some(
        (index) =>
          messageContent(rows[index]).isLoading ||
          isMessageStreaming(rows[index], index) ||
          hasPendingChoice(rows[index], index),
      )
    ) {
      continue;
    }
    const split = splitAgentWork(
      messageContent(rows[finalIndex]),
      members.length > 1,
    );
    if (!split) continue;
    splits.set(finalIndex, split);
    for (const index of members) ownerByRow.set(index, finalIndex);
  }
  return { emptyRows, splits, ownerByRow, segments };
});

provide(latestDeliveries, (props.variant === "main" && !props.remoteHistory && inject(latestDeliveries, null)) ||
  computed(() => deliveryUpdates(props.messages)));

const foldedRowIndexes = computed(() => {
  const { emptyRows, ownerByRow } = agentWorkLayout.value;
  const hidden = new Set(emptyRows);
  for (const [index, owner] of ownerByRow) {
    if (index !== owner && !agentWorkExpanded(props.messages[owner], owner)) {
      hidden.add(index);
    }
  }
  return hidden;
});

/**
 * One block as this list renders it, tagged with its index in the message's
 * full block list.
 *
 * The collapsed capsule renders a filtered list, so the position inside the
 * rendered list is NOT a block index — while `ReasoningBlock`'s `open` event
 * is resolved by index against the full list (Chat.vue's
 * `activeReasoningParts`). The two spaces are kept apart here instead of
 * silently opening a different block (or an empty panel, which is what a
 * mismatched index used to produce).
 */
interface RenderedBlock {
  block: MessageDisplayBlock;
  index: number;
  hasFollowingContent: boolean;
}

function visibleBlocks(
  message: ChatRecord,
  messageIndex: number,
): RenderedBlock[] {
  const split = agentWorkLayout.value.splits.get(messageIndex);
  const collapsed = split && !agentWorkExpanded(message, messageIndex);
  const blocks = collapsed ? split.finalBlocks : renderBlocks(message);
  const entries: RenderedBlock[] = [];
  let hasFollowingContent = false;
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    entries[i] = {
      block: blocks[i],
      index: collapsed ? split.finalBlockIndex : i,
      hasFollowingContent,
    };
    if (blocks[i].kind === "content") hasFollowingContent = true;
  }
  return entries;
}

function toggleAgentWork(message: ChatRecord, messageIndex: number) {
  const key = agentWorkKey(message, messageIndex);
  const next = new Set(expandedAgentWork.value);
  if (!next.delete(key)) {
    next.add(key);
  }
  expandedAgentWork.value = next;
}

// 2026-10-08 (elecvoid243): LLM request injection trail. One gutter marker
// per bot turn whose request carried plugin injections; the panel lists
// plugin / handler / field deltas. Mirrors the agent-work expansion above.
const expandedInjectionTrails = ref(new Set<string>());

function injectionTrailKey(message: ChatRecord, messageIndex: number) {
  return message.id != null ? String(message.id) : `idx-${messageIndex}`;
}

function injectionItems(message: ChatRecord) {
  return messageContent(message).llmRequestInjections?.items || [];
}

function devSnapshotItems(message: ChatRecord) {
  return messageContent(message).llmRequestSnapshots || [];
}

function injectionChangeCount(message: ChatRecord) {
  return injectionItems(message).reduce(
    (total, item) => total + (item.changes?.length || 0),
    0,
  );
}

function injectionTrailOpen(message: ChatRecord, messageIndex: number) {
  return expandedInjectionTrails.value.has(
    injectionTrailKey(message, messageIndex),
  );
}

function toggleInjectionTrail(message: ChatRecord, messageIndex: number) {
  const key = injectionTrailKey(message, messageIndex);
  const next = new Set(expandedInjectionTrails.value);
  if (!next.delete(key)) {
    next.add(key);
  }
  expandedInjectionTrails.value = next;
}

function injectionTooltip(message: ChatRecord) {
  return tm("llmRequestInjections.tooltip", {
    count: injectionChangeCount(message),
  });
}

// A search hit can sit inside the work trail the capsule hides, so a jump
// from the message-search dialog hands over the target's absolute history
// index and the id of the matched record. The row may still be missing when
// the request arrives (the jump pages older history first), so the reveal
// waits for it and is then adopted into expandedAgentWork — from that point
// the capsule is an ordinary expansion the user can collapse again. The
// parent clears the index once the landing is done, which re-arms the next
// jump, even to the same index.
const adoptedRevealKey = ref<string | null>(null);

watch(
  [
    () => props.revealWorkIndex,
    () => props.revealWorkMessageId,
    () => props.messages,
    () => props.historyOffset,
  ],
  () => {
    const target = props.revealWorkIndex;
    if (target == null) {
      adoptedRevealKey.value = null;
      return;
    }
    // The record id names the matched row exactly; the absolute index is only
    // the fallback for a jump that carries no id. Keying the adoption on the
    // id keeps a jump to the same index in another session from being taken
    // for the one already applied here.
    const wantedId = props.revealWorkMessageId;
    const revealKey = wantedId != null ? `id:${wantedId}` : `idx:${target}`;
    if (adoptedRevealKey.value === revealKey) return;
    const localIndex =
      wantedId != null
        ? props.messages.findIndex(
            (candidate) => String(candidate.id) === String(wantedId),
          )
        : target - props.historyOffset;
    if (localIndex < 0) return;
    const message = props.messages[localIndex];
    if (!message) return;
    adoptedRevealKey.value = revealKey;
    // History inherited from a branched session hides behind the collapsed
    // branch divider, so the matched row would not even be on screen.
    if (isCollapsedInherited(localIndex)) toggleBranchCollapsed();
    const ownerIndex =
      agentWorkLayout.value.ownerByRow.get(localIndex) ?? localIndex;
    const key = agentWorkKey(props.messages[ownerIndex], ownerIndex);
    if (!expandedAgentWork.value.has(key)) {
      const next = new Set(expandedAgentWork.value);
      next.add(key);
      expandedAgentWork.value = next;
    }
    // A hit inside the thinking text stays unreadable in the main list, which
    // renders reasoning only in the sidebar: hand that block over, with the
    // keyword for the sidebar to land on.
    const query = props.revealWorkQuery.trim();
    if (!query) return;
    const needle = query.toLowerCase();
    const blockIndex = renderBlocks(message).findIndex(
      (block) =>
        block.kind === "thinking" &&
        block.parts.some(
          (part) =>
            part.type === "think" &&
            String(part.think || "")
              .toLowerCase()
              .includes(needle),
        ),
    );
    if (blockIndex >= 0) {
      emit("openReasoning", { message, blockIndex, query });
    }
  },
  { immediate: true },
);

/**
 * Preserve translated word order while styling the duration separately.
 *
 * Args:
 *   message: Completed bot record containing optional duration statistics.
 *
 * Returns:
 *   Text fragments surrounding the duration slot, or the standalone label.
 */
function agentWorkLabel(message: ChatRecord) {
  const stats = messageContent(message).agentStats;
  const duration = stats ? agentDuration(stats) : "";
  return duration
    ? tm("agentWork.workedFor", { duration: "{duration}" }).split("{duration}")
    : [tm("agentWork.worked")];
}

function handleMouseUp(event: MouseEvent, message: ChatRecord) {
  if (props.enableThreadSelection && !isUserMessage(message)) {
    emit("selectBotText", event, message);
  }
}

function messageThreads(message: ChatRecord) {
  return message.threads || [];
}

function threadCountLabel(count: number) {
  return tm("thread.count", { count });
}

function threadPreview(thread: ChatThread) {
  return truncate(thread.selected_text || tm("thread.title"), 48);
}

function partUrl(part: MessagePart) {
  if (part.embedded_url) return part.embedded_url;
  if (part.embedded_file?.url) return part.embedded_file.url;
  if (part.attachment_id) {
    return fileApi.contentUrl(part.attachment_id);
  }
  const lookupFilename = part.stored_filename || part.filename;
  if (lookupFilename) {
    return fileApi.byNameUrl(lookupFilename);
  }
  return "";
}

function plainTextFromMessage(message: ChatRecord) {
  return messageParts(message)
    .filter((part) => part.type === "plain" && part.text)
    .map((part) => part.text)
    .join("\n");
}

// Lazily index histories with a quote missing its selected text.
// Preserve the first match even when numeric and string IDs overlap.
const replyTargets = computed(() => {
  const targets = new Map<string, ChatRecord>();
  for (const row of props.messages) {
    const id = String(row.id);
    if (!targets.has(id)) targets.set(id, row);
  }
  return targets;
});

function replyPreview(messageId?: string | number, fallback?: string) {
  if (fallback) return truncate(fallback, 80);
  const found = replyTargets.value.get(String(messageId));
  const text = found ? plainTextFromMessage(found) : "";
  return text ? truncate(text, 80) : tm("reply.replyTo");
}

function truncate(value: string, max: number) {
  return value.length > max ? `${value.slice(0, max)}...` : value;
}

function scrollToMessage(messageId?: string | number) {
  if (!messageId) return;
  const index = props.messages.findIndex(
    (message) => String(message.id) === String(messageId),
  );
  if (index < 0) return;
  nextTick(() => {
    listRoot.value
      ?.querySelectorAll(".message-row")
      [index]?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
}

function formatJson(value: unknown) {
  if (typeof value === "string") {
    const parsed = parseJsonSafe(value);
    if (parsed !== value) return JSON.stringify(parsed, null, 2);
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value ?? "");
  }
}

function parseJsonSafe(value: unknown) {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

const emptyRefs = { used: [] as Array<Record<string, unknown>> };

function normalizeRefs(refs: unknown) {
  if (!refs) return emptyRefs;
  const used = Array.isArray((refs as any)?.used)
    ? (refs as any).used
    : Array.isArray(refs)
    ? refs
    : [];
  return used.length ? { used: normalizeRefItems(used) } : emptyRefs;
}

function normalizeRefItems(items: unknown[]) {
  return items
    .map((item: any) => ({
      index: item?.index,
      title: item?.title || item?.url || tm("refs.title"),
      url: item?.url,
      snippet: item?.snippet,
      favicon: item?.favicon,
    }))
    .filter((item) => item.url);
}

function handleOpenRefs(refs: unknown) {
  if (!props.manageRefsSidebar) {
    emit("openRefs", refs);
    return;
  }
  selectedRefs.value =
    refs && typeof refs === "object" ? (refs as Record<string, unknown>) : null;
  refsSidebarOpen.value = true;
}

function normalizeToolCall(tool: Record<string, unknown>) {
  const normalized = { ...tool };
  normalized.args = normalized.args ?? normalized.arguments ?? {};
  normalized.ts = normalized.ts ?? Date.now() / 1000;
  if (normalized.result && typeof normalized.result === "object") {
    normalized.result = JSON.stringify(normalized.result, null, 2);
  }
  return normalized;
}

function isIPythonToolCall(tool: Record<string, unknown>) {
  const name = String(tool.name || "").toLowerCase();
  return name.includes("python") || name.includes("ipython");
}

function toolCallStatusText(tool: Record<string, unknown>) {
  if (tool.status === "interrupted") return tm("toolStatus.interrupted");
  if (tool.finished_ts) return tm("toolStatus.done");
  return tm("toolStatus.running");
}

async function copyMessage(message: ChatRecord) {
  const text = plainTextFromMessage(message);
  if (!text) return;
  await copyToClipboard(text);
}

async function downloadPart(part: MessagePart) {
  const key = part.attachment_id || part.stored_filename || part.filename || "";
  if (!key) return;
  downloadingFiles.value = new Set(downloadingFiles.value).add(key);
  try {
    const response = await axios.get(partUrl(part), { responseType: "blob" });
    const url = URL.createObjectURL(response.data);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = part.filename || "file";
    anchor.click();
    URL.revokeObjectURL(url);
  } finally {
    const next = new Set(downloadingFiles.value);
    next.delete(key);
    downloadingFiles.value = next;
  }
}

function openImage(url: string) {
  imagePreview.url = url;
  imagePreview.visible = true;
}

function closeImage() {
  imagePreview.visible = false;
  imagePreview.url = "";
}

function formatTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (number: number) => String(number).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(
    date.getSeconds(),
  )}`;
}

function inputTokens(stats: any) {
  const usage = stats?.token_usage || {};
  return usage.input_other || 0;
}

function outputTokens(stats: any) {
  return stats?.token_usage?.output || 0;
}

function cachedInputTokens(stats: any) {
  return stats?.token_usage?.input_cached || 0;
}

function agentDuration(stats: any) {
  const directDuration = readPositiveNumber(stats, [
    "duration",
    "total_duration",
  ]);
  if (directDuration !== null) return formatDuration(directDuration);

  const startTime = readPositiveNumber(stats, ["start_time"]);
  const endTime = readPositiveNumber(stats, ["end_time"]);
  if (startTime === null || endTime === null || endTime < startTime) return "-";
  return formatDuration(endTime - startTime);
}

function agentTtft(stats: any) {
  const ttft = readPositiveNumber(stats, [
    "time_to_first_token",
    "ttft",
    "first_token_latency",
  ]);
  if (ttft === null) return "";
  return formatDuration(ttft);
}

function readPositiveNumber(source: any, keys: string[]) {
  for (const key of keys) {
    const value = Number(source?.[key]);
    if (Number.isFinite(value) && value > 0) return value;
  }
  return null;
}

function formatDuration(seconds: number) {
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const restSeconds = Math.round(seconds % 60);
  return `${minutes}m ${restSeconds}s`;
}
</script>

<style scoped>
.chat-message-list {
  container: chat-messages / inline-size;
  --chat-border: rgba(var(--v-border-color), 0.16);
  --chat-muted: rgba(var(--v-theme-on-surface), 0.62);
  width: 100%;
  color: rgb(var(--v-theme-on-surface));
}

.chat-message-list.is-dark {
  --chat-border: rgba(255, 255, 255, 0.1);
}

.messages-list {
  display: flex;
  flex-direction: column;
  gap: 22px;
}

.message-row {
  display: flex;
  gap: 10px;
  max-width: 100%;
}

.message-row.from-user {
  justify-content: flex-end;
}

.message-row.branch-divider-row {
  justify-content: center;
}

.branch-divider-row .message-stack {
  flex: 1 1 auto;
  max-width: 100%;
  align-items: center;
}

.branch-divider {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  color: var(--chat-muted);
  font-size: 12px;
}

.branch-divider::before,
.branch-divider::after {
  content: "";
  flex: 1 1 0;
  height: 1px;
  background: var(--chat-border);
}

.branch-divider-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  color: inherit;
  cursor: pointer;
  white-space: nowrap;
}

.branch-divider-toggle:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.history-load-more {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 8px 0 4px;
}

.history-load-error {
  font-size: 12px;
  color: rgb(var(--v-theme-error));
}

.history-load-more-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 14px;
  border-radius: 999px;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.65);
  cursor: pointer;
  white-space: nowrap;
}

.history-load-more-btn.is-error {
  color: rgb(var(--v-theme-error));
  border: 1px solid rgba(var(--v-theme-error), 0.4);
}

.history-load-more-btn:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.history-load-more-btn:disabled {
  cursor: default;
}

.message-stack {
  display: flex;
  flex-direction: column;
  max-width: min(1000px, 95%);
}

.agent-message-source {
  display: inline-flex;
  align-items: center;
  align-self: flex-end;
  gap: 9px;
  max-inline-size: min(100%, 320px);
  min-inline-size: 0;
  padding: 7px 10px 7px 8px;
  margin-bottom: 6px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: 12px;
  background: rgba(var(--v-theme-primary), 0.035);
  color: rgba(var(--v-theme-on-surface), 0.88);
  text-decoration: none;
  transition:
    background-color 140ms ease,
    border-color 140ms ease;
}

.agent-message-source:hover {
  border-color: rgba(var(--v-theme-primary), 0.26);
  background: rgba(var(--v-theme-primary), 0.075);
  text-decoration: none;
}

.agent-message-source:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 3px;
}

.agent-message-source-icon {
  display: grid;
  place-items: center;
  flex: 0 0 28px;
  height: 28px;
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
}

.agent-message-source-icon svg,
.agent-message-source-arrow {
  width: 16px;
  height: 16px;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.agent-message-source-copy {
  min-width: 0;
}

.agent-message-source-title,
.agent-message-source-account {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.agent-message-source-title {
  display: block;
  font-size: 13px;
  font-weight: 500;
  line-height: 18px;
}

.agent-message-source-meta {
  display: flex;
  flex-wrap: wrap;
  overflow-wrap: anywhere;
  align-items: center;
  gap: 4px;
  color: var(--chat-muted);
  font-size: 11px;
  line-height: 15px;
}

.session-outcome {
  font-size: 13px;
  line-height: 1.6;
}

.agent-message-source-arrow {
  flex-shrink: 0;
  color: rgb(var(--v-theme-primary));
  transition: transform 140ms ease;
}

.agent-message-source:hover .agent-message-source-arrow {
  transform: translate(1px, -1px);
}

.from-bot .message-stack {
  flex: 1 1 0;
  min-width: 0;
  /* 2026-10-03 widen-bot-message (elecvoid243): bot stack cap follows
     --chat-content-max-width, now 960 px so longer assistant messages
     (code-heavy replies, table output) use more of the viewport without
     wrapping prematurely. Mobile media query still resets this to 100%
     below 760 px, so this only affects desktop/tablet. */
  max-width: 960px;
}

.from-user .message-stack {
  align-items: flex-end;
  max-width: 72%;
}

.sent-attachments {
  display: flex;
  max-width: 100%;
  gap: 10px;
  margin-bottom: 8px;
  padding: 2px 2px 4px;
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: thin;
}

.sent-attachments.has-media {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.sent-item { display: contents; }

.sent-item:has(.image-comments),
.sent-attachments:has(.image-comments) {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  overflow: visible;
  gap: 6px;
}

.image-comments {
  width: min(300px, 65vw);
  border: 1px solid rgba(var(--v-theme-on-surface), .15);
  border-radius: 12px;
  font-size: 13px;
  text-align: left;
  background: rgb(var(--v-theme-surface));
}
.image-comments summary,
.image-comments div {
  display: flex;
  gap: 8px;
  padding: 8px 12px;
}
.image-comments summary {
  align-items: center;
  cursor: pointer;
  font-weight: 500;
  list-style: none;
}
.image-comments summary::-webkit-details-marker { display: none; }
.image-comments summary .v-icon:last-child { margin-left: auto; }
.image-comments[open] summary .v-icon:last-child { transform: rotate(180deg); }
.image-comments div {
  border-top: 1px solid rgba(var(--v-theme-on-surface), .1);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.image-comments b {
  background: #2563eb;
  color: white;
  padding: 0 5px;
  min-width: 19px;
  height: 19px;
  border-radius: 12px;
  text-align: center;
}
.sent-attachments.images-only {
  max-width: min(420px, 100%);
}

.message-bubble {
  position: relative;
  border-radius: 8px;
  padding: 10px 14px;
  font-size: var(--chat-body-font-size, 0.9375rem);
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.message-bubble.user {
  color: var(--v-theme-primaryText);
  padding: 12px 18px;
  max-width: 100%;
  border-radius: 16px;
  background: rgba(var(--v-theme-primary), 0.16);
}

.message-bubble.bot {
  background: transparent;
  padding-left: 0;
}

/* 2026-10-18 (elecvoid243): reserve a gutter for the injection marker at the
   bubble head. It is part of the message, not the activity rail, so it must
   never overlap the first line; the extra right padding keeps the text clear.
   The rule is intentionally more specific than the narrow-container
   `padding-inline: 0` override below. */
.message-bubble.bot.has-injection {
  padding-right: 38px;
}

.plain-content {
  white-space: pre-wrap;
}

/* 2026-11-07 (elecvoid243): editing a message is rewriting the user's own
   words, so the editor borrows the composer's shape instead of the sent
   bubble's: it takes the full chat width and a lighter neutral surface. The
   user lane is deliberately overridden — 72 % of the column made a long draft
   unreadable, which is the whole point of editing it. */
.message-row.editing-row .message-stack {
  flex: 1 1 auto;
  width: 100%;
  max-width: 100%;
  align-items: stretch;
}

.message-row.editing-row .message-bubble.user {
  width: 100%;
  max-width: 100%;
  padding: 14px 16px 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: rgb(var(--v-theme-on-surface));
}

.inline-message-editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
}

.inline-message-editor-input {
  width: 100%;
  /* Default height is a few lines, not one: edit opens on readable text. The
     ceiling matches the composer so a long draft scrolls inside the card
     rather than pushing the conversation out of the viewport. */
  min-height: 96px;
  max-height: min(420px, 48vh);
  padding: 2px 2px 0;
  border: 0;
  outline: 0;
  /* resizeEditTextarea() owns the height; a drag handle would be overwritten
     by the next keystroke. */
  resize: none;
  overflow-y: auto;
  background: transparent;
  color: inherit;
  font: inherit;
  line-height: 1.65;
  white-space: pre-wrap;
}

.inline-message-editor-actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
  margin-top: 2px;
}

.inline-message-editor-action {
  min-height: 34px;
  padding: 0 14px;
  border-radius: 14px;
}

.chat-message-list :deep(.markdown-content p) {
  margin: 0.25rem 0;
}

.unknown-part {
  max-width: 100%;
  overflow-x: auto;
  border-radius: 8px;
  padding: 10px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  font-size: 13px;
  line-height: 1.5;
}

.reply-quote {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  border: 0;
  border-left: 3px solid rgb(var(--v-theme-primary));
  border-radius: 6px;
  padding: 7px 9px;
  margin-bottom: 8px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: inherit;
  cursor: pointer;
  text-align: left;
}

.tool-call-block {
  margin: 8px 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.message-bubble.bot
  > .tool-call-block:first-child
  :deep(.tool-call-card:first-child) {
  margin-top: 0;
}

.tool-call-inline-status {
  color: var(--chat-muted);
  font-size: 12px;
}

/* 2026-10-08 (elecvoid243): the rail is a fixed 20 px column so rows never
   shift. 2026-10-18: it now holds ONLY the turn-activity mark; the injection
   marker moved to the bubble head, so it can never push the thinking ring
   onto the next line. The top offset centres the 18 px mark in the bubble's
   first line: 10 px top padding + half of its 1.65 line-height − 9 px half
   the mark = 1 px + 0.825 × the chat body font size. It follows that font
   size setting rather than a fixed pixel offset. The first block's own top
   margin is zeroed below, so the waiting line, a reasoning header, and plain
   text all start at that same 10 px — one offset keeps the mark centred on
   any of them. */
.message-rail {
  flex: 0 0 20px;
  width: 20px;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding-top: calc(var(--chat-body-font-size, 0.9375rem) * 0.825 + 1px);
}

/* A block that opens the bubble needs no top margin: the bubble's 10 px
   padding already separates it from what came before. Dropping it also keeps
   the rail mark on the same optical line as the first line (see above) —
   with the 6 px reasoning margin in place that line would sit 6 px lower. */
.message-bubble :deep(.reasoning-block:first-child) {
  margin-top: 0;
}

/* 2026-10-18 (elecvoid243): the injection marker is a message-head action,
   not a rail item. It is absolutely positioned over the reserved right
   gutter so it never participates in vertical layout — the generation mark
   keeps the first line no matter how many injections a turn has. */
.injection-marker {
  position: absolute;
  top: 13px;
  right: 12px;
  z-index: 1;
  width: 20px;
  height: 20px;
  padding: 0;
  display: grid;
  place-items: center;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.22);
  border-radius: 6px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.55);
  cursor: pointer;
  transition:
    border-color 0.12s ease-out,
    color 0.12s ease-out,
    background 0.12s ease-out;
}

.injection-marker-icon {
  width: 11px;
  height: 11px;
}

.injection-marker:hover {
  border-color: rgba(var(--v-theme-on-surface), 0.34);
  color: rgba(var(--v-theme-on-surface), 0.82);
  background: rgba(var(--v-theme-on-surface), 0.07);
}

.injection-marker.is-open {
  background: rgb(var(--v-theme-on-surface));
  border-color: rgb(var(--v-theme-on-surface));
  color: rgb(var(--v-theme-surface));
}

.injection-marker:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.5);
  outline-offset: 1px;
}

/* Waiting row: the rail owns the orbit mark on desktop, so this inline copy is
   only the narrow-screen fallback (see the media query below). The compound
   selector outranks the indicator's own root rule, whose order in the bundle
   is not ours to rely on. */
.loading-message {
  display: flex;
  align-items: center;
  gap: 8px;
}

.loading-message .loading-marker {
  display: none;
  width: 15px;
  height: 15px;
  flex: 0 0 auto;
}

/* Read at the message's own size: the reasoning header ("思考了 N 次") inherits
   the bubble's font-size, while ThinkingIndicator carries a slightly smaller
   scale for the reasoning sidebar. Inheriting size and line-height here keeps
   "思考中..." identical to the streaming status line, and keeps the 26 px line
   box the rail offset above is aligned to. */
.loading-message :deep(.thinking-indicator) {
  font-size: inherit;
  line-height: inherit;
}

@media (max-width: 560px) {
  .message-rail {
    display: none;
  }

  /* Without the rail the wait spinner moves next to its label, so the phone
     layout still shows that a reply is on the way. */
  .loading-message .loading-marker {
    display: block;
  }
}

/* Live run timer: a quiet status line, not a floating chip. The label
   carries the turn heartbeat as a left-to-right shimmer across its own
   glyphs, so no extra dot competes with the reply.

   The row is a child of the message stack, directly after the reply,
   so the readout starts exactly on the body text column and follows
   the last paragraph without the 22 px gap between message rows. Its
   top margin is tuned to leave equal breathing room above and below.

   The readout rides the chat body font size, so it never reads as a
   different size than the reply. */
.run-timer-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  margin-top: -11px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  /* Same variable as the message body: the readout follows the
     adjustable chat text size instead of a fixed rem size. */
  font-size: var(--chat-body-font-size, 0.9375rem);
  font-weight: 500;
  line-height: 1.4;
  letter-spacing: 0.01em;
  font-variant-numeric: tabular-nums;
}

.run-timer-label {
  display: inline-flex;
  align-items: center;
  min-width: 0;
  /* Blend the active theme's primary toward the text colour, so the
     light palette gets a deeper blue and the dark palette a softer one
     instead of a bright, glaring accent. */
  color: rgb(var(--v-theme-primary));
  color: color-mix(
    in srgb,
    rgb(var(--v-theme-primary)) 75%,
    rgb(var(--v-theme-on-surface))
  );
  background-image: linear-gradient(
    90deg,
    currentColor 0%,
    currentColor 38%,
    rgb(var(--v-theme-primary)) 50%,
    currentColor 62%,
    currentColor 100%
  );
  background-repeat: no-repeat;
  background-position: 100% 0;
  background-size: 200% 100%;
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
  animation: run-timer-flow 1.8s linear infinite;
}

.run-timer-label-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Three standalone SVG icons share the label's 1.4 line box, so their
   centers align with the text instead of sitting on its baseline. */
.run-timer-ellipsis {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  gap: 0.214em;
  height: 1.4em;
  margin-left: 0.42em;
  -webkit-text-fill-color: currentColor;
}

.run-timer-ellipsis-dot {
  display: block;
  flex: 0 0 auto;
  width: 0.285em;
  height: 0.285em;
  overflow: visible;
  fill: currentColor;
  opacity: 0.18;
  transform: scale(0.78);
  transform-origin: 50% 50%;
  animation: run-timer-ellipsis-dot 1.2s ease-in-out infinite;
}

.run-timer-ellipsis-dot:nth-child(2) {
  animation-delay: 0.4s;
}

.run-timer-ellipsis-dot:nth-child(3) {
  animation-delay: 0.8s;
}

.run-timer-duration {
  flex: 0 0 auto;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.85);
}

@keyframes run-timer-flow {
  from {
    background-position: 100% 0;
  }
  to {
    background-position: 0% 0;
  }
}

@keyframes run-timer-ellipsis-dot {
  0%,
  100% {
    opacity: 0.18;
    transform: scale(0.78);
  }
  10%,
  29% {
    opacity: 1;
    transform: scale(1);
  }
  39%,
  100% {
    opacity: 0.18;
    transform: scale(0.78);
  }
}

@media (max-width: 760px) {
  .run-timer-row {
    margin-top: -10px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .run-timer-label {
    animation: none;
    background-image: none;
    -webkit-text-fill-color: currentColor;
  }

  .run-timer-ellipsis-dot {
    animation: none;
    opacity: 1;
    transform: none;
  }
}

/* The completed-work capsule is a status readout, not a chip. It borrows
   the composer's quiet anatomy — a 28 px row of 14 px tabular text with no
   border or fill at rest — so it reads as part of the reply instead of a
   floating control. Only hover / expanded paint a wash. The negative left
   inset cancels the horizontal padding so the checkmark starts on the same
   column as the body text. `font: inherit` matters: a bare <button> would
   otherwise fall back to the browser UI font and break the chat type; the
   0.875rem size below keeps the capsule one step under the reply it
   summarises instead of shouting over it. */
.agent-work-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
  margin: 0 0 9px -8px;
}

.agent-work-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  max-width: 100%;
  height: 28px;
  margin: 0;
  padding: 0 8px;
  border: 0;
  border-radius: 14px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.55);
  font: inherit;
  font-size: 0.875rem;
  font-weight: 500;
  line-height: 1;
  letter-spacing: 0.01em;
  cursor: pointer;
  user-select: none;
  text-align: left;
  transition:
    background 0.16s ease,
    color 0.16s ease;
}

.agent-work-pill:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.agent-work-pill:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.45);
  outline-offset: 1px;
}

/* Separate the work summary from the full message body. */
.agent-work-divider {
  width: 100%;
  height: 3px;
  margin: 0 0 10px;
  border-radius: 999px;
  background: linear-gradient(
    to right,
    rgba(var(--v-theme-primary), 0.65),
    rgba(var(--v-theme-primary), 0.12)
  );
}

.agent-work-pill-icon {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.48);
  transition: color 0.16s ease;
}

.agent-work-pill:hover .agent-work-pill-icon {
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.agent-work-pill-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.agent-work-pill-duration {
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.agent-work-pill-chevron {
  flex-shrink: 0;
  margin-left: 1px;
  /* Explicit colour, not opacity: the stroke follows currentColor, so a
     second opacity layer would compound with the label's 0.55 alpha and
     wash the chevron out. */
  color: rgba(var(--v-theme-on-surface), 0.5);
  transition:
    transform 0.18s ease,
    color 0.16s ease;
}

.agent-work-pill:hover .agent-work-pill-chevron {
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.agent-work-pill--expanded {
  background: rgba(var(--v-theme-on-surface), 0.05);
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.agent-work-pill--expanded:hover {
  background: rgba(var(--v-theme-on-surface), 0.07);
}

.agent-work-pill--expanded .agent-work-pill-chevron {
  transform: rotate(180deg);
}

@media (prefers-reduced-motion: reduce) {
  .agent-message-source,
  .agent-message-source-arrow,
  .agent-work-pill,
  .agent-work-pill-chevron {
    transition: none;
  }
}

.message-meta {
  display: flex;
  align-items: center;
  gap: 2px;
  min-height: 24px;
  color: var(--chat-muted);
  font-size: 12px;
}

.dev-mode-marker {
  display: inline-flex;
  align-items: center;
  height: 18px;
  margin-right: 4px;
  padding: 0 5px;
  border: 1px solid rgba(var(--v-theme-primary), 0.32);
  border-radius: 3px;
  background: transparent;
  color: rgba(var(--v-theme-primary), 0.9);
  font-family: var(--mono, ui-monospace, monospace);
  font-size: 9.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  cursor: pointer;
}

.dev-mode-marker:hover {
  border-color: rgba(var(--v-theme-primary), 0.6);
  background: rgba(var(--v-theme-primary), 0.08);
}

.dev-mode-marker:focus-visible {
  outline: 2px solid rgba(var(--v-theme-primary), 0.5);
  outline-offset: 1px;
}

.message-meta-refs {
  display: flex;
  align-items: center;
}

.from-bot .message-meta :deep(> .v-btn:first-child) {
  margin-inline-start: -6px;
}

.from-bot .message-time:not(:first-child) {
  margin-inline-start: 6px;
}

.message-thread-meta {
  min-height: 24px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  border-radius: 8px;
  padding: 0 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 12px;
  line-height: 24px;
  cursor: pointer;
}

.message-thread-meta:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.thread-menu-item {
  max-width: min(320px, 72vw);
}

.thread-menu-title {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.from-user .message-meta {
  justify-content: flex-end;
}

@media (hover: hover) and (pointer: fine) {
  .from-user .message-meta {
    opacity: 0;
    pointer-events: none;
  }

  .from-user:hover .message-meta,
  .from-user:focus-within .message-meta {
    opacity: 1;
    pointer-events: auto;
  }
}

.stats-card {
  min-width: 150px;
  padding: 8px 10px;
}

.stats-row {
  display: flex;
  justify-content: space-between;
  margin-bottom: 4px;
  padding: 2px 0;
  font-size: 13px;
  line-height: 1.35;
}

.stats-row span {
  color: var(--chat-muted);
}

.stats-row strong {
  font-size: 12px;
  font-weight: 600;
}

.threaded-message-content {
  color: inherit;
}

.image-preview-overlay {
  display: flex;
  align-items: center;
  justify-content: center;
}

.preview-image {
  max-width: min(92vw, 1200px);
  max-height: 90vh;
  object-fit: contain;
  cursor: zoom-out;
}

.variant-thread .messages-list {
  gap: 14px;
}

.variant-thread .message-stack {
  max-width: min(360px, 90%);
}

.variant-thread .from-user .message-stack {
  max-width: 92%;
}

.variant-thread .from-bot .message-stack {
  max-width: 100%;
}

.variant-thread .message-bubble {
  padding: 9px 12px;
  border-radius: 18px;
}

.variant-thread .message-bubble.user {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgb(var(--v-theme-on-surface));
  color: rgb(var(--v-theme-surface));
}

.variant-thread .message-bubble.bot {
  border: 0;
  background: transparent;
  padding-left: 12px;
}

@container chat-messages (max-width: 600px) {
  .message-bubble.bot {
    padding-inline: 0;
  }
}

@media (max-width: 760px) {
  .messages-list {
    gap: 18px;
  }

  .message-row.from-bot {
    flex-direction: column;
    gap: 2px;
  }

  .message-row.from-bot .message-stack {
    max-width: 100%;
  }

  .message-stack {
    max-width: 96%;
  }

  .from-user .message-stack {
    max-width: 96%;
  }

  .message-bubble {
    padding: 9px 12px;
  }

  .message-rail {
    padding-top: calc(var(--chat-body-font-size, 0.9375rem) * 0.825);
  }

  .message-bubble.user {
    padding: 10px 14px;
  }



  .video-part {
    max-height: 300px;
  }

  .variant-thread .messages-list {
    gap: 12px;
  }

  .variant-thread .message-stack,
  .variant-thread .from-bot .message-stack {
    max-width: 100%;
  }

  .variant-thread .from-user .message-stack {
    max-width: 96%;
  }

  .variant-thread .message-bubble.bot {
    padding-left: 0;
  }
}
</style>
