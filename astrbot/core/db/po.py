import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TypedDict

from deprecated import deprecated
from sqlalchemy import Column, DateTime, Index, LargeBinary, desc
from sqlmodel import JSON, Field, SQLModel, Text, UniqueConstraint


class TimestampMixin(SQLModel):
    # Preserve legacy storage instead of SQLModel's inferred UTCDateTime type.
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_type=DateTime(timezone=False),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_type=DateTime(timezone=False),
        sa_column_kwargs={"onupdate": lambda: datetime.now(timezone.utc)},
    )


class DashboardAccount(TimestampMixin, SQLModel, table=True):
    """Persistent login identity with an immutable WebChat resource owner."""

    __tablename__: str = "dashboard_accounts"

    account_id: str = Field(
        default_factory=lambda: f"account_{uuid.uuid4().hex}", primary_key=True
    )
    username: str = Field(nullable=False, unique=True)
    password_hash: str = Field(nullable=False)
    role: str = Field(default="user", nullable=False)
    enabled: bool = Field(default=True, nullable=False)
    token_version: int = Field(default=0, nullable=False)
    # Only the migrated administrator has a legacy owner. Never recompute it
    # from the mutable login name or assign unowned data to new accounts.
    legacy_owner: str | None = Field(default=None, unique=True)
    bootstrap_key: str | None = Field(default=None, unique=True)

    @property
    def resource_owner(self) -> str:
        """Return the stable sender and resource identity.

        Returns:
            Original administrator owner or the new account's internal ID.
        """
        return self.legacy_owner if self.legacy_owner is not None else self.account_id


class RemoteChatExposure(TimestampMixin, SQLModel, table=True):
    """Account-owned exposure policy for direct remote ChatUI connections."""

    __tablename__: str = "remote_chat_exposures"

    account_id: str = Field(primary_key=True)
    mode: str = Field(default="selected", nullable=False)
    session_ids: list[str] = Field(default_factory=list, sa_type=JSON)


class RemoteChatCredential(TimestampMixin, SQLModel, table=True):
    """Revocable account-bound verifier; plaintext is returned only at creation."""

    __tablename__: str = "remote_chat_credentials"

    credential_id: str = Field(
        default_factory=lambda: uuid.uuid4().hex, primary_key=True
    )
    account_id: str = Field(index=True, nullable=False)
    account_token_version: int = Field(nullable=False)
    name: str = Field(nullable=False)
    key_hash: str = Field(unique=True, index=True, nullable=False)
    revoked: bool = Field(default=False, nullable=False)


class RemoteChatConnection(TimestampMixin, SQLModel, table=True):
    """A direct outbound binding; its reusable secret stays encrypted server-side."""

    __tablename__: str = "remote_chat_connections"

    connection_id: str = Field(
        default_factory=lambda: uuid.uuid4().hex, primary_key=True
    )
    account_id: str = Field(index=True, nullable=False)
    name: str = Field(nullable=False)
    base_url: str = Field(nullable=False)
    encrypted_key: str = Field(nullable=False, repr=False)
    revision: str = Field(default_factory=lambda: uuid.uuid4().hex, nullable=False)


class RemoteChatAttachment(TimestampMixin, SQLModel, table=True):
    """Scope pending remote uploads before they appear in ordinary history."""

    __tablename__: str = "remote_chat_attachments"

    attachment_id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    session_id: str = Field(index=True)
    credential_hash: str = Field(repr=False)
    filename: str


class ChatSessionCreation(TimestampMixin, SQLModel, table=True):
    """Server-recorded origin of a local or directly bound remote ChatUI session."""

    __tablename__: str = "chat_session_creations"

    session_id: str = Field(primary_key=True)
    connection_id: str = Field(default="", primary_key=True)
    connection_revision: str = Field(default="", primary_key=True)
    owner: str = Field(index=True, nullable=False)
    kind: str = Field(nullable=False)
    source_session_id: str | None = Field(default=None, index=True)
    display_name: str | None = Field(default=None)
    connection_name: str | None = Field(default=None)
    credential_id: str | None = Field(default=None)
    credential_name: str | None = Field(default=None)


class PlatformStat(SQLModel, table=True):
    """This class represents the statistics of bot usage across different platforms.

    Note: In astrbot v4, we moved `platform` table to here.
    """

    __tablename__: str = "platform_stats"

    id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": True})
    timestamp: datetime = Field(nullable=False, sa_type=DateTime(timezone=False))
    platform_id: str = Field(nullable=False)
    platform_type: str = Field(nullable=False)  # such as "aiocqhttp", "slack", etc.
    count: int = Field(default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "timestamp",
            "platform_id",
            "platform_type",
            name="uix_platform_stats",
        ),
    )


class ProviderStat(TimestampMixin, SQLModel, table=True):
    """Per-response provider stats for internal agent runs."""

    __tablename__: str = "provider_stats"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    agent_type: str = Field(default="internal", nullable=False, index=True)
    status: str = Field(default="completed", nullable=False, index=True)
    umo: str = Field(nullable=False, index=True)
    conversation_id: str | None = Field(default=None, index=True)
    provider_id: str = Field(nullable=False, index=True)
    provider_model: str | None = Field(default=None, index=True)
    token_input_other: int = Field(default=0, nullable=False)
    token_input_cached: int = Field(default=0, nullable=False)
    token_output: int = Field(default=0, nullable=False)
    start_time: float = Field(default=0.0, nullable=False)
    end_time: float = Field(default=0.0, nullable=False)
    time_to_first_token: float = Field(default=0.0, nullable=False)


