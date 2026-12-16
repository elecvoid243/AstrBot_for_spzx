from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary, WeakValueDictionary

if TYPE_CHECKING:
    from astrbot.core.platform import AstrMessageEvent


class AgentManualPause:
    """Share a reversible, chat-owned pause with current and starting runners."""

    def __init__(self) -> None:
        """Initialize an open admission gate with no human observation."""
        self.revision = 0
        self.requested = asyncio.Event()
        self.resumed = asyncio.Event()
        self.resumed.set()
        self.observation = ""

    def pause(self) -> None:
        """Invalidate pending plans before allowing any asynchronous work."""
        self.revision += 1
        self.resumed.clear()
        self.requested.set()

    def resume(self, observation: str = "") -> None:
        """Open the gate only after explicit handback or terminal cancellation.

        Args:
            observation: Fresh browser state obtained before renewing admission.
        """
        self.observation = observation
        self.requested.clear()
        self.resumed.set()


class ActiveEventRegistry:
    """维护 unified_msg_origin 到活跃事件的映射。

    用于在 reset 等场景下终止该会话正在处理的事件。
    """

    def __init__(self) -> None:
        self._events: dict[str, set[AstrMessageEvent]] = defaultdict(set)
        self._agent_stop_callbacks: dict[AstrMessageEvent, Callable[[], None]] = {}
        self._background_tasks: dict[
            str, dict[asyncio.Task[None], AstrMessageEvent]
        ] = defaultdict(dict)
        self._background_cancel_requested: set[asyncio.Task[None]] = set()
        self._manual_pauses: WeakKeyDictionary[
            asyncio.AbstractEventLoop, WeakValueDictionary[str, AgentManualPause]
        ] = WeakKeyDictionary()

    def get_agent_manual_pause(self, umo: str) -> AgentManualPause:
        """Get the shared gate without retaining completed chats indefinitely.

        Args:
            umo: Trusted chat identity from the event or owning browser plugin.

        Returns:
            The gate retained by its active runners and browser owner.
        """
        loop = asyncio.get_running_loop()
        gates = self._manual_pauses.setdefault(loop, WeakValueDictionary())
        gate = gates.get(umo)
        if gate is None:
            gate = AgentManualPause()
            gates[umo] = gate
        return gate

    def register(self, event: AstrMessageEvent) -> None:
        """Admit an event before asynchronous request preparation can begin.

        Args:
            event: Trusted platform event whose current control boundary is retained.
        """
        events = self._events[event.unified_msg_origin]
        if event in events:
            return
        events.add(event)
        if not hasattr(event, "set_extra"):
            return
        try:
            gate = self.get_agent_manual_pause(event.unified_msg_origin)
        except RuntimeError:
            # Synchronous registry clients do not prepare asynchronous Agent turns.
            return
        event.set_extra(
            "_agent_manual_pause_boundary",
            (gate, gate.revision - int(gate.requested.is_set())),
        )

    def has_active_agent(self, umo: str) -> bool:
        """Check running foreground or background Agent executions.

        Args:
            umo: Trusted unified message origin owning the browser.

        Returns:
            Whether takeover must wait for an Agent execution to finish.
        """
        return (
            bool(self._events.get(umo))
            or any(
                event.unified_msg_origin == umo for event in self._agent_stop_callbacks
            )
            or any(not task.done() for task in self._background_tasks.get(umo, {}))
        )

    def unregister(self, event: AstrMessageEvent) -> None:
        umo = event.unified_msg_origin
        self._agent_stop_callbacks.pop(event, None)
        self._events[umo].discard(event)
        if not self._events[umo]:
            del self._events[umo]

    def register_agent_stop_callback(
        self,
        event: AstrMessageEvent,
        callback: Callable[[], None],
    ) -> None:
        """Register immediate Agent cancellation for an active event.

        Args:
            event: Event that owns the active Agent execution.
            callback: Callback that requests cancellation of the active execution.
        """
        self._agent_stop_callbacks[event] = callback

    def unregister_agent_stop_callback(self, event: AstrMessageEvent) -> None:
        """Remove the Agent cancellation callback for an event.

        Args:
            event: Event whose active Agent execution has finished.
        """
        self._agent_stop_callbacks.pop(event, None)

    def get_background_stop_signal(self, event: AstrMessageEvent) -> asyncio.Event:
        """Return the shared stop signal for an event's background execution.

        Repeated calls for the same event reuse its signal, including a signal
        propagated by reference into a background wakeup event. New user events
        have independent signals.

        Args:
            event: Event that owns the background execution.

        Returns:
            The in-memory stop signal shared by the event and its wakeup events.
        """
        signal = event.get_extra("_background_stop_signal")
        if signal is None:
            signal = asyncio.Event()
            event.set_extra("_background_stop_signal", signal)
        if event.get_extra("agent_stop_requested"):
            signal.set()
        return signal

    def register_background_task(
        self,
        event: AstrMessageEvent,
        task: asyncio.Task[None],
    ) -> None:
        """Track a background task independently of its foreground execution.

        The registry retains the task and its owner by unified message origin
        until completion. An already stopped owner causes immediate cancellation.

        Args:
            event: Event that owns the task and its shared stop signal.
            task: Background execution task to retain and remove on completion.

        Returns:
            None.
        """
        if task.done():
            return
        umo = event.unified_msg_origin
        self._background_tasks[umo][task] = event

        def remove_task(done_task: asyncio.Task[None]) -> None:
            tasks = self._background_tasks.get(umo)
            if tasks is not None:
                tasks.pop(done_task, None)
                if not tasks:
                    del self._background_tasks[umo]
            self._background_cancel_requested.discard(done_task)

        task.add_done_callback(remove_task)
        if self.get_background_stop_signal(event).is_set():
            self._background_cancel_requested.add(task)
            task.cancel()

    def uses_worktree(self, tree: Path) -> bool:
        """Check running and background events before removing a worktree.

        Args:
            tree: Canonical absolute checkout root under consideration.

        Returns:
            Whether a live event still uses this checkout, even after a switch.
        """
        from astrbot.core.workspace import RunWorkspace

        background = (tasks.values() for tasks in self._background_tasks.values())
        for events in chain(self._events.values(), background):
            for event in events:
                selected = getattr(event, "run_workspace", None)
                if isinstance(selected, RunWorkspace) and selected.cwd.is_relative_to(
                    tree
                ):
                    return True
        return False

    def stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
    ) -> int:
        """终止指定 UMO 的所有活跃事件及其后台任务。

        Args:
            umo: 统一消息来源标识符。
            exclude: 需要排除的事件（通常是发起 reset 的事件本身）。

        Returns:
            被终止的事件数量。
        """
        events = set(self._events.get(umo, []))
        events.update(
            event
            for task, event in self._background_tasks.get(umo, {}).items()
            if not task.done()
        )
        for event in events:
            if event is not exclude:
                event.stop_event()
        return self.request_agent_stop_all(umo, exclude)

    def request_agent_stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
        *,
        message_id: str | None = None,
        goal_id: str | None = None,
    ) -> int:
        """Request agent cancellation while allowing history cleanup to finish.

        Args:
            umo: Unified message origin of the active events.
            exclude: Event to exclude from cancellation.
            message_id: Optional message identity limiting cancellation to one turn.
            goal_id: Optional goal identity. When set, only turns carrying that
                ``goal_id`` extra are stopped, so a goal edit/clear cannot
                cancel an ordinary user turn running in the same session.

        Returns:
            Number of distinct events receiving a cancellation request.
        """
        tasks = self._background_tasks.get(umo, {})
        events = set(self._events.get(umo, []))
        events.update(event for task, event in tasks.items() if not task.done())
        count = 0
        for event in events:
            if (
                event is not exclude
                and (message_id is None or event.message_obj.message_id == message_id)
                and (goal_id is None or event.get_extra("goal_id") == goal_id)
            ):
                event.set_extra("agent_stop_requested", True)
                self.get_background_stop_signal(event).set()
                callback = self._agent_stop_callbacks.get(event)
                if callback:
                    callback()
                count += 1
        for task, event in list(tasks.items()):
            if (
                event is not exclude
                and (message_id is None or event.message_obj.message_id == message_id)
                and (goal_id is None or event.get_extra("goal_id") == goal_id)
                and not task.done()
                and task not in self._background_cancel_requested
            ):
                # Repeated stop requests must not interrupt cancellation cleanup.
                self._background_cancel_requested.add(task)
                task.cancel()
        return count


active_event_registry = ActiveEventRegistry()
