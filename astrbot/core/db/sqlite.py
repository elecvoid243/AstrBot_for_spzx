import asyncio
import json
import logging
import mimetypes
import os
import sqlite3
import threading
import typing as T
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from deprecated import deprecated
from sqlalchemy import CursorResult, Row, case, literal, not_, union_all
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import aliased, defer
from sqlmodel import col, delete, desc, func, or_, select, text, update

from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import (
    AgentTeam,
    AgentTeamRun,
    AgentTeamRunMessage,
    AgentTeamWorkflow,
    AgentWorkflowControl,
    AgentWorkflowRun,
    AgentWorkflowRunArchive,
    ApiKey,
    Attachment,
    ChatSessionCreation,
    ChatUIProject,
    CommandConfig,
    CommandConflict,
    ConversationV2,
    CronJob,
    DashboardAccount,
    Persona,
    PersonaFolder,
    PlatformMessageHistory,
    PlatformSession,
    PlatformStat,
    Preference,
    ProjectTodo,
    ProviderStat,
    SessionBranchRelation,
    SessionProjectRelation,
    SQLModel,
    UmoAlias,
    WebChatSubagentRun,
    WebChatThread,
    is_run_conversation_id,
)
from astrbot.core.db.po import (
    Platform as DeprecatedPlatformStat,
)
from astrbot.core.db.po import (
    Stats as DeprecatedStats,
)
from astrbot.core.sentinels import NOT_GIVEN
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.webchat_access import webchat_resource_owner

logger = logging.getLogger("astrbot")


def _dashboard_conversation_visibility():
    """Build the request's WebChat ownership filter.

    Returns:
        A SQL condition; kernel work and independent API keys are unrestricted.
    """
    owner = webchat_resource_owner.get()
    if owner is None:
        return literal(True)
    owned = select(
        literal("webchat:FriendMessage:webchat!")
        + PlatformSession.creator
        + literal("!")
        + PlatformSession.session_id
    ).where(PlatformSession.creator == owner, PlatformSession.platform_id == "webchat")
    owned_short = select(
        literal("webchat:FriendMessage:") + PlatformSession.session_id
    ).where(PlatformSession.creator == owner, PlatformSession.platform_id == "webchat")
    # Threads have their own origins but are not platform sessions. Both the
    # thread and its WebChat parent must belong to the authenticated owner.
    owned_threads = (
        select(
            literal("webchat:FriendMessage:webchat!")
            + WebChatThread.creator
            + literal("!")
            + WebChatThread.thread_id
        )
        .join(
            PlatformSession,
            PlatformSession.session_id == WebChatThread.parent_session_id,
        )
        .where(
            WebChatThread.creator == owner,
            PlatformSession.creator == owner,
            PlatformSession.platform_id == "webchat",
        )
    )
    return or_(
        (ConversationV2.platform_id != "webchat")
        & ~col(ConversationV2.user_id).startswith("webchat:"),
        col(ConversationV2.user_id).in_(owned),
        col(ConversationV2.user_id).in_(owned_short),
        col(ConversationV2.user_id).in_(owned_threads),
    )


def _dashboard_attachment_visibility(owner: str | None = None):
    """Limit attachment access to the trusted owner, including legacy data.

    Args:
        owner: Explicit trusted owner, otherwise the current runtime identity.

    Returns:
        SQL condition preserving unowned legacy files for the original admin.
    """
    owner = owner if owner is not None else webchat_resource_owner.get()
    if owner is None:
        return literal(True)
    legacy_owner = (
        select(DashboardAccount.legacy_owner)
        .where(DashboardAccount.bootstrap_key == "dashboard")
        .scalar_subquery()
    )
    return or_(
        Attachment.owner == owner,
        (Attachment.owner.is_(None)) & (legacy_owner == owner),
    )


TxResult = T.TypeVar("TxResult")
CRON_FIELD_NOT_SET = object()


def _webchat_session_title_match(keyword: str):
    """Build a correlated EXISTS condition matching WebChat session titles.

    WebChat generates its title on the platform session instead of the
    conversation row, so the conversation is matched through the unified
    message origin suffix ``!<session_id>``.

    Args:
        keyword: Search text matched against the session display name.

    Returns:
        A SQLAlchemy EXISTS expression usable inside a conversation query.
    """
    return (
        select(1)
        .where(col(PlatformSession.display_name).ilike(f"%{keyword}%"))
        .where(
            col(ConversationV2.user_id).like(
                literal("%!").concat(col(PlatformSession.session_id)),
            )
        )
        .exists()
    )


def _delete_active_worktree(session_id: str):
    """Build the cleanup performed atomically with session membership changes.

    Args:
        session_id: Session whose active selection is being discarded.

    Returns:
        A deletion restricted to the session's worktree selection.
    """
    from astrbot.core.workspace import ACTIVE_WORKTREE_KEY

    return delete(Preference).where(
        col(Preference.scope) == "chat_workspace",
        col(Preference.scope_id) == session_id,
        col(Preference.key) == ACTIVE_WORKTREE_KEY,
    )