class ConversationV2(TimestampMixin, SQLModel, table=True):
    __tablename__: str = "conversations"

    inner_conversation_id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    conversation_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    platform_id: str = Field(nullable=False)
    user_id: str = Field(nullable=False)
    content: list | None = Field(default=None, sa_type=JSON)

    title: str | None = Field(default=None, max_length=255)
    persona_id: str | None = Field(default=None)
    token_usage: int = Field(default=0, nullable=False)
    """content is a list of OpenAI-formated messages in list[dict] format.
    token_usage is the total token value of the messages.
    when 0, will use estimated token counter.
    """

    __table_args__ = (
        Index(
            "ix_conversations_created_at_inner_id",
            desc("created_at"),
            desc("inner_conversation_id"),
        ),
        Index(
            "ix_conversations_platform_created_at_inner_id",
            "platform_id",
            desc("created_at"),
            desc("inner_conversation_id"),
        ),
        UniqueConstraint(
            "conversation_id",
            name="uix_conversation_id",
        ),
    )


class PersonaFolder(TimestampMixin, SQLModel, table=True):
    """Persona 文件夹，支持递归层级结构。

    用于组织和管理多个 Persona，类似于文件系统的目录结构。
    """

    __tablename__: str = "persona_folders"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    folder_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    parent_id: str | None = Field(default=None, max_length=36)
    """父文件夹ID，NULL表示根目录"""
    description: str | None = Field(default=None, sa_type=Text)
    sort_order: int = Field(default=0)

    __table_args__ = (
        UniqueConstraint(
            "folder_id",
            name="uix_persona_folder_id",
        ),
    )


class Persona(TimestampMixin, SQLModel, table=True):
    """Persona is a set of instructions for LLMs to follow.

    It can be used to customize the behavior of LLMs.
    """

    __tablename__: str = "personas"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    persona_id: str = Field(max_length=255, nullable=False)
    system_prompt: str = Field(sa_type=Text, nullable=False)
    begin_dialogs: list | None = Field(default=None, sa_type=JSON)
    """a list of strings, each representing a dialog to start with"""
    tools: list | None = Field(default=None, sa_type=JSON)
    """None means use ALL tools for default, empty list means no tools, otherwise a list of tool names."""
    skills: list | None = Field(default=None, sa_type=JSON)
    """None means use ALL skills for default, empty list means no skills, otherwise a list of skill names."""
    custom_error_message: str | None = Field(default=None, sa_type=Text)
    """Optional custom error message sent to end users when the agent request fails."""
    folder_id: str | None = Field(default=None, max_length=36)
    """所属文件夹ID，NULL 表示在根目录"""
    sort_order: int = Field(default=0)
    """排序顺序"""

    __table_args__ = (
        UniqueConstraint(
            "persona_id",
            name="uix_persona_id",
        ),
    )


class CronJob(TimestampMixin, SQLModel, table=True):
    """Cron job definition for scheduler and WebUI management."""

    __tablename__: str = "cron_jobs"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    job_id: str = Field(
        max_length=64,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    description: str | None = Field(default=None, sa_type=Text)
    job_type: str = Field(max_length=32, nullable=False)  # basic | active_agent
    cron_expression: str | None = Field(default=None, max_length=255)
    timezone: str | None = Field(default=None, max_length=64)
    payload: dict = Field(default_factory=dict, sa_type=JSON)
    enabled: bool = Field(default=True)
    persistent: bool = Field(default=True)
    run_once: bool = Field(default=False)
    status: str = Field(default="scheduled", max_length=32)
    last_run_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))
    next_run_time: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=False)
    )
    last_error: str | None = Field(default=None, sa_type=Text)


class AgentAssetTombstone(TimestampMixin, SQLModel, table=True):
    """Persistent deletion of an entire role or workflow identity."""

    __tablename__: str = "agent_asset_tombstones"
    kind: str = Field(primary_key=True)
    asset_id: str = Field(primary_key=True)
    owner_username: str = Field(index=True)


class AgentAssetDraft(TimestampMixin, SQLModel, table=True):
    """Mutable owner-scoped editing snapshot for a versioned asset."""

    __tablename__: str = "agent_asset_drafts"
    kind: str = Field(primary_key=True)
    asset_id: str = Field(primary_key=True)
    owner_username: str = Field(index=True)
    body: dict = Field(sa_type=JSON)
    base_version: int | None = Field(default=None)
    revision: int = Field(default=1)
    published_revision: int | None = Field(default=None)
    published_version: int | None = Field(default=None)


class AgentAssetDraftPublication(SQLModel, table=True):
    """Idempotency record for each published draft revision."""

    __tablename__: str = "agent_asset_draft_publications"
    kind: str = Field(primary_key=True)
    asset_id: str = Field(primary_key=True)
    revision: int = Field(primary_key=True)
    version: int


class AgentRoleVersion(TimestampMixin, SQLModel, table=True):
    """Immutable reusable role definitions, independent of member sessions."""

    __tablename__: str = "agent_role_versions"

    role_id: str = Field(primary_key=True)
    version: int = Field(primary_key=True)
    owner_username: str = Field(index=True)
    definition: dict = Field(sa_type=JSON)


class AgentRoleInstallation(SQLModel, table=True):
    """Local resource bindings for a specific role version."""

    __tablename__: str = "agent_role_installations"

    role_id: str = Field(primary_key=True)
    version: int = Field(primary_key=True)
    installation: dict = Field(default_factory=dict, sa_type=JSON)


