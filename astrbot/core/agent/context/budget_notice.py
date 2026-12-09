"""Model-facing notices for the token budget strategy.

These strings are English control messages sent to the model. The four budget
levels move the model from planning to handoff. The exhausted notice applies
when trimming cannot free enough room. The resume notice orders the recovery
that follows a window reset.
"""

SYSTEM_NOTICE_PREFIX = "[SYSTEM NOTICE]"

EARLY_NOTICE = (
    f"{SYSTEM_NOTICE_PREFIX} 25% of this window's context budget is used. The "
    "window is replaced when it fills. Plan the remaining work and start "
    "a handoff note if the task may span windows."
)

PLANNING_NOTICE = (
    f"{SYSTEM_NOTICE_PREFIX} 50% of this window's context budget is used. Keep "
    "the task scoped. Read only what you need and update the handoff note "
    "with verified progress and decisions needed in the next window."
)

WRAP_UP_NOTICE = (
    f"{SYSTEM_NOTICE_PREFIX} 75% of this window's context budget is used. "
    "Keep work scoped and update the handoff note with verified progress and next "
    "steps. Continue with small, useful steps while they fit. Call new_context only "
    "if the remaining budget is insufficient for the next task step and its result; "
    "confirm the handoff note was written first."
)

HANDOFF_NOTICE = (
    f"{SYSTEM_NOTICE_PREFIX} 90% of this window's context budget is used. "
    "Prepare to switch windows: use notes_write to record the user's goal and "
    "constraints, verified progress and results, decisions and reasons, unfinished "
    "work, blockers, exact next action and completion criteria, current window ID, "
    "and relevant request, file, and tool-result references. Confirm the note was "
    "written, then call new_context and continue the task in the fresh window. "
    "If the retained context still leaves no room, avoid repeated resets."
)

EXHAUSTED_TEXT = (
    f"{SYSTEM_NOTICE_PREFIX} The context is at its limit and cannot be trimmed "
    "further. Give the current result without starting new tool calls other "
    "than notes_read or history_read. If the task is unfinished, state what "
    "is verified, what remains, and what prevents continuation."
)

WINDOW_RESUME_TEXT = (
    f"{SYSTEM_NOTICE_PREFIX} A new context window just started; the previous "
    "window was archived. Restore the current task in this order: (1) call "
    "notes_list and read the handoff note with notes_read; (2) read the "
    "previous window's tail with history_read (a negative offset counts back "
    "from the end), or locate the topic with history_search. Do not call "
    "conversation_search to reconstruct the current task: it may return "
    "messages from other conversations and is not a trustworthy source for "
    "this work."
)
