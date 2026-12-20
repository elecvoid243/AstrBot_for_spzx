import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class SubcallResult:
    notices: list[str]
    value: dict | None = None
    error: str | None = None
    stop: str | None = None

    def require_confirmation(self, notice: str) -> None:
        """End the program before JavaScript can retry a destructive operation.

        Args:
            notice: Tool-specific target, operation and confirmation instructions.
        """
        self.notices.append(notice)
        self.stop = "User confirmation required."


@dataclass
class ApprovalHandoff:
    """Keep the exclusive tool parked until its program has been torn down."""

    subcall_id: str
    completed: asyncio.Queue
    release: asyncio.Event
    allowed: Callable[[], Awaitable[bool]] | None = None
    card: dict | None = None


approval_handoff: ContextVar[ApprovalHandoff | None] = ContextVar(
    "ptc_approval", default=None
)

current_subcall: ContextVar[SubcallResult | None] = ContextVar(
    "ptc_subcall", default=None
)