class AgentWorkflowVersion(TimestampMixin, SQLModel, table=True):
    """Immutable single-task workflow assets with pinned role references."""

    __tablename__: str = "agent_workflow_versions"
    asset_id: str = Field(primary_key=True)
    version: int = Field(primary_key=True)
    owner_username: str = Field(index=True)
    definition: dict = Field(sa_type=JSON)


class AgentAssetExample(SQLModel, table=True):
    """Owner's provisioned example identity, retained after ordinary asset deletion."""

    __tablename__: str = "agent_asset_examples"  # pyright: ignore[reportIncompatibleVariableOverride]
    owner_username: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    asset_id: str = Field(unique=True)


class AgentWorkflowChatAccess(SQLModel, table=True):
    """Explicit local access to one fixed asset version for a platform caller."""

    __tablename__: str = "agent_workflow_chat_access"  # pyright: ignore[reportIncompatibleVariableOverride]
    asset_id: str = Field(primary_key=True)
    platform_id: str = Field(primary_key=True)
    sender_id: str = Field(primary_key=True)
    owner_username: str = Field(index=True)
    version: int
    profile_id: str
    source: str


class AgentWorkflowApiAccess(SQLModel, table=True):
    """Explicit permission for an API key to start one fixed asset version."""

    __tablename__: str = "agent_workflow_api_access"  # pyright: ignore[reportIncompatibleVariableOverride]
    asset_id: str = Field(primary_key=True)
    key_id: str = Field(primary_key=True)
    owner_username: str
    version: int


class AgentWorkflowChatDelivery(SQLModel, table=True):
    """Durable delivery cursor; platform messages can be retried after restart."""

    __tablename__: str = "agent_workflow_chat_deliveries"  # pyright: ignore[reportIncompatibleVariableOverride]
    run_id: str = Field(primary_key=True)
    delivered: list[str] = Field(default_factory=list, sa_type=JSON)
    finished: bool = False


class AgentWorkflowPackage(SQLModel, table=True):
    """Imported identity and content recorded in the installation transaction."""

    owner_username: str = Field(primary_key=True)
    package_id: str = Field(primary_key=True)
    version: int = Field(primary_key=True)
    asset_id: str = Field(index=True)
    installed_version: int = Field(default=1)
    digest: str
    package: dict = Field(sa_type=JSON)
    role_ids: dict = Field(sa_type=JSON)


class AgentWorkflowRun(TimestampMixin, SQLModel, table=True):
    """Independent v2 runs; one task and attempt are stored atomically."""

    __tablename__: str = "agent_workflow_runs"
    run_id: str = Field(primary_key=True)
    owner_username: str = Field(index=True)
    status: str = Field(default="running", index=True)
    snapshot: dict = Field(sa_type=JSON)
    state: dict = Field(default_factory=dict, sa_type=JSON)
    pending_result: dict | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    result: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))


class AgentWorkflowSchedule(SQLModel, table=True):
    """Persisted scheduling revision serializes task claims within one run."""

    __tablename__: str = "agent_workflow_schedules"  # pyright: ignore[reportIncompatibleVariableOverride]
    run_id: str = Field(primary_key=True)
    revision: int = 0


RUN_CONVERSATION_PREFIX = "workflow-run-"


def is_run_conversation_id(session_id: str) -> bool:
    """Recognize reserved IDs for projected root runs.

    Args:
        session_id: Chat session identity supplied by a caller.

    Returns:
        Whether the ID contains the namespace and a full root UUID.
    """
    return (
        re.fullmatch(rf"{RUN_CONVERSATION_PREFIX}[0-9a-f]{{32}}", session_id)
        is not None
    )


class AgentWorkflowRunArchive(SQLModel, table=True):
    """Store sidebar visibility for an archived root run conversation."""

    __tablename__: str = "agent_workflow_run_archives"
    run_id: str = Field(primary_key=True, foreign_key="agent_workflow_runs.run_id")


class AgentWorkflowLaunchReceipt(SQLModel, table=True):
    """Bind an authenticated source request to its atomically committed root."""

    __tablename__: str = "agent_workflow_launch_receipts"  # pyright: ignore[reportIncompatibleVariableOverride]
    principal: str = Field(primary_key=True)
    request_id: str = Field(primary_key=True)
    fingerprint: str
    run_id: str


class AgentWorkflowRerun(SQLModel, table=True):
    """Map one request against a completed root to its committed new run."""

    __tablename__: str = "agent_workflow_reruns"  # pyright: ignore[reportIncompatibleVariableOverride]
    source_run_id: str = Field(primary_key=True)
    request_id: str = Field(primary_key=True)
    run_id: str


class AgentWorkflowControl(SQLModel, table=True):
    """Durable whole-run admission decision and idempotent control requests."""

    __tablename__: str = "agent_workflow_controls"  # pyright: ignore[reportIncompatibleVariableOverride]
    run_id: str = Field(primary_key=True)
    status: str = "active"
    revision: int = 0
    requests: dict = Field(default_factory=dict, sa_type=JSON)


class AgentWorkflowTodo(TimestampMixin, SQLModel, table=True):
    """Frozen human request, durable response and single task consumption."""

    __tablename__: str = "agent_workflow_todos"  # pyright: ignore[reportIncompatibleVariableOverride]
    todo_id: str = Field(primary_key=True)
    root_run_id: str = Field(index=True)
    task_run_id: str = Field(index=True)
    data: dict = Field(sa_type=JSON)


