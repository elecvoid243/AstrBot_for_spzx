import hashlib
import json
import uuid
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from astrbot.api import logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.agent_teams.assets import RoleAssetError
from astrbot.core.agent_teams.chat import ChatCaller
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.workspace import (
    PLATFORM_WORKSPACE_KEY,
    RunWorkspace,
    can_use_platform_workspace,
)

from .commands import (
    AdminCommands,
    ConversationCommands,
    FileAccessCommands,
    HelpCommand,
    NameCommand,
    ProviderCommands,
    SetUnsetCommands,
    SIDCommand,
)


class Main(star.Star):
    def __init__(self, context: star.Context) -> None:
        self.context = context

        self.admin_c = AdminCommands(self.context)
        self.conversation_c = ConversationCommands(self.context)
        self.help_c = HelpCommand(self.context)
        self.name_c = NameCommand(self.context)
        self.provider_c = ProviderCommands(self.context)
        self.setunset_c = SetUnsetCommands(self.context)
        self.sid_c = SIDCommand(self.context)
        self.file_access_c = FileAccessCommands(self.context)

    @filter.command("help")
    async def help(self, event: AstrMessageEvent) -> None:
        """查看帮助信息"""
        await self.help_c.help(event)

    @filter.command("sid")
    async def sid(self, event: AstrMessageEvent) -> None:
        """获取会话 ID 及其他相关信息"""
        await self.sid_c.sid(event)

    @filter.command("asset")
    async def asset(self, event: AstrMessageEvent, request: GreedyStr) -> None:
        """Explicitly invoke an opened asset or inspect its returned result.

        Args:
            event: Actual platform sender and source conversation.
            request: Asset name/ID followed by an optional pipe and JSON inputs.
        """
        if event.get_extra("agent_team_execution") is not None:
            return

        wecom_event = None
        if event.get_platform_name() == "wecom_ai_bot":
            from astrbot.core.platform.sources.wecom_ai_bot.wecomai_event import (
                WecomAIBotMessageEvent,
            )

            wecom_event = cast(WecomAIBotMessageEvent, event)
            raw = wecom_event.message_obj.raw_message
            stream_id = (
                raw.get("stream_id", wecom_event.session_id)
                if isinstance(raw, dict)
                else wecom_event.session_id
            )
            pending = wecom_event.queue_mgr.get_pending_response(stream_id) or {}
            callback = pending.get("callback_params", {})
            if callback.get("connection_mode") == "long_connection":
                available = (
                    bool(wecom_event.long_connection_sender)
                    and isinstance(callback.get("req_id"), str)
                    and bool(callback["req_id"])
                )
            else:
                available = bool(pending.get("source_response_available"))
            if not available:
                logger.warning(
                    "Asset invocation requires an available original WeCom response"
                )
                event.stop_event()
                return

        async def send_source(actual: ChatCaller | None, text: str) -> bool:
            """Keep explicit asset output on this event's original response.

            Args:
                actual: Caller verified against the saved grant, when available.
                text: Safe status, clarification or final result projection.

            Returns:
                True after the original response channel accepted the message.
            """
            if wecom_event is not None:
                accepted = await wecom_event.send(
                    event.plain_result(text), source_only=True
                )
            else:
                accepted = await event.send(event.plain_result(text))
            return accepted is not False

        context = cast(star.Context, self.context)
        service = context.workflow_service
        if service is None:
            await send_source(None, "Asset invocation is unavailable.")
            event.stop_event()
            return
        try:
            caller = ChatCaller(
                platform_id=str(event.get_platform_id()),
                sender_id=str(event.get_sender_id()),
                source=event.unified_msg_origin,
                profile_id=context.astrbot_config_mgr.get_conf_info(
                    event.unified_msg_origin
                )["id"],
            )
            # CommandFilter normalizes whitespace for argument matching. Read
            # the original event tail so quoted JSON input keeps its exact text.
            command_parts = event.get_message_str().split(maxsplit=1)
            request = GreedyStr(
                command_parts[1].strip() if len(command_parts) > 1 else ""
            )

            if not request or request == "list":
                offered = await service.chat.list_assets(caller)
                text = 'Usage: /asset <name or ID> | {"input":"value"}\n'
                text += json.dumps(offered, ensure_ascii=False)
                await send_source(caller, text)
            elif request == "whoami":
                await send_source(
                    caller, json.dumps(caller.model_dump(), ensure_ascii=False)
                )
            elif request.startswith("connect "):
                connection = await service.chat.confirm_browser(
                    caller, request.removeprefix("connect ").strip()
                )
                await send_source(caller, json.dumps(connection, ensure_ascii=False))
            elif request.startswith("answer "):
                parts = request.split(maxsplit=3)
                if len(parts) != 4:
                    raise ValueError("Usage: /asset answer <run> <todo> <JSON answer>")
                payload = json.loads(parts[3])
                if not isinstance(payload, dict):
                    raise ValueError("Answer must be a JSON object")
                payload["request_id"] = str(uuid.uuid4())
                projection = await service.chat.answer_browser_todo(
                    caller, parts[1], parts[2], payload
                )
                await send_source(caller, json.dumps(projection, ensure_ascii=False))
            elif request.startswith("status "):
                run_id = request.removeprefix("status ").strip()
                await service.chat.get_run(caller, run_id)

                delivered = await service.chat.deliver_pending(send_source, run_id)
                if not delivered:
                    projection = await service.chat.get_run(caller, run_id)
                    text = json.dumps(projection, ensure_ascii=False)
                    for offset in range(0, len(text), 1500):
                        await send_source(caller, text[offset : offset + 1500])
            else:
                selector, separator, raw_inputs = request.partition("|")
                inputs = json.loads(raw_inputs) if separator else {}
                if not isinstance(inputs, dict):
                    raise ValueError("Inputs must be a JSON object")
                message_id = getattr(event.message_obj, "message_id", None)
                request_id = (
                    hashlib.sha256(str(message_id).encode()).hexdigest()
                    if message_id and message_id != "unknown"
                    else None
                )
                response = await service.chat.invoke(
                    caller, selector.strip(), inputs, request_id=request_id
                )
                if response["status"] == "accepted":
                    run_id = response["run_id"]
                    if not await service.chat.deliver_pending(send_source, run_id):
                        projected = await service.chat.get_run(caller, run_id)
                        await send_source(
                            caller,
                            f"Run {run_id}: {projected['status']}. Details: {response['detail_path']}",
                        )
                else:
                    await send_source(caller, json.dumps(response, ensure_ascii=False))
        except (RoleAssetError, ValueError, ValidationError) as exc:
            await send_source(None, str(exc))
        event.stop_event()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("name")
    async def name(self, event: AstrMessageEvent, alias: GreedyStr) -> None:
        """Set display name for current UMO"""
        await self.name_c.name(event, alias)

    @filter.command("project")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def project(self, event: AstrMessageEvent, request: GreedyStr) -> None:
        """管理当前消息来源的工作区：load <绝对路径> / status / unload。

        Args:
            event: Incoming message with its original platform identity.
            request: Operation and optional directory.
        """
        context = cast(star.Context, self.context)
        if not can_use_platform_workspace(event, context):
            event.set_result(
                event.plain_result("仅限非 ChatUI 平台的 AstrBot 管理员使用。")
            )
            return
        umo = event.unified_msg_origin
        db = context.get_db()
        # CommandFilter collapses repeated whitespace, including inside paths.
        raw = event.get_message_str().split(maxsplit=1)
        parts = (raw[1] if len(raw) > 1 else request).strip().split(maxsplit=1)
        if len(parts) == 2 and parts[0] == "load":
            try:
                directory = Path(parts[1]).expanduser()
                if not directory.is_absolute():
                    raise ValueError
                root = directory.resolve(strict=True)
                RunWorkspace(root, root).validate()
                next(root.iterdir(), None)
            except (OSError, RuntimeError, ValueError):
                reply = "目录不可用，请提供可访问的绝对目录路径。原工作区未更改。"
            else:
                await db.insert_preference_or_update(
                    "umo", umo, PLATFORM_WORKSPACE_KEY, {"val": str(root)}
                )
                reply = f"已加载工作区：{root}"
        elif parts == ["status"]:
            binding = await db.get_preference("umo", umo, PLATFORM_WORKSPACE_KEY)
            reply = "当前消息来源未加载工作区。"
            if binding is not None:
                root = Path(binding.value["val"])
                try:
                    RunWorkspace(root, root).validate()
                except OSError:
                    reply = f"工作区不可用：{root}"
                else:
                    reply = f"当前工作区：{root}"
        elif parts == ["unload"]:
            await db.remove_preference("umo", umo, PLATFORM_WORKSPACE_KEY)
            reply = "已卸载当前消息来源的工作区。"
        else:
            reply = "用法：/project load <绝对路径> | /project status | /project unload"
        event.set_result(event.plain_result(reply))

    @filter.command("mode")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def mode(self, event: AstrMessageEvent, mode: str | None = None) -> None:
        """查看或切换文件访问模式：full / readonly / workspace"""
        await self.file_access_c.set_mode(event, mode)

    @filter.command("reset")
    @filter.permission_type(filter.PermissionType.SHARED_GROUP_ADMIN)
    async def reset(self, message: AstrMessageEvent) -> None:
        """开始新对话，保留之前的历史。

        Args:
            message: 命令事件，标识会话与发送者。
        """
        await self.conversation_c.new_conv(message)

    @filter.command("stop")
    async def stop(self, message: AstrMessageEvent) -> None:
        """停止 Agent 执行"""
        await self.conversation_c.stop(message)

    @filter.command("new")
    @filter.permission_type(filter.PermissionType.SHARED_GROUP_ADMIN)
    async def new_conv(self, message: AstrMessageEvent) -> None:
        """开始新对话，保留之前的历史。

        Args:
            message: 命令事件，标识会话与发送者。
        """
        await self.conversation_c.new_conv(message)

    @filter.command("stats")
    async def stats(self, message: AstrMessageEvent) -> None:
        """显示当前会话的 Token 用量统计"""
        await self.conversation_c.stats(message)

    @filter.command("context")
    async def context(self, message: AstrMessageEvent) -> None:
        """显示当前上下文窗口的 Token 占用"""
        await self.conversation_c.cmd_context(message)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("provider")
    async def provider(
        self,
        event: AstrMessageEvent,
        idx: str | int | None = None,
        idx2: int | None = None,
    ) -> None:
        """查看或切换 LLM Provider"""
        await self.provider_c.provider(event, idx, idx2)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("dashboard_update")
    async def update_dashboard(self, event: AstrMessageEvent) -> None:
        """更新 AstrBot WebUI"""
        await self.admin_c.update_dashboard(event)

    @filter.command("set")
    async def set_variable(self, event: AstrMessageEvent, key: str, value: str) -> None:
        """设置会话变量"""
        await self.setunset_c.set_variable(event, key, value)

    @filter.command("unset")
    async def unset_variable(self, event: AstrMessageEvent, key: str) -> None:
        """移除会话变量"""
        await self.setunset_c.unset_variable(event, key)
