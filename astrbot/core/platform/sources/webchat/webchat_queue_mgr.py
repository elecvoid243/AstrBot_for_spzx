import asyncio
from collections.abc import Awaitable, Callable

from astrbot import logger

SYSTEM_SUBSCRIBER_QUEUE_SIZE = 256
"""Max buffered system-event payloads per subscriber; overflow is dropped."""


def _extract_conversation_id(session_id: str) -> str:
    """Extract raw webchat conversation id from event/session id."""
    if session_id.startswith("webchat!"):
        parts = session_id.split("!", 2)
        if len(parts) == 3:
            return parts[2]
    return session_id


class WebChatQueueMgr:
    def __init__(self, queue_maxsize: int = 128, back_queue_maxsize: int = 512) -> None:
        self.queues: dict[str, asyncio.Queue] = {}
        """Conversation ID to asyncio.Queue mapping"""
        self.back_queues: dict[str, asyncio.Queue] = {}
        """Request ID to asyncio.Queue mapping for responses"""
        self._back_queue_close_events: dict[str, asyncio.Event] = {}
        self._conversation_back_requests: dict[str, set[str]] = {}
        self._request_conversation: dict[str, str] = {}
        self._queue_close_events: dict[str, asyncio.Event] = {}
        self._listener_tasks: dict[str, asyncio.Task] = {}
        self._listener_callback: Callable[[tuple], Awaitable[None]] | None = None
        self.queue_maxsize = queue_maxsize
        self.back_queue_maxsize = back_queue_maxsize
        self.system_subscribers: dict[str, set[asyncio.Queue]] = {}
        """Conversation ID to system-event subscriber queues (fan-out)."""

    def get_or_create_queue(self, conversation_id: str) -> asyncio.Queue:
        """Get or create a queue for the given conversation ID"""
        if conversation_id not in self.queues:
            self.queues[conversation_id] = asyncio.Queue(maxsize=self.queue_maxsize)
            self._queue_close_events[conversation_id] = asyncio.Event()
            self._start_listener_if_needed(conversation_id)
        return self.queues[conversation_id]

    def get_or_create_back_queue(
        self,
        request_id: str,
        conversation_id: str | None = None,
    ) -> asyncio.Queue:
        """Get or create a back queue for the given request ID"""
        if request_id not in self.back_queues:
            self.back_queues[request_id] = asyncio.Queue(
                maxsize=self.back_queue_maxsize
            )
            self._back_queue_close_events[request_id] = asyncio.Event()
        if conversation_id:
            self._request_conversation[request_id] = conversation_id
            if conversation_id not in self._conversation_back_requests:
                self._conversation_back_requests[conversation_id] = set()
            self._conversation_back_requests[conversation_id].add(request_id)
        return self.back_queues[request_id]

    async def put_back_queue(self, request_id: str, data: object) -> bool:
        """Write a response while the request queue remains active.

        Args:
            request_id: Response request identifier.
            data: Payload to enqueue.

        Returns:
            Whether an active response queue accepted the payload.
        """
        queue = self.back_queues.get(request_id)
        close_event = self._back_queue_close_events.get(request_id)
        if queue is None or close_event is None or close_event.is_set():
            return False

        try:
            queue.put_nowait(data)
            return True
        except asyncio.QueueFull:
            pass

        put_task = asyncio.create_task(queue.put(data))
        close_task = asyncio.create_task(close_event.wait())
        try:
            done, _ = await asyncio.wait(
                {put_task, close_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if close_task in done:
                return False
            await put_task
            return True
        finally:
            for task in (put_task, close_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(put_task, close_task, return_exceptions=True)

    def remove_back_queue(self, request_id: str):
        """Remove back queue for the given request ID"""
        close_event = self._back_queue_close_events.pop(request_id, None)
        if close_event is not None:
            close_event.set()
        self.back_queues.pop(request_id, None)
        conversation_id = self._request_conversation.pop(request_id, None)
        if conversation_id:
            request_ids = self._conversation_back_requests.get(conversation_id)
            if request_ids is not None:
                request_ids.discard(request_id)
                if not request_ids:
                    self._conversation_back_requests.pop(conversation_id, None)

    def subscribe_system(self, conversation_id: str) -> asyncio.Queue:
        """Register a system-event subscriber queue for a conversation.

        Args:
            conversation_id: Raw webchat conversation id.

        Returns:
            A new bounded queue receiving mirrored event payloads.
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=SYSTEM_SUBSCRIBER_QUEUE_SIZE)
        self.system_subscribers.setdefault(conversation_id, set()).add(queue)
        return queue

    def unsubscribe_system(self, conversation_id: str, queue: asyncio.Queue) -> None:
        """Remove a system-event subscriber; cleans up the empty bucket."""
        subscribers = self.system_subscribers.get(conversation_id)
        if not subscribers:
            return
        subscribers.discard(queue)
        if not subscribers:
            self.system_subscribers.pop(conversation_id, None)

    def has_system_subscribers(self, conversation_id: str) -> bool:
        """Return True when at least one system-event subscriber exists."""
        return bool(self.system_subscribers.get(conversation_id))

    async def put_system_event(self, conversation_id: str, payload: dict) -> bool:
        """Mirror one event payload to all system-event subscribers.

        Zero-cost no-op when nobody subscribes. A full subscriber queue drops
        the payload (chat display is best-effort) and never blocks the sender.

        Args:
            conversation_id: Raw webchat conversation id.
            payload: The exact payload dict also written to the back queue.

        Returns:
            True when at least one subscriber existed, False otherwise.
        """
        subscribers = self.system_subscribers.get(conversation_id)
        if not subscribers:
            return False
        for subscriber in list(subscribers):
            try:
                subscriber.put_nowait(payload)
            except asyncio.QueueFull:
                logger.debug(
                    f"System event subscriber queue full for {conversation_id}, "
                    "dropping payload"
                )
        return True

    def remove_queues(self, conversation_id: str) -> None:
        """Remove queues for the given conversation ID"""
        for request_id in list(
            self._conversation_back_requests.get(conversation_id, set())
        ):
            self.remove_back_queue(request_id)
        self._conversation_back_requests.pop(conversation_id, None)
        self.remove_queue(conversation_id)

    def remove_queue(self, conversation_id: str):
        """Remove input queue and listener for the given conversation ID"""
        self.queues.pop(conversation_id, None)

        close_event = self._queue_close_events.pop(conversation_id, None)
        if close_event is not None:
            close_event.set()

        task = self._listener_tasks.pop(conversation_id, None)
        if task is not None:
            task.cancel()

    def list_back_request_ids(self, conversation_id: str) -> list[str]:
        """List active back-queue request IDs for a conversation."""
        return list(self._conversation_back_requests.get(conversation_id, set()))

    def has_queue(self, conversation_id: str) -> bool:
        """Check if a queue exists for the given conversation ID"""
        return conversation_id in self.queues

    def set_listener(
        self,
        callback: Callable[[tuple], Awaitable[None]],
    ):
        self._listener_callback = callback
        for conversation_id in list(self.queues.keys()):
            self._start_listener_if_needed(conversation_id)

    async def clear_listener(self) -> None:
        self._listener_callback = None
        for close_event in list(self._queue_close_events.values()):
            close_event.set()
        self._queue_close_events.clear()

        listener_tasks = list(self._listener_tasks.values())
        for task in listener_tasks:
            task.cancel()
        if listener_tasks:
            await asyncio.gather(*listener_tasks, return_exceptions=True)
        self._listener_tasks.clear()

    def _start_listener_if_needed(self, conversation_id: str):
        if self._listener_callback is None:
            return
        if conversation_id in self._listener_tasks:
            task = self._listener_tasks[conversation_id]
            if not task.done():
                return
        queue = self.queues.get(conversation_id)
        close_event = self._queue_close_events.get(conversation_id)
        if queue is None or close_event is None:
            return
        task = asyncio.create_task(
            self._listen_to_queue(conversation_id, queue, close_event),
            name=f"webchat_listener_{conversation_id}",
        )
        self._listener_tasks[conversation_id] = task
        task.add_done_callback(
            lambda _: self._listener_tasks.pop(conversation_id, None)
        )
        logger.debug(f"Started listener for conversation: {conversation_id}")

    async def _listen_to_queue(
        self,
        conversation_id: str,
        queue: asyncio.Queue,
        close_event: asyncio.Event,
    ):
        while True:
            get_task = asyncio.create_task(queue.get())
            close_task = asyncio.create_task(close_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {get_task, close_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if close_task in done:
                    break
                data = get_task.result()
                if self._listener_callback is None:
                    continue
                admission = None
                try:
                    # A reserved queue slot cannot deliver uncommitted inbox data.
                    if (
                        isinstance(data, tuple)
                        and len(data) == 3
                        and isinstance(data[2], dict)
                    ):
                        admission = data[2].pop("_agent_input_admission", None)
                        if admission is not None and not await asyncio.shield(
                            admission
                        ):
                            continue
                    await self._listener_callback(data)
                except Exception as e:
                    logger.error(
                        f"Error processing message from conversation {conversation_id}: {e}"
                    )
                    if admission is not None or (
                        isinstance(data, tuple)
                        and len(data) == 3
                        and isinstance(data[2], dict)
                        and data[2].get("_agent_message_source")
                    ):
                        request_id = data[2]["message_id"]
                        await self.put_back_queue(
                            request_id,
                            {"type": "_unsubmitted_agent_inputs", "data": [request_id]},
                        )
                        await self.put_back_queue(
                            request_id, {"type": "end", "message_id": request_id}
                        )
            except asyncio.CancelledError:
                break
            finally:
                if not get_task.done():
                    get_task.cancel()
                if not close_task.done():
                    close_task.cancel()


class OrphanRunState:
    """Lightweight run state for a reply with no dashboard consumer.

    Goal-loop / collab synthetic turns bypass ChatService._send_chat, so they
    have no ChatRunState. Registering them here lets the dashboard's
    active-run recovery (snapshot + resume stream) cover them too.
    """

    def __init__(self, run_id: str, conversation_id: str) -> None:
        self.run_id = run_id
        self.conversation_id = conversation_id
        self.message_parts: list[dict] = []
        self.subscribers: set[asyncio.Queue] = set()


class OrphanRunRegistry:
    """Registry of in-flight orphan runs, with per-run event fan-out."""

    def __init__(self) -> None:
        self._runs: dict[str, OrphanRunState] = {}
        self._finished: set[str] = set()

    def register(self, run_id: str, conversation_id: str) -> OrphanRunState:
        run = self._runs.get(run_id)
        if run is None:
            run = OrphanRunState(run_id, conversation_id)
            self._runs[run_id] = run
        return run

    def get(self, run_id: str) -> OrphanRunState | None:
        return self._runs.get(run_id)

    def update(self, run_id: str, message_parts: list[dict]) -> None:
        run = self._runs.get(run_id)
        if run is not None:
            run.message_parts = message_parts

    def finish(self, run_id: str) -> None:
        """Mark finished, notify subscribers with a terminal end event."""
        run = self._runs.pop(run_id, None)
        if run is None:
            return
        self._finished.add(run_id)
        for queue in list(run.subscribers):
            try:
                queue.put_nowait({"type": "end", "data": "", "message_id": run_id})
            except asyncio.QueueFull:
                pass
        run.subscribers.clear()

    def was_finished_orphan(self, run_id: str) -> bool:
        return run_id in self._finished

    def subscribe(self, run_id: str) -> asyncio.Queue | None:
        run = self._runs.get(run_id)
        if run is None:
            return None
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        run.subscribers.add(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue) -> None:
        run = self._runs.get(run_id)
        if run is not None:
            run.subscribers.discard(queue)

    def publish(self, message_id, payload: dict) -> None:
        """Fan one mirrored payload out to the orphan run's subscribers."""
        run = self._runs.get(str(message_id)) if message_id is not None else None
        if run is None:
            return
        for queue in list(run.subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def active_for_conversation(self, conversation_id: str) -> list[OrphanRunState]:
        return [
            run for run in self._runs.values() if run.conversation_id == conversation_id
        ]


orphan_run_registry = OrphanRunRegistry()


webchat_queue_mgr = WebChatQueueMgr()