class AgentWorkflowAttempt(SQLModel, table=True):
    """Immutable failed attempt evidence retained when explicitly retrying."""

    __tablename__: str = "agent_workflow_attempts"  # pyright: ignore[reportIncompatibleVariableOverride]
    attempt_id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    data: dict = Field(sa_type=JSON)


class AgentWorkflowArtifact(TimestampMixin, SQLModel, table=True):
    """Immutable versions of validated task output, with idempotent revisions."""

    __tablename__: str = "agent_workflow_artifacts"  # pyright: ignore[reportIncompatibleVariableOverride]
    __table_args__ = (UniqueConstraint("artifact_id", "submission_id"),)
    artifact_id: str = Field(primary_key=True)
    version: int = Field(primary_key=True)
    run_id: str = Field(index=True)
    submission_id: str
    contract: dict | None = Field(default=None, sa_type=JSON)
    content: dict = Field(sa_type=JSON)


class AgentWorkflowFile(SQLModel, table=True):
    """Ready file bytes in system-managed durable storage, without local paths."""

    __tablename__: str = "agent_workflow_files"  # pyright: ignore[reportIncompatibleVariableOverride]
    file_id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    filename: str
    media_type: str
    content: bytes = Field(sa_type=LargeBinary)


class AgentWorkflowEvent(SQLModel, table=True):
    """Durable task events committed with the facts they describe."""

    __tablename__: str = "agent_workflow_events"  # pyright: ignore[reportIncompatibleVariableOverride]
    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(index=True)
    kind: str
    data: dict = Field(default_factory=dict, sa_type=JSON)


class AgentWorkflowMessage(TimestampMixin, SQLModel, table=True):
    """A scoped member delivery and its atomic context-checkpoint consumption."""

    __tablename__: str = "agent_workflow_messages"  # pyright: ignore[reportIncompatibleVariableOverride]
    __table_args__ = (
        UniqueConstraint("root_run_id", "scope_id", "sender_member_id", "request_id"),
    )
    message_id: str = Field(primary_key=True)
    root_run_id: str = Field(index=True)
    scope_id: str
    sender_member_id: str
    recipient_member_id: str = Field(index=True)
    sender_task_run_id: str
    sender_attempt_id: str
    request_id: str
    payload: dict = Field(sa_type=JSON)
    consumption: dict | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )


class AgentWorkflowProcess(TimestampMixin, SQLModel, table=True):
    """Complete observed responses/results, independent of execution checkpoints."""

    __tablename__: str = "agent_workflow_process"  # pyright: ignore[reportIncompatibleVariableOverride]
    record_id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    task_id: str
    attempt_id: str
    member_id: str
    kind: str
    data: dict = Field(sa_type=JSON)


class AgentWorkflowCheckpoint(SQLModel, table=True):
    """Latest consistent built-in execution boundary, separate from display history."""

    __tablename__: str = "agent_workflow_checkpoints"  # pyright: ignore[reportIncompatibleVariableOverride]
    run_id: str = Field(primary_key=True)
    attempt_id: str
    phase: str
    invocation_id: str
    started_tools: list[str] = Field(default_factory=list, sa_type=JSON)
    result_submission: bool = False
    data: dict = Field(sa_type=JSON)


class AgentWorkflowToolCall(TimestampMixin, SQLModel, table=True):
    """Per-call durable intent, result and context position within an attempt."""

    __tablename__: str = "agent_workflow_tool_calls"  # pyright: ignore[reportIncompatibleVariableOverride]
    record_id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    attempt_id: str
    invocation_id: str
    call_id: str
    call_index: int
    name: str
    args: dict = Field(sa_type=JSON)
    status: str = "intent"
    execution_id: str
    started_execution_id: str | None = None
    raw_results: list[dict] = Field(default_factory=list, sa_type=JSON)
    context_position: int | None = None


class AgentWorkflowToolRecovery(SQLModel, table=True):
    """Declared recovery capability and durable decisions for one original call."""

    __tablename__: str = "agent_workflow_tool_recovery"  # pyright: ignore[reportIncompatibleVariableOverride]
    record_id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    data: dict = Field(default_factory=dict, sa_type=JSON)


class AgentWorkflowUsage(TimestampMixin, SQLModel, table=True):
    """Durable delivery receipts; accounting never owns execution state."""

    __tablename__: str = "agent_workflow_usage"  # pyright: ignore[reportIncompatibleVariableOverride]
    receipt_id: str = Field(primary_key=True)
    root_run_id: str = Field(index=True)
    run_id: str = Field(index=True)
    attempt_id: str
    invocation_id: str
    execution_id: str
    data: dict = Field(sa_type=JSON)


class AgentTeam(TimestampMixin, SQLModel, table=True):
    """An Agent Teams team: named members bound to WebChat sessions."""

    __tablename__: str = "agent_teams"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    team_id: str = Field(max_length=32, nullable=False, unique=True)
    owner_username: str = Field(max_length=64, nullable=False)
    name: str = Field(max_length=64, nullable=False)
    coordinator_member_id: str = Field(max_length=32, nullable=False)
    # [{member_id, name, session_id, umo, persona_id, provider_id, system_prompt}]
    members: list = Field(default_factory=list, sa_type=JSON)
    # {failure_policy, reply_timeout, max_rounds, max_parallel, inject_max_length}
    config: dict = Field(default_factory=dict, sa_type=JSON)


class AgentLegacyMigration(SQLModel, table=True):
    """Atomic definition migration receipt, including unresolved source drafts."""

    owner_username: str = Field(primary_key=True, max_length=64)
    team_id: str = Field(primary_key=True, max_length=32)
    preview_token: str
    source_digest: str
    result: dict = Field(sa_type=JSON)


