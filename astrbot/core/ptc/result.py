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


current_subcall: ContextVar[SubcallResult | None] = ContextVar(
    "ptc_subcall", default=None
)
