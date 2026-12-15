from __future__ import annotations

import asyncio
import os
import stat
import subprocess
from pathlib import Path

from sqlmodel import col, select

from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import ChatSessionCreation, PlatformSession, WebChatThread
from astrbot.core.git_workspace import GitWorkspace, git_status
from astrbot.core.utils.datetime_utils import to_utc_isoformat
from astrbot.core.utils.webchat_access import dashboard_account_context
from astrbot.core.workspace import (
    ACTIVE_WORKTREE_KEY,
    API_KEY_USERNAME_PREFIX,
    WORKSPACE_TYPE_CUSTOM,
    WORKSPACE_TYPE_PROJECT,
    WorkspaceUnavailable,
    WorktreeUnavailable,
    default_workspace_root,
    normalize_project_workspace_type,
    normalize_workspace_path,
    parse_webchat_umo,
    resolve_project_workspace_root,
    resolve_run_workspace,
    workspace_path_to_root,
)
from astrbot.dashboard.schemas import (
    ChatWorkspaceChange,
    ChatWorktreeActivation,
    ChatWorktreeManagement,
)

_WORKSPACE_FILE_MAX_BYTES = 512 * 1024


class ChatUIProjectServiceError(Exception):
    pass


class ChatUIProjectService:
    def __init__(self, db: BaseDatabase) -> None:
        self.db = db

    async def chat_workspace(
        self, username: str, umo: str, *, change: ChatWorkspaceChange | None = None
    ) -> dict:
        """Query or change one owned session's persisted project binding.

        Args:
            username: Authenticated resource owner.
            umo: Exact WebChat session origin.
            change: Omit for status. A null directory exits the project.

        Returns:
            The confirmed project and current working directory.

        Raises:
            ChatUIProjectServiceError: Invalid owner, session, or directory.
        """
        from astrbot.core.pipeline.process_stage.follow_up import active_run_directory

        parsed = parse_webchat_umo(umo)
        if not parsed or parsed[0] != username:
            raise ChatUIProjectServiceError("Permission denied")
        session = await self._get_owned_session(username, parsed[1])
        kind = "GroupMessage" if session.is_group else "FriendMessage"
        if (
            session.platform_id != "webchat"
            or umo != f"webchat:{kind}:webchat!{username}!{session.session_id}"
        ):
            raise ChatUIProjectServiceError("Permission denied")
        current = await self.db.get_project_by_session(session.session_id, creator=None)
        if current and current.creator != username:
            raise ChatUIProjectServiceError("Permission denied")
        if change is not None:
            if change.directory is None:
                if current:
                    try:
                        default_workspace_root(umo).mkdir(parents=True, exist_ok=True)
                    except (OSError, ValueError, RuntimeError) as exc:
                        raise ChatUIProjectServiceError(
                            "Session workspace unavailable"
                        ) from exc
                    await self.db.remove_session_from_project(session.session_id)
            else:
                path = Path(change.directory.strip())
                if not path.is_absolute():
                    raise ChatUIProjectServiceError(
                        "An absolute project path is required"
                    )
                activation = None
                # Only checkout roots have a Git pointer file. A selected
                # module stays its own project even inside a linked checkout.
                if (path / ".git").is_file():
                    self._normalize_workspace_config(
                        {
                            "workspace_type": WORKSPACE_TYPE_CUSTOM,
                            "workspace_path": str(path),
                        }
                    )
                    try:
                        selected_root = path.resolve(strict=True)
                        repo = await asyncio.to_thread(
                            GitWorkspace.inspect, selected_root
                        )
                        main = Path(repo.worktrees[0]["path"])
                        if repo.root == selected_root and main != selected_root:
                            await asyncio.to_thread(
                                repo.working_directory, selected_root
                            )
                            path = await asyncio.to_thread(repo.working_directory, main)
                            activation = {
                                "path": str(selected_root),
                                "common_dir": str(repo.common_dir),
                            }
                    except (
                        ValueError,
                        OSError,
                        RuntimeError,
                        subprocess.TimeoutExpired,
                    ) as exc:
                        raise ChatUIProjectServiceError(
                            "Cannot verify the selected and main worktrees"
                        ) from exc
                target = await self.create_project(
                    username,
                    {
                        "title": path.name or str(path),
                        "workspace_type": WORKSPACE_TYPE_CUSTOM,
                        "workspace_path": str(path),
                    },
                )
                if not target["resolved_workspace_path"]:
                    raise ChatUIProjectServiceError("Project workspace is unavailable")
                if (
                    activation
                    or not current
                    or current.project_id != target["project_id"]
                ):
                    await self.db.add_session_to_project(
                        session.session_id,
                        target["project_id"],
                        active_worktree=activation,
                    )
                else:
                    await self.db.remove_preference(
                        "chat_workspace", session.session_id, ACTIVE_WORKTREE_KEY
                    )
        try:
            selected = await resolve_run_workspace(umo, self.db)
        except WorkspaceUnavailable as exc:
            if not current or change:
                raise ChatUIProjectServiceError(str(exc)) from exc
            project = self._serialize_project(current)
            tree_failed = isinstance(exc, WorktreeUnavailable)
            directory = project["resolved_workspace_path"]
            return {
                "umo": umo,
                "project": project,
                "unavailable": "worktree" if tree_failed else "project",
                "active_worktree": exc.path if tree_failed else None,
                "loaded": False,
                "directory": None,
                "cwd": None,
                "running_cwd": active_run_directory(umo),
                "git_status": await asyncio.to_thread(git_status, Path(directory))
                if tree_failed and directory and exc.path
                else None,
                "agents_md": False,
            }
        except (ValueError, OSError, RuntimeError) as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc
        project = (
            await self.get_project(username, selected.project_id)
            if selected.project_id
            else None
        )
        agents_md = False
        if project:
            for directory in dict.fromkeys((selected.cwd, selected.project_root)):
                try:
                    info = (directory / "AGENTS.md").lstat()
                except FileNotFoundError:
                    continue
                except OSError:
                    break
                agents_md = (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and info.st_size > 0
                )
                break
        return {
            "umo": umo,
            "project": project,
            "unavailable": None,
            "loaded": project is not None,
            "directory": str(selected.project_root) if project else None,
            "active_worktree": str(selected.active_worktree)
            if selected.active_worktree
            else None,
            "cwd": str(selected.cwd),
            "running_cwd": active_run_directory(umo),
            "git_status": await asyncio.to_thread(git_status, selected.cwd)
            if project
            else None,
            "agents_md": agents_md,
        }

    async def chat_worktrees(
        self,
        username: str,
        umo: str,
        *,
        change: ChatWorktreeActivation | ChatWorktreeManagement | None = None,
    ) -> dict:
        """List, manage or select checkouts for the project of one owned main session.

        Args:
            username: Authenticated Dashboard administrator's resource owner.
            umo: Exact main session origin.
            change: Optional management operation or activation change.

        Returns:
            Git checkout list for reads or confirmed workspace for changes.

        Raises:
            ChatUIProjectServiceError: The session, repository or selection is invalid.
        """
        session, root = await self.require_chat_workspace(username, umo)
        if not isinstance(session, PlatformSession):
            raise ChatUIProjectServiceError("Select a worktree in the main session")
        sid = session.session_id
        project = await self.db.get_project_by_session(sid, creator=username)
        if (
            project is None
            or resolve_project_workspace_root(project, fallback_umo=umo) != root
        ):
            raise ChatUIProjectServiceError("No project loaded")
        if isinstance(change, ChatWorktreeActivation) and change.path is None:
            await self.db.remove_preference("chat_workspace", sid, ACTIVE_WORKTREE_KEY)
            return await self.chat_workspace(username, umo)
        try:
            repo = await asyncio.to_thread(GitWorkspace.inspect, root)
            if isinstance(change, ChatWorktreeManagement):
                try:
                    if change.action == "add":
                        selected = await resolve_run_workspace(umo, self.db)
                        source = await asyncio.to_thread(
                            GitWorkspace.inspect, selected.cwd
                        )
                        if (
                            source.common_dir != repo.common_dir
                            or selected.project_id != project.project_id
                        ):
                            raise ChatUIProjectServiceError("worktree_invalid")
                        await asyncio.to_thread(
                            source.add_worktree,
                            change.branch,
                            Path(change.path) if change.path is not None else None,
                            existing=change.existing,
                            detach=change.detach,
                            base=change.base,
                        )
                    else:
                        target = Path(change.path or "")
                        if change.action == "remove":
                            from astrbot.core.utils.active_event_registry import (
                                active_event_registry,
                            )

                            if active_event_registry.uses_worktree(target):
                                raise ChatUIProjectServiceError("worktree_in_use")
                            for pref in await self.db.get_preferences(
                                scope="chat_workspace", key=ACTIVE_WORKTREE_KEY
                            ):
                                if (
                                    Path(pref.value.get("path", "")) == target
                                    and await self.db.get_platform_session_by_id(
                                        pref.scope_id
                                    )
                                ):
                                    raise ChatUIProjectServiceError("worktree_in_use")
                        await asyncio.to_thread(
                            repo.manage_worktree,
                            change.action,
                            target,
                            reason=change.reason,
                            force=change.force,
                        )
                except ValueError as exc:
                    raise ChatUIProjectServiceError(str(exc)) from exc
                repo = await asyncio.to_thread(GitWorkspace.inspect, root)
            if not isinstance(change, ChatWorktreeActivation):
                active = await self.db.get_preference(
                    "chat_workspace", sid, ACTIVE_WORKTREE_KEY
                )
                return {
                    "umo": umo,
                    "loaded": True,
                    "directory": str(root),
                    "worktrees": repo.worktrees,
                    "active_worktree": active.value["path"]
                    if active and active.value.get("project_id") == project.project_id
                    else None,
                }
            tree = Path(change.path or "")
            await asyncio.to_thread(repo.working_directory, tree)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ChatUIProjectServiceError(
                "Git worktree or corresponding project directory is unavailable"
            ) from exc
        await self.db.insert_preference_or_update(
            "chat_workspace",
            sid,
            ACTIVE_WORKTREE_KEY,
            {
                "project_id": project.project_id,
                "path": str(tree),
                "common_dir": str(repo.common_dir),
            },
        )
        return await self.chat_workspace(username, umo)

    async def create_project(self, username: str, data: object) -> dict:
        payload = self._as_payload(data)
        if username.startswith(API_KEY_USERNAME_PREFIX):
            requested_workspace_type = normalize_project_workspace_type(
                payload.get("workspace_type", WORKSPACE_TYPE_PROJECT)
            )
            if (
                requested_workspace_type == WORKSPACE_TYPE_CUSTOM
                or "workspace_path" in payload
            ):
                raise ChatUIProjectServiceError(
                    "API key projects cannot use custom workspaces"
                )
        title = payload.get("title")
        emoji = payload.get("emoji", "📁")
        description = payload.get("description")
        spcode_auto_load = bool(payload.get("spcode_auto_load", True))
        spcode_force = bool(payload.get("spcode_force", False))
        spcode_no_agentsmd = bool(payload.get("spcode_no_agentsmd", False))
        spcode_no_codegraph = bool(payload.get("spcode_no_codegraph", False))
        workspace_type, workspace_path = self._normalize_workspace_config(payload)

        if not title:
            raise ChatUIProjectServiceError("Missing key: title")

        try:
            project = await self.db.create_chatui_project(
                creator=username,
                title=title,
                emoji=emoji,
                description=description,
                workspace_type=workspace_type,
                workspace_path=workspace_path,
                spcode_auto_load=spcode_auto_load,
                spcode_force=spcode_force,
                spcode_no_agentsmd=spcode_no_agentsmd,
                spcode_no_codegraph=spcode_no_codegraph,
            )
        except (OSError, ValueError) as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc
        return self._serialize_project(project)

    async def list_projects(self, username: str) -> list[dict]:
        projects = await self.db.get_chatui_projects_by_creator(creator=username)
        return [self._serialize_project(project) for project in projects]

    async def get_project(self, username: str, project_id: str | None) -> dict:
        if not project_id:
            raise ChatUIProjectServiceError("Missing key: project_id")

        project = await self._get_owned_project(username, project_id)
        return self._serialize_project(project)

    async def get_project_from_query(
        self,
        username: str,
        project_id: str | None,
    ) -> dict:
        return await self.get_project(username, project_id)

    async def update_project(self, username: str, data: object) -> None:
        payload = self._as_payload(data)
        project_id = payload.get("project_id")
        if not project_id:
            raise ChatUIProjectServiceError("Missing key: project_id")

        project = await self._get_owned_project(username, project_id)
        workspace_type = None
        workspace_path = None
        if username.startswith(API_KEY_USERNAME_PREFIX):
            requested_workspace_type = normalize_project_workspace_type(
                payload.get("workspace_type", project.workspace_type)
            )
            if (
                "workspace_type" in payload
                and requested_workspace_type == WORKSPACE_TYPE_CUSTOM
            ) or "workspace_path" in payload:
                raise ChatUIProjectServiceError(
                    "API key projects cannot use custom workspaces"
                )
            if normalize_project_workspace_type(project.workspace_type) == (
                WORKSPACE_TYPE_CUSTOM
            ):
                payload = {**payload, "workspace_type": WORKSPACE_TYPE_PROJECT}
        if "workspace_type" in payload or "workspace_path" in payload:
            workspace_type, workspace_path = self._normalize_workspace_config(
                payload,
                fallback_type=project.workspace_type,
                fallback_path=project.workspace_path,
            )
        try:
            await self.db.update_chatui_project(
                project_id=project_id,
                title=payload.get("title"),
                emoji=payload.get("emoji"),
                description=payload.get("description"),
                workspace_type=workspace_type,
                workspace_path=workspace_path,
                spcode_auto_load=payload.get("spcode_auto_load"),
                spcode_force=payload.get("spcode_force"),
                spcode_no_agentsmd=payload.get("spcode_no_agentsmd"),
                spcode_no_codegraph=payload.get("spcode_no_codegraph"),
            )
        except (OSError, ValueError) as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc

    async def delete_project(self, username: str, project_id: str | None) -> None:
        if not project_id:
            raise ChatUIProjectServiceError("Missing key: project_id")

        await self._get_owned_project(username, project_id)
        await self.db.delete_chatui_project(project_id)

    async def delete_project_from_query(
        self,
        username: str,
        project_id: str | None,
    ) -> None:
        await self.delete_project(username, project_id)

    async def add_session_to_project(self, username: str, data: object) -> None:
        payload = self._as_payload(data)
        session_id = payload.get("session_id")
        project_id = payload.get("project_id")
        position = payload.get("position")

        if not session_id:
            raise ChatUIProjectServiceError("Missing key: session_id")
        if not project_id:
            raise ChatUIProjectServiceError("Missing key: project_id")
        if position is not None:
            try:
                position = int(position)
            except (TypeError, ValueError):
                position = None

        await self._get_owned_project(username, project_id)
        await self._get_owned_session(username, session_id)
        await self.db.add_session_to_project(session_id, project_id, position)

    async def remove_session_from_project(self, username: str, data: object) -> None:
        payload = self._as_payload(data)
        session_id = payload.get("session_id")

        if not session_id:
            raise ChatUIProjectServiceError("Missing key: session_id")

        await self._get_owned_session(username, session_id)
        project = await self.db.get_project_by_session(session_id, username)
        if project is None:
            raise ChatUIProjectServiceError("Project is unavailable")
        await self._get_owned_project(username, project.project_id)
        await self.db.remove_session_from_project(session_id)

    async def get_project_sessions(
        self,
        username: str,
        project_id: str | None,
    ) -> list[dict]:
        if not project_id:
            raise ChatUIProjectServiceError("Missing key: project_id")

        await self._get_owned_project(username, project_id)
        # 2026-08-13 session archive: archived sessions leave the project
        # list; they live in the archived section until restored.
        sessions = await self.db.get_project_sessions(project_id, exclude_archived=True)
        sessions_data = [
            self._serialize_session(session)
            for session in sessions
            if session.creator == username and session.platform_id == "webchat"
        ]

        # 2026-08-13: attach branch relations (same derivation as the flat
        # session list in ChatService.get_sessions) so project rows can
        # render branch badges / jump-to-source. Relations are filtered to
        # pairs that both belong to this project.
        session_ids = {item["session_id"] for item in sessions_data}
        name_by_id = {
            item["session_id"]: item["display_name"] for item in sessions_data
        }
        relations = await self.db.get_branch_relations()
        allowed_sources = None
        if dashboard_account_context.get() is not None:
            sources = await self.db.get_platform_sessions_by_ids(
                list({relation["source_session_id"] for relation in relations.values()})
            )
            allowed_sources = {
                source.session_id
                for source in sources
                if source.creator == username and source.platform_id == "webchat"
            }
        children: dict[str, list[str]] = {}
        for child_id, relation in relations.items():
            if child_id not in session_ids:
                continue
            source_id = relation["source_session_id"]
            if source_id in session_ids:
                children.setdefault(source_id, []).append(child_id)

        for item in sessions_data:
            sid = item["session_id"]
            relation = relations.get(sid)
            item["branch_source"] = (
                {
                    "session_id": relation["source_session_id"],
                    "message_id": relation["source_message_id"],
                }
                if relation
                and (
                    allowed_sources is None
                    or relation["source_session_id"] in allowed_sources
                )
                else None
            )
            item["branches"] = [
                {"session_id": child_id, "display_name": name_by_id.get(child_id)}
                for child_id in children.get(sid, [])
            ]

        # 2026-12-09 "parents only" mode: a project row also names the session
        # it came from, so agent-created children fold inside a project too.
        # A parent outside this project is simply not loaded here, which keeps
        # the child top level (same rule as the flat list).
        agent_parents: dict[str, str] = {}
        async with self.db.get_db() as connection:
            edges = (
                (
                    await connection.execute(
                        select(ChatSessionCreation).where(
                            ChatSessionCreation.owner == username,
                            ChatSessionCreation.kind == "local_agent",
                            col(ChatSessionCreation.session_id).in_(
                                sorted(session_ids)
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        for edge in edges:
            if edge.source_session_id:
                agent_parents[edge.session_id] = edge.source_session_id

        for item in sessions_data:
            sid = item["session_id"]
            branch_parent = item.get("branch_source")
            agent_parent = agent_parents.get(sid)
            if branch_parent:
                item["parent_session"] = {
                    "session_id": branch_parent["session_id"],
                    "kind": "branch",
                }
            elif agent_parent:
                item["parent_session"] = {
                    "session_id": agent_parent,
                    "kind": "agent",
                }
            else:
                item["parent_session"] = None
        return sessions_data

    async def get_project_sessions_from_query(
        self,
        username: str,
        project_id: str | None,
    ) -> list[dict]:
        return await self.get_project_sessions(username, project_id)

    async def list_workspace_files(
        self,
        username: str,
        project_id: str,
        relative_path: str = "",
    ) -> dict:
        """List one directory inside an owned project's workspace.

        Args:
            username: Dashboard username.
            project_id: ChatUI project ID.
            relative_path: Directory path relative to the workspace root.

        Returns:
            Directory metadata and its direct child entries.

        Raises:
            ChatUIProjectServiceError: If the path is invalid or unreadable.
        """
        project = await self._get_owned_project(username, project_id)
        fallback_umo = f"webchat:FriendMessage:webchat!{project.creator}!default"
        try:
            resolved_workspace_root = resolve_project_workspace_root(
                project,
                fallback_umo=fallback_umo,
            )
        except ValueError as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc
        workspace_root_path = os.path.normcase(
            os.path.realpath(resolved_workspace_root)
        )
        workspace_root = Path(workspace_root_path)
        raw_path = str(relative_path or "").strip()
        normalized_path = Path(raw_path.replace("\\", "/") or ".")
        if normalized_path.is_absolute() or ".." in normalized_path.parts:
            raise ChatUIProjectServiceError("Invalid workspace path")

        target_dir_path = os.path.normcase(
            os.path.realpath(os.path.join(workspace_root_path, normalized_path))
        )
        # Keep the separator to reject sibling paths with the same name prefix.
        workspace_root_prefix = os.path.join(workspace_root_path, "")
        if target_dir_path != workspace_root_path and not target_dir_path.startswith(
            workspace_root_prefix
        ):
            raise ChatUIProjectServiceError("Workspace path escapes project directory")
        target_dir = Path(target_dir_path)
        if not workspace_root.exists() and normalized_path == Path("."):
            return {"path": "", "entries": []}
        if not target_dir.is_dir():
            raise ChatUIProjectServiceError("Workspace directory not found")

        try:
            children = sorted(
                target_dir.iterdir(),
                key=lambda item: (not item.is_dir(), item.name.lower()),
            )
        except OSError as exc:
            raise ChatUIProjectServiceError(
                "Workspace directory cannot be read"
            ) from exc

        entries = []
        for entry in children:
            if entry.is_symlink():
                continue
            try:
                if not entry.is_dir() and not entry.is_file():
                    continue
                stat = entry.stat()
            except OSError:
                continue
            is_directory = entry.is_dir()
            entries.append(
                {
                    "name": entry.name,
                    "path": entry.relative_to(workspace_root).as_posix(),
                    "type": "directory" if is_directory else "file",
                    "size": 0 if is_directory else stat.st_size,
                    "readable": (
                        not is_directory and stat.st_size <= _WORKSPACE_FILE_MAX_BYTES
                    ),
                }
            )

        current_path = target_dir.relative_to(workspace_root).as_posix()
        return {
            "path": "" if current_path == "." else current_path,
            "entries": entries,
        }

    async def get_workspace_file(
        self,
        username: str,
        project_id: str,
        relative_path: str,
    ) -> dict:
        """Read a UTF-8 text file inside an owned project's workspace.

        Args:
            username: Dashboard username.
            project_id: ChatUI project ID.
            relative_path: File path relative to the workspace root.

        Returns:
            Relative path, UTF-8 content, and byte size.

        Raises:
            ChatUIProjectServiceError: If the file is invalid or cannot be previewed.
        """
        _, target_file = await self.get_workspace_file_location(
            username,
            project_id,
            relative_path,
        )

        try:
            with target_file.open("rb") as file:
                content_bytes = file.read(_WORKSPACE_FILE_MAX_BYTES + 1)
        except OSError as exc:
            raise ChatUIProjectServiceError("Workspace file cannot be read") from exc
        if len(content_bytes) > _WORKSPACE_FILE_MAX_BYTES:
            raise ChatUIProjectServiceError("Workspace file is too large to preview")
        try:
            content = content_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ChatUIProjectServiceError(
                "Workspace file is not valid UTF-8 text"
            ) from exc

        return {
            "path": relative_path,
            "content": content,
            "size": len(content_bytes),
        }

    async def get_workspace_file_location(
        self,
        username: str,
        project_id: str,
        relative_path: str,
    ) -> tuple[Path, Path]:
        """Resolve a file inside an owned project's workspace.

        Args:
            username: Dashboard username.
            project_id: ChatUI project ID.
            relative_path: File path relative to the workspace root.

        Returns:
            Validated workspace root and absolute path to the workspace file.

        Raises:
            ChatUIProjectServiceError: If the file path is invalid or missing.
        """
        project = await self._get_owned_project(username, project_id)
        fallback_umo = f"webchat:FriendMessage:webchat!{project.creator}!default"
        try:
            resolved_workspace_root = resolve_project_workspace_root(
                project,
                fallback_umo=fallback_umo,
            )
        except ValueError as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc
        workspace_root_path = os.path.normcase(
            os.path.realpath(resolved_workspace_root)
        )
        raw_path = str(relative_path or "").strip()
        normalized_path = Path(raw_path.replace("\\", "/"))
        if (
            not raw_path
            or normalized_path.is_absolute()
            or ".." in normalized_path.parts
        ):
            raise ChatUIProjectServiceError("Invalid workspace path")

        # Match server-enumerated entries so request values never form a file path.
        target_file = Path(workspace_root_path)
        path_parts = normalized_path.parts
        for index, part in enumerate(path_parts):
            try:
                children = {entry.name: entry for entry in target_file.iterdir()}
            except OSError as exc:
                raise ChatUIProjectServiceError(
                    "Workspace file cannot be read"
                ) from exc
            child = children.get(part)
            if child is None:
                raise ChatUIProjectServiceError("Workspace file not found")
            if child.is_symlink():
                if not child.resolve(strict=False).is_relative_to(
                    Path(workspace_root_path)
                ):
                    raise ChatUIProjectServiceError(
                        "Workspace path escapes project directory"
                    )
                raise ChatUIProjectServiceError("Workspace file not found")
            if index < len(path_parts) - 1 and not child.is_dir():
                raise ChatUIProjectServiceError("Workspace file not found")
            target_file = child
        if not path_parts or not target_file.is_file():
            raise ChatUIProjectServiceError("Workspace file not found")

        return Path(workspace_root_path), target_file

    async def require_chat_workspace(
        self, owner: str, umo: str, *, directory: str | None = None
    ) -> tuple[PlatformSession | WebChatThread, Path]:
        """Resolve the workspace of a persisted, owned chat resource.

        Args:
            owner: Trusted principal's stable resource owner.
            umo: Exact origin of a main WebChat session or side thread.
            directory: Optional directory that must match the resolved root.

        Returns:
            The owned resource and its canonical workspace root.

        Raises:
            ChatUIProjectServiceError: A resource, association or path is invalid.
        """
        parsed = parse_webchat_umo(umo)
        if parsed is None or parsed[0] != owner:
            raise ChatUIProjectServiceError("Permission denied")
        resource_id = parsed[1]
        resource = await self.db.get_platform_session_by_id(resource_id)
        if resource is None:
            resource = await self.db.get_webchat_thread_by_id(resource_id)
            if resource is None or resource.creator != owner:
                raise ChatUIProjectServiceError("Permission denied")
            session = await self._get_owned_session(owner, resource.parent_session_id)
            if resource.parent_message_id:
                message = await self.db.get_platform_message_history_by_id(
                    resource.parent_message_id
                )
                if (
                    message is None
                    or message.user_id != session.session_id
                    or message.platform_id != "webchat"
                ):
                    raise ChatUIProjectServiceError("Permission denied")
            expected = f"webchat:FriendMessage:webchat!{owner}!{resource_id}"
        else:
            session = await self._get_owned_session(owner, resource_id)
            message_type = "GroupMessage" if session.is_group else "FriendMessage"
            expected = f"webchat:{message_type}:webchat!{owner}!{resource_id}"
        if umo != expected or session.platform_id != "webchat":
            raise ChatUIProjectServiceError("Permission denied")
        project = await self.db.get_project_by_session(session.session_id, creator=None)
        if project is not None:
            await self._get_owned_project(owner, project.project_id)
        try:
            root = resolve_project_workspace_root(
                project, fallback_umo=expected
            ).resolve()
            if project is not None and not root.is_dir():
                raise ChatUIProjectServiceError("Project workspace is unavailable")
            if directory is not None and (
                not isinstance(directory, str) or Path(directory).resolve() != root
            ):
                raise ChatUIProjectServiceError(
                    "Project directory does not match the session"
                )
        except (OSError, ValueError) as exc:
            raise ChatUIProjectServiceError("Invalid workspace directory") from exc
        return resource, root

    async def validate_project_operation(
        self, owner: str, umo: str, operation: str, payload: dict | None = None
    ) -> dict:
        """Prepare the audited project plugin's public operation fields.

        Args:
            owner: Authenticated principal's resource owner.
            umo: Explicit origin of the target chat resource.
            operation: project-status, project-load or project-unload.
            payload: Public fields supplied to the plugin extension.

        Returns:
            Safe plugin fields derived from the owned session and project.

        Raises:
            ChatUIProjectServiceError: Fields or project association are invalid.
        """
        if operation not in {"project-status", "project-load", "project-unload"}:
            raise ChatUIProjectServiceError("Project operation is unavailable")
        if payload is not None and not isinstance(payload, dict):
            raise ChatUIProjectServiceError("Invalid project payload")
        payload = dict(payload or {})
        fields = (
            {"umo"}
            if operation != "project-load"
            else {
                "umo",
                "directory",
                "force",
                "no_agentsmd",
                "no_codegraph",
                "create",
                "git_init",
            }
        )
        if set(payload) - fields or payload.get("umo", umo) != umo:
            raise ChatUIProjectServiceError("Unsupported project fields")
        resource, root = await self.require_chat_workspace(
            owner, umo, directory=payload.get("directory")
        )
        if operation != "project-load":
            return {"umo": umo}
        session_id = (
            resource.parent_session_id
            if isinstance(resource, WebChatThread)
            else resource.session_id
        )
        project = await self.db.get_project_by_session(session_id, owner)
        if project is None or not isinstance(payload.get("directory"), str):
            raise ChatUIProjectServiceError("Project is unavailable")
        for key in ("force", "no_agentsmd", "no_codegraph", "create", "git_init"):
            if key in payload and not isinstance(payload[key], bool):
                raise ChatUIProjectServiceError("Invalid project flag")
        if payload.get("create") or payload.get("git_init"):
            raise ChatUIProjectServiceError("Project directory must already exist")
        # 2026-11-07: project load now follows one rule on the plugin side —
        # inject AGENTS.md when the directory already contains one, never
        # generate it, never initialize codegraph. Legacy spcode_no_* project
        # columns are therefore ignored instead of being replayed as load
        # flags; keeping them here would let stale per-project settings
        # override the new contract.
        return {
            "umo": umo,
            "directory": str(root),
            "force": payload.get("force", False),
        }

    async def _get_owned_project(self, username: str, project_id: str):
        project = await self.db.get_chatui_project_by_id(project_id)
        if not project:
            raise ChatUIProjectServiceError(f"Project {project_id} not found")
        if project.creator != username:
            raise ChatUIProjectServiceError("Permission denied")
        return project

    async def _get_owned_session(self, username: str, session_id: str):
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatUIProjectServiceError(f"Session {session_id} not found")
        if session.creator != username or (
            dashboard_account_context.get() is not None
            and session.platform_id != "webchat"
        ):
            raise ChatUIProjectServiceError("Permission denied")
        return session

    @staticmethod
    def _serialize_project(project) -> dict:
        workspace_type = normalize_project_workspace_type(
            getattr(project, "workspace_type", WORKSPACE_TYPE_PROJECT)
        )
        workspace_path = normalize_workspace_path(
            getattr(project, "workspace_path", None)
        )
        try:
            resolved_workspace_path = str(
                resolve_project_workspace_root(project, fallback_umo="")
            )
        except (ValueError, OSError, RuntimeError):
            resolved_workspace_path = None
        return {
            "project_id": project.project_id,
            "title": project.title,
            "emoji": project.emoji,
            "description": project.description,
            "workspace_type": workspace_type,
            "workspace_path": workspace_path,
            "resolved_workspace_path": resolved_workspace_path,
            "spcode_auto_load": bool(getattr(project, "spcode_auto_load", True)),
            "spcode_force": bool(getattr(project, "spcode_force", False)),
            "spcode_no_agentsmd": bool(getattr(project, "spcode_no_agentsmd", False)),
            "spcode_no_codegraph": bool(getattr(project, "spcode_no_codegraph", False)),
            "created_at": to_utc_isoformat(project.created_at),
            "updated_at": to_utc_isoformat(project.updated_at),
        }

    @staticmethod
    def _serialize_session(session) -> dict:
        return {
            "session_id": session.session_id,
            "platform_id": session.platform_id,
            "creator": session.creator,
            "display_name": session.display_name,
            "is_group": session.is_group,
            "created_at": to_utc_isoformat(session.created_at),
            "updated_at": to_utc_isoformat(session.updated_at),
            # 2026-09-18 (elecvoid243): project session rows carry the same
            # star marker as the flat ChatUI session list.
            "starred": bool(session.starred),
            "star_color": getattr(session, "star_color", None),
        }

    @staticmethod
    def _as_payload(data: object) -> dict:
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _normalize_workspace_config(
        payload: dict,
        *,
        fallback_type: str | None = None,
        fallback_path: str | None = None,
    ) -> tuple[str, str | None]:
        """Normalize project workspace config from request payload.

        Args:
            payload: Request payload.
            fallback_type: Existing workspace type used when omitted.
            fallback_path: Existing workspace path used when omitted.

        Returns:
            Normalized workspace type and path.

        Raises:
            ChatUIProjectServiceError: If the mode or custom directory is invalid.
        """
        workspace_type = payload.get(
            "workspace_type", fallback_type or WORKSPACE_TYPE_PROJECT
        )
        if workspace_type not in (WORKSPACE_TYPE_PROJECT, WORKSPACE_TYPE_CUSTOM):
            raise ChatUIProjectServiceError("Invalid project workspace type")
        raw_path = payload.get(
            "workspace_path",
            fallback_path if workspace_type == WORKSPACE_TYPE_CUSTOM else None,
        )
        workspace_path = normalize_workspace_path(raw_path)

        if workspace_type == WORKSPACE_TYPE_PROJECT:
            if raw_path is not None:
                raise ChatUIProjectServiceError(
                    "Select custom mode to specify a workspace path"
                )
            return workspace_type, None

        if not workspace_path:
            raise ChatUIProjectServiceError("Custom workspace requires a path")
        try:
            workspace_root = workspace_path_to_root(workspace_path)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ChatUIProjectServiceError(str(exc)) from exc
        if not workspace_root.exists():
            raise ChatUIProjectServiceError("Custom workspace path does not exist")
        if not workspace_root.is_dir():
            raise ChatUIProjectServiceError("Custom workspace path must be a directory")
        if not os.access(workspace_root, os.R_OK | os.W_OK | os.X_OK):
            raise ChatUIProjectServiceError(
                "Custom workspace path requires read, write, and enter permissions"
            )
        return workspace_type, workspace_path