class AgentTeamWorkflow(TimestampMixin, SQLModel, table=True):
    """A saved manual-orchestration DAG template bound to one team."""

    __tablename__: str = "agent_team_workflows"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    workflow_id: str = Field(max_length=32, nullable=False, unique=True)
    team_id: str = Field(max_length=32, nullable=False, index=True)
    name: str = Field(max_length=64, nullable=False)
    # {nodes: [{id, member_id, task, title?}], edges: [{from, to}]}
    graph: dict = Field(default_factory=dict, sa_type=JSON)
    # {node_id: {x, y}} editor canvas positions
    layout: dict = Field(default_factory=dict, sa_type=JSON)


class AgentTeamRun(TimestampMixin, SQLModel, table=True):
    """One execution of a team (auto or DAG mode), persisted per transition."""

    __tablename__: str = "agent_team_runs"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    run_id: str = Field(max_length=32, nullable=False, unique=True)
    team_id: str = Field(max_length=32, nullable=False, index=True)
    workflow_id: str | None = Field(default=None, max_length=32)
    mode: str = Field(max_length=8, nullable=False)  # auto | dag
    input: str = Field(sa_type=Text, nullable=False, default="")
    status: str = Field(max_length=16, nullable=False, default="running", index=True)
    result_summary: str = Field(sa_type=Text, nullable=False, default="")
    graph_snapshot: dict = Field(default_factory=dict, sa_type=JSON)
    # {node_id: {status, member_id, task_rendered, result, error, started_at,
    #            finished_at}}; node status: pending|running|done|failed|skipped
    node_states: dict = Field(default_factory=dict, sa_type=JSON)
    # auto mode only (Plan 3): [{n, assignments, results_digest}]
    rounds: list = Field(default_factory=list, sa_type=JSON)


class AgentTeamRunMessage(TimestampMixin, SQLModel, table=True):
    """One transcript row of an agent team run (per member turn/event).

    ``id`` doubles as the pagination cursor for the transcript API.
    """

    __tablename__: str = "agent_team_run_messages"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    run_id: str = Field(max_length=32, nullable=False, index=True)
    member_id: str = Field(max_length=32, nullable=False, index=True)
    node_id: str | None = Field(default=None, max_length=32)
    # Auto-mode round number; None for DAG-mode rows.
    round: int | None = Field(default=None)
    # Key merging streaming deltas within one turn.
    turn_id: str = Field(max_length=64, nullable=False)
    direction: str = Field(
        max_length=8, nullable=False
    )  # sent | reply | choice | system
    text: str | None = Field(default=None, sa_type=Text)
    parts: list | None = Field(default=None, sa_type=JSON)
    # SQLAlchemy's declarative API reserves the attribute name ``metadata``,
    # so the column is mapped from ``meta`` under its schema name.
    meta: dict | None = Field(default=None, sa_column=Column("metadata", JSON))


class Preference(TimestampMixin, SQLModel, table=True):
    """This class represents preferences for bots."""

    __tablename__: str = "preferences"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    scope: str = Field(nullable=False)
    """Scope of the preference, such as 'global', 'umo', 'plugin'."""
    scope_id: str = Field(nullable=False)
    """ID of the scope, such as 'global', 'umo', 'plugin_name'."""
    key: str = Field(nullable=False)
    value: dict = Field(sa_type=JSON, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "scope",
            "scope_id",
            "key",
            name="uix_preference_scope_scope_id_key",
        ),
    )


class PlatformMessageHistory(TimestampMixin, SQLModel, table=True):
    """This class represents the message history for a specific platform.

    It stores user, bot, and platform-specific messages independently from LLM
    conversation checkpoints.
    """

    __tablename__: str = "platform_message_history"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    platform_id: str = Field(nullable=False)
    user_id: str = Field(nullable=False)  # An id of group, user in platform
    sender_id: str | None = Field(default=None)  # ID of the sender in the platform
    sender_name: str | None = Field(
        default=None,
    )  # Name of the sender in the platform
    content: dict = Field(sa_type=JSON, nullable=False)  # a message chain list
    llm_checkpoint_id: str | None = Field(default=None, index=True)

    __table_args__ = (
        Index(
            "ix_platform_message_history_platform_user_id",
            "platform_id",
            "user_id",
            "id",
        ),
        # Branch backfill joins history to sessions on user_id alone; the
        # composite index above cannot serve that lookup.
        Index(
            "ix_platform_message_history_user_id",
            "user_id",
        ),
    )


class ChatSessionRemoteRequest(SQLModel, table=True):
    """Sender-side identity for checking an uncertain delivery without resending."""

    __tablename__: str = "chat_session_remote_requests"  # pyright: ignore[reportIncompatibleVariableOverride]

    account_id: str = Field(primary_key=True)
    source_id: str = Field(primary_key=True)
    invocation_id: str = Field(primary_key=True)
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()), unique=True)
    connection_id: str
    connection_revision: str
    session_id: str
    payload_digest: str
    completion_status: str | None = None


class ChatSessionRemoteReservation(SQLModel, table=True):
    """Origin decision recorded before a peer may spend a chain reservation."""

    __tablename__: str = "chat_session_remote_reservations"  # pyright: ignore[reportIncompatibleVariableOverride]

    account_id: str = Field(primary_key=True)
    chain_id: str = Field(primary_key=True)
    request_id: str = Field(primary_key=True)
    decision: dict = Field(sa_type=JSON)


