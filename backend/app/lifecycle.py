from __future__ import annotations

"""Explicit, validated lifecycle states for sessions, turns, tool calls, approvals.

The state machines are intentionally small: one table of legal transitions per
entity, validated before persistence. Every accepted transition is recorded in
``state_transitions`` so the full history is traceable.
"""

SESSION_STATES = ("active", "ended", "archived")
TURN_STATES = ("starting", "running", "canceling", "succeeded", "failed", "canceled", "interrupted")
TOOL_CALL_STATES = (
    "pending",
    "awaiting_approval",
    "running",
    "retry_wait",
    "succeeded",
    "failed",
    "denied",
    "canceled",
    "uncertain",
)
APPROVAL_STATES = ("pending", "allowed", "denied", "expired")

TERMINAL_TURN_STATES = frozenset({"succeeded", "failed", "canceled", "interrupted"})
ACTIVE_TURN_STATES = frozenset({"starting", "running", "canceling"})
TERMINAL_TOOL_CALL_STATES = frozenset({"succeeded", "failed", "denied", "canceled", "uncertain"})
TERMINAL_APPROVAL_STATES = frozenset({"allowed", "denied", "expired"})

# Session lifecycle: users may end, archive, or re-activate a session.
SESSION_TRANSITIONS: dict[str, frozenset[str]] = {
    "active": frozenset({"ended", "archived"}),
    "ended": frozenset({"active", "archived"}),
    "archived": frozenset({"active"}),
}

# Turn lifecycle. Canceling is still active: cancellation propagates to tools
# and approvals, who settle the turn into one of the terminal states.
TURN_TRANSITIONS: dict[str, frozenset[str]] = {
    "starting": frozenset({"running", "canceling", "failed", "canceled", "interrupted"}),
    "running": frozenset({"canceling", "succeeded", "failed", "canceled", "interrupted"}),
    "canceling": frozenset({"succeeded", "failed", "canceled", "interrupted"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "canceled": frozenset(),
    "interrupted": frozenset(),
}

# Tool-call lifecycle. ``uncertain`` is a terminal state for calls that were
# running (or waiting to retry) when the process died: they may have had side
# effects, so Iris never replays them automatically.
TOOL_CALL_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"awaiting_approval", "running", "denied", "failed", "canceled"}),
    "awaiting_approval": frozenset({"running", "denied", "canceled", "failed"}),
    "running": frozenset({"succeeded", "failed", "retry_wait", "canceled", "uncertain"}),
    "retry_wait": frozenset({"running", "failed", "canceled", "uncertain"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "denied": frozenset(),
    "canceled": frozenset(),
    "uncertain": frozenset(),
}

APPROVAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"allowed", "denied", "expired"}),
    "allowed": frozenset(),
    "denied": frozenset(),
    "expired": frozenset(),
}

_TRANSITIONS = {
    "session": SESSION_TRANSITIONS,
    "turn": TURN_TRANSITIONS,
    "tool_call": TOOL_CALL_TRANSITIONS,
    "approval": APPROVAL_TRANSITIONS,
}

_INITIAL_STATES = {
    "session": {"active"},
    "turn": {"starting"},
    "tool_call": {"pending"},
    "approval": {"pending"},
}


class InvalidTransition(ValueError):
    def __init__(self, entity_type: str, from_state: str | None, to_state: str) -> None:
        super().__init__(
            f"invalid {entity_type} state transition: {from_state or '(new)'} -> {to_state}"
        )
        self.entity_type = entity_type
        self.from_state = from_state
        self.to_state = to_state


def validate_transition(
    entity_type: str, from_state: str | None, to_state: str
) -> None:
    """Raise ``InvalidTransition`` unless the transition is legal.

    A ``None`` source state represents creation of a new entity and must map
    to one of that entity's initial states. Same-state updates are not
    transitions; callers should skip them, and they are rejected here so the
    recorded transition history stays meaningful.
    """
    transitions = _TRANSITIONS.get(entity_type)
    if transitions is None:
        raise ValueError(f"unknown entity type: {entity_type}")
    if to_state not in transitions:
        raise InvalidTransition(entity_type, from_state, to_state)
    if from_state is None:
        if to_state not in _INITIAL_STATES[entity_type]:
            raise InvalidTransition(entity_type, None, to_state)
        return
    if from_state not in transitions or to_state not in transitions[from_state]:
        raise InvalidTransition(entity_type, from_state, to_state)


def is_terminal(entity_type: str, state: str) -> bool:
    if entity_type == "turn":
        return state in TERMINAL_TURN_STATES
    if entity_type == "tool_call":
        return state in TERMINAL_TOOL_CALL_STATES
    if entity_type == "approval":
        return state in TERMINAL_APPROVAL_STATES
    if entity_type == "session":
        return state == "archived"
    return False


def tool_call_entity_id(turn_id: str, tool_call_id: str) -> str:
    return f"{turn_id}:{tool_call_id}"