class SQLiteDatabase(BaseDatabase):
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.DATABASE_URL = f"sqlite+aiosqlite:///{db_path}"
        self.inited = False
        super().__init__()

    async def initialize(self) -> None:
        """Initialize the database by creating tables if they do not exist."""
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.execute(text("PRAGMA busy_timeout=30000"))
            await conn.execute(text("PRAGMA synchronous=NORMAL"))
            await conn.execute(text("PRAGMA cache_size=20000"))
            await conn.execute(text("PRAGMA temp_store=MEMORY"))
            await conn.execute(text("PRAGMA mmap_size=134217728"))
            await conn.execute(text("PRAGMA optimize"))
            # SQLite does not implicitly start a transaction for DDL.
            await conn.execute(text("BEGIN"))
            # Preserve edited and deleted starter workflows from the single-example registry.
            if (
                await conn.exec_driver_sql(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_workflow_examples'"
                )
            ).scalar():
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO agent_asset_examples(owner_username, kind, asset_id) "
                    "SELECT owner_username, 'workflow', asset_id FROM agent_workflow_examples"
                )
            await self._ensure_workflow_message_scope_identity(conn)
            # Preserve existing requests while replacing the old one-request-per-task index.
            indexes = (
                await conn.execute(text("PRAGMA index_list(agent_workflow_todos)"))
            ).all()
            for index in indexes:
                name, unique = index[1], bool(index[2])
                if not unique:
                    continue
                escaped_name = name.replace('"', '""')
                columns = (
                    await conn.exec_driver_sql(f'PRAGMA index_info("{escaped_name}")')
                ).all()
                if [column[2] for column in columns] != ["task_run_id"]:
                    continue
                if (
                    name != "ix_agent_workflow_todos_task_run_id"
                    or index[3] != "c"
                    or index[4]
                ):
                    raise RuntimeError(f"Unexpected unique todo task index: {name}")
                raw_connection = await conn.get_raw_connection()
                if not raw_connection.driver_connection.in_transaction:
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                await conn.execute(
                    text("DROP INDEX ix_agent_workflow_todos_task_run_id")
                )
                await conn.execute(
                    text(
                        "CREATE INDEX ix_agent_workflow_todos_task_run_id ON agent_workflow_todos (task_run_id)"
                    )
                )
            # 确保 personas 表有 folder_id、sort_order、skills 列（前向兼容）
            await self._ensure_persona_folder_columns(conn)
            await self._ensure_persona_skills_column(conn)
            await self._ensure_persona_custom_error_message_column(conn)
            await self._ensure_platform_message_history_checkpoint_column(conn)
            await self._ensure_platform_session_columns(conn)
            await self._ensure_webchat_thread_columns(conn)
            await self._ensure_chatui_project_workspace_columns(conn)
            inbox_columns = {
                row[1]
                for row in await conn.execute(
                    text("PRAGMA table_info(chat_session_inbox)")
                )
            }
            if "processing_status" not in inbox_columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE chat_session_inbox ADD COLUMN processing_status VARCHAR"
                )
            if "result_message_id" not in inbox_columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE chat_session_inbox ADD COLUMN result_message_id INTEGER"
                )
            if "completion_status" not in inbox_columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE chat_session_inbox ADD COLUMN completion_status VARCHAR"
                )
            if "remote_return" not in inbox_columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE chat_session_inbox ADD COLUMN remote_return JSON"
                )
            remote_columns = {
                row[1]
                for row in await conn.execute(
                    text("PRAGMA table_info(chat_session_remote_requests)")
                )
            }
            if "completion_status" not in remote_columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE chat_session_remote_requests ADD COLUMN completion_status VARCHAR"
                )
            board_columns = {
                row[1]
                for row in await conn.execute(
                    text("PRAGMA table_info(chatui_projects)")
                )
            }
            if "todo_lane_order" not in board_columns:
                await conn.exec_driver_sql(
                    """ALTER TABLE chatui_projects ADD COLUMN todo_lane_order JSON NOT NULL DEFAULT '["todo","doing","done"]'"""
                )
            card_columns = {
                row[1]
                for row in await conn.execute(
                    text("PRAGMA table_info(chatui_project_todos)")
                )
            }
            for name in ("checklist", "labels"):
                if name not in card_columns:
                    await conn.exec_driver_sql(
                        f"ALTER TABLE chatui_project_todos ADD COLUMN {name} JSON NOT NULL DEFAULT '[]'"
                    )
            # 2026-12-12: card creation and modification times. Cards created
            # before this column keep 0, so the board reports an unknown time
            # instead of an invented one.
            for name in ("created_at", "updated_at"):
                if name not in card_columns:
                    await conn.exec_driver_sql(
                        f"ALTER TABLE chatui_project_todos ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
                    )
            await self._ensure_chatui_project_spcode_columns(conn)
            await self._ensure_session_project_relation_position_column(conn)
            await self._ensure_conversation_indexes(conn)
            # T19 installations stored every imported entry at local version one.
            package_columns = await conn.execute(
                text("PRAGMA table_info(agentworkflowpackage)")
            )
            if "installed_version" not in {row[1] for row in package_columns}:
                await conn.execute(
                    text(
                        "ALTER TABLE agentworkflowpackage ADD COLUMN installed_version INTEGER NOT NULL DEFAULT 1"
                    )
                )
            # The table-level unique constraint already provides an index for UMO
            # lookups. Older schemas also created this redundant explicit index.
            await conn.execute(text("DROP INDEX IF EXISTS ix_umo_aliases_umo"))
            # Existing rows remain unowned and visible only to the bootstrap admin.
            attachment_columns = await conn.execute(
                text("PRAGMA table_info(attachments)")
            )
            if "owner" not in {row[1] for row in attachment_columns}:
                # sqlite3 legacy transaction mode does not BEGIN for DDL.
                # Keep the new column and legacy inventory in one retryable
                # transaction even when no earlier statement started one.
                raw_connection = await conn.get_raw_connection()
                if not raw_connection.driver_connection.in_transaction:
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                await conn.execute(
                    text("ALTER TABLE attachments ADD COLUMN owner TEXT")
                )
                data_root = Path(get_astrbot_data_path())
                for directory in (
                    data_root / "attachments",
                    data_root / "webchat" / "imgs",
                ):
                    root = directory.resolve()
                    if not root.is_dir():
                        continue
                    for candidate in root.iterdir():
                        path = candidate.resolve()
                        if not path.is_relative_to(root) or not path.is_file():
                            continue
                        existing = await conn.execute(
                            select(Attachment.attachment_id).where(
                                Attachment.path == str(path)
                            )
                        )
                        if existing.first() is not None:
                            continue
                        mime_type = (
                            mimetypes.guess_type(path.name)[0]
                            or "application/octet-stream"
                        )
                        kind = {
                            "image": "image",
                            "audio": "record",
                            "video": "video",
                        }.get(mime_type.partition("/")[0], "file")
                        now = datetime.now(timezone.utc)
                        await conn.execute(
                            sqlite_insert(Attachment).values(
                                attachment_id=str(uuid.uuid4()),
                                path=str(path),
                                type=kind,
                                mime_type=mime_type,
                                owner=None,
                                created_at=now,
                                updated_at=now,
                            )
                        )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_attachments_owner ON attachments (owner)"
                )
            )
            await self._ensure_session_list_indexes(conn)
            await conn.commit()
        await self._backfill_session_branch_relations_once()
        self.inited = True

    async def _ensure_session_list_indexes(self, conn) -> None:
        """Create the sidebar/branch indexes on databases created before them.

        ``SQLModel.metadata.create_all`` skips existing tables, so an upgrade
        needs an explicit CREATE INDEX IF NOT EXISTS for each new index.

        Args:
            conn: Active SQLAlchemy connection used during SQLite initialization.
        """
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_sessions_creator_archived_updated_at "
                "ON platform_sessions (creator, archived, updated_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_message_history_user_id "
                "ON platform_message_history (user_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_session_branch_relations_source_session_id "
                "ON session_branch_relations (source_session_id)"
            )
        )

    async def _backfill_session_branch_relations_once(self) -> None:
        """Rebuild legacy branch edges and correct the original backfill.

        ``PRAGMA user_version = 2`` records the corrected migration. The scan is
        the only one of its kind: every later list read goes through the
        relation table. Archived sessions are included on purpose — the read
        path filters them, so restoring one brings its badge back.

        Failures are logged and retried on the next startup instead of
        blocking the whole database initialization.
        """
        try:
            async with self.engine.begin() as conn:
                version = int(
                    (await conn.execute(text("PRAGMA user_version"))).scalar_one()
                )
                if version >= 2:
                    return
                # Start the transaction before the first write so a failed rebuild
                # also rolls back the old relation rows.
                await conn.execute(text("BEGIN IMMEDIATE"))
                version = (await conn.execute(text("PRAGMA user_version"))).scalar_one()
                if version < 2:
                    await self.rebuild_session_branch_relations(conn)
                    await conn.execute(text("PRAGMA user_version = 2"))
        except Exception:
            logger.exception(
                "Failed to backfill session_branch_relations; will retry on next start"
            )

    async def rebuild_session_branch_relations(
        self, connection: AsyncConnection | AsyncSession
    ) -> None:
        """Rebuild the relation table using each child's own latest divider.

        Args:
            connection: Transaction containing the existing or restored history.
        """
        await connection.execute(delete(SessionBranchRelation))
        await connection.execute(
            text(
                """
                WITH latest_divider AS (
                    SELECT user_id, max(id) AS id
                    FROM platform_message_history
                    WHERE platform_id = 'webchat'
                      AND CAST(content AS TEXT) LIKE '%"branch_info"%'
                      AND CASE WHEN json_valid(content)
                          THEN json_extract(content, '$.type') = 'branch_info'
                          ELSE 0 END
                    GROUP BY user_id
                )
                INSERT INTO session_branch_relations
                    (child_session_id, source_session_id, source_message_id)
                SELECT child.session_id, source.session_id,
                       json_extract(pmh.content, '$.source_message_id')
                FROM latest_divider divider
                JOIN platform_message_history pmh ON pmh.id = divider.id
                JOIN platform_sessions child ON child.session_id = divider.user_id
                JOIN platform_sessions source
                  ON source.session_id = json_extract(pmh.content, '$.source_session_id')
                 AND source.creator = child.creator
                WHERE child.platform_id = 'webchat' AND source.platform_id = 'webchat'
                  AND source.session_id != child.session_id
                """
            )
        )

    async def _ensure_conversation_indexes(self, conn) -> None:
        """Create indexes used by the dashboard conversation list.

        Args:
            conn: Active SQLAlchemy connection used during SQLite initialization.
        """
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_conversations_created_at_inner_id "
                "ON conversations (created_at DESC, inner_conversation_id DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_conversations_platform_created_at_inner_id "
                "ON conversations (platform_id, created_at DESC, inner_conversation_id DESC)"
            )
        )

    async def _ensure_workflow_message_scope_identity(self, conn) -> None:
        """Upgrade the identified message table without changing stored deliveries.

        Args:
            conn: SQLite connection in an explicit transaction.

        Raises:
            RuntimeError: The existing table does not match a known schema.
        """
        columns = (
            await conn.execute(text("PRAGMA table_info(agent_workflow_messages)"))
        ).all()
        expected = [
            ("created_at", "DATETIME", 1, 0),
            ("updated_at", "DATETIME", 1, 0),
            ("message_id", "VARCHAR", 1, 1),
            ("root_run_id", "VARCHAR", 1, 0),
            ("scope_id", "VARCHAR", 1, 0),
            ("sender_member_id", "VARCHAR", 1, 0),
            ("recipient_member_id", "VARCHAR", 1, 0),
            ("sender_task_run_id", "VARCHAR", 1, 0),
            ("sender_attempt_id", "VARCHAR", 1, 0),
            ("request_id", "VARCHAR", 1, 0),
            ("payload", "JSON", 1, 0),
            ("consumption", "JSON", 0, 0),
        ]
        if [(r[1], r[2].upper(), r[3], r[5]) for r in columns] != expected or any(
            r[4] is not None for r in columns
        ):
            raise RuntimeError("Unknown agent_workflow_messages column structure")
        indexes = (
            await conn.execute(text("PRAGMA index_list(agent_workflow_messages)"))
        ).all()
        definitions = {}
        for index in indexes:
            name = index[1]
            if not name.replace("_", "").isalnum():
                raise RuntimeError("Unknown agent_workflow_messages index")
            definitions[name] = (
                index[2],
                index[3],
                index[4],
                tuple(
                    row[2]
                    for row in (
                        await conn.execute(text(f'PRAGMA index_info("{name}")'))
                    ).all()
                ),
            )
        old_key = ("root_run_id", "sender_member_id", "request_id")
        new_key = ("root_run_id", "scope_id", "sender_member_id", "request_id")
        expected_indexes = {
            "ix_agent_workflow_messages_root_run_id": (0, "c", 0, ("root_run_id",)),
            "ix_agent_workflow_messages_recipient_member_id": (
                0,
                "c",
                0,
                ("recipient_member_id",),
            ),
            "sqlite_autoindex_agent_workflow_messages_1": (1, "pk", 0, ("message_id",)),
        }
        unique_name = "sqlite_autoindex_agent_workflow_messages_2"
        unique = definitions.pop(unique_name, None)
        triggers = (
            await conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'agent_workflow_messages'"
                )
            )
        ).all()
        if definitions != expected_indexes or unique not in {
            (1, "u", 0, old_key),
            (1, "u", 0, new_key),
        }:
            raise RuntimeError("Unknown agent_workflow_messages indexes")
        if unique[3] == new_key:
            return
        if triggers:
            raise RuntimeError("Unknown agent_workflow_messages triggers")
        from sqlalchemy.schema import CreateTable

        from astrbot.core.db.po import AgentWorkflowMessage

        actual = (
            await conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agent_workflow_messages'"
                )
            )
        ).scalar_one()
        expected_ddl = str(
            CreateTable(AgentWorkflowMessage.__table__).compile(dialect=conn.dialect)
        ).replace(
            "root_run_id, scope_id, sender_member_id, request_id",
            "root_run_id, sender_member_id, request_id",
        )
        if "".join(actual.split()).lower() != "".join(expected_ddl.split()).lower():
            raise RuntimeError("Unknown agent_workflow_messages table definition")
        await conn.execute(
            text("""CREATE TABLE agent_workflow_messages_rebuild (
            created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
            message_id VARCHAR NOT NULL PRIMARY KEY, root_run_id VARCHAR NOT NULL,
            scope_id VARCHAR NOT NULL, sender_member_id VARCHAR NOT NULL,
            recipient_member_id VARCHAR NOT NULL, sender_task_run_id VARCHAR NOT NULL,
            sender_attempt_id VARCHAR NOT NULL, request_id VARCHAR NOT NULL,
            payload JSON NOT NULL, consumption JSON,
            UNIQUE (root_run_id, scope_id, sender_member_id, request_id)
        )""")
        )
        names = ", ".join(row[1] for row in columns)
        await conn.execute(
            text(
                f"INSERT INTO agent_workflow_messages_rebuild ({names}) SELECT {names} FROM agent_workflow_messages"
            )
        )
        await conn.execute(text("DROP TABLE agent_workflow_messages"))
        await conn.execute(
            text(
                "ALTER TABLE agent_workflow_messages_rebuild RENAME TO agent_workflow_messages"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX ix_agent_workflow_messages_root_run_id ON agent_workflow_messages (root_run_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX ix_agent_workflow_messages_recipient_member_id ON agent_workflow_messages (recipient_member_id)"
            )
        )

    async def _ensure_persona_folder_columns(self, conn) -> None:
        """确保 personas 表有 folder_id 和 sort_order 列。

        这是为了支持旧版数据库的平滑升级。新版数据库通过 SQLModel
        的 metadata.create_all 自动创建这些列。
        """
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "folder_id" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE personas ADD COLUMN folder_id VARCHAR(36) DEFAULT NULL"
                )
            )
        if "sort_order" not in columns:
            await conn.execute(
                text("ALTER TABLE personas ADD COLUMN sort_order INTEGER DEFAULT 0")
            )

    async def _ensure_persona_skills_column(self, conn) -> None:
        """确保 personas 表有 skills 列。

        这是为了支持旧版数据库的平滑升级。新版数据库通过 SQLModel
        的 metadata.create_all 自动创建这些列。
        """
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "skills" not in columns:
            await conn.execute(text("ALTER TABLE personas ADD COLUMN skills JSON"))

    async def _ensure_persona_custom_error_message_column(self, conn) -> None:
        """确保 personas 表有 custom_error_message 列。"""
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "custom_error_message" not in columns:
            await conn.execute(
                text("ALTER TABLE personas ADD COLUMN custom_error_message TEXT")
            )

    async def _ensure_platform_message_history_checkpoint_column(self, conn) -> None:
        """Ensure platform_message_history has llm_checkpoint_id."""
        result = await conn.execute(text("PRAGMA table_info(platform_message_history)"))
        columns = {row[1] for row in result.fetchall()}

        if "llm_checkpoint_id" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE platform_message_history "
                    "ADD COLUMN llm_checkpoint_id VARCHAR DEFAULT NULL"
                )
            )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_message_history_llm_checkpoint_id "
                "ON platform_message_history (llm_checkpoint_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_message_history_platform_user_id "
                "ON platform_message_history (platform_id, user_id, id)"
            )
        )

    async def _ensure_platform_session_columns(self, conn) -> None:
        """Ensure platform_sessions has the forward-compat columns.

        Older databases created before the archive / starring features lack
        `archived` and `starred`; add them with the same defaults the model
        declares.
        """
        result = await conn.execute(text("PRAGMA table_info(platform_sessions)"))
        columns = {row[1] for row in result.fetchall()}

        if "archived" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE platform_sessions "
                    "ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
                )
            )

        # 2026-09-18 (elecvoid243) chatui session starring: same forward
        # compat story as `archived` above — databases created before the
        # feature need the column added in place.
        if "starred" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE platform_sessions "
                    "ADD COLUMN starred INTEGER NOT NULL DEFAULT 0"
                )
            )

        # 2026-12-09: colored session marks. Nullable on purpose — a session
        # without a mark has no color.
        if "star_color" not in columns:
            await conn.execute(
                text("ALTER TABLE platform_sessions ADD COLUMN star_color VARCHAR(16)")
            )

    async def _ensure_webchat_thread_columns(self, conn) -> None:
        """Ensure webchat_threads has the thread-purpose kind column."""
        result = await conn.execute(text("PRAGMA table_info(webchat_threads)"))
        columns = {row[1] for row in result.fetchall()}

        if "kind" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE webchat_threads "
                    "ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT 'side'"
                )
            )

    async def _ensure_chatui_project_workspace_columns(self, conn) -> None:
        """Ensure chatui_projects has workspace configuration columns."""
        result = await conn.execute(text("PRAGMA table_info(chatui_projects)"))
        columns = {row[1] for row in result.fetchall()}

        if "workspace_type" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN workspace_type VARCHAR(32) NOT NULL DEFAULT 'session'"
                )
            )
        if "workspace_path" not in columns:
            await conn.execute(
                text("ALTER TABLE chatui_projects ADD COLUMN workspace_path VARCHAR")
            )
        from astrbot.core.workspace import (
            project_workspace_root,
            workspace_path_to_root,
        )

        if "workspace_key" not in columns:
            await conn.exec_driver_sql(
                "ALTER TABLE chatui_projects ADD COLUMN workspace_key TEXT"
            )
        if "workspace_conflict" not in columns:
            await conn.exec_driver_sql(
                "ALTER TABLE chatui_projects ADD COLUMN workspace_conflict BOOLEAN NOT NULL DEFAULT 0"
            )

        # Only legacy session projects need a new directory. Missing roots
        # of previously managed projects must stay missing across restarts.
        rows = await conn.exec_driver_sql(
            "SELECT project_id FROM chatui_projects WHERE lower(workspace_type) = 'session' "
            "OR (substr(creator, 1, 8) = 'api_key:' AND lower(workspace_type) = 'custom')"
        )
        for (project_id,) in rows:
            try:
                project_workspace_root(project_id).mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError, RuntimeError):
                logger.warning(
                    "Cannot provision project workspace %s", project_id, exc_info=True
                )
            await conn.exec_driver_sql(
                "UPDATE chatui_projects SET workspace_type='project', workspace_path=NULL, workspace_key=NULL WHERE project_id=?",
                (project_id,),
            )
        await conn.exec_driver_sql(
            "UPDATE chatui_projects SET workspace_path=NULL WHERE substr(creator,1,8)='api_key:' AND workspace_path IS NOT NULL"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_project_workspace ON chatui_projects (creator, workspace_key)"
        )
        # Preserve every legacy board and session. The oldest binding wins
        # and additional projects stay unavailable until explicitly relocated.
        rows = await conn.exec_driver_sql(
            "SELECT project_id,workspace_type,workspace_path FROM chatui_projects "
            "WHERE workspace_key IS NULL AND NOT workspace_conflict ORDER BY inner_id"
        )
        for project_id, mode, path in rows:
            try:
                root = (
                    workspace_path_to_root(path)
                    if mode == "custom"
                    else project_workspace_root(project_id)
                )
            except (OSError, ValueError, RuntimeError, TypeError):
                logger.warning("Unavailable project workspace %s", project_id)
                continue
            result = await conn.exec_driver_sql(
                "UPDATE OR IGNORE chatui_projects SET workspace_key=? WHERE project_id=?",
                (os.path.normcase(root), project_id),
            )
            if not result.rowcount:
                await conn.exec_driver_sql(
                    "UPDATE chatui_projects SET workspace_conflict=1 WHERE project_id=?",
                    (project_id,),
                )

    async def _ensure_chatui_project_spcode_columns(self, conn) -> None:
        """Ensure chatui_projects has spcode integration columns (BOOLEAN)."""
        result = await conn.execute(text("PRAGMA table_info(chatui_projects)"))
        columns = {row[1] for row in result.fetchall()}

        # spcode 集成（2026-07-28）：自动加载 / 强制 / 无 codegraph 三个开关。
        # Task 1 在 SQLModel 上新增了这些字段；新库由 metadata.create_all 自动建出，
        # 老库需要在这里补齐，否则 insert/update 会因缺列失败。
        if "spcode_auto_load" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN spcode_auto_load BOOLEAN NOT NULL DEFAULT 1"
                )
            )
        if "spcode_force" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN spcode_force BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        if "spcode_no_codegraph" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN spcode_no_codegraph BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        # 2026-09-09：ProjectDialog 的加载步骤改成正向 chip 后新增
        # no_agentsmd（跳过 AGENTS.md 子步骤），同样需要给老库补列。
        if "spcode_no_agentsmd" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN spcode_no_agentsmd BOOLEAN NOT NULL DEFAULT 0"
                )
            )

    async def _ensure_session_project_relation_position_column(self, conn) -> None:
        """Add and backfill the explicit ``position`` ordering column.

        2026-08-14 (elecvoid243): project sessions were previously ordered by
        ``PlatformSession.updated_at``; the new ``position`` column makes the
        order explicit so drag-to-position inserts survive a reload. Existing
        relations keep their old visual order by backfilling sequential
        positions (0 = top) in ``updated_at`` descending order.
        """
        result = await conn.execute(
            text("PRAGMA table_info(session_project_relations)")
        )
        columns = {row[1] for row in result.fetchall()}

        if "position" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE session_project_relations "
                    "ADD COLUMN position INTEGER NOT NULL DEFAULT 0"
                )
            )

            # Backfill once (position defaults to 0 for all rows, which would
            # collapse their relative order into a tie). Group by project and
            # assign 0..n-1 using the pre-existing updated_at order so existing
            # projects keep their old visual order.
            rows_result = await conn.execute(
                text(
                    "SELECT r.id, r.project_id, s.updated_at "
                    "FROM session_project_relations AS r "
                    "JOIN platform_sessions AS s "
                    "ON s.session_id = r.session_id "
                    "ORDER BY r.project_id ASC, s.updated_at DESC, r.id ASC"
                )
            )
            rows = rows_result.fetchall()
            positions_by_project: dict[str, int] = {}
            for row in rows:
                project_id = row[1]
                next_position = positions_by_project.get(project_id, 0)
                await conn.execute(
                    text(
                        "UPDATE session_project_relations "
                        "SET position = :position WHERE id = :id"
                    ),
                    {"position": next_position, "id": row[0]},
                )
                positions_by_project[project_id] = next_position + 1

    # ====
    # Platform Statistics
    # ====

    async def insert_platform_stats(
        self,
        platform_id,
        platform_type,
        count=1,
        timestamp=None,
    ) -> None:
        """Increment one platform statistic.

        Args:
            platform_id: Platform identifier.
            platform_type: Adapter type.
            count: Number of events to add.
            timestamp: Stored timestamp, defaulting to the current local hour.
        """
        if timestamp is None:
            timestamp = datetime.now().replace(minute=0, second=0, microsecond=0)
        await self.insert_platform_stats_batch(
            {(timestamp, platform_id, platform_type): count}
        )

    async def insert_platform_stats_batch(
        self, counts: dict[tuple[datetime, str, str], int]
    ) -> None:
        """Increment all supplied platform counters in a single transaction.

        Args:
            counts: Increments keyed by timestamp, platform ID and adapter type.
        """
        if not counts:
            return
        async with self.get_db() as session, session.begin():
            await session.execute(
                text("""
                INSERT INTO platform_stats (timestamp, platform_id, platform_type, count)
                VALUES (:timestamp, :platform_id, :platform_type, :count)
                ON CONFLICT(timestamp, platform_id, platform_type) DO UPDATE SET
                    count = platform_stats.count + EXCLUDED.count
                """),
                [
                    {
                        "timestamp": timestamp,
                        "platform_id": platform_id,
                        "platform_type": platform_type,
                        "count": count,
                    }
                    for (timestamp, platform_id, platform_type), count in counts.items()
                ],
            )

    async def count_platform_stats(self) -> int:
        """Count the number of platform statistics records."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(func.count(col(PlatformStat.platform_id))).select_from(
                    PlatformStat,
                ),
            )
            count = result.scalar_one_or_none()
            return count if count is not None else 0

    async def get_platform_stats(self, offset_sec: int = 86400) -> list[PlatformStat]:
        """Get platform statistics within the specified offset in seconds and group by platform_id."""
        async with self.get_db() as session:
            session: AsyncSession
            now = datetime.now()
            start_time = now - timedelta(seconds=offset_sec)
            result = await session.execute(
                text("""
                SELECT * FROM platform_stats
                WHERE timestamp >= :start_time
                GROUP BY platform_id
                ORDER BY timestamp DESC
                """),
                {"start_time": start_time},
            )
            return list(result.scalars().all())

    async def insert_provider_stat(
        self,
        *,
        umo: str,
        provider_id: str,
        provider_model: str | None = None,
        conversation_id: str | None = None,
        status: str = "completed",
        stats: dict | None = None,
        agent_type: str = "internal",
    ) -> ProviderStat:
        """Insert a provider stat record for a single agent response."""
        stats = stats or {}
        token_usage = stats.get("token_usage", {})

        token_input_other = int(token_usage.get("input_other", 0) or 0)
        token_input_cached = int(token_usage.get("input_cached", 0) or 0)
        token_output = int(token_usage.get("output", 0) or 0)

        start_time = float(stats.get("start_time", 0.0) or 0.0)
        end_time = float(stats.get("end_time", 0.0) or 0.0)
        time_to_first_token = float(stats.get("time_to_first_token", 0.0) or 0.0)

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                record = ProviderStat(
                    agent_type=agent_type,
                    status=status,
                    umo=umo,
                    conversation_id=conversation_id,
                    provider_id=provider_id,
                    provider_model=provider_model,
                    token_input_other=token_input_other,
                    token_input_cached=token_input_cached,
                    token_output=token_output,
                    start_time=start_time,
                    end_time=end_time,
                    time_to_first_token=time_to_first_token,
                )
                session.add(record)
                await session.flush()
                await session.refresh(record)
                return record

    # ====
    # Conversation Management
    # ====

    async def get_conversations(self, user_id=None, platform_id=None):
        async with self.get_db() as session:
            session: AsyncSession
            query = select(ConversationV2).where(_dashboard_conversation_visibility())

            if user_id:
                query = query.where(ConversationV2.user_id == user_id)
            if platform_id:
                query = query.where(ConversationV2.platform_id == platform_id)
            # order by
            query = query.order_by(desc(ConversationV2.created_at))
            result = await session.execute(query)

            return result.scalars().all()

    async def get_conversation_by_id(self, cid):
        async with self.get_db() as session:
            session: AsyncSession
            query = select(ConversationV2).where(
                ConversationV2.conversation_id == cid,
                _dashboard_conversation_visibility(),
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_all_conversations(self, page=1, page_size=20):
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(ConversationV2)
                .order_by(desc(ConversationV2.created_at))
                .offset(offset)
                .limit(page_size),
            )
            return result.scalars().all()

    async def get_filtered_conversations(
        self,
        page=1,
        page_size=20,
        platform_ids=None,
        search_query="",
        include_history=True,
        **kwargs,
    ):
        async with self.get_db() as session:
            session: AsyncSession
            # Build the base query with filters
            base_query = select(ConversationV2)
            conditions = [_dashboard_conversation_visibility()]

            if platform_ids:
                conditions.append(col(ConversationV2.platform_id).in_(platform_ids))
            # WebChat titles live on the platform session, not on the
            # conversation row, so the search also matches session titles.
            if search_query:
                escaped_search_query = json.dumps(
                    search_query,
                    ensure_ascii=True,
                )[1:-1]
                conditions.append(
                    or_(
                        col(ConversationV2.title).ilike(f"%{search_query}%"),
                        col(ConversationV2.user_id).ilike(f"%{search_query}%"),
                        col(ConversationV2.conversation_id).ilike(f"%{search_query}%"),
                        col(ConversationV2.content).ilike(f"%{search_query}%"),
                        col(ConversationV2.content).ilike(f"%{escaped_search_query}%"),
                        _webchat_session_title_match(search_query),
                    )
                )
            keyword_query = str(kwargs.get("keyword_query") or "").strip()
            if keyword_query:
                escaped_keyword_query = json.dumps(
                    keyword_query,
                    ensure_ascii=True,
                )[1:-1]
                conditions.append(
                    or_(
                        col(ConversationV2.title).ilike(f"%{keyword_query}%"),
                        col(ConversationV2.content).ilike(f"%{keyword_query}%"),
                        col(ConversationV2.content).ilike(f"%{escaped_keyword_query}%"),
                        _webchat_session_title_match(keyword_query),
                    )
                )
            message_types = kwargs.get("message_types") or []
            if message_types:
                conditions.append(
                    or_(
                        *(
                            col(ConversationV2.user_id).like(f"%:{msg_type}:%")
                            for msg_type in message_types
                        )
                    )
                )
            platforms = kwargs.get("platforms") or []
            if platforms:
                conditions.append(col(ConversationV2.platform_id).in_(platforms))
            exclude_ids = kwargs.get("exclude_ids") or []
            for exclude_id in exclude_ids:
                # Match the whole UMO or its platform segment only, so an id
                # like "astrbot" does not swallow platforms such as
                # "astrbotweb". Escape LIKE wildcards inside the id itself.
                escaped = (
                    exclude_id.replace("\\", "\\\\")
                    .replace("%", r"\%")
                    .replace("_", r"\_")
                )
                conditions.append(
                    not_(
                        or_(
                            col(ConversationV2.user_id) == exclude_id,
                            col(ConversationV2.user_id).like(
                                f"{escaped}:%", escape="\\"
                            ),
                        )
                    )
                )
            exclude_platforms = kwargs.get("exclude_platforms") or []
            if exclude_platforms:
                conditions.append(
                    not_(col(ConversationV2.platform_id).in_(exclude_platforms))
                )
            umo_query = str(kwargs.get("umo_query") or "").strip()
            if umo_query:
                conditions.append(col(ConversationV2.user_id).ilike(f"%{umo_query}%"))

            if conditions:
                base_query = base_query.where(*conditions)

            group_by_session = bool(kwargs.get("group_by_session", False))

            # Get total count matching the filters
            count_target = (
                func.distinct(ConversationV2.user_id)
                if group_by_session
                else ConversationV2.inner_conversation_id
            )
            count_query = select(func.count(count_target))
            if conditions:
                count_query = count_query.where(*conditions)
            total_count = await session.execute(count_query)
            total = total_count.scalar_one()

            # Get paginated results
            offset = (page - 1) * page_size
            sort_by = kwargs.get("sort_by", "created_at")
            sort_order = kwargs.get("sort_order", "desc")
            sort_column = (
                ConversationV2.updated_at
                if sort_by == "updated_at"
                else ConversationV2.created_at
            )
            order = sort_column.asc if sort_order == "asc" else sort_column.desc
            tie_breaker = (
                ConversationV2.inner_conversation_id.asc
                if sort_order == "asc"
                else ConversationV2.inner_conversation_id.desc
            )
            if group_by_session:
                session_sort = func.max(sort_column).label("session_sort")
                session_tie_breaker = func.max(
                    ConversationV2.inner_conversation_id
                ).label("session_tie_breaker")
                session_query = select(
                    ConversationV2.user_id,
                    session_sort,
                    session_tie_breaker,
                )
                if conditions:
                    session_query = session_query.where(*conditions)
                session_order = (
                    session_sort.asc if sort_order == "asc" else session_sort.desc
                )
                session_tie_order = (
                    session_tie_breaker.asc
                    if sort_order == "asc"
                    else session_tie_breaker.desc
                )
                session_rows = await session.execute(
                    session_query.group_by(ConversationV2.user_id)
                    .order_by(session_order())
                    .order_by(session_tie_order())
                    .offset(offset)
                    .limit(page_size)
                )
                session_ids = [row[0] for row in session_rows.all()]
                if not session_ids:
                    return [], total
                session_rank = case(
                    {session_id: index for index, session_id in enumerate(session_ids)},
                    value=ConversationV2.user_id,
                    else_=len(session_ids),
                )
                result_query = (
                    base_query.where(col(ConversationV2.user_id).in_(session_ids))
                    .order_by(session_rank)
                    .order_by(order())
                    .order_by(tie_breaker())
                )
            else:
                result_query = (
                    base_query.order_by(order())
                    .order_by(tie_breaker())
                    .offset(offset)
                    .limit(page_size)
                )
            if not include_history:
                result_query = result_query.options(defer(ConversationV2.content))
            if (
                not group_by_session
                and sort_by == "created_at"
                and (len(platforms) > 1 or len(platform_ids or []) > 1)
            ):
                # SQLite may choose the narrow platform index for IN queries and
                # then materialize a temporary sort. Force the global ordering
                # index for multi-platform pages while keeping ORM row mapping.
                compiled = result_query.compile(
                    dialect=sqlite_dialect(paramstyle="named"),
                    compile_kwargs={"render_postcompile": True},
                )
                indexed_sql = compiled.string.replace(
                    "FROM conversations",
                    "FROM conversations INDEXED BY "
                    "ix_conversations_created_at_inner_id",
                    1,
                )
                conversation_columns = [
                    column
                    for column in ConversationV2.__table__.columns
                    if include_history or column.name != "content"
                ]
                result_query = select(ConversationV2).from_statement(
                    text(indexed_sql).columns(*conversation_columns),
                )
                if not include_history:
                    result_query = result_query.options(
                        defer(ConversationV2.content),
                    )
                result = await session.execute(result_query, compiled.params)
            else:
                result = await session.execute(result_query)
            conversations = result.scalars().all()

            return conversations, total

    async def get_conversation_platform_ids(self) -> list[str]:
        """Return distinct platform IDs referenced by conversation history.

        Returns:
            Sorted platform IDs that have at least one conversation.
        """
        async with self.get_db() as session:
            result = await session.execute(
                select(ConversationV2.platform_id)
                .distinct()
                .order_by(ConversationV2.platform_id)
            )
            return [platform_id for platform_id in result.scalars() if platform_id]

    async def create_conversation(
        self,
        user_id,
        platform_id,
        content=None,
        title=None,
        persona_id=None,
        cid=None,
        created_at=None,
        updated_at=None,
    ):
        kwargs = {}
        if cid:
            kwargs["conversation_id"] = cid
        if created_at:
            kwargs["created_at"] = created_at
        if updated_at:
            kwargs["updated_at"] = updated_at
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_conversation = ConversationV2(
                    user_id=user_id,
                    content=content or [],
                    platform_id=platform_id,
                    title=title,
                    persona_id=persona_id,
                    **kwargs,
                )
                session.add(new_conversation)
                return new_conversation

    async def update_conversation(
        self, cid, title=None, persona_id=None, content=None, token_usage=None
    ):
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = update(ConversationV2).where(
                    col(ConversationV2.conversation_id) == cid,
                    _dashboard_conversation_visibility(),
                )
                values = {}
                if title is not None:
                    values["title"] = title
                if persona_id is not None:
                    values["persona_id"] = persona_id
                if content is not None:
                    values["content"] = content
                if token_usage is not None:
                    values["token_usage"] = token_usage
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_conversation_by_id(cid)

    async def delete_conversation(self, cid) -> None:
        if (
            webchat_resource_owner.get() is not None
            and await self.get_conversation_by_id(cid) is None
        ):
            raise PermissionError("Resource is unavailable")
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.conversation_id) == cid,
                        _dashboard_conversation_visibility(),
                    ),
                )

    async def delete_conversations_by_user_id(self, user_id: str) -> None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.user_id) == user_id,
                        _dashboard_conversation_visibility(),
                    ),
                )

    async def get_session_conversations(
        self,
        page=1,
        page_size=20,
        search_query=None,
        platform=None,
    ) -> tuple[list[dict], int]:
        """Get paginated session conversations with joined conversation and persona details."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size

            base_query = (
                select(
                    col(Preference.scope_id).label("session_id"),
                    func.json_extract(Preference.value, "$.val").label(
                        "conversation_id",
                    ),  # type: ignore
                    col(ConversationV2.persona_id).label("persona_id"),
                    col(ConversationV2.title).label("title"),
                    col(Persona.persona_id).label("persona_name"),
                )
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    func.json_extract(Preference.value, "$.val")
                    == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Persona,
                    col(ConversationV2.persona_id) == Persona.persona_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 搜索筛选
            if search_query:
                search_pattern = f"%{search_query}%"
                base_query = base_query.where(
                    or_(
                        col(Preference.scope_id).ilike(search_pattern),
                        col(ConversationV2.title).ilike(search_pattern),
                        col(Persona.persona_id).ilike(search_pattern),
                    ),
                )

            # 平台筛选
            if platform:
                platform_pattern = f"{platform}:%"
                base_query = base_query.where(
                    col(Preference.scope_id).like(platform_pattern),
                )

            # 排序
            base_query = base_query.order_by(Preference.scope_id)

            # 分页结果
            result_query = base_query.offset(offset).limit(page_size)
            result = await session.execute(result_query)
            rows = result.fetchall()

            # 查询总数（应用相同的筛选条件）
            count_base_query = (
                select(func.count(col(Preference.scope_id)))
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    func.json_extract(Preference.value, "$.val")
                    == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Persona,
                    col(ConversationV2.persona_id) == Persona.persona_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 应用相同的搜索和平台筛选条件到计数查询
            if search_query:
                search_pattern = f"%{search_query}%"
                count_base_query = count_base_query.where(
                    or_(
                        col(Preference.scope_id).ilike(search_pattern),
                        col(ConversationV2.title).ilike(search_pattern),
                        col(Persona.persona_id).ilike(search_pattern),
                    ),
                )

            if platform:
                platform_pattern = f"{platform}:%"
                count_base_query = count_base_query.where(
                    col(Preference.scope_id).like(platform_pattern),
                )

            total_result = await session.execute(count_base_query)
            total = total_result.scalar() or 0

            sessions_data = [
                {
                    "session_id": row.session_id,
                    "conversation_id": row.conversation_id,
                    "persona_id": row.persona_id,
                    "title": row.title,
                    "persona_name": row.persona_name,
                }
                for row in rows
            ]
            return sessions_data, total

    async def insert_platform_message_history(
        self,
        platform_id,
        user_id,
        content,
        sender_id=None,
        sender_name=None,
        llm_checkpoint_id=None,
        max_messages=None,
    ):
        """Insert a new platform message history record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_history = PlatformMessageHistory(
                    platform_id=platform_id,
                    user_id=user_id,
                    content=content,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    llm_checkpoint_id=llm_checkpoint_id,
                )
                session.add(new_history)
                await session.flush()
                if max_messages is not None:
                    keep_ids = (
                        select(PlatformMessageHistory.id)
                        .where(
                            col(PlatformMessageHistory.platform_id) == platform_id,
                            col(PlatformMessageHistory.user_id) == user_id,
                        )
                        .order_by(desc(PlatformMessageHistory.id))
                        .limit(max(1, int(max_messages)))
                    )
                    await session.execute(
                        delete(PlatformMessageHistory).where(
                            col(PlatformMessageHistory.platform_id) == platform_id,
                            col(PlatformMessageHistory.user_id) == user_id,
                            col(PlatformMessageHistory.id).not_in(keep_ids),
                        )
                    )
                return new_history

    async def update_platform_message_history(
        self,
        message_id: int,
        content: dict | None = None,
        llm_checkpoint_id: str | None = None,
    ) -> None:
        """Update a platform message history record."""
        values = {}
        if content is not None:
            values["content"] = content
        if llm_checkpoint_id is not None:
            values["llm_checkpoint_id"] = llm_checkpoint_id
        if not values:
            return

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(PlatformMessageHistory)
                    .where(col(PlatformMessageHistory.id) == message_id)
                    .values(**values)
                )

    async def delete_platform_message_history_by_id(self, message_id: int) -> None:
        """Delete a platform message history record by ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(PlatformMessageHistory).where(
                        col(PlatformMessageHistory.id) == message_id
                    )
                )

    async def delete_platform_message_offset(
        self,
        platform_id,
        user_id,
        offset_sec=86400,
    ) -> None:
        """Delete platform message history records newer than the specified offset."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # created_at stores UTC wall-clock values, so compare in UTC.
                now = datetime.now(timezone.utc)
                cutoff_time = now - timedelta(seconds=offset_sec)
                await session.execute(
                    delete(PlatformMessageHistory).where(
                        col(PlatformMessageHistory.platform_id) == platform_id,
                        col(PlatformMessageHistory.user_id) == user_id,
                        col(PlatformMessageHistory.created_at) >= cutoff_time,
                    ),
                )

    async def get_platform_message_history(
        self,
        platform_id,
        user_id,
        page=1,
        page_size=20,
        before_id=None,
    ):
        """Get platform message history records.

        Records come back newest-first by ``id`` (insertion order); callers
        reverse them when they need ascending order.

        Args:
            platform_id: Platform instance ID.
            user_id: Unified message origin for the group.
            page: 1-based page number. Ignored when ``before_id`` is set.
            page_size: Number of rows per page.
            before_id: Exclusive cursor; only records with a smaller id are
                returned. None starts from the newest rows.
        """
        async with self.get_db() as session:
            session: AsyncSession
            # Cursor column and ORDER BY column must agree, otherwise the page
            # boundaries skip or repeat rows whenever `created_at` order drifts
            # from insertion order (which would also drift the absolute indices
            # `get_message_markers` derives from those boundaries). Ordering by
            # `id` additionally lets the (platform_id, user_id, id) index serve
            # a cursor page as a range scan instead of sort + offset.
            query = (
                select(PlatformMessageHistory)
                .where(
                    PlatformMessageHistory.platform_id == platform_id,
                    PlatformMessageHistory.user_id == user_id,
                )
                .order_by(desc(PlatformMessageHistory.id))
            )
            if before_id is not None:
                # Exclusive and self-anchored: `page` carries no meaning here,
                # so the offset is deliberately not applied.
                result = await session.execute(
                    query.where(PlatformMessageHistory.id < before_id).limit(page_size)
                )
            else:
                offset = (page - 1) * page_size
                result = await session.execute(query.offset(offset).limit(page_size))
            return result.scalars().all()

    async def count_platform_message_history(
        self,
        platform_id,
        user_id,
        before_id=None,
    ) -> int:
        """Count platform message history records.

        Args:
            platform_id: Platform instance ID.
            user_id: Unified message origin for the group.
            before_id: When set, only count records with a smaller id.

        Returns:
            Number of matching records.
        """
        async with self.get_db() as session:
            session: AsyncSession
            query = (
                select(func.count())
                .select_from(PlatformMessageHistory)
                .where(
                    PlatformMessageHistory.platform_id == platform_id,
                    PlatformMessageHistory.user_id == user_id,
                )
            )
            if before_id is not None:
                query = query.where(PlatformMessageHistory.id < before_id)
            result = await session.execute(query)
            return int(result.scalar_one() or 0)

    async def get_platform_message_history_by_id(
        self, message_id: int
    ) -> PlatformMessageHistory | None:
        """Get a platform message history record by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformMessageHistory).where(
                PlatformMessageHistory.id == message_id
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_session_branch_relations(
        self,
        session_ids: set[str] | None = None,
        creator: str | None = None,
    ) -> list[SessionBranchRelation]:
        """Return branch edges whose child session is not archived.

        Reads the metadata table, never message content, so the cost stays
        flat as histories grow. Archived children are filtered here so the
        sidebar never renders relations for hidden sessions.

        Args:
            session_ids: Restrict results to edges touching these sessions.
            creator: Restrict both endpoints to this WebChat owner.

        Returns:
            Branch relation rows ordered by child session ID.
        """
        if session_ids is not None and not session_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            query = (
                select(SessionBranchRelation)
                .join(
                    PlatformSession,
                    col(PlatformSession.session_id)
                    == col(SessionBranchRelation.child_session_id),
                )
                .where(col(PlatformSession.archived) == 0)
                .order_by(col(SessionBranchRelation.child_session_id))
            )
            if session_ids is not None:
                query = query.where(
                    or_(
                        col(SessionBranchRelation.child_session_id).in_(session_ids),
                        col(SessionBranchRelation.source_session_id).in_(session_ids),
                    )
                )
            if creator is not None:
                source = aliased(PlatformSession)
                query = query.join(
                    source,
                    col(source.session_id)
                    == col(SessionBranchRelation.source_session_id),
                ).where(
                    col(PlatformSession.creator) == creator,
                    col(PlatformSession.platform_id) == "webchat",
                    col(source.creator) == creator,
                    col(source.platform_id) == "webchat",
                )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def upsert_session_branch_relation(
        self,
        child_session_id: str,
        source_session_id: str,
        source_message_id: int | None,
    ) -> None:
        """Insert or replace the branch edge owned by a child session.

        Args:
            child_session_id: Session created by the branch.
            source_session_id: Session the context was inherited from.
            source_message_id: Message the branch was cut at, if known.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                existing = await session.get(SessionBranchRelation, child_session_id)
                if existing is None:
                    session.add(
                        SessionBranchRelation(
                            child_session_id=child_session_id,
                            source_session_id=source_session_id,
                            source_message_id=source_message_id,
                        )
                    )
                else:
                    existing.source_session_id = source_session_id
                    existing.source_message_id = source_message_id

    async def create_webchat_thread(
        self,
        creator: str,
        parent_session_id: str,
        parent_message_id: int,
        base_checkpoint_id: str,
        selected_text: str,
        kind: str = "side",
    ) -> WebChatThread:
        """Create a WebChat side thread."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                thread = WebChatThread(
                    creator=creator,
                    parent_session_id=parent_session_id,
                    parent_message_id=parent_message_id,
                    base_checkpoint_id=base_checkpoint_id,
                    selected_text=selected_text,
                    kind=kind,
                )
                session.add(thread)
                await session.flush()
                await session.refresh(thread)
                return thread

    async def get_webchat_thread_by_id(
        self,
        thread_id: str,
    ) -> WebChatThread | None:
        """Get a WebChat side thread by thread_id."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(WebChatThread).where(WebChatThread.thread_id == thread_id)
            )
            return result.scalar_one_or_none()

    async def get_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
        creator: str | None = None,
    ) -> list[WebChatThread]:
        """Get side threads for a parent WebChat session."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(WebChatThread).where(
                WebChatThread.parent_session_id == parent_session_id
            )
            if creator is not None:
                query = query.where(WebChatThread.creator == creator)
            query = query.order_by(col(WebChatThread.created_at))
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_webchat_thread_by_parent_message_and_text(
        self,
        parent_session_id: str,
        parent_message_id: int,
        selected_text: str,
        creator: str | None = None,
    ) -> WebChatThread | None:
        """Get an existing side thread for the same selected text."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(WebChatThread).where(
                WebChatThread.parent_session_id == parent_session_id,
                WebChatThread.parent_message_id == parent_message_id,
                WebChatThread.selected_text == selected_text,
            )
            if creator is not None:
                query = query.where(WebChatThread.creator == creator)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    @staticmethod
    def _invalidate_thread_approvals(thread_ids: list[str]) -> None:
        """Invalidate approvals after bulk SQL deletes bypass ORM row events.

        Args:
            thread_ids: Deleted side chat identifiers.
        """
        from astrbot.core.tools.file_approval import registry

        for thread_id in thread_ids:
            registry.invalidate(session_id=thread_id, reason="side chat deleted")

    async def delete_webchat_thread(self, thread_id: str) -> None:
        """Delete a WebChat side thread."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id) == thread_id
                    )
                )
        self._invalidate_thread_approvals([thread_id])

    async def delete_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
        *,
        creator: str | None = None,
    ) -> list[str]:
        """Delete side threads owned by the caller under a parent session.

        Args:
            parent_session_id: Parent session identifier.
            creator: Required owner for account-backed deletion, or None for maintenance.

        Returns:
            Identifiers of the deleted threads.
        """
        threads = await self.get_webchat_threads_by_parent_session(
            parent_session_id, creator=creator
        )
        thread_ids = [thread.thread_id for thread in threads]
        if not thread_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id).in_(thread_ids)
                    )
                )
        self._invalidate_thread_approvals(thread_ids)
        return thread_ids

    async def delete_webchat_threads_by_parent_message_ids(
        self,
        parent_session_id: str,
        parent_message_ids: list[int],
        *,
        creator: str | None = None,
    ) -> list[str]:
        """Delete owned threads linked to messages in one parent session.

        Args:
            parent_session_id: Parent session identifier.
            parent_message_ids: Message identifiers whose threads should be removed.
            creator: Required owner for account-backed deletion, or None for maintenance.

        Returns:
            Identifiers of the deleted threads.
        """
        if not parent_message_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            query = select(WebChatThread.thread_id).where(
                WebChatThread.parent_session_id == parent_session_id,
                col(WebChatThread.parent_message_id).in_(parent_message_ids),
            )
            if creator is not None:
                query = query.where(WebChatThread.creator == creator)
            result = await session.execute(query)
            thread_ids = list(result.scalars().all())
        if not thread_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id).in_(thread_ids)
                    )
                )
        self._invalidate_thread_approvals(thread_ids)
        return thread_ids

    async def insert_attachment(self, path, type, mime_type):
        """Insert a new attachment record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                if webchat_resource_owner.get() is not None:
                    foreign = await session.execute(
                        select(Attachment.attachment_id).where(
                            Attachment.path == path,
                            _dashboard_attachment_visibility().is_not(True),
                        )
                    )
                    if foreign.first() is not None:
                        raise PermissionError("Attachment is unavailable")
                new_attachment = Attachment(
                    path=path,
                    owner=webchat_resource_owner.get(),
                    type=type,
                    mime_type=mime_type,
                )
                session.add(new_attachment)
                return new_attachment

    async def get_attachment_by_id(self, attachment_id):
        """Get an attachment by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Attachment).where(
                Attachment.attachment_id == attachment_id,
                _dashboard_attachment_visibility(),
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_attachment_by_path(self, path: str) -> Attachment | None:
        """Resolve an owned attachment for the legacy filename download entry.

        Args:
            path: Canonical path inside a Chat attachment directory.

        Returns:
            An accessible attachment, or None without exposing foreign metadata.
        """
        async with self.get_db() as session:
            result = await session.execute(
                select(Attachment).where(
                    Attachment.path == path, _dashboard_attachment_visibility()
                )
            )
            return result.scalars().first()

    async def get_attachments(
        self,
        attachment_ids: list[str],
        *,
        owner: str | None = None,
        unreferenced_only: bool = False,
    ) -> list:
        """Get the authorized subset of candidate attachment references.

        Args:
            attachment_ids: Candidate IDs from chat history.
            owner: Explicit trusted owner, otherwise the current runtime owner.
            unreferenced_only: Exclude attachments referenced by live owned chats.

        Returns:
            Accessible attachment records.
        """
        if not attachment_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Attachment).where(
                col(Attachment.attachment_id).in_(attachment_ids),
                _dashboard_attachment_visibility(owner),
            )
            if unreferenced_only:
                owner = owner if owner is not None else webchat_resource_owner.get()
                main_sessions = (
                    select(PlatformSession.session_id)
                    .where(
                        PlatformSession.platform_id
                        == PlatformMessageHistory.platform_id
                    )
                    .correlate(PlatformMessageHistory)
                )
                threads = (
                    select(WebChatThread.thread_id)
                    .join(
                        PlatformSession,
                        WebChatThread.parent_session_id == PlatformSession.session_id,
                    )
                    .where(PlatformSession.platform_id == "webchat")
                )
                if owner is not None:
                    main_sessions = main_sessions.where(
                        PlatformSession.creator == owner
                    )
                    threads = threads.where(
                        WebChatThread.creator == owner, PlatformSession.creator == owner
                    )
                # Only persisted references in live resources of this owner count.
                # A foreign or orphan history row must not pin another owner's file.
                parts = func.json_each(
                    PlatformMessageHistory.content, "$.message"
                ).table_valued("value", "type", joins_implicitly=True)
                part = case((parts.c.type == "object", parts.c.value), else_="{}")
                calls = func.json_each(part, "$.tool_calls").table_valued(
                    "value", "type", joins_implicitly=True
                )
                call = case((calls.c.type == "object", calls.c.value), else_="{}")
                images = func.json_each(call, "$.image_attachment_ids").table_valued(
                    "value", joins_implicitly=True
                )
                retained_tool_image = (
                    select(1)
                    .select_from(calls)
                    .select_from(images)
                    .where(images.c.value == Attachment.attachment_id)
                    .correlate(parts, Attachment)
                    .exists()
                )
                history_follow_up = func.json_tree(part, "$.activity").table_valued(
                    "value", "fullkey", joins_implicitly=True
                )
                retained_history_follow_up = (
                    select(1)
                    .select_from(history_follow_up)
                    .where(
                        func.replace(history_follow_up.c.fullkey, '"', "").like(
                            "$.activity[%].attachments[%].attachment_id"
                        ),
                        history_follow_up.c.value == Attachment.attachment_id,
                    )
                    .correlate(parts, Attachment)
                    .exists()
                )
                retained = (
                    select(1)
                    .select_from(PlatformMessageHistory)
                    .select_from(parts)
                    .where(
                        or_(
                            func.json_extract(part, "$.attachment_id")
                            == Attachment.attachment_id,
                            retained_tool_image,
                            retained_history_follow_up,
                        ),
                        or_(
                            (PlatformMessageHistory.platform_id == "webchat_thread")
                            & col(PlatformMessageHistory.user_id).in_(threads),
                            (PlatformMessageHistory.platform_id != "webchat_thread")
                            & col(PlatformMessageHistory.user_id).in_(main_sessions),
                        ),
                    )
                    .correlate(Attachment)
                    .exists()
                )
                trace_follow_up = func.json_tree(
                    WebChatSubagentRun.data, "$.activity"
                ).table_valued("value", "fullkey", joins_implicitly=True)
                webchat_sessions = select(PlatformSession.session_id).where(
                    PlatformSession.platform_id == "webchat"
                )
                if owner is not None:
                    webchat_sessions = webchat_sessions.where(
                        PlatformSession.creator == owner
                    )
                retained_trace_follow_up = (
                    select(1)
                    .select_from(WebChatSubagentRun)
                    .select_from(trace_follow_up)
                    .where(
                        or_(
                            col(WebChatSubagentRun.session_id).in_(webchat_sessions),
                            col(WebChatSubagentRun.session_id).in_(threads),
                        ),
                        func.replace(trace_follow_up.c.fullkey, '"', "").like(
                            "$.activity[%].attachments[%].attachment_id"
                        ),
                        trace_follow_up.c.value == Attachment.attachment_id,
                    )
                    .correlate(Attachment)
                    .exists()
                )
                query = query.where(~retained, ~retained_trace_follow_up)
            result = await session.execute(query)
            return list(result.scalars().all())

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment by its ID.

        Returns True if the attachment was deleted, False if it was not found.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = delete(Attachment).where(
                    col(Attachment.attachment_id) == attachment_id,
                    _dashboard_attachment_visibility(),
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount > 0

    async def delete_attachments(
        self, attachment_ids: list[str], *, owner: str | None = None
    ) -> int:
        """Delete only candidate records authorized for the same owner.

        Args:
            attachment_ids: Previously authorized candidate IDs.
            owner: Explicit trusted owner, otherwise the current runtime owner.

        Returns:
            Number of records deleted.
        """
        if not attachment_ids:
            return 0
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = delete(Attachment).where(
                    col(Attachment.attachment_id).in_(attachment_ids),
                    _dashboard_attachment_visibility(owner),
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount

    async def create_api_key(
        self,
        name: str,
        key_hash: str,
        key_prefix: str,
        scopes: list[str] | None,
        created_by: str,
        expires_at: datetime | None = None,
    ) -> ApiKey:
        """Create a new API key record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                api_key = ApiKey(
                    name=name,
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    scopes=scopes,
                    created_by=created_by,
                    expires_at=expires_at,
                )
                session.add(api_key)
                await session.flush()
                await session.refresh(api_key)
                return api_key

    async def list_api_keys(self) -> list[ApiKey]:
        """List all API keys."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ApiKey).order_by(desc(ApiKey.created_at))
            )
            return list(result.scalars().all())

    async def get_api_key_by_id(self, key_id: str) -> ApiKey | None:
        """Get an API key by key_id."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ApiKey).where(ApiKey.key_id == key_id)
            )
            return result.scalar_one_or_none()

    async def get_active_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        """Get an active API key by hash (not revoked, not expired)."""
        async with self.get_db() as session:
            session: AsyncSession
            now = datetime.now(timezone.utc)
            query = select(ApiKey).where(
                ApiKey.key_hash == key_hash,
                col(ApiKey.revoked_at).is_(None),
                or_(col(ApiKey.expires_at).is_(None), col(ApiKey.expires_at) > now),
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def touch_api_key(self, key_id: str) -> None:
        """Update last_used_at of an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(ApiKey)
                    .where(col(ApiKey.key_id) == key_id)
                    .values(last_used_at=datetime.now(timezone.utc)),
                )

    async def revoke_api_key(self, key_id: str) -> bool:
        """Revoke an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = (
                    update(ApiKey)
                    .where(col(ApiKey.key_id) == key_id)
                    .values(revoked_at=datetime.now(timezone.utc))
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount > 0

    async def delete_api_key(self, key_id: str) -> bool:
        """Delete an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                result = T.cast(
                    CursorResult,
                    await session.execute(
                        delete(ApiKey).where(col(ApiKey.key_id) == key_id)
                    ),
                )
                return result.rowcount > 0

    async def insert_persona(
        self,
        persona_id,
        system_prompt,
        begin_dialogs=None,
        tools=None,
        skills=None,
        custom_error_message=None,
        folder_id=None,
        sort_order=0,
    ):
        """Insert a new persona record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_persona = Persona(
                    persona_id=persona_id,
                    system_prompt=system_prompt,
                    begin_dialogs=begin_dialogs or [],
                    tools=tools,
                    skills=skills,
                    custom_error_message=custom_error_message,
                    folder_id=folder_id,
                    sort_order=sort_order,
                )
                session.add(new_persona)
                await session.flush()
                await session.refresh(new_persona)
                return new_persona

    async def get_persona_by_id(self, persona_id):
        """Get a persona by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Persona).where(Persona.persona_id == persona_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_personas(self):
        """Get all personas for a specific bot."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Persona)
            result = await session.execute(query)
            return result.scalars().all()

    async def update_persona(
        self,
        persona_id,
        system_prompt=None,
        begin_dialogs=None,
        tools=NOT_GIVEN,
        skills=NOT_GIVEN,
        custom_error_message=NOT_GIVEN,
    ):
        """Update a persona's system prompt or begin dialogs."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = update(Persona).where(col(Persona.persona_id) == persona_id)
                values = {}
                if system_prompt is not None:
                    values["system_prompt"] = system_prompt
                if begin_dialogs is not None:
                    values["begin_dialogs"] = begin_dialogs
                if tools is not NOT_GIVEN:
                    values["tools"] = tools
                if skills is not NOT_GIVEN:
                    values["skills"] = skills
                if custom_error_message is not NOT_GIVEN:
                    values["custom_error_message"] = custom_error_message
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_persona_by_id(persona_id)

    async def delete_persona(self, persona_id) -> None:
        """Delete a persona by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Persona).where(col(Persona.persona_id) == persona_id),
                )

    # ====
    # Persona Folder Management
    # ====

    async def insert_persona_folder(
        self,
        name: str,
        parent_id: str | None = None,
        description: str | None = None,
        sort_order: int = 0,
    ) -> PersonaFolder:
        """Insert a new persona folder."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_folder = PersonaFolder(
                    name=name,
                    parent_id=parent_id,
                    description=description,
                    sort_order=sort_order,
                )
                session.add(new_folder)
                await session.flush()
                await session.refresh(new_folder)
                return new_folder

    async def get_persona_folder_by_id(self, folder_id: str) -> PersonaFolder | None:
        """Get a persona folder by its folder_id."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PersonaFolder).where(PersonaFolder.folder_id == folder_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_persona_folders(
        self, parent_id: str | None = None
    ) -> list[PersonaFolder]:
        """Get all persona folders, optionally filtered by parent_id.

        Args:
            parent_id: If None, returns root folders only. If specified, returns
                       children of that folder.
        """
        async with self.get_db() as session:
            session: AsyncSession
            if parent_id is None:
                # Get root folders (parent_id is NULL)
                query = (
                    select(PersonaFolder)
                    .where(col(PersonaFolder.parent_id).is_(None))
                    .order_by(col(PersonaFolder.sort_order), col(PersonaFolder.name))
                )
            else:
                query = (
                    select(PersonaFolder)
                    .where(PersonaFolder.parent_id == parent_id)
                    .order_by(col(PersonaFolder.sort_order), col(PersonaFolder.name))
                )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_all_persona_folders(self) -> list[PersonaFolder]:
        """Get all persona folders."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PersonaFolder).order_by(
                col(PersonaFolder.sort_order), col(PersonaFolder.name)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def update_persona_folder(
        self,
        folder_id: str,
        name: str | None = None,
        parent_id: T.Any = NOT_GIVEN,
        description: T.Any = NOT_GIVEN,
        sort_order: int | None = None,
    ) -> PersonaFolder | None:
        """Update a persona folder."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = update(PersonaFolder).where(
                    col(PersonaFolder.folder_id) == folder_id
                )
                values: dict[str, T.Any] = {}
                if name is not None:
                    values["name"] = name
                if parent_id is not NOT_GIVEN:
                    values["parent_id"] = parent_id
                if description is not NOT_GIVEN:
                    values["description"] = description
                if sort_order is not None:
                    values["sort_order"] = sort_order
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_persona_folder_by_id(folder_id)

    async def delete_persona_folder(self, folder_id: str) -> None:
        """Delete a folder, moving its direct personas and child folders to root.

        Descendant folders retain their contents and internal hierarchy.

        Args:
            folder_id: ID of the folder to delete.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # Move personas to root directory
                await session.execute(
                    update(Persona)
                    .where(col(Persona.folder_id) == folder_id)
                    .values(folder_id=None)
                )
                # Preserve child subtrees by moving them to the root directory.
                await session.execute(
                    update(PersonaFolder)
                    .where(col(PersonaFolder.parent_id) == folder_id)
                    .values(parent_id=None)
                )
                # Delete the folder
                await session.execute(
                    delete(PersonaFolder).where(
                        col(PersonaFolder.folder_id) == folder_id
                    ),
                )

    async def move_persona_to_folder(
        self, persona_id: str, folder_id: str | None
    ) -> Persona | None:
        """Move a persona to a folder (or root if folder_id is None)."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(Persona)
                    .where(col(Persona.persona_id) == persona_id)
                    .values(folder_id=folder_id)
                )
        return await self.get_persona_by_id(persona_id)

    async def get_personas_by_folder(
        self, folder_id: str | None = None
    ) -> list[Persona]:
        """Get all personas in a specific folder.

        Args:
            folder_id: If None, returns personas in root directory.
        """
        async with self.get_db() as session:
            session: AsyncSession
            if folder_id is None:
                query = (
                    select(Persona)
                    .where(col(Persona.folder_id).is_(None))
                    .order_by(col(Persona.sort_order), col(Persona.persona_id))
                )
            else:
                query = (
                    select(Persona)
                    .where(Persona.folder_id == folder_id)
                    .order_by(col(Persona.sort_order), col(Persona.persona_id))
                )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def batch_update_sort_order(
        self,
        items: list[dict],
    ) -> None:
        """Batch update sort_order for personas and/or folders.

        Args:
            items: List of dicts with keys:
                - id: The persona_id or folder_id
                - type: Either "persona" or "folder"
                - sort_order: The new sort_order value
        """
        if not items:
            return

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                for item in items:
                    item_id = item.get("id")
                    item_type = item.get("type")
                    sort_order = item.get("sort_order")

                    if item_id is None or item_type is None or sort_order is None:
                        continue

                    if item_type == "persona":
                        await session.execute(
                            update(Persona)
                            .where(col(Persona.persona_id) == item_id)
                            .values(sort_order=sort_order)
                        )
                    elif item_type == "folder":
                        await session.execute(
                            update(PersonaFolder)
                            .where(col(PersonaFolder.folder_id) == item_id)
                            .values(sort_order=sort_order)
                        )

    async def insert_preference_or_update(self, scope, scope_id, key, value):
        """Insert a new preference record or update if it exists."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = select(Preference).where(
                    Preference.scope == scope,
                    Preference.scope_id == scope_id,
                    Preference.key == key,
                )
                result = await session.execute(query)
                existing_preference = result.scalar_one_or_none()
                if (
                    scope == "chat_workspace"
                    and key == "active_worktree"
                    and (
                        existing_preference is None
                        or existing_preference.value != value
                    )
                ):
                    from astrbot.core.tools.file_approval import registry

                    registry.invalidate(
                        session_id=scope_id, reason="active worktree changed"
                    )
                if existing_preference:
                    existing_preference.value = value
                else:
                    new_preference = Preference(
                        scope=scope,
                        scope_id=scope_id,
                        key=key,
                        value=value,
                    )
                    session.add(new_preference)
                return existing_preference or new_preference

    async def get_preference(self, scope, scope_id, key):
        """Get a preference by key."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Preference).where(
                Preference.scope == scope,
                Preference.scope_id == scope_id,
                Preference.key == key,
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    def get_preference_sync(
        self,
        scope: str,
        scope_id: str,
        key: str,
    ) -> dict | None:
        """Synchronous point query for a single preference value.

        Uses a dedicated stdlib sqlite3 connection instead of the async
        SQLAlchemy pool, so deprecated synchronous SharedPreferences APIs never
        wait on (or deadlock against) the event-loop-owned pool. The database
        runs in WAL mode, so this short index lookup can read concurrently with
        the async writer.

        Args:
            scope: Preference scope.
            scope_id: Identifier within the preference scope.
            key: Preference key.

        Returns:
            The stored value dict (e.g. ``{"val": ...}``), or None if missing.
        """
        conn = sqlite3.connect(Path(self.db_path), timeout=30)
        try:
            row = conn.execute(
                "SELECT value FROM preferences "
                "WHERE scope = ? AND scope_id = ? AND key = ?",
                (scope, scope_id, key),
            ).fetchone()
            if row is None:
                return None
            value = row[0]
            return (
                json.loads(value)
                if isinstance(value, (str, bytes, bytearray))
                else value
            )
        finally:
            conn.close()

    def get_preferences_sync(
        self,
        scope: str,
        scope_id: str | None = None,
        key: str | None = None,
    ) -> list[Preference]:
        """Synchronously query preferences within a scope.

        This compatibility path uses a dedicated sqlite3 connection instead of
        the async SQLAlchemy pool. It only loads the range explicitly requested
        by the deprecated synchronous API and is never called during startup.

        Args:
            scope: Preference scope to query.
            scope_id: Optional identifier within the scope.
            key: Optional preference key.

        Returns:
            Preferences matching the supplied filters.
        """
        query = "SELECT scope, scope_id, key, value FROM preferences WHERE scope = ?"
        params: list[str] = [scope]
        if scope_id is not None:
            query += " AND scope_id = ?"
            params.append(scope_id)
        if key is not None:
            query += " AND key = ?"
            params.append(key)

        conn = sqlite3.connect(Path(self.db_path), timeout=30)
        try:
            rows = conn.execute(query, params).fetchall()
            preferences = []
            for row_scope, row_scope_id, row_key, row_value in rows:
                value = (
                    json.loads(row_value)
                    if isinstance(row_value, (str, bytes, bytearray))
                    else row_value
                )
                preferences.append(
                    Preference(
                        scope=row_scope,
                        scope_id=row_scope_id,
                        key=row_key,
                        value=value,
                    )
                )
            return preferences
        finally:
            conn.close()

    async def get_preferences(self, scope=None, scope_id=None, key=None):
        """Get preferences, optionally filtered by scope, scope ID, or key."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Preference)
            if scope is not None:
                query = query.where(Preference.scope == scope)
            if scope_id is not None:
                query = query.where(Preference.scope_id == scope_id)
            if key is not None:
                query = query.where(Preference.key == key)
            result = await session.execute(query)
            return result.scalars().all()

    async def remove_preference(self, scope, scope_id, key) -> None:
        """Remove a preference by scope ID and key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Preference).where(
                        col(Preference.scope) == scope,
                        col(Preference.scope_id) == scope_id,
                        col(Preference.key) == key,
                    ),
                )
            if scope == "chat_workspace" and key == "active_worktree":
                from astrbot.core.tools.file_approval import registry

                registry.invalidate(
                    session_id=scope_id, reason="active worktree cleared"
                )
            await session.commit()

    async def clear_preferences(self, scope, scope_id) -> None:
        """Clear all preferences for a specific scope ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Preference).where(
                        col(Preference.scope) == scope,
                        col(Preference.scope_id) == scope_id,
                    ),
                )
            await session.commit()

    # ====
    # Command Configuration & Conflict Tracking
    # ====

    async def _run_in_tx(
        self,
        fn: Callable[[AsyncSession], Awaitable[TxResult]],
    ) -> TxResult:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                return await fn(session)

    @staticmethod
    def _apply_updates(model, **updates) -> None:
        for field, value in updates.items():
            if value is not None:
                setattr(model, field, value)

    @staticmethod
    def _new_command_config(
        handler_full_name: str,
        plugin_name: str,
        module_path: str,
        original_command: str,
        *,
        resolved_command: str | None = None,
        enabled: bool | None = None,
        keep_original_alias: bool | None = None,
        conflict_key: str | None = None,
        resolution_strategy: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_managed: bool | None = None,
    ) -> CommandConfig:
        return CommandConfig(
            handler_full_name=handler_full_name,
            plugin_name=plugin_name,
            module_path=module_path,
            original_command=original_command,
            resolved_command=resolved_command,
            enabled=True if enabled is None else enabled,
            keep_original_alias=False
            if keep_original_alias is None
            else keep_original_alias,
            conflict_key=conflict_key or original_command,
            resolution_strategy=resolution_strategy,
            note=note,
            extra_data=extra_data,
            auto_managed=bool(auto_managed),
        )

    @staticmethod
    def _new_command_conflict(
        conflict_key: str,
        handler_full_name: str,
        plugin_name: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolved_command: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_generated: bool | None = None,
    ) -> CommandConflict:
        return CommandConflict(
            conflict_key=conflict_key,
            handler_full_name=handler_full_name,
            plugin_name=plugin_name,
            status=status or "pending",
            resolution=resolution,
            resolved_command=resolved_command,
            note=note,
            extra_data=extra_data,
            auto_generated=bool(auto_generated),
        )

    async def get_command_configs(self) -> list[CommandConfig]:
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(select(CommandConfig))
            return list(result.scalars().all())

    async def get_command_config(
        self,
        handler_full_name: str,
    ) -> CommandConfig | None:
        async with self.get_db() as session:
            session: AsyncSession
            return await session.get(CommandConfig, handler_full_name)

    async def upsert_command_config(
        self,
        handler_full_name: str,
        plugin_name: str,
        module_path: str,
        original_command: str,
        *,
        resolved_command: str | None = None,
        enabled: bool | None = None,
        keep_original_alias: bool | None = None,
        conflict_key: str | None = None,
        resolution_strategy: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_managed: bool | None = None,
    ) -> CommandConfig:
        async def _op(session: AsyncSession) -> CommandConfig:
            config = await session.get(CommandConfig, handler_full_name)
            if not config:
                config = self._new_command_config(
                    handler_full_name,
                    plugin_name,
                    module_path,
                    original_command,
                    resolved_command=resolved_command,
                    enabled=enabled,
                    keep_original_alias=keep_original_alias,
                    conflict_key=conflict_key,
                    resolution_strategy=resolution_strategy,
                    note=note,
                    extra_data=extra_data,
                    auto_managed=auto_managed,
                )
                session.add(config)
            else:
                self._apply_updates(
                    config,
                    plugin_name=plugin_name,
                    module_path=module_path,
                    original_command=original_command,
                    resolved_command=resolved_command,
                    enabled=enabled,
                    keep_original_alias=keep_original_alias,
                    conflict_key=conflict_key,
                    resolution_strategy=resolution_strategy,
                    note=note,
                    extra_data=extra_data,
                    auto_managed=auto_managed,
                )
            await session.flush()
            await session.refresh(config)
            return config

        return await self._run_in_tx(_op)

    async def delete_command_config(self, handler_full_name: str) -> None:
        await self.delete_command_configs([handler_full_name])

    async def delete_command_configs(self, handler_full_names: list[str]) -> None:
        if not handler_full_names:
            return

        async def _op(session: AsyncSession) -> None:
            await session.execute(
                delete(CommandConfig).where(
                    col(CommandConfig.handler_full_name).in_(handler_full_names),
                ),
            )

        await self._run_in_tx(_op)

    async def list_command_conflicts(
        self,
        status: str | None = None,
    ) -> list[CommandConflict]:
        async with self.get_db() as session:
            session: AsyncSession
            query = select(CommandConflict)
            if status:
                query = query.where(CommandConflict.status == status)
            result = await session.execute(query)
            return list(result.scalars().all())

    async def upsert_command_conflict(
        self,
        conflict_key: str,
        handler_full_name: str,
        plugin_name: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolved_command: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_generated: bool | None = None,
    ) -> CommandConflict:
        async def _op(session: AsyncSession) -> CommandConflict:
            result = await session.execute(
                select(CommandConflict).where(
                    CommandConflict.conflict_key == conflict_key,
                    CommandConflict.handler_full_name == handler_full_name,
                ),
            )
            record = result.scalar_one_or_none()
            if not record:
                record = self._new_command_conflict(
                    conflict_key,
                    handler_full_name,
                    plugin_name,
                    status=status,
                    resolution=resolution,
                    resolved_command=resolved_command,
                    note=note,
                    extra_data=extra_data,
                    auto_generated=auto_generated,
                )
                session.add(record)
            else:
                self._apply_updates(
                    record,
                    plugin_name=plugin_name,
                    status=status,
                    resolution=resolution,
                    resolved_command=resolved_command,
                    note=note,
                    extra_data=extra_data,
                    auto_generated=auto_generated,
                )
            await session.flush()
            await session.refresh(record)
            return record

        return await self._run_in_tx(_op)

    async def delete_command_conflicts(self, ids: list[int]) -> None:
        if not ids:
            return

        async def _op(session: AsyncSession) -> None:
            await session.execute(
                delete(CommandConflict).where(col(CommandConflict.id).in_(ids)),
            )

        await self._run_in_tx(_op)

    # ====
    # Deprecated Methods
    # ====

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_base_stats(self, offset_sec=86400):
        """Get base statistics within the specified offset in seconds."""

        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                now = datetime.now()
                start_time = now - timedelta(seconds=offset_sec)
                result = await session.execute(
                    select(PlatformStat).where(PlatformStat.timestamp >= start_time),
                )
                all_datas = result.scalars().all()
                deprecated_stats = DeprecatedStats()
                for data in all_datas:
                    deprecated_stats.platform.append(
                        DeprecatedPlatformStat(
                            name=data.platform_id,
                            count=data.count,
                            timestamp=int(data.timestamp.timestamp()),
                        ),
                    )
                return deprecated_stats

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_total_message_count(self):
        """Get the total message count from platform statistics."""

        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                result = await session.execute(
                    select(func.sum(PlatformStat.count)).select_from(PlatformStat),
                )
                total_count = result.scalar_one_or_none()
                return total_count if total_count is not None else 0

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_grouped_base_stats(self, offset_sec=86400):
        # group by platform_id
        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                now = datetime.now()
                start_time = now - timedelta(seconds=offset_sec)
                result = await session.execute(
                    select(PlatformStat.platform_id, func.sum(PlatformStat.count))
                    .where(PlatformStat.timestamp >= start_time)
                    .group_by(PlatformStat.platform_id),
                )
                grouped_stats = result.all()
                deprecated_stats = DeprecatedStats()
                for platform_id, count in grouped_stats:
                    deprecated_stats.platform.append(
                        DeprecatedPlatformStat(
                            name=platform_id,
                            count=count,
                            timestamp=int(start_time.timestamp()),
                        ),
                    )
                return deprecated_stats

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    # ====
    # Platform Session Management
    # ====

    async def create_platform_session(
        self,
        creator: str,
        platform_id: str = "webchat",
        session_id: str | None = None,
        display_name: str | None = None,
        is_group: int = 0,
    ) -> PlatformSession:
        """Create a new Platform session."""
        if isinstance(session_id, str) and is_run_conversation_id(session_id):
            raise ValueError("Run conversation IDs are reserved")
        kwargs = {}
        if session_id:
            kwargs["session_id"] = session_id

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_session = PlatformSession(
                    creator=creator,
                    platform_id=platform_id,
                    display_name=display_name,
                    is_group=is_group,
                    **kwargs,
                )
                session.add(new_session)
                await session.flush()
                await session.refresh(new_session)
        if platform_id == "webchat":
            from astrbot.core.star.star_handler import notify_chatui_session_created

            await notify_chatui_session_created(new_session.session_id, creator)
        return new_session

    async def get_platform_session_by_id(
        self, session_id: str
    ) -> PlatformSession | None:
        """Get a Platform session by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformSession).where(
                PlatformSession.session_id == session_id,
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_platform_sessions_by_ids(
        self, session_ids: list[str]
    ) -> list[PlatformSession]:
        """Get platform sessions by IDs."""
        if not session_ids:
            return []

        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformSession).where(
                col(PlatformSession.session_id).in_(session_ids)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_platform_sessions_by_creator(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> list[dict]:
        """Get all Platform sessions for a specific creator (username) and optionally platform.

        Returns a list of dicts containing session info and project info (if session belongs to a project).
        """
        (
            sessions_with_projects,
            _,
        ) = await self.get_platform_sessions_by_creator_paginated(
            creator=creator,
            platform_id=platform_id,
            page=page,
            page_size=page_size,
            exclude_project_sessions=False,
        )
        return sessions_with_projects

    @staticmethod
    def _build_platform_sessions_query(
        creator: str,
        platform_id: str | None = None,
        exclude_project_sessions: bool = False,
        archived: bool | None = None,
        search: str | None = None,
    ):
        query = (
            select(
                PlatformSession,
                col(ChatUIProject.project_id),
                col(ChatUIProject.title).label("project_title"),
                col(ChatUIProject.emoji).label("project_emoji"),
            )
            .outerjoin(
                SessionProjectRelation,
                col(PlatformSession.session_id)
                == col(SessionProjectRelation.session_id),
            )
            .outerjoin(
                ChatUIProject,
                (
                    col(SessionProjectRelation.project_id)
                    == col(ChatUIProject.project_id)
                )
                & (col(ChatUIProject.creator) == creator),
            )
            .where(col(PlatformSession.creator) == creator)
        )

        if platform_id:
            query = query.where(PlatformSession.platform_id == platform_id)
        if exclude_project_sessions:
            query = query.where(col(ChatUIProject.project_id).is_(None))
        if archived is not None:
            # 2026-08-13 session archive: filter by the archived flag.
            query = query.where(col(PlatformSession.archived) == (1 if archived else 0))
        if search:
            # Case-insensitive substring filter on the display name. SQLite
            # ILIKE is ASCII-case-insensitive (Chinese has no case), matching
            # the previous Python-level `search.lower() in name.lower()`.
            query = query.where(PlatformSession.display_name.ilike(f"%{search}%"))

        return query

    @staticmethod
    def _rows_to_session_dicts(rows: T.Sequence[Row[tuple]]) -> list[dict]:
        sessions_with_projects = []
        for row in rows:
            platform_session = row[0]
            project_id = row[1]
            project_title = row[2]
            project_emoji = row[3]

            session_dict = {
                "session": platform_session,
                "project_id": project_id,
                "project_title": project_title,
                "project_emoji": project_emoji,
            }
            sessions_with_projects.append(session_dict)

        return sessions_with_projects

    async def get_platform_sessions_by_creator_paginated(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        exclude_project_sessions: bool = False,
        archived: bool | None = None,
        search: str | None = None,
        count_total: bool = True,
        session_ids: list[str] | None = None,
    ) -> tuple[list[dict], int]:
        """Get paginated Platform sessions for a creator with total count.

        Args:
            creator: Username owning the sessions.
            platform_id: Optional platform filter.
            page: 1-based page number.
            page_size: Number of sessions per page.
            exclude_project_sessions: When True, hide sessions that belong
                to a ChatUI project.
            archived: When None keep both states; True returns only archived
                sessions; False excludes archived sessions.
            search: Optional case-insensitive substring filter on the
                session display name, applied at the database layer.
            count_total: When False the matching-row count is skipped and
                0 is returned. The ChatUI sidebar only needs the page, so it
                avoids a second scan on every scroll.
            session_ids: Optional IDs to restrict the page to.

        Returns:
            tuple[list[dict], int]: (sessions_with_project_info, total_count);
            total_count is 0 when ``count_total`` is False.
        """
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size

            base_query = self._build_platform_sessions_query(
                creator=creator,
                platform_id=platform_id,
                exclude_project_sessions=exclude_project_sessions,
                archived=archived,
                search=search,
            )
            if session_ids is not None:
                base_query = base_query.where(
                    col(PlatformSession.session_id).in_(session_ids)
                )

            if count_total:
                total_result = await session.execute(
                    select(func.count()).select_from(base_query.subquery())
                )
                total = int(total_result.scalar_one() or 0)
            else:
                total = 0

            result_query = (
                base_query.order_by(
                    desc(PlatformSession.updated_at), col(PlatformSession.session_id)
                )
                .offset(offset)
                .limit(page_size)
            )
            result = await session.execute(result_query)

            sessions_with_projects = self._rows_to_session_dicts(result.all())
            return sessions_with_projects, total

    @staticmethod
    def _run_conversations_query(creator: str, archived: bool | None = None):
        """Build the owner-scoped root query shared by list, detail and archive.

        Args:
            creator: Authenticated Dashboard run owner.
            archived: Optional conversation visibility filter.

        Returns:
            A query for root runs and their optional archive flags.
        """
        snapshot = col(AgentWorkflowRun.snapshot)
        archive_id = col(AgentWorkflowRunArchive.run_id)
        query = (
            select(AgentWorkflowRun, archive_id.is_not(None).label("archived"))
            .outerjoin(
                AgentWorkflowRunArchive,
                archive_id == col(AgentWorkflowRun.run_id),
            )
            .where(
                col(AgentWorkflowRun.owner_username) == creator,
                snapshot["root_run_id"].as_string() == col(AgentWorkflowRun.run_id),
                snapshot["parent_run_id"].as_string().is_(None),
            )
        )
        if archived is not None:
            query = query.where(
                archive_id.is_not(None) if archived else archive_id.is_(None)
            )
        return query

    @staticmethod
    def _workflow_member_session_ids(creator: str):
        """Find the private Chat storage used by a workflow's execution members.

        Args:
            creator: Dashboard owner of the workflow executions.

        Returns:
            IDs from task snapshots, frozen teams and spawned team members.
        """
        owned = col(AgentWorkflowRun.owner_username) == creator
        snapshot = col(AgentWorkflowRun.snapshot)
        frozen = func.json_each(snapshot["members"].as_json()).table_valued("value")
        spawned = func.json_each(
            col(AgentWorkflowRun.state)["members"].as_json()
        ).table_valued("value")
        members = union_all(
            select(
                snapshot["member"]["session_id"].as_string().label("session_id")
            ).where(owned),
            select(func.json_extract(frozen.c.value, "$.member.session_id"))
            .select_from(AgentWorkflowRun)
            .join(frozen, literal(True))
            .where(owned),
            select(func.json_extract(spawned.c.value, "$.member.session_id"))
            .select_from(AgentWorkflowRun)
            .join(spawned, literal(True))
            .where(owned),
        ).subquery()
        return select(members.c.session_id).where(members.c.session_id.is_not(None))

    async def get_mixed_chat_session_ids(
        self,
        creator: str,
        platform_id: str | None,
        *,
        archived: bool = False,
        search: str | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[str], int]:
        """Order both session types before taking a sidebar snapshot or archive page.

        Args:
            creator: Authenticated Dashboard owner.
            platform_id: Optional chat platform filter.
            archived: Whether to include archived sessions.
            search: Optional title substring.
            offset: Starting position for a numbered archive page.
            limit: Archive page size, or None to capture all sidebar IDs.

        Returns:
            Ordered typed keys and the total count when paginating the archive.
        """
        chats = self._build_platform_sessions_query(
            creator, platform_id, not archived, archived, search
        ).with_only_columns(
            (literal("chat:") + col(PlatformSession.session_id)).label("key"),
            col(PlatformSession.updated_at).label("updated_at"),
        )
        if platform_id in (None, "", "webchat", "workflow_run"):
            if platform_id == "workflow_run":
                chats = chats.where(literal(False))
            else:
                chats = chats.where(
                    ~col(PlatformSession.session_id).in_(
                        self._workflow_member_session_ids(creator)
                    )
                )
            runs = self._run_conversations_query(creator, archived).with_only_columns(
                (literal("run:") + col(AgentWorkflowRun.run_id)).label("key"),
                col(AgentWorkflowRun.updated_at).label("updated_at"),
            )
            if search:
                runs = runs.where(
                    col(AgentWorkflowRun.snapshot)["definition"]["name"]
                    .as_string()
                    .ilike(f"%{search}%")
                )
            rows = union_all(chats, runs).subquery()
        else:
            rows = chats.subquery()

        query = select(rows.c.key).order_by(rows.c.updated_at.desc(), rows.c.key)
        async with self.get_db() as session:
            total = 0
            if limit is not None:
                await session.execute(text("BEGIN"))
                total = (
                    await session.execute(select(func.count()).select_from(rows))
                ).scalar_one()
                query = query.offset(offset).limit(limit)
            return list((await session.execute(query)).scalars()), total

    async def get_run_conversations(
        self, creator: str, run_ids: list[str], *, archived: bool | None = None
    ) -> list[dict]:
        """Load a page of authorized summaries without deserializing run snapshots.

        Args:
            creator: Authenticated Dashboard owner.
            run_ids: Requested root IDs.
            archived: Optional archive state filter.

        Returns:
            Current summaries with their persisted archive flags.
        """
        if not run_ids:
            return []
        snapshot = col(AgentWorkflowRun.snapshot)
        run_id = col(AgentWorkflowRun.run_id)
        control_status = col(AgentWorkflowControl.status)
        query = (
            self._run_conversations_query(creator, archived)
            .with_only_columns(
                run_id,
                col(AgentWorkflowRun.owner_username),
                col(AgentWorkflowRun.created_at),
                col(AgentWorkflowRun.updated_at),
                col(AgentWorkflowRunArchive.run_id).is_not(None).label("archived"),
                snapshot["asset_id"].as_string().label("asset_id"),
                snapshot["asset_version"].as_integer().label("asset_version"),
                snapshot["definition"]["name"].as_string().label("display_name"),
                func.coalesce(
                    snapshot["debug_fork"]["definition"]["draft_revision"].as_integer(),
                    snapshot["trial"]["draft_revision"].as_integer(),
                    snapshot["debug_fork"]["source"]["draft_revision"].as_integer(),
                ).label("draft_revision"),
                case(
                    (control_status == "paused", "paused"),
                    else_=col(AgentWorkflowRun.status),
                ).label("status"),
            )
            .outerjoin(AgentWorkflowControl, col(AgentWorkflowControl.run_id) == run_id)
            .where(run_id.in_(run_ids))
        )
        async with self.get_db() as session:
            result = await session.execute(query)
            return [dict(row) for row in result.mappings()]

    async def set_run_conversation_archived(
        self, creator: str, run_id: str, archived: bool
    ) -> bool:
        """Change sidebar visibility without writing to the run.

        Args:
            creator: Authenticated Dashboard owner.
            run_id: Root run whose conversation visibility is changing.
            archived: True to archive the conversation, False to restore it.

        Returns:
            Whether the root run exists and belongs to the owner.
        """
        root = (
            self._run_conversations_query(creator)
            .with_only_columns(col(AgentWorkflowRun.run_id))
            .where(col(AgentWorkflowRun.run_id) == run_id)
        )
        async with self.get_db() as session, session.begin():
            if archived:
                await session.execute(
                    sqlite_insert(AgentWorkflowRunArchive)
                    .from_select(["run_id"], root)
                    .on_conflict_do_nothing(index_elements=["run_id"])
                )
            else:
                await session.execute(
                    delete(AgentWorkflowRunArchive).where(
                        col(AgentWorkflowRunArchive.run_id).in_(root)
                    )
                )
            return (await session.execute(root)).scalar_one_or_none() is not None

    async def get_sidebar_session_ids(
        self, creator: str, platform_id: str | None
    ) -> list[str]:
        """Capture sidebar ordering without loading session details.

        Args:
            creator: Owner of the visible sessions.
            platform_id: Optional platform filter.

        Returns:
            Active, non-project session IDs in most recently updated order.
        """
        query = (
            self._build_platform_sessions_query(
                creator, platform_id, exclude_project_sessions=True, archived=False
            )
            # Workflow members keep their own WebChat storage under the run
            # owner. The "chats" sidebar scope lists every platform except
            # runs, so it must hide that storage exactly like the mixed list
            # does; otherwise switching scope would surface private member
            # conversations.
            .where(
                ~col(PlatformSession.session_id).in_(
                    self._workflow_member_session_ids(creator)
                )
            )
            .with_only_columns(col(PlatformSession.session_id))
            .order_by(desc(PlatformSession.updated_at), col(PlatformSession.session_id))
        )
        async with self.get_db() as session:
            result = await session.execute(query)
            return list(dict.fromkeys(result.scalars()))

    async def update_platform_session(
        self,
        session_id: str,
        display_name: str | None = None,
        archived: int | None = None,
    ) -> None:
        """Update a Platform session's timestamp and optionally other fields.

        Args:
            session_id: Session to update.
            display_name: New display name, or None to keep it.
            archived: New archived flag (0/1), or None to keep it.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                values: dict[str, T.Any] = {"updated_at": datetime.now(timezone.utc)}
                if display_name is not None:
                    values["display_name"] = display_name
                if archived is not None:
                    values["archived"] = archived

                await session.execute(
                    update(PlatformSession)
                    .where(col(PlatformSession.session_id) == session_id)
                    .values(**values),
                )
        if archived:
            from astrbot.core.tools.file_approval import registry

            registry.invalidate(session_id=session_id, reason="session archived")

    async def set_platform_session_starred(self, session_id: str, starred: int) -> None:
        """Set the starred flag of a Platform session.

        Unlike ``update_platform_session`` this deliberately keeps
        ``updated_at`` unchanged: the ChatUI session list is ordered by
        ``updated_at DESC``, so a bumped timestamp would jump the starred
        row to the top instead of merely marking it (see
        ``ChatService.set_session_star``).

        ``updated_at`` has a column-level ``onupdate`` (``TimestampMixin``),
        which fires on *any* update of the row, so the column is pinned to
        its own current value to opt out of that refresh.

        Args:
            session_id: Session to update.
            starred: New starred flag (1 to star, 0 to unstar).
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(PlatformSession)
                    .where(col(PlatformSession.session_id) == session_id)
                    .values(
                        starred=starred,
                        updated_at=col(PlatformSession.updated_at),
                    ),
                )

    async def set_platform_session_star_color(
        self, session_id: str, star_color: str | None
    ) -> None:
        """Set the mark color of a Platform session.

        Keeps ``updated_at`` pinned like
        ``set_platform_session_starred`` does: the ChatUI session list is
        ordered by ``updated_at DESC``, so a bumped timestamp would jump
        the marked row to the top instead of merely marking it.

        Args:
            session_id: Session to update.
            star_color: Hex color of the mark, or None to clear it.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(PlatformSession)
                    .where(col(PlatformSession.session_id) == session_id)
                    .values(
                        star_color=star_color,
                        updated_at=col(PlatformSession.updated_at),
                    ),
                )

    async def delete_platform_session(self, session_id: str) -> None:
        """Delete a Platform session by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(_delete_active_worktree(session_id))
                # Branch edges are metadata owned by the two sessions; drop
                # both directions so no orphan row survives the delete.
                await session.execute(
                    delete(SessionBranchRelation).where(
                        (col(SessionBranchRelation.child_session_id) == session_id)
                        | (col(SessionBranchRelation.source_session_id) == session_id)
                    ),
                )
                await session.execute(
                    delete(ChatSessionCreation).where(
                        (ChatSessionCreation.source_session_id == session_id)
                        | (
                            (ChatSessionCreation.connection_id == "")
                            & (ChatSessionCreation.session_id == session_id)
                            & (ChatSessionCreation.kind != "remote_agent")
                        )
                    ),
                )
                # Inbound Agent creation receipts let the original credential
                # verify a deletion without revealing arbitrary session existence.
                await session.execute(
                    delete(PlatformSession).where(
                        col(PlatformSession.session_id) == session_id,
                    ),
                )

        from astrbot.core.tools.file_approval import registry

        registry.invalidate(session_id=session_id, reason="session deleted")

    # ====
    # UMO Alias Management
    # ====

    async def upsert_umo_alias(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str | None,
        user_alias: str | None,
    ) -> UmoAlias:
        """Create or replace user-controlled alias metadata for a UMO.

        Args:
            umo: Unified message origin to name.
            creator_sender_id: Sender responsible for the manual alias update.
            auto_name: Latest name discovered from platform metadata.
            user_alias: User-controlled display alias.

        Returns:
            Persisted UMO alias record.
        """
        now = datetime.now(timezone.utc)
        statement = sqlite_insert(UmoAlias).values(
            umo=umo,
            creator_sender_id=creator_sender_id,
            auto_name=auto_name,
            user_alias=user_alias,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UmoAlias.umo],
            set_={
                "creator_sender_id": statement.excluded.creator_sender_id,
                "auto_name": statement.excluded.auto_name,
                "user_alias": statement.excluded.user_alias,
                "updated_at": now,
            },
        )
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(statement)
                result = await session.execute(
                    select(UmoAlias).where(col(UmoAlias.umo) == umo)
                )
                return result.scalar_one()

    async def upsert_umo_auto_name(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str,
    ) -> None:
        """Persist an automatic UMO name without changing its manual alias.

        Args:
            umo: Unified message origin to name.
            creator_sender_id: Sender that first caused the UMO to be recorded.
            auto_name: Name discovered from the inbound platform message.
        """
        now = datetime.now(timezone.utc)
        statement = sqlite_insert(UmoAlias).values(
            umo=umo,
            creator_sender_id=creator_sender_id,
            auto_name=auto_name,
            user_alias=None,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UmoAlias.umo],
            set_={
                "auto_name": statement.excluded.auto_name,
                "updated_at": now,
            },
            where=col(UmoAlias.auto_name).is_distinct_from(
                statement.excluded.auto_name
            ),
        )
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(statement)

    async def get_umo_alias(self, umo: str) -> UmoAlias | None:
        """Get alias metadata for one UMO."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(UmoAlias).where(col(UmoAlias.umo) == umo)
            )
            return result.scalar_one_or_none()

    async def get_umo_aliases(self, umos: list[str] | None = None) -> list[UmoAlias]:
        """Get alias metadata, optionally restricted to a UMO list."""
        if umos is not None and not umos:
            return []

        async with self.get_db() as session:
            session: AsyncSession
            query = select(UmoAlias)
            if umos is not None:
                query = query.where(col(UmoAlias.umo).in_(umos))
            result = await session.execute(query)
            return list(result.scalars().all())

    # ====
    # ChatUI Project Management
    # ====

    async def create_chatui_project(
        self,
        creator: str,
        title: str,
        emoji: str | None = "📁",
        description: str | None = None,
        workspace_type: str = "project",
        workspace_path: str | None = None,
    ) -> ChatUIProject:
        """Create a new ChatUI project.

        Args:
            creator: Username of the project creator.
            title: Title of the project.
            emoji: Emoji icon for the project.
            description: Description of the project.
            workspace_type: Workspace mode (project or custom).
            workspace_path: Custom workspace path.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                project = ChatUIProject(
                    creator=creator,
                    title=title,
                    emoji=emoji,
                    description=description,
                    workspace_type=workspace_type,
                    workspace_path=workspace_path,
                )
                from astrbot.core.workspace import (
                    project_workspace_root,
                    workspace_path_to_root,
                )

                if workspace_type == "project":
                    root = project_workspace_root(project.project_id)
                    root.mkdir(parents=True, exist_ok=True)
                elif workspace_type == "custom" and workspace_path:
                    root = workspace_path_to_root(workspace_path)
                else:
                    raise ValueError("Invalid project workspace type")
                project.workspace_key = os.path.normcase(root)
                await session.execute(
                    sqlite_insert(ChatUIProject)
                    .values(**project.model_dump(exclude={"inner_id"}))
                    .on_conflict_do_nothing(index_elements=["creator", "workspace_key"])
                )
                result = await session.execute(
                    select(ChatUIProject).where(
                        ChatUIProject.creator == creator,
                        ChatUIProject.workspace_key == project.workspace_key,
                    )
                )
                return result.scalar_one()

    async def get_chatui_project_by_id(self, project_id: str) -> ChatUIProject | None:
        """Get a ChatUI project by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ChatUIProject).where(
                    col(ChatUIProject.project_id) == project_id,
                ),
            )
            return result.scalar_one_or_none()

    async def get_chatui_projects_by_creator(
        self,
        creator: str,
        page: int = 1,
        page_size: int = 100,
    ) -> list[ChatUIProject]:
        """Get all ChatUI projects for a specific creator."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(ChatUIProject)
                .where(col(ChatUIProject.creator) == creator)
                .order_by(desc(ChatUIProject.updated_at))
                .limit(page_size)
                .offset(offset),
            )
            return list(result.scalars().all())

    async def update_chatui_project(
        self,
        project_id: str,
        title: str | None = None,
        emoji: str | None = None,
        description: str | None = None,
        workspace_type: str | None = None,
        workspace_path: str | None = None,
    ) -> None:
        """Update a ChatUI project.

        Args:
            project_id: The ID of the project to update.
            title: New title, or None to leave unchanged.
            emoji: New emoji, or None to leave unchanged.
            description: New description, or None to leave unchanged.
            workspace_type: New workspace type, or None to leave unchanged.
            workspace_path: New workspace path, or None to leave unchanged.
                Note: when workspace_type is not None, this is written
                unconditionally (see pre-existing behavior).
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                values: dict[str, T.Any] = {"updated_at": datetime.now(timezone.utc)}
                if title is not None:
                    values["title"] = title
                if emoji is not None:
                    values["emoji"] = emoji
                if description is not None:
                    values["description"] = description
                if workspace_type is not None:
                    from astrbot.core.workspace import (
                        project_workspace_root,
                        workspace_path_to_root,
                    )

                    await session.execute(text("BEGIN IMMEDIATE"))
                    existing = (
                        await session.execute(
                            select(ChatUIProject).where(
                                ChatUIProject.project_id == project_id
                            )
                        )
                    ).scalar_one()
                    if workspace_type == "project":
                        root = project_workspace_root(project_id)
                        if existing.workspace_type != "project":
                            root.mkdir(parents=True, exist_ok=True)
                    elif workspace_type == "custom" and workspace_path:
                        root = workspace_path_to_root(workspace_path)
                    else:
                        raise ValueError("Invalid project workspace type")
                    key = os.path.normcase(root)
                    collision = await session.execute(
                        select(ChatUIProject.project_id).where(
                            ChatUIProject.creator == existing.creator,
                            ChatUIProject.project_id != project_id,
                            ChatUIProject.workspace_key == key,
                        )
                    )
                    if collision.first():
                        raise ValueError("Workspace already belongs to another project")
                    values["workspace_key"] = key
                    values["workspace_conflict"] = False
                    values["workspace_type"] = workspace_type
                    values["workspace_path"] = workspace_path

                await session.execute(
                    update(ChatUIProject)
                    .where(col(ChatUIProject.project_id) == project_id)
                    .values(**values),
                )
        if workspace_type is not None:
            from astrbot.core.tools.file_approval import registry

            registry.invalidate(
                project_id=project_id, reason="project workspace changed"
            )

    async def delete_chatui_project(self, project_id: str) -> None:
        """Delete a ChatUI project by its ID."""
        from astrbot.core.workspace import ACTIVE_WORKTREE_KEY

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # Membership and activation end together. A dedicated checkout
                # remains owned by its branch session until that session is deleted.
                await session.execute(
                    delete(Preference).where(
                        col(Preference.scope) == "chat_workspace",
                        col(Preference.key) == ACTIVE_WORKTREE_KEY,
                        col(Preference.value)["project_id"].as_string() == project_id,
                    )
                )
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.project_id) == project_id,
                    ),
                )
                # Then delete the project
                await session.execute(
                    delete(ProjectTodo).where(col(ProjectTodo.project_id) == project_id)
                )
                await session.execute(
                    delete(ChatUIProject).where(
                        col(ChatUIProject.project_id) == project_id,
                    ),
                )
        from astrbot.core.tools.file_approval import registry

        registry.invalidate(project_id=project_id, reason="project deleted")

    async def add_session_to_project(
        self,
        session_id: str,
        project_id: str,
        position: int | None = None,
        *,
        active_worktree: dict[str, str] | None = None,
    ) -> SessionProjectRelation:
        """Add a session to a project, optionally at an ordered position.

        Args:
            session_id: Session to associate with the project.
            project_id: Target project.
            active_worktree: Verified linked checkout to activate in the
                same transaction as the project change.
            position: 0-based index in the project's *visible* session list
                (0 = top). ``None`` prepends the session to the top, matching
                the old "newest first" ordering. The remaining sessions are
                shifted down so positions stay contiguous. Archived sessions
                keep their relations but are hidden from the ChatUI list, so
                the index is mapped onto the full relation list by counting
                only non-archived rows.

        Returns:
            The created (or re-created) relation.

        Raises:
            No explicit error for invalid positions; ``position`` is clamped
            to ``[0, len(project_sessions)]``.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                same_project = select(SessionProjectRelation).where(
                    col(SessionProjectRelation.session_id) == session_id,
                    col(SessionProjectRelation.project_id) == project_id,
                )
                existing = (await session.execute(same_project)).scalar_one_or_none()
                if active_worktree is not None or existing is None:
                    from astrbot.core.tools.file_approval import registry

                    registry.invalidate(
                        session_id=session_id, reason="project or worktree changed"
                    )
                if active_worktree is not None:
                    from astrbot.core.workspace import ACTIVE_WORKTREE_KEY

                    await session.execute(_delete_active_worktree(session_id))
                    session.add(
                        Preference(
                            scope="chat_workspace",
                            scope_id=session_id,
                            key=ACTIVE_WORKTREE_KEY,
                            value={**active_worktree, "project_id": project_id},
                        )
                    )
                    if existing is not None and position is None:
                        return existing
                else:
                    # Reordering a project session must preserve its selection.
                    await session.execute(
                        _delete_active_worktree(session_id).where(
                            ~same_project.exists()
                        )
                    )
                # Move between projects / reorder within the same project:
                # drop any existing relation first, then re-insert.
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.session_id) == session_id,
                    ),
                )
                ordered_result = await session.execute(
                    select(
                        SessionProjectRelation,
                        col(PlatformSession.archived),
                    )
                    .join(
                        PlatformSession,
                        col(PlatformSession.session_id)
                        == col(SessionProjectRelation.session_id),
                    )
                    .where(
                        col(SessionProjectRelation.project_id) == project_id,
                    )
                    .order_by(
                        col(SessionProjectRelation.position).asc(),
                        col(SessionProjectRelation.id).asc(),
                    ),
                )
                rows = list(ordered_result.all())
                ordered = [relation for relation, _ in rows]

                if position is None:
                    insert_index = 0
                else:
                    # ``position`` counts only non-archived rows (the ChatUI
                    # hides archived sessions); map it back onto the full
                    # relation list so the session lands where the user sees it.
                    insert_index = len(ordered)
                    visible_seen = 0
                    for row_index, (_, archived) in enumerate(rows):
                        if archived:
                            continue
                        if visible_seen == position:
                            insert_index = row_index
                            break
                        visible_seen += 1

                relation = SessionProjectRelation(
                    session_id=session_id,
                    project_id=project_id,
                    position=0,
                )
                ordered.insert(insert_index, relation)
                for index, item in enumerate(ordered):
                    item.position = index

                session.add(relation)
                await session.flush()
                await session.refresh(relation)
                return relation

    async def remove_session_from_project(self, session_id: str) -> None:
        """Remove a session from its project."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(_delete_active_worktree(session_id))
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.session_id) == session_id,
                    ),
                )
        from astrbot.core.tools.file_approval import registry

        registry.invalidate(session_id=session_id, reason="project removed")

    async def get_project_sessions(
        self,
        project_id: str,
        page: int = 1,
        page_size: int = 100,
        exclude_archived: bool = False,
    ) -> list[PlatformSession]:
        """Get all sessions in a project.

        Args:
            project_id: Target project.
            page: 1-based page number.
            page_size: Sessions per page.
            exclude_archived: When True, hide archived sessions from the
                project session list.
        """
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            query = (
                select(PlatformSession)
                .join(
                    SessionProjectRelation,
                    col(PlatformSession.session_id)
                    == col(SessionProjectRelation.session_id),
                )
                .where(col(SessionProjectRelation.project_id) == project_id)
            )
            if exclude_archived:
                query = query.where(col(PlatformSession.archived) == 0)
            result = await session.execute(
                query.order_by(
                    col(SessionProjectRelation.position).asc(),
                    desc(PlatformSession.updated_at),
                )
                .limit(page_size)
                .offset(offset),
            )
            return list(result.scalars().all())

    async def get_project_by_session(
        self, session_id: str, creator: str | None
    ) -> ChatUIProject | None:
        """Get the project that a session belongs to.

        Args:
            session_id: Persisted parent session ID.
            creator: Project owner filter, or None to inspect the actual association.

        Returns:
            The associated project, if it matches the optional owner filter.
        """
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ChatUIProject)
                .join(
                    SessionProjectRelation,
                    col(ChatUIProject.project_id)
                    == col(SessionProjectRelation.project_id),
                )
                .where(
                    col(SessionProjectRelation.session_id) == session_id,
                    col(ChatUIProject.creator) == creator
                    if creator is not None
                    else True,
                ),
            )
            return result.scalar_one_or_none()

    # ====
    # Cron Job Management
    # ====

    async def create_cron_job(
        self,
        name: str,
        job_type: str,
        cron_expression: str | None,
        *,
        timezone: str | None = None,
        payload: dict | None = None,
        description: str | None = None,
        enabled: bool = True,
        persistent: bool = True,
        run_once: bool = False,
        status: str | None = None,
        job_id: str | None = None,
    ) -> CronJob:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                job = CronJob(
                    name=name,
                    job_type=job_type,
                    cron_expression=cron_expression,
                    timezone=timezone,
                    payload=payload or {},
                    description=description,
                    enabled=enabled,
                    persistent=persistent,
                    run_once=run_once,
                    status=status or "scheduled",
                )
                if job_id:
                    job.job_id = job_id
                session.add(job)
                await session.flush()
                await session.refresh(job)
                return job

    async def update_cron_job(
        self,
        job_id: str,
        *,
        name: str | None | object = CRON_FIELD_NOT_SET,
        cron_expression: str | None | object = CRON_FIELD_NOT_SET,
        timezone: str | None | object = CRON_FIELD_NOT_SET,
        payload: dict | None | object = CRON_FIELD_NOT_SET,
        description: str | None | object = CRON_FIELD_NOT_SET,
        enabled: bool | None | object = CRON_FIELD_NOT_SET,
        persistent: bool | None | object = CRON_FIELD_NOT_SET,
        run_once: bool | None | object = CRON_FIELD_NOT_SET,
        status: str | None | object = CRON_FIELD_NOT_SET,
        next_run_time: datetime | None | object = CRON_FIELD_NOT_SET,
        last_run_at: datetime | None | object = CRON_FIELD_NOT_SET,
        last_error: str | None | object = CRON_FIELD_NOT_SET,
    ) -> CronJob | None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                updates: dict = {}
                for key, val in {
                    "name": name,
                    "cron_expression": cron_expression,
                    "timezone": timezone,
                    "payload": payload,
                    "description": description,
                    "enabled": enabled,
                    "persistent": persistent,
                    "run_once": run_once,
                    "status": status,
                    "next_run_time": next_run_time,
                    "last_run_at": last_run_at,
                    "last_error": last_error,
                }.items():
                    if val is CRON_FIELD_NOT_SET:
                        continue
                    updates[key] = val

                stmt = (
                    update(CronJob)
                    .where(col(CronJob.job_id) == job_id)
                    .values(**updates)
                    .execution_options(synchronize_session="fetch")
                )
                await session.execute(stmt)
                result = await session.execute(
                    select(CronJob).where(col(CronJob.job_id) == job_id)
                )
                return result.scalar_one_or_none()

    async def delete_cron_job(self, job_id: str) -> None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(CronJob).where(col(CronJob.job_id) == job_id)
                )

    async def get_cron_job(self, job_id: str) -> CronJob | None:
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(CronJob).where(col(CronJob.job_id) == job_id)
            )
            return result.scalar_one_or_none()

    async def list_cron_jobs(self, job_type: str | None = None) -> list[CronJob]:
        async with self.get_db() as session:
            session: AsyncSession
            query = select(CronJob)
            if job_type:
                query = query.where(col(CronJob.job_type) == job_type)
            query = query.order_by(desc(CronJob.created_at))
            result = await session.execute(query)
            return list(result.scalars().all())

    # ====
    # Agent Teams
    # ====

    async def create_agent_team(
        self,
        *,
        team_id: str,
        owner_username: str,
        name: str,
        coordinator_member_id: str,
        members: list,
        config: dict,
    ) -> AgentTeam:
        """Create one agent team row.

        Args:
            team_id: Unique team identifier.
            owner_username: Dashboard username owning the team.
            name: Team display name.
            coordinator_member_id: Member id acting as coordinator.
            members: List of member dicts.
            config: Team-level run configuration.

        Returns:
            The persisted AgentTeam.
        """
        team = AgentTeam(
            team_id=team_id,
            owner_username=owner_username,
            name=name,
            coordinator_member_id=coordinator_member_id,
            members=members,
            config=config,
        )

        async def _op(session: AsyncSession) -> AgentTeam:
            session.add(team)
            return team

        return await self._run_in_tx(_op)

    async def get_agent_team(self, team_id: str) -> AgentTeam | None:
        """Get an agent team by its ID."""
        statement = select(AgentTeam).where(AgentTeam.team_id == team_id)

        async def _op(session: AsyncSession) -> AgentTeam | None:
            return (await session.execute(statement)).scalars().first()

        return await self._run_in_tx(_op)

    async def get_agent_teams_by_owner(self, owner_username: str) -> list[AgentTeam]:
        """Get all agent teams owned by a dashboard user, latest first."""
        statement = (
            select(AgentTeam)
            .where(AgentTeam.owner_username == owner_username)
            .order_by(AgentTeam.id.desc())
        )

        async def _op(session: AsyncSession) -> list[AgentTeam]:
            return list((await session.execute(statement)).scalars().all())

        return await self._run_in_tx(_op)

    async def update_agent_team(self, team_id: str, **updates) -> None:
        """Update an agent team; ``None`` values are skipped."""

        async def _op(session: AsyncSession) -> None:
            team = (
                (
                    await session.execute(
                        select(AgentTeam).where(AgentTeam.team_id == team_id)
                    )
                )
                .scalars()
                .first()
            )
            if team is None:
                return None
            self._apply_updates(team, **updates)
            team.updated_at = datetime.now()
            session.add(team)
            return None

        await self._run_in_tx(_op)

    async def delete_agent_team(self, team_id: str) -> None:
        """Delete an agent team by its ID."""

        async def _op(session: AsyncSession) -> None:
            team = (
                (
                    await session.execute(
                        select(AgentTeam).where(AgentTeam.team_id == team_id)
                    )
                )
                .scalars()
                .first()
            )
            if team is not None:
                await session.delete(team)
            return None

        await self._run_in_tx(_op)

    async def create_agent_team_workflow(
        self,
        *,
        workflow_id: str,
        team_id: str,
        name: str,
        graph: dict,
        layout: dict,
    ) -> AgentTeamWorkflow:
        """Create one agent team workflow row.

        Args:
            workflow_id: Unique workflow identifier.
            team_id: Owning team identifier.
            name: Workflow display name.
            graph: DAG graph dict ({nodes, edges}).
            layout: Editor canvas positions ({node_id: {x, y}}).

        Returns:
            The persisted AgentTeamWorkflow.
        """
        workflow = AgentTeamWorkflow(
            workflow_id=workflow_id,
            team_id=team_id,
            name=name,
            graph=graph,
            layout=layout,
        )

        async def _op(session: AsyncSession) -> AgentTeamWorkflow:
            session.add(workflow)
            return workflow

        return await self._run_in_tx(_op)

    async def get_agent_team_workflow(
        self, workflow_id: str
    ) -> AgentTeamWorkflow | None:
        """Get an agent team workflow by its ID."""
        statement = select(AgentTeamWorkflow).where(
            AgentTeamWorkflow.workflow_id == workflow_id
        )

        async def _op(session: AsyncSession) -> AgentTeamWorkflow | None:
            return (await session.execute(statement)).scalars().first()

        return await self._run_in_tx(_op)

    async def get_agent_team_workflows_by_team(
        self, team_id: str
    ) -> list[AgentTeamWorkflow]:
        """Get all workflows saved for a team, latest first."""
        statement = (
            select(AgentTeamWorkflow)
            .where(AgentTeamWorkflow.team_id == team_id)
            .order_by(AgentTeamWorkflow.id.desc())
        )

        async def _op(session: AsyncSession) -> list[AgentTeamWorkflow]:
            return list((await session.execute(statement)).scalars().all())

        return await self._run_in_tx(_op)

    async def update_agent_team_workflow(self, workflow_id: str, **updates) -> None:
        """Update an agent team workflow; ``None`` values are skipped."""

        async def _op(session: AsyncSession) -> None:
            workflow = (
                (
                    await session.execute(
                        select(AgentTeamWorkflow).where(
                            AgentTeamWorkflow.workflow_id == workflow_id
                        )
                    )
                )
                .scalars()
                .first()
            )
            if workflow is None:
                return None
            self._apply_updates(workflow, **updates)
            workflow.updated_at = datetime.now()
            session.add(workflow)
            return None

        await self._run_in_tx(_op)

    async def delete_agent_team_workflow(self, workflow_id: str) -> None:
        """Delete an agent team workflow by its ID."""

        async def _op(session: AsyncSession) -> None:
            workflow = (
                (
                    await session.execute(
                        select(AgentTeamWorkflow).where(
                            AgentTeamWorkflow.workflow_id == workflow_id
                        )
                    )
                )
                .scalars()
                .first()
            )
            if workflow is not None:
                await session.delete(workflow)
            return None

        await self._run_in_tx(_op)

    async def create_agent_team_run(
        self,
        *,
        run_id: str,
        team_id: str,
        workflow_id: str | None,
        mode: str,
        input: str,
        status: str,
        graph_snapshot: dict,
        node_states: dict,
        rounds: list,
    ) -> AgentTeamRun:
        """Create one agent team run row.

        Args:
            run_id: Unique run identifier.
            team_id: Executing team identifier.
            workflow_id: Saved workflow used in DAG mode, else None.
            mode: Run mode, ``auto`` or ``dag``.
            input: User input that started the run.
            status: Initial run status.
            graph_snapshot: DAG snapshot dict ({nodes, edges}).
            node_states: Per-node state dict.
            rounds: Auto-mode round records.

        Returns:
            The persisted AgentTeamRun.
        """
        run = AgentTeamRun(
            run_id=run_id,
            team_id=team_id,
            workflow_id=workflow_id,
            mode=mode,
            input=input,
            status=status,
            graph_snapshot=graph_snapshot,
            node_states=node_states,
            rounds=rounds,
        )

        async def _op(session: AsyncSession) -> AgentTeamRun:
            session.add(run)
            return run

        return await self._run_in_tx(_op)

    async def get_agent_team_run(self, run_id: str) -> AgentTeamRun | None:
        """Get an agent team run by its ID."""
        statement = select(AgentTeamRun).where(AgentTeamRun.run_id == run_id)

        async def _op(session: AsyncSession) -> AgentTeamRun | None:
            return (await session.execute(statement)).scalars().first()

        return await self._run_in_tx(_op)

    async def get_agent_team_runs_by_team(self, team_id: str) -> list[AgentTeamRun]:
        """Get all runs of a team, latest first."""
        statement = (
            select(AgentTeamRun)
            .where(AgentTeamRun.team_id == team_id)
            .order_by(AgentTeamRun.id.desc())
        )

        async def _op(session: AsyncSession) -> list[AgentTeamRun]:
            return list((await session.execute(statement)).scalars().all())

        return await self._run_in_tx(_op)

    async def get_active_agent_team_run(self, team_id: str) -> AgentTeamRun | None:
        """Get the latest active (running/paused) run of a team, if any."""
        statement = (
            select(AgentTeamRun)
            .where(
                AgentTeamRun.team_id == team_id,
                AgentTeamRun.status.in_(["running", "paused"]),
            )
            .order_by(AgentTeamRun.id.desc())
        )

        async def _op(session: AsyncSession) -> AgentTeamRun | None:
            return (await session.execute(statement)).scalars().first()

        return await self._run_in_tx(_op)

    async def update_agent_team_run(self, run_id: str, **updates) -> None:
        """Update an agent team run; ``None`` values are skipped."""

        async def _op(session: AsyncSession) -> None:
            run = (
                (
                    await session.execute(
                        select(AgentTeamRun).where(AgentTeamRun.run_id == run_id)
                    )
                )
                .scalars()
                .first()
            )
            if run is None:
                return None
            self._apply_updates(run, **updates)
            run.updated_at = datetime.now()
            session.add(run)
            return None

        await self._run_in_tx(_op)

    async def get_agent_team_runs_by_status(
        self, statuses: list[str]
    ) -> list[AgentTeamRun]:
        """Get all runs whose status is in the given list, latest first."""
        statement = (
            select(AgentTeamRun)
            .where(AgentTeamRun.status.in_(statuses))
            .order_by(AgentTeamRun.id.desc())
        )

        async def _op(session: AsyncSession) -> list[AgentTeamRun]:
            return list((await session.execute(statement)).scalars().all())

        return await self._run_in_tx(_op)

    async def append_agent_team_run_message(
        self,
        *,
        run_id: str,
        member_id: str,
        node_id: str | None,
        round: int | None,
        turn_id: str,
        direction: str,
        text: str | None,
        parts: list | None,
        metadata: dict | None,
    ) -> AgentTeamRunMessage:
        """Append one transcript row for a run member.

        Args:
            run_id: Owning run identifier.
            member_id: Owning member identifier.
            node_id: DAG node the turn belongs to, when applicable.
            round: Auto-mode round number, when applicable.
            turn_id: Key merging streaming deltas within one turn.
            direction: One of ``sent | reply | choice | system``.
            text: Final full text of the turn, when applicable.
            parts: Structured message parts (think/tool/attachment), if any.
            metadata: Extra event data (e.g. system-event reasons), if any.

        Returns:
            The persisted AgentTeamRunMessage (with its cursor id).
        """
        message = AgentTeamRunMessage(
            run_id=run_id,
            member_id=member_id,
            node_id=node_id,
            round=round,
            turn_id=turn_id,
            direction=direction,
            text=text,
            parts=parts,
            meta=metadata,
        )

        async def _op(session: AsyncSession) -> AgentTeamRunMessage:
            session.add(message)
            return message

        return await self._run_in_tx(_op)

    async def get_agent_team_run_transcript(
        self,
        run_id: str,
        member_id: str,
        before_id: int | None,
        limit: int = 50,
    ) -> list[AgentTeamRunMessage]:
        """Get one page of a member's transcript, newest first.

        Args:
            run_id: Owning run identifier.
            member_id: Owning member identifier.
            before_id: Exclusive cursor; only rows with ``id < before_id``
                are returned. None starts from the newest row.
            limit: Page size.

        Returns:
            Rows ordered by id DESC; the caller reverses for chronological
            display.
        """
        statement = (
            select(AgentTeamRunMessage)
            .where(
                AgentTeamRunMessage.run_id == run_id,
                AgentTeamRunMessage.member_id == member_id,
            )
            .order_by(AgentTeamRunMessage.id.desc())
            .limit(limit)
        )
        if before_id is not None:
            statement = statement.where(AgentTeamRunMessage.id < before_id)

        async def _op(session: AsyncSession) -> list[AgentTeamRunMessage]:
            return list((await session.execute(statement)).scalars().all())

        return await self._run_in_tx(_op)

    async def trim_agent_team_run_transcript(
        self, run_id: str, member_id: str, keep: int = 500
    ) -> int:
        """Trim a member's transcript, keeping only the newest rows.

        Args:
            run_id: Owning run identifier.
            member_id: Owning member identifier.
            keep: Number of newest rows (by id) to retain.

        Returns:
            Number of deleted rows.
        """
        surplus = (
            select(AgentTeamRunMessage.id)
            .where(
                AgentTeamRunMessage.run_id == run_id,
                AgentTeamRunMessage.member_id == member_id,
            )
            .order_by(AgentTeamRunMessage.id.desc())
            .offset(keep)
        )
        statement = delete(AgentTeamRunMessage).where(
            AgentTeamRunMessage.id.in_(surplus)
        )

        async def _op(session: AsyncSession) -> int:
            result = T.cast(CursorResult, await session.execute(statement))
            return result.rowcount

        return await self._run_in_tx(_op)