class ChatSessionInboxMessage(TimestampMixin, SQLModel, table=True):
    """One trusted Agent delivery. Its body lives only in platform history."""

    __tablename__ = "chat_session_inbox"  # type: ignore

    message_id: str = Field(primary_key=True)
    account_id: str
    source_id: str
    source: dict = Field(sa_type=JSON)
    session_id: str
    request_id: str
    payload_digest: str
    input_message_id: int
    sequence: int
    chain_id: str = Field(index=True)
    chain_count: int
    chain_limit: int
    reply_to_message_id: str | None = None
    delivery_mode: str = "auto"
    notify_on_completion: bool = False
    # Null keeps pre-upgrade inputs outside the notification lifecycle.
    completion_status: str | None = None
    remote_return: dict | None = Field(default=None, sa_type=JSON, repr=False)
    creation: dict | None = Field(default=None, sa_type=JSON)
    follow_up: bool
    status: str = "claimed"
    processing_run_id: str | None = Field(default=None, index=True)
    # Only terminal evidence survives restart. Live state belongs to the runner.
    processing_status: str | None = None
    result_message_id: int | None = None

    __table_args__ = (
        UniqueConstraint("account_id", "source_id", "request_id"),
        UniqueConstraint("account_id", "session_id", "sequence"),
        Index("ix_session_inbox_status", "account_id", "session_id", "status"),
    )

    def receipt(self) -> dict:
        """Return the public delivery identity and last confirmed processing state.

        Returns:
            Compatible send receipt without private request or budget metadata.
        """
        return {
            "status": "accepted_follow_up" if self.follow_up else "accepted",
            "session_id": self.session_id,
            "message_id": self.message_id,
            "run_id": self.message_id,
            "input_message_id": self.input_message_id,
            "detail_path": f"/#/chat/{self.session_id}",
            "sequence": self.sequence,
            "delivery_mode": self.delivery_mode,
            "notify_on_completion": self.notify_on_completion,
            "inbox_status": self.status,
            "processing_run_id": self.processing_run_id,
            "processing_status": self.processing_status
            or ("queued" if self.status in ("pending", "claimed") else self.status),
            "result_message_id": self.result_message_id,
        }


class WebChatSubagentRun(SQLModel, table=True):
    """Durable progress of one WebChat subagent invocation."""

    __tablename__: str = "webchat_subagent_runs"

    run_id: str = Field(primary_key=True)
    session_id: str = Field(primary_key=True, index=True)
    umo: str = Field(index=True)
    agent_instance_id: str = Field(index=True)
    agent_name: str
    background: bool = False
    status: str = "running"
    cleaned: bool = False
    started_ts: float = 0
    revision: int = 0
    data: dict = Field(sa_type=JSON, nullable=False)


WEBCHAT_THREAD_KIND_SIDE = "side"
WEBCHAT_THREAD_KIND_DRAFT = "draft"


class WebChatThread(TimestampMixin, SQLModel, table=True):
    """A side thread created from a selected WebChat assistant response."""

    __tablename__: str = "webchat_threads"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    thread_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    creator: str = Field(nullable=False, index=True)
    parent_session_id: str = Field(nullable=False, index=True)
    parent_message_id: int = Field(nullable=False, index=True)
    base_checkpoint_id: str = Field(nullable=False, index=True)
    selected_text: str = Field(sa_type=Text, nullable=False)
    # "side" for side chats and branch threads; "draft" for prompt draft
    # conversations. Explicit so side-chat lists can exclude drafts without
    # relying on sentinel values.
    kind: str = Field(default=WEBCHAT_THREAD_KIND_SIDE, max_length=16, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "thread_id",
            name="uix_webchat_thread_id",
        ),
    )


class PlatformSession(TimestampMixin, SQLModel, table=True):
    """Platform session table for managing user sessions across different platforms.

    A session represents a chat window for a specific user on a specific platform.
    Each session can have multiple conversations (对话) associated with it.
    """

    __tablename__: str = "platform_sessions"

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    session_id: str = Field(
        max_length=100,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    platform_id: str = Field(default="webchat", nullable=False)
    """Platform identifier (e.g., 'webchat', 'qq', 'discord')"""
    creator: str = Field(nullable=False)
    """Username of the session creator"""
    display_name: str | None = Field(default=None, max_length=255)
    """Display name for the session"""
    is_group: int = Field(default=0, nullable=False)
    """0 for private chat, 1 for group chat (not implemented yet)"""
    archived: int = Field(default=0, nullable=False)
    """1 when the session is archived (hidden from the ChatUI sidebar
    session lists and moved to the archive section); 0 otherwise."""
    starred: int = Field(default=0, nullable=False)
    """1 when the user starred the session from the ChatUI sidebar context
    menu (kept at the front of the row as a quick-find marker); 0 otherwise."""
    star_color: str | None = Field(default=None, max_length=16)
    """Hex color of the sidebar mark on this session (2026-12-09). NULL when
    the session carries no mark, or when it was marked without an explicit
    color (the UI then falls back to the default mark color)."""

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            name="uix_platform_session_id",
        ),
        # Sidebar list: WHERE creator=? AND archived=? ORDER BY updated_at
        # DESC. Without this the planner scans every session and sorts in a
        # temp b-tree; with it the page is a range read.
        Index(
            "ix_platform_sessions_creator_archived_updated_at",
            "creator",
            "archived",
            desc("updated_at"),
        ),
    )


