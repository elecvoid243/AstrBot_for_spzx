from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class OpenModel(BaseModel):
    model_config = ConfigDict(extra="allow")


# 2026-12-09: the ChatUI sidebar marks a session with one of these colors.
# The dashboard frontend owns the same palette and only ever sends one of
# these hex values, so the API rejects anything else instead of storing an
# arbitrary CSS color.
SESSION_STAR_COLORS: tuple[str, ...] = (
    "#ef5350",
    "#ff7043",
    "#f9a825",
    "#66bb6a",
    "#26a69a",
    "#42a5f5",
    "#ab47bc",
    "#212121",
)


class BrowserControlSessionRequest(BaseModel):
    """Bind a short-lived browser control connection to an owned chat."""

    model_config = ConfigDict(extra="forbid", strict=True)
    chat_id: str = Field(min_length=1, max_length=256)
    generation: str = Field(min_length=1, max_length=128)
    browser_session_id: str = Field(min_length=1, max_length=128)


class BrowserControlSessionResponse(BaseModel):
    ticket: str
    expires_in: int
    websocket_path: str


class BrowserControlTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tab_id: str = Field(min_length=1, max_length=128)
    document_id: str = Field(min_length=1, max_length=128)
    viewport_width: float = Field(gt=0, le=32768, allow_inf_nan=False)
    viewport_height: float = Field(gt=0, le=32768, allow_inf_nan=False)
    scroll_x: float = Field(allow_inf_nan=False)
    scroll_y: float = Field(allow_inf_nan=False)
    position_revision: int | None = Field(default=None, ge=0)


class BrowserControlCommand(BaseModel):
    """Closed input vocabulary; browser targets can only be validated, not chosen."""

    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal[
        "click",
        "pointer",
        "wheel",
        "key",
        "text",
        "reset_keys",
        "heartbeat",
        "release",
        "resize",
    ]
    control_epoch: int = Field(ge=1)
    width: int | None = Field(default=None, ge=320, le=2560)
    height: int | None = Field(default=None, ge=240, le=1600)
    device_scale_factor: float | None = Field(
        default=None, ge=1, le=2, allow_inf_nan=False
    )
    input_id: int | None = Field(default=None, ge=1)
    x: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    y: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    click_count: Literal[1, 2] = 1
    delta_x: float | None = Field(default=None, ge=-2048, le=2048, allow_inf_nan=False)
    delta_y: float | None = Field(default=None, ge=-2048, le=2048, allow_inf_nan=False)
    target: BrowserControlTarget | None = None
    code: str | None = Field(default=None, max_length=32)
    key: str | None = Field(default=None, max_length=32)
    phase: Literal["down", "move", "up", "cancel"] | None = None
    modifiers: int = Field(default=0, ge=0, le=15)
    repeat: bool = False
    text: str | None = Field(default=None, min_length=1, max_length=2048)
    source: Literal["typing", "composition", "paste"] | None = None


