"""Lifecycle and transport for one Agent run."""

import asyncio
import json
import subprocess
import sys
import tempfile
from collections import deque
from importlib.util import find_spec
from pathlib import Path
from uuid import uuid4

from mcp.types import ImageContent

from astrbot.core.utils.astrbot_path import get_astrbot_temp_path


class PtcRuntime:
    def __init__(self) -> None:
        self.process: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        # Only the parent knows the offsets into this private, delete-on-close file.
        self._image_file = None
        self._images: dict[str, tuple[int, int, str]] = {}
        self._state = "{}"

    async def close(self) -> None:
        """Release the Agent run's worker and committed state."""
        self._images.clear()
        if self._image_file is not None:
            self._image_file.close()
            self._image_file = None
        self._state = "{}"
        await self._stop_worker()

    async def _stop_worker(self) -> None:
        """Stop the isolated worker, including a non-yielding JS program."""
        process, self.process = self.process, None
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.communicate()

    async def execute(
        self, code, names, dispatch, timeout_ms, trace=None, selected=None
    ) -> str:
        """Run one program with a wall-clock deadline including tool calls.

        Args:
            code: JavaScript function body.
            names: Short names advertised to this isolate.
            dispatch: Main-process validator and tool executor.
            timeout_ms: Overall deadline in milliseconds.
            trace: Optional observer of subcall status and successful commits.
            selected: Receives explicitly selected images on successful commit.

        Returns:
            Selected output or a program failure notice.

        Raises:
            asyncio.CancelledError: The Agent was interrupted.
        """
        async with self.lock:
            calls = []
            start = self._image_file.seek(0, 2) if self._image_file else 0
            committed = False
            try:
                output, state, images, refs = await asyncio.wait_for(
                    self._exchange(code, names, dispatch, calls, trace),
                    timeout_ms / 1000,
                )
                if state is not None:
                    if len(state.encode("utf-8")) > 16 * 1024 * 1024:
                        output = "run_code failed: state exceeds 16 MiB."
                    elif any(
                        not isinstance(ref, str)
                        or (ref not in images and ref not in self._images)
                        for ref in refs
                    ):
                        output = "run_code failed: invalid or expired image reference."
                    else:
                        emitted = []
                        if selected is not None:
                            for ref in dict.fromkeys(refs):
                                offset, length, mime = (
                                    images.get(ref) or self._images[ref]
                                )
                                self._image_file.seek(offset)
                                data = self._image_file.read(length)
                                if len(data) != length:
                                    raise RuntimeError("Incomplete PTC image")
                                emitted.append(
                                    ImageContent(
                                        type="image",
                                        data=data.decode("ascii"),
                                        mimeType=mime,
                                    )
                                )
                            selected.extend(emitted)
                        self._images.update(images)
                        self._state = state
                        committed = True
                        if trace is not None:
                            trace.success = True
                        return output
            except asyncio.TimeoutError:
                await self._stop_worker()
                output = "run_code failed: program timed out."
            except asyncio.CancelledError:
                await self._stop_worker()
                raise
            except Exception as exc:
                await self._stop_worker()
                output = f"run_code failed: {exc}"
            finally:
                if not committed and self._image_file is not None:
                    self._image_file.truncate(start)

            for status, label in (
                ("completed", "Completed (effects retained)"),
                ("failed", "Failed (effects possible)"),
                ("not_started", "Not executed"),
                ("uncertain", "Outcome uncertain (effects possible)"),
            ):
                entries = [
                    f"#{c['id']} {c['name']}" for c in calls if c["status"] == status
                ]
                if entries:
                    output += f"\n{label}: " + ", ".join(entries)
            return output

    async def _exchange(
        self, code, names, dispatch, calls, trace
    ) -> tuple[str, str | None, dict[str, tuple[int, int, str]], list[str]]:
        images = {}
        if self.process is not None and self.process.returncode is not None:
            await self._stop_worker()
        if self.process is None:
            spec = find_spec("py_mini_racer")
            if not spec or not spec.origin:
                raise RuntimeError("mini-racer is unavailable")
            self.process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-u",
                str(Path(__file__).with_name("worker.py")),
                str(Path(spec.origin).parent.parent),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=128 * 1024 * 1024,
            )
        reader, writer = self.process.stdout, self.process.stdin
        assert reader and writer
        request = {"code": code, "names": names, "state": self._state}
        queued = deque()
        active = {}
        completed = asyncio.Queue()

        async def run_call(call):
            call["status"] = "running"
            if trace is not None:
                trace.update(call)
            try:
                result = await dispatch(call["name"], call.get("args"))
                if contents := result.pop("_images", None):
                    if self._image_file is None:
                        directory = Path(get_astrbot_temp_path())
                        directory.mkdir(parents=True, exist_ok=True)
                        self._image_file = tempfile.TemporaryFile(dir=directory)
                    refs = []
                    for image in contents:
                        ref = uuid4().hex
                        offset = self._image_file.tell()
                        length = self._image_file.write(image.data.encode("ascii"))
                        images[ref] = (offset, length, image.mimeType)
                        refs.append(ref)
                    result["value"]["images"] = refs
                call["attachments"] = result.pop("_attachments", None)
                # Display-only text must never enter the worker response.
                call["display"] = result.pop("_display", None)
                call["result"] = result
                if "stop" in result:
                    call["status"] = "not_started"
                elif "error" in result:
                    call["status"] = "failed"
                else:
                    call["status"] = "completed"
                return result
            finally:
                if call["status"] == "running":
                    call["status"] = "uncertain"
                if trace is not None:
                    trace.update(call)
                # Keep only status for failure reporting after the trace is copied.
                call.pop("display", None)
                call.pop("attachments", None)
                call.pop("result", None)
                call.pop("args", None)

        reads = {"read_file", "grep"}
        try:
            while True:
                writer.write(json.dumps(request, allow_nan=False).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()
                if not line:
                    raise RuntimeError("V8 worker exited unexpectedly")
                event = json.loads(line)
                # A terminal batch is recorded for diagnostics only. Never
                # dispatch its requests, including the rejected 129th call.
                for call in event.get("calls", ()):
                    call["status"] = "queued" if len(calls) < 128 else "not_started"
                    calls.append(call)
                    if trace is not None:
                        trace.append(call)
                    if len(calls) > 128:
                        raise RuntimeError("Exceeded 128 tool calls")
                    queued.append(call)
                if event["type"] == "fatal":
                    raise RuntimeError(event["message"])
                if event["type"] == "error":
                    return f"run_code failed: {event['message']}", None, {}, []
                if event["type"] == "done":
                    if active or queued:
                        raise RuntimeError(
                            "Program returned with unfinished tool calls"
                        )
                    return event["output"], event["state"], images, event["images"]
                if event["type"] != "calls":
                    raise RuntimeError("Unexpected V8 worker message")
                # Only the front of the queue may join an active read batch.
                while queued and len(active) < 4:
                    call = queued[0]
                    if active and (
                        call["name"] not in reads
                        or any(item["name"] not in reads for item in active.values())
                    ):
                        break
                    queued.popleft()
                    task = asyncio.create_task(run_call(call))
                    active[task] = call
                    task.add_done_callback(completed.put_nowait)
                # Timers in V8 can issue more calls or finish the program
                # while a slow subcall is still running.
                try:
                    task = await asyncio.wait_for(completed.get(), timeout=0.05)
                except asyncio.TimeoutError:
                    request = None
                    continue
                call = active.pop(task)
                result = task.result()
                if "stop" in result:
                    raise RuntimeError(result["stop"])
                request = {"id": call["id"], **result}
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise RuntimeError("V8 worker exited unexpectedly") from exc
        finally:
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            for call in calls:
                if call["status"] == "queued":
                    call["status"] = "not_started"
                    if trace is not None:
                        trace.update(call)