class UmoAlias(TimestampMixin, SQLModel, table=True):
    """User-facing names for unified message origins."""

    __tablename__: str = "umo_aliases"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    umo: str = Field(nullable=False, max_length=512)
    creator_sender_id: str = Field(nullable=False, max_length=255)
    auto_name: str | None = Field(default=None, max_length=255)
    user_alias: str | None = Field(default=None, max_length=255)

    __table_args__ = (
        UniqueConstraint(
            "umo",
            name="uix_umo_alias_umo",
        ),
    )


class Attachment(TimestampMixin, SQLModel, table=True):
    """This class represents attachments for messages in AstrBot.

    Attachments can be images, files, or other media types.
    """

    __tablename__: str = "attachments"

    inner_attachment_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    attachment_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    owner: str | None = Field(default=None, index=True)
    path: str = Field(nullable=False)  # Path to the file on disk
    type: str = Field(nullable=False)  # Type of the file (e.g., 'image', 'file')
    mime_type: str = Field(nullable=False)  # MIME type of the file

    __table_args__ = (
        UniqueConstraint(
            "attachment_id",
            name="uix_attachment_id",
        ),
    )


class ApiKey(TimestampMixin, SQLModel, table=True):
    """API keys used by external developers to access Open APIs."""

    __tablename__: str = "api_keys"

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    key_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    name: str = Field(max_length=255, nullable=False)
    key_hash: str = Field(max_length=128, nullable=False, unique=True)
    key_prefix: str = Field(max_length=24, nullable=False)
    scopes: list | None = Field(default=None, sa_type=JSON)
    created_by: str = Field(max_length=255, nullable=False)
    last_used_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=False)
    )
    expires_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))

    __table_args__ = (
        UniqueConstraint(
            "key_id",
            name="uix_api_key_id",
        ),
        UniqueConstraint(
            "key_hash",
            name="uix_api_key_hash",
        ),
    )


class DashboardTrustedDevice(TimestampMixin, SQLModel, table=True):
    """Trusted dashboard device token used to skip TOTP for a limited time."""

    __tablename__: str = "dashboard_trusted_devices"

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    token_hash: str = Field(max_length=64, nullable=False, unique=True, index=True)
    totp_secret_hash: str = Field(max_length=64, nullable=False, index=True)
    expires_at: datetime = Field(
        nullable=False, index=True, sa_type=DateTime(timezone=False)
    )


class ChatUIProject(TimestampMixin, SQLModel, table=True):
    """This class represents projects for organizing ChatUI conversations.

    Projects allow users to group related conversations together.
    """

    __tablename__: str = "chatui_projects"
    todo_lane_order: list[str] = Field(
        default_factory=lambda: ["todo", "doing", "done"], sa_type=JSON
    )

    inner_id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    project_id: str = Field(
        max_length=36,
        nullable=False,
        unique=True,
        default_factory=lambda: str(uuid.uuid4()),
    )
    creator: str = Field(nullable=False)
    """Username of the project creator"""
    emoji: str | None = Field(default="📁", max_length=10)
    """Emoji icon for the project"""
    title: str = Field(nullable=False, max_length=255)
    """Title of the project"""
    description: str | None = Field(default=None, max_length=1000)
    """Description of the project"""
    workspace_type: str = Field(default="project", nullable=False, max_length=32)
    """Workspace mode: project or custom"""
    workspace_path: str | None = Field(default=None, max_length=1024)
    """Custom workspace path"""
    workspace_key: str | None = Field(default=None)
    workspace_conflict: bool = Field(
        default=False, nullable=False, sa_column_kwargs={"server_default": "0"}
    )
    spcode_auto_load: bool = Field(default=True, nullable=False)
    """Legacy:静默加载开关。2026-09-09 起前端不再提供该选项,
    custom 工作区项目一律静默加载,该字段仅为兼容旧数据保留。"""
    spcode_force: bool = Field(default=False, nullable=False)
    """静默 load 时若 umo 已加载其他项目,是否强制覆盖。"""
    spcode_no_agentsmd: bool = Field(default=False, nullable=False)
    """Legacy: 挂载时跳过 AGENTS.md 注入。2026-11-07 起项目加载固定按
    “AGENTS.md 存在则注入”执行,该字段仅为兼容旧数据保留,不再被消费。"""
    spcode_no_codegraph: bool = Field(default=False, nullable=False)
    """Legacy: 挂载时跳过 codegraph。项目加载自 2026-11-07 起不再自动
    codegraph init,该字段仅为兼容旧数据保留,不再被消费。"""

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            name="uix_chatui_project_id",
        ),
    )


class ProjectTodo(SQLModel, table=True):
    """A user-managed card on one ChatUI project board."""

    __tablename__: str = "chatui_project_todos"
    id: str = Field(primary_key=True)
    project_id: str = Field(index=True, foreign_key="chatui_projects.project_id")
    title: str
    description: str = ""
    checklist: list[dict] = Field(default_factory=list, sa_type=JSON)
    labels: list[dict] = Field(default_factory=list, sa_type=JSON)
    status: str = "todo"
    position: int = 0
    reminder: dict | None = Field(default=None, sa_type=JSON)
    next_due: int | None = Field(default=None, index=True)
    unread_at: int | None = None
    session_id: str | None = None
    pending_session_id: str | None = None
    dispatch_receipt: str | None = None
    revision: int = 0
    created_at: int = 0
    """Unix seconds when the card was created.

    0 marks a card created before this column existed, so the board reports
    an unknown creation time instead of an invented one.
    """
    updated_at: int = 0
    """Unix seconds of the last change to the card.

    Content edits, lane moves (including a move to done) and agent
    dispatches all refresh it. 0 marks a card whose history predates this
    column.
    """


