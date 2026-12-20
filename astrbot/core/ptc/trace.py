"""WebChat-only execution events, independent of the model tool result."""

import asyncio
import json
import time
from uuid import uuid4


class ProgramTrace:
    def __init__(self, call_id, tools):
        self.call_id = call_id
        self.program_id = uuid4().hex
        self.tools = tools
        self.success = False
        self.interrupted = False
        self.interrupted_at = None
        self.pending = asyncio.Queue()

    def update(self, record):
        """Snapshot each transition before the scheduler mutates its record.

        Args:
            record: A worker request annotated by the main-process scheduler.
        """
        tool = self.tools.get(record["name"])
        call = {
            "id": f"{self.program_id}:{record['id']}",
            "name": tool.name if tool else record["name"],
            "status": record["status"],
            "args": record.get("args"),
        }
        value = record.get("result", {}).get("value")
        if "approval" in record:
            call["approval"] = record["approval"]
            if record["approval"] == "pending":
                self.interrupted_at = time.time()
        if record.get("attachments"):
            call["_attachments"] = record["attachments"]
        if (
            record["name"] in ("edit_file", "apply_patch")
            and isinstance(value, dict)
            and value.get("mode") in ("edit", "applied", "preview", "rollback")
        ):
            call["file_diff"] = value
        elif record["name"] in ("write_file", "remove_file") and isinstance(
            value, dict
        ):
            call["file_diff"] = {
                "mode": "write" if record["name"] == "write_file" else "remove",
                "path": value["path"],
            }
        if record.get("display"):
            call["result"] = record["display"]
        elif "result" in record:
            result = record["result"]
            if isinstance(result, dict) and "value" in result:
                result = result["value"]
            call["result"] = json.dumps(result, ensure_ascii=False, indent=2)
        self.pending.put_nowait(call)

    append = update

    async def publish(self, event):
        """Serialize live changes before the ordinary tool result is sent.

        Args:
            event: Originating WebChat request.
        """
        from astrbot.core.message.components import Json
        from astrbot.core.message.message_event_result import MessageChain

        attachment_ids = []
        while True:
            call = await self.pending.get()
            data = {"id": self.call_id, "status": "running"}
            if self.interrupted_at:
                data.update(status="interrupted", finished_ts=self.interrupted_at)
            if call is None:
                data["finished_ts"] = self.interrupted_at or time.time()
                data["status"] = (
                    "interrupted"
                    if self.interrupted
                    else "completed"
                    if self.success
                    else "failed"
                )
            else:
                # Index into the parent's owned attachments so retention and
                # session transfers work exactly as for ordinary tool calls.
                start = len(attachment_ids)
                attachment_ids.extend(call.pop("_attachments", ()))
                if len(attachment_ids) > start:
                    call["image_indices"] = list(range(start, len(attachment_ids)))
                    data["image_attachment_ids"] = attachment_ids.copy()
                data["subcall"] = call
            await event.send(MessageChain(type="ptc_trace", chain=[Json(data=data)]))
            if call is None:
                return