class ConfigProfileCreateRequest(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None


class ConfigContentRequest(OpenModel):
    pass


class RenameRequest(BaseModel):
    name: str | None = None


class EnabledPatch(BaseModel):
    enabled: bool


class ApiKeyCreateRequest(OpenModel):
    name: str | None = None
    scopes: list[str] | None = None
    expires_in_days: int | None = None


class ApiKeyIdRequest(BaseModel):
    key_id: str


class LoginRequest(OpenModel):
    username: str | None = None
    password: str | None = None
    code: str | None = None
    trust_device_flag: bool | None = None


class AuthSessionData(OpenModel):
    token: str
    username: str
    account_id: str
    role: Literal["admin", "user"]
    resource_owner: str
    change_pwd_hint: bool = False
    md5_pwd_hint: bool = False
    password_upgrade_required: bool = False


class AuthSessionResponse(BaseModel):
    status: str
    message: str | None = None
    data: AuthSessionData | None = None


class AuthSetupRequest(OpenModel):
    username: str | None = None
    password: str | None = None
    confirm_password: str | None = None


class TotpSetupRequest(OpenModel):
    secret: str | None = None
    code: str | None = None


class AccountUpdateRequest(OpenModel):
    password: str | None = None
    new_password: str | None = None
    confirm_password: str | None = None
    new_username: str | None = None


class BackupUploadInitRequest(OpenModel):
    filename: str | None = None
    total_size: int | None = None


class BackupUploadSessionRequest(OpenModel):
    upload_id: str | None = None


class ChatUploadInitRequest(OpenModel):
    filename: str | None = None
    total_size: int | None = None
    content_type: str | None = None


class ChatUploadSessionRequest(OpenModel):
    upload_id: str | None = None


class BackupImportRequest(OpenModel):
    confirmed: bool | None = None


class BackupRenameRequest(OpenModel):
    new_name: str | None = None


class UpdateRequest(OpenModel):
    version: str | None = None
    proxy: str | None = None
    reboot: bool | None = None
    progress_id: str | None = None


class PipInstallRequest(OpenModel):
    package: str | None = None
    mirror: str | None = None


class UpdateSourcesRequest(OpenModel):
    core_release_api_url: str | None = None
    core_package_base_url: str | None = None
    dashboard_registry_url_template: str | None = None


class ChatBranchWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["inherit", "new"]
    branch: str | None = None
    path: str | None = None
    automatic: bool = False
    include_uncommitted: bool = True


class ChatWorktreeManagement(BaseModel):
    umo: str
    action: Literal["add", "lock", "unlock", "remove"]
    path: str | None = None
    branch: str | None = None
    existing: bool = False
    detach: bool = False
    base: str = "HEAD"
    force: bool = False
    reason: str | None = None


class ChatWorktreeActivation(BaseModel):
    umo: str
    path: str | None = Field(
        ...,
        description="Registered Git checkout, or null to use the project directory.",
    )


class ChatWorkspaceChange(BaseModel):
    umo: str
    directory: str | None = Field(
        ..., description="Absolute project path. Null leaves the project."
    )


class ChatProjectRequest(OpenModel):
    project_id: str | None = None
    title: str | None = None
    emoji: str | None = None
    description: str | None = None
    workspace_type: Literal["project", "custom"] | None = Field(
        default=None,
        description="Shared workspace mode. API keys support only the default project mode.",
    )
    workspace_path: str | None = Field(
        default=None,
        description="Dashboard-only custom workspace path.",
    )


class ChatProjectSessionRequest(OpenModel):
    project_id: str | None = None
    session_id: str | None = None


class ChatSessionBatchDeleteRequest(OpenModel):
    session_ids: list[str]


class ChatSessionBatchArchiveRequest(ChatSessionBatchDeleteRequest):
    run_ids: list[str] = Field(default_factory=list)


class RunConversationArchiveRequest(BaseModel):
    archived: bool


class ChatSessionPatchRequest(OpenModel):
    display_name: str | None = None
    starred: bool | None = None
    star_color: str | None = None
    """Hex color of the session mark. An empty string clears the color; the
    field being absent leaves the current color untouched."""


class GoalActionRequest(OpenModel):
    action: Literal["pause", "resume", "clear"]


class GoalSetRequest(OpenModel):
    goal: str
    max_turns: int | None = None


class FileAccessModeSetRequest(OpenModel):
    umo: str
    mode: Literal["full", "readonly", "workspace"]


class FileAccessRootsSetRequest(OpenModel):
    """Replace a session's custom workspace-whitelist roots."""

    umo: str
    roots: list[str]


class ChatOpenFileRequest(OpenModel):
    """Request to open a local file on the AstrBot host (2026-08-14)."""

    path: str


class ChatSubagentFollowUpRequest(OpenModel):
    """Set retention or deliver a message to an owned subagent."""

    session_id: str
    subagent_run_id: str
    text: str = ""
    attachments: list[dict[str, str]] = Field(default_factory=list)
    keep_alive: bool | None = None
    continue_conversation: bool = False


class ChatFileChangeSource(OpenModel):
    """Identify the owned conversation and server-produced change record."""

    session_id: str = ""
    message_id: int | str | None = None
    run_id: str | None = None


class ChatFileChangeDiffRequest(ChatFileChangeSource):
    """Request the net diff for one file changed during an agent turn."""

    path: str
    backup_id: str = ""
    expect_sha256: str = ""


class ChatFileChangeRestoreRequest(ChatFileChangeSource):
    """Request to undo one file changed during an agent turn."""

    path: str
    backup_id: str
    expect_sha256: str = ""


class ChatFileChangeRestoreRemovedRequest(ChatFileChangeSource):
    """Request to restore one file removed via the recycle bin."""

    path: str


class ChatFileChangeStatusItem(OpenModel):
    """One file to check against its pre-turn baseline backup."""

    path: str
    backup_id: str = ""


class ChatFileChangeStatusRequest(ChatFileChangeSource):
    """Batch request checking which turn-changed files match their baseline."""

    files: list[ChatFileChangeStatusItem] = []


class ChatMessagePatchRequest(OpenModel):
    content: dict[str, Any]


class ChatSessionCompletion(BaseModel):
    """Server-confirmed outcome of a consumed ChatUI input."""

    message_id: str
    processing_run_id: str
    processing_status: Literal["completed", "failed", "cancelled"]
    result_message_id: int | None
    error: str | None = Field(default=None, max_length=256)


class ChatAgentMessageSource(BaseModel):
    """Server-owned provenance; never accepted as a message request field."""

    kind: Literal["agent", "completion"] = "agent"
    completion: ChatSessionCompletion | None = None
    message_id: str | None = None
    account_id: str
    login_name: str
    session_id: str
    display_name: str

    remote: bool = False
    target_id: str | None = None
    connection_name: str | None = None
    instance_name: str | None = None


class ChatHistoryContent(OpenModel):
    type: str
    message: list[dict[str, Any]] = Field(default_factory=list)
    agent_source: ChatAgentMessageSource | None = None


class ChatHistoryRecord(OpenModel):
    id: int
    content: ChatHistoryContent


class RunConversationSummary(BaseModel):
    """Safe metadata for a single Dashboard root run conversation."""

    run_id: str
    asset_id: str
    asset_version: int | None
    status: str
    draft_revision: int | None = None


class ChatSessionMetadata(BaseModel):
    session_id: str
    platform_id: str
    creator: str
    display_name: str | None
    is_group: int
    created_at: str | None
    updated_at: str | None
    starred: bool
    star_color: str | None = None
    session_type: Literal["workflow_run"] | None = None
    run_conversation: RunConversationSummary | None = None
    archived: bool | None = None


class ChatHistoryPage(OpenModel):
    history: list[ChatHistoryRecord] = Field(default_factory=list)
    session: ChatSessionMetadata | None = None


class ChatHistoryResponse(BaseModel):
    status: str
    message: str | None = None
    data: ChatHistoryPage | None = None


class ChatSessionCreationSource(BaseModel):
    kind: Literal["local_agent", "remote", "remote_agent"]
    session_id: str | None = None
    display_name: str | None = None
    credential_name: str | None = None


class ChatCreatedSession(BaseModel):
    session_id: str
    display_name: str | None = None
    connection_id: str | None = None
    connection_revision: str | None = None
    connection_name: str | None = None


class ChatSessionCreationRelations(BaseModel):
    source: ChatSessionCreationSource | None
    created: list[ChatCreatedSession]


class ChatSessionCreationRelationsResponse(BaseModel):
    status: str
    message: str | None = None
    data: ChatSessionCreationRelations | None = None


class ChatFlags(BaseModel):
    enable_inline_genui: bool = True
    enable_default_system_prompt: bool = True
    enable_streaming: bool = True


class ChatMessageRegenerateRequest(OpenModel):
    config_id: str | None = None
    thinking_effort: str | None = None
    selected_provider: str | None = None
    selected_model: str | None = None
    enable_streaming: bool | None = None
    flags: ChatFlags | None = None


class ChatThreadCreateRequest(OpenModel):
    session_id: str
    parent_message_id: str | int | None = None
    selected_text: str | None = None
    # 2026-10-22 side-chat: start a thread with no parent message and an
    # empty conversation, used by the temporary side chat panel.
    side_chat: bool = False
    # 2026-12-19 prompt draft: a new empty-context conversation used by the
    # ChatUI draft mode. Distinct from side chats in menus and persistence.
    draft: bool = False


class ChatThreadMessageRequest(OpenModel):
    message: Any
    config_id: str | None = None
    selected_provider: str | None = None
    selected_model: str | None = None
    thinking_effort: str | None = None
    enable_streaming: bool | None = None
    flags: ChatFlags | None = None


class ChatSessionConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config_id: str


class ChatSessionSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_provider: str | None = None
    selected_model: str | None = None
    thinking_effort: str | None = None
    effort_preset: str | None = None


class ChatNextStepSuggestionRequest(OpenModel):
    """Model selection for one stateless next-step suggestion request.

    2026-12-09: the ChatUI asks for the line right after a settled turn. The
    fields mirror the regenerate selection so the suggestion uses the same
    model the turn did; an omitted selection resolves the session's saved
    choice, exactly like a send.
    """

    config_id: str | None = None
    selected_provider: str | None = None
    selected_model: str | None = None


class ChatBtwRequest(BaseModel):
    """One-shot side question bound to an owned ChatUI session."""

    model_config = ConfigDict(extra="forbid")

    umo: str = ""
    prompt: str = ""
    provider_id: str | None = None


class ChatUiThinkingEffortValueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str
    active_preset: str | None = None


class ChatUiThinkingEffortPresetsRequest(OpenModel):
    """Full thinking-effort definition submitted by the preset editor.

    `presets` and `active_preset` are validated in the service layer so that
    rejections carry a precise message; `value` is optional and keeps the
    stored selection when omitted.
    """

    presets: list[Any] = Field(default_factory=list)
    active_preset: str = ""
    value: str | None = None


class ChatUiQuickMessagesRequest(OpenModel):
    """Click-to-send phrase list submitted by the quick-message editor.

    Validated in the service layer so rejections carry a precise message.
    """

    model_config = ConfigDict(extra="forbid")
    items: list[Any] = Field(default_factory=list)


class DeveloperModeRequest(BaseModel):
    """Toggle payload for the ChatUI developer mode.

    Strict booleans reject strings such as ``"yes"`` so a malformed UI
    request cannot silently enable the snapshot surface.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class CronJobRequest(OpenModel):
    pass


class CommandUpdateRequest(BaseModel):
    enabled: bool | None = None
    alias: str | None = None
    aliases: list[str] | None = None
    permission_group: str | None = None


class CommandToggleRequest(BaseModel):
    handler_full_name: str
    enabled: bool


class CommandRenameRequest(BaseModel):
    handler_full_name: str
    new_name: str
    aliases: list[str] | None = None


class CommandPermissionRequest(BaseModel):
    handler_full_name: str
    permission: str


class SubAgentConfigRequest(OpenModel):
    main_enable: bool | None = None
    enable: bool | None = None
    remove_main_duplicate_tools: bool | None = None
    agent_ids: list[str] | None = None
    agents: list[dict[str, Any]] | None = None


class TraceSettingsRequest(BaseModel):
    trace_enable: bool | None = None


class StorageCleanupRequest(BaseModel):
    target: str = "all"


class GhProxyTestRequest(BaseModel):
    proxy_url: str | None = None


class OpenApiChatRequest(OpenModel):
    message: Any = None
    session_id: str | None = None
    conversation_id: str | None = None
    username: str | None = Field(
        default=None,
        description=(
            "Caller-declared WebChat sender/session owner. Configured AstrBot "
            "administrator IDs require the chat:admin API key subscope."
        ),
    )
    config_id: str | None = None
    config_name: str | None = None
    platform_id: str | None = None
    enable_streaming: bool | None = None
    flags: ChatFlags | None = None


class ImMessageRequest(OpenModel):
    umo: str | None = None
    message: Any = None
    type: str | None = None


class KnowledgeBaseRequest(OpenModel):
    kb_name: str | None = Field(None, alias="name")
    description: str | None = None
    emoji: str | None = None
    embedding_provider_id: str | None = None
    rerank_provider_id: str | None = None
    chunk_size: int | None = None
    chunk_overlap: int | None = None
    top_k_dense: int | None = None
    top_k_sparse: int | None = None
    top_m_final: int | None = None

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    def canonical_payload(self) -> dict[str, Any]:
        """Return the service-facing knowledge base payload.

        Returns:
            Dictionary accepted by KnowledgeBaseService.
        """
        return self.model_dump(
            exclude_unset=True,
            include={
                "kb_name",
                "description",
                "emoji",
                "embedding_provider_id",
                "rerank_provider_id",
                "chunk_size",
                "chunk_overlap",
                "top_k_dense",
                "top_k_sparse",
                "top_m_final",
            },
            by_alias=False,
        )


class KnowledgeBaseCreateRequest(KnowledgeBaseRequest):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="allow",
        json_schema_extra={"required": ["name", "embedding_provider_id"]},
    )


class KnowledgeBaseImportRequest(OpenModel):
    documents: list[dict[str, Any]] | None = None
    batch_size: int | None = None
    tasks_limit: int | None = None
    max_retries: int | None = None


class KnowledgeBaseUrlImportRequest(OpenModel):
    url: str | None = None
    urls: list[str] | None = None
    chunk_size: int | None = None
    chunk_overlap: int | None = None
    batch_size: int | None = None
    tasks_limit: int | None = None
    max_retries: int | None = None


class KnowledgeBaseRetrieveRequest(OpenModel):
    query: str | None = None
    top_k: int | None = None
    threshold: float | None = None
    rerank: bool | None = None


class ToolEnabledRequest(BaseModel):
    enabled: bool


class ToolPermissionRequest(BaseModel):
    permission: Literal["admin", "member"]


class McpServerRequest(OpenModel):
    name: str | None = None
    oldName: str | None = None
    active: bool | None = None
    enabled: bool | None = None
    config: dict[str, Any] | None = None
    mcpServers: dict[str, Any] | None = None


class McpServerByNameRequest(OpenModel):
    server_name: str
    config: dict[str, Any] | None = None
    mcp_server_config: dict[str, Any] | None = None
    enabled: bool | None = None


class ModelScopeSyncRequest(BaseModel):
    access_token: str | None = None


class T2iTemplateRequest(BaseModel):
    name: str | None = None
    content: str | None = None


class T2iActiveTemplateRequest(BaseModel):
    name: str


class PersonaRequest(OpenModel):
    persona_id: str | None = None
    system_prompt: str | None = None
    begin_dialogs: list[Any] | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None
    custom_error_message: str | None = None
    folder_id: str | None = None
    sort_order: int | None = None


class PersonaByIdRequest(OpenModel):
    persona_id: str


class PersonaMoveRequest(BaseModel):
    persona_id: str
    folder_id: str | None = None


class PersonaReorderItem(BaseModel):
    id: str
    type: Literal["persona", "folder"]
    sort_order: int


class PersonaReorderRequest(BaseModel):
    items: list[PersonaReorderItem]


class PersonaFolderRequest(OpenModel):
    folder_id: str | None = None
    name: str | None = None
    parent_id: str | None = None
    description: str | None = None
    sort_order: int | None = None


class SkillUpdateRequest(OpenModel):
    enabled: bool | None = None
    active: bool | None = None

    def active_value(self) -> bool:
        if self.enabled is not None:
            return self.enabled
        if self.active is not None:
            return self.active
        return True


class SkillByNameUpdateRequest(SkillUpdateRequest):
    skill_name: str


class SkillFileUpdateRequest(OpenModel):
    skill_name: str
    path: str
    content: str = ""


class SkillNeoRequest(OpenModel):
    skill_name: str | None = None
    name: str | None = None
    candidate_id: str | None = None
    release_id: str | None = None
    profile_id: str | None = None
    payload: dict[str, Any] | None = None


class ConversationRef(BaseModel):
    user_id: str
    cid: str


class ConversationPatchRequest(OpenModel):
    user_id: str | None = None
    title: str | None = None
    persona_id: str | None = None


class ConversationMessagesReplaceRequest(OpenModel):
    user_id: str | None = None
    history: list[Any] | str | None = None
    messages: list[Any] | str | None = None


class ConversationBatchDeleteRequest(BaseModel):
    conversations: list[ConversationRef]


class ConversationExportRequest(BaseModel):
    conversations: list[ConversationRef]


class ChatSessionImportConfirmRequest(BaseModel):
    import_id: str


class BotConfigRequest(OpenModel):
    bot_id: str | None = None
    id: str | None = None
    name: str | None = None
    type: str | None = None
    enabled: bool | None = None
    enable: bool | None = None
    config: dict[str, Any] | None = None

    def to_dashboard_config(self, *, fallback_id: str | None = None) -> dict[str, Any]:
        config = dict(
            self.config
            or self.model_dump(
                exclude={"bot_id", "config", "enabled"},
                exclude_none=True,
            )
        )
        if fallback_id and "id" not in config:
            config["id"] = fallback_id
        if self.type and "type" not in config:
            config["type"] = self.type
        if self.id and "id" not in config:
            config["id"] = self.id
        if self.enabled is not None:
            config["enable"] = self.enabled
        elif self.enable is not None:
            config["enable"] = self.enable
        elif "enable" not in config:
            config["enable"] = True
        return config


class BotRegistrationRequest(OpenModel):
    action: Literal["start", "poll"] | str | None = None
    platform_config: dict[str, Any] | None = None
    registration_code: str | None = None
    device_code: str | None = None


class ProviderSourceRequest(OpenModel):
    source_id: str | None = None
    id: str | None = None
    config: dict[str, Any] | None = None

    def to_dashboard_config(self, *, fallback_id: str | None = None) -> dict[str, Any]:
        config = dict(
            self.config
            or self.model_dump(exclude={"source_id", "config"}, exclude_none=True)
        )
        if not config.get("id"):
            # 不覆盖已有 id；self.id（显式指定）优先于 fallback_id（旧值兜底）
            if fallback := (self.id or fallback_id):
                config["id"] = fallback
        return config


class ProviderConfigRequest(OpenModel):
    provider_id: str | None = None
    source_id: str | None = None
    id: str | None = None
    provider_source_id: str | None = None
    provider_config: dict[str, Any] | None = None
    capability: str | None = None
    enabled: bool | None = None
    enable: bool | None = None
    config: dict[str, Any] | None = None

    def to_dashboard_config(
        self,
        *,
        fallback_id: str | None = None,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        config = dict(
            self.config
            or self.model_dump(
                exclude={
                    "provider_id",
                    "source_id",
                    "provider_config",
                    "config",
                    "capability",
                    "enabled",
                },
                exclude_none=True,
            )
        )
        if fallback_id and "id" not in config:
            config["id"] = fallback_id
        if self.id and "id" not in config:
            config["id"] = self.id
        if source_id:
            config["provider_source_id"] = source_id
        elif self.provider_source_id and "provider_source_id" not in config:
            config["provider_source_id"] = self.provider_source_id
        if self.enabled is not None:
            config["enable"] = self.enabled
        elif self.enable is not None:
            config["enable"] = self.enable
        elif "enable" not in config:
            config["enable"] = True
        if self.capability and "provider_type" not in config:
            capability_map = {
                "chat": "chat_completion",
                "stt": "speech_to_text",
                "tts": "text_to_speech",
                "embedding": "embedding",
                "rerank": "rerank",
                "decision": "decision",
            }
            config["provider_type"] = capability_map.get(
                self.capability, self.capability
            )
        return config


class ProviderListQuery(BaseModel):
    capability: str | None = None
    source_id: str | None = None
    enabled: bool | None = None


class PluginVersionSupportRequest(OpenModel):
    astrbot_version: str | None = None
    plugin_ids: list[str] | None = None


class PluginInstallRequest(OpenModel):
    repository: str | None = None
    url: str | None = None
    download_url: str | None = None
    proxy: str | None = None
    ignore_version_check: bool | None = None


class PluginValidateRepoRequest(OpenModel):
    repository: str | None = None
    url: str | None = None
    proxy: str | None = None


class PluginSourceBindRequest(OpenModel):
    install_method: str | None = None
    registry_url: str | None = None
    market_plugin_id: str | None = None


class PluginUpdateRequest(OpenModel):
    plugin_id: str | None = None
    plugin_ids: list[str] | None = None
    name: str | None = None
    names: list[str] | None = None
    proxy: str | None = None
    download_url: str | None = None
    download_urls: dict[str, str] | None = None


class PluginByIdRequest(OpenModel):
    plugin_id: str


class PluginEnabledRequest(PluginByIdRequest):
    enabled: bool


class PluginConfigUpdateRequest(PluginByIdRequest):
    config: dict[str, Any] | None = None


class PluginConfigPayload(OpenModel):
    config: dict[str, Any] | None = None


class PluginLogLevelPayload(OpenModel):
    level: str | None = None
    """Log level name (DEBUG/INFO/WARNING/ERROR/CRITICAL), or null to follow the global level."""


class PluginSourceRequest(OpenModel):
    id: str | None = None
    name: str | None = None
    url: str | None = None
    sources: list[Any] | None = None


class PluginUninstallRequest(OpenModel):
    delete_config: bool | None = None
    delete_data: bool | None = None


class PluginConfigFileDeleteRequest(OpenModel):
    path: str | None = None
    file: str | None = None
    filename: str | None = None
    key: str | None = None


class ConfigRoutesReplaceRequest(BaseModel):
    routing: dict[str, str]


class ConfigRouteUpsertRequest(BaseModel):
    config_id: str = Field(..., min_length=1)


class SessionRuleRequest(OpenModel):
    umo: str | None = None
    rule_key: str | None = None
    rule_value: Any = None


class UmoListRequest(OpenModel):
    umo: str | None = None
    umos: list[str] | None = None
    scope: Literal["all", "group", "private", "custom_group"] | None = None
    group_id: str | None = None
    rule_key: str | None = None


class BatchSessionProviderRequest(UmoListRequest):
    provider_id: str | None = None
    provider_type: (
        Literal[
            "chat_completion",
            "speech_to_text",
            "text_to_speech",
        ]
        | None
    ) = None


class BatchSessionServiceRequest(UmoListRequest):
    session_enabled: bool | None = None
    llm_enabled: bool | None = None
    tts_enabled: bool | None = None


class SessionGroupRequest(OpenModel):
    id: str | None = None
    name: str | None = None
    umos: list[str] | None = None
    add_umos: list[str] | None = None
    remove_umos: list[str] | None = None