class SessionProjectRelation(SQLModel, table=True):
    """This class represents the relationship between platform sessions and ChatUI projects."""

    __tablename__: str = "session_project_relations"

    id: int | None = Field(
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
        default=None,
    )
    session_id: str = Field(nullable=False, max_length=100)
    """Session ID from PlatformSession"""
    project_id: str = Field(nullable=False, max_length=36)
    """Project ID from ChatUIProject"""
    position: int = Field(default=0, nullable=False)
    """0-based sort index inside the project (lower = higher in the list).

    2026-08-14 (elecvoid243): explicit ordering so sessions dragged into a
    project can be inserted at the exact drop position instead of relying on
    the session's ``updated_at``.
    """

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            name="uix_session_project_relation",
        ),
    )


class SessionBranchRelation(SQLModel, table=True):
    """One branch edge: a child session inherits context from a source session.

    The ``branch_info`` divider message stays in platform history for history
    rendering; this table carries the same edge as session metadata so the
    sidebar never has to scan message content to draw branch badges.
    """

    __tablename__: str = "session_branch_relations"

    child_session_id: str = Field(primary_key=True, max_length=100)
    """Session ID of the branch (the child)."""
    source_session_id: str = Field(nullable=False, max_length=100, index=True)
    """Session ID the branch inherited context from."""
    source_message_id: int | None = Field(default=None)
    """Platform message history ID the branch was cut at."""


class CommandConfig(TimestampMixin, SQLModel, table=True):
    """Per-command configuration overrides for dashboard management."""

    __tablename__ = "command_configs"  # type: ignore

    handler_full_name: str = Field(
        primary_key=True,
        max_length=512,
    )
    plugin_name: str = Field(nullable=False, max_length=255)
    module_path: str = Field(nullable=False, max_length=255)
    original_command: str = Field(nullable=False, max_length=255)
    resolved_command: str | None = Field(default=None, max_length=255)
    enabled: bool = Field(default=True, nullable=False)
    keep_original_alias: bool = Field(default=False, nullable=False)
    conflict_key: str | None = Field(default=None, max_length=255)
    resolution_strategy: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, sa_type=Text)
    extra_data: dict | None = Field(default=None, sa_type=JSON)
    auto_managed: bool = Field(default=False, nullable=False)


class CommandConflict(TimestampMixin, SQLModel, table=True):
    """Conflict tracking for duplicated command names."""

    __tablename__ = "command_conflicts"  # type: ignore

    id: int | None = Field(
        default=None, primary_key=True, sa_column_kwargs={"autoincrement": True}
    )
    conflict_key: str = Field(nullable=False, max_length=255)
    handler_full_name: str = Field(nullable=False, max_length=512)
    plugin_name: str = Field(nullable=False, max_length=255)
    status: str = Field(default="pending", max_length=32)
    resolution: str | None = Field(default=None, max_length=64)
    resolved_command: str | None = Field(default=None, max_length=255)
    note: str | None = Field(default=None, sa_type=Text)
    extra_data: dict | None = Field(default=None, sa_type=JSON)
    auto_generated: bool = Field(default=False, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "conflict_key",
            "handler_full_name",
            name="uix_conflict_handler",
        ),
    )


@dataclass
class Conversation:
    """LLM 对话类

    对于 WebChat，history 存储了包括指令、回复、图片等在内的所有消息。
    对于其他平台的聊天，不存储非 LLM 的回复（因为考虑到已经存储在各自的平台上）。

    在 v4.0.0 版本及之后，WebChat 的历史记录被迁移至 `PlatformMessageHistory` 表中，
    """

    platform_id: str
    user_id: str
    cid: str
    """对话 ID, 是 uuid 格式的字符串"""
    history: str = ""
    """字符串格式的对话列表。"""
    title: str | None = ""
    persona_id: str | None = ""
    created_at: int = 0
    updated_at: int = 0
    token_usage: int = 0
    """对话的总 token 数量。AstrBot 会保留最近一次 LLM 请求返回的总 token 数，方便统计。token_usage 可能为 0，表示未知。"""


class Personality(TypedDict):
    """LLM 人格类。

    在 v4.0.0 版本及之后，推荐使用上面的 Persona 类。并且， mood_imitation_dialogs 字段已被废弃。
    """

    prompt: str
    name: str
    begin_dialogs: list[str]
    mood_imitation_dialogs: list[str]
    """情感模拟对话预设。在 v4.0.0 版本及之后，已被废弃。"""
    tools: list[str] | None
    """工具列表。None 表示使用所有工具，空列表表示不使用任何工具"""
    skills: list[str] | None
    """Skills 列表。None 表示使用所有 Skills，空列表表示不使用任何 Skills"""
    custom_error_message: str | None
    """可选的人格自定义报错回复信息。配置后将优先发送给最终用户。"""

    # cache
    _begin_dialogs_processed: list[dict]
    _mood_imitation_dialogs_processed: str


# ====
# Deprecated, and will be removed in future versions.
# ====


@deprecated(version="4.0.0", reason="Use PlatformStat instead.")
@dataclass
class Platform:
    """平台使用统计数据"""

    name: str
    count: int
    timestamp: int


@deprecated(version="4.0.0", reason="Use get_platform_stats() instead.")
@dataclass
class Stats:
    platform: list[Platform] = field(default_factory=list)
