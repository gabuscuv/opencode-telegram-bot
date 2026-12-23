"""Session existence, execution activity, and Supervisor task state separation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from telegram_supervisor.opencode_models import SessionInfo, SessionMessage


class SessionActivityState(StrEnum):
    """Observed execution activity of an OpenCode session."""

    RUNNING = "RUNNING"
    IDLE = "IDLE"
    COMPLETED = "COMPLETED"
    INTERRUPTED = "INTERRUPTED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class SessionActivity:
    """Execution activity resolved from OpenCode's active-session endpoint and outcome."""

    state: SessionActivityState
    active_status: str | None = None
    last_outcome: str | None = None
    active_query_available: bool = False
    detail: str | None = None

    @property
    def is_running(self) -> bool:
        return self.state is SessionActivityState.RUNNING

    @property
    def is_terminal(self) -> bool:
        return self.state in {
            SessionActivityState.COMPLETED,
            SessionActivityState.INTERRUPTED,
            SessionActivityState.FAILED,
        }


@dataclass(frozen=True, slots=True)
class SessionOverview:
    """Read-only session metadata, activity, and optional latest-message information."""

    project_id: str
    session: SessionInfo
    activity: SessionActivity
    latest_message: SessionMessage | None = None
    latest_message_error: str | None = None

    @property
    def created_at(self) -> float | None:
        return getattr(self.session.time, "created", None)

    @property
    def updated_at(self) -> float | None:
        return getattr(self.session.time, "updated", None)

    @property
    def last_activity_at(self) -> float | None:
        updated = self.updated_at
        return updated if updated is not None else self.created_at


def resolve_session_activity(
    session: SessionInfo,
    *,
    active_sessions: Mapping[str, str] | None,
    active_query_error: str | None = None,
) -> SessionActivity:
    """Resolve activity without treating missing metadata as finished.

    ``GET /api/session/active`` is authoritative for whether a session is
    executing right now. ``Session.Info.outcome`` only records a terminal
    outcome of an execution; it is optional and absent for idle/running
    sessions. If the active-session query is unavailable, current activity is
    reported as ``UNKNOWN`` while preserving any recorded outcome.
    """

    outcome = session.outcome
    if active_sessions is None:
        detail = (
            "OpenCode active-session status could not be retrieved; "
            "current execution activity is unknown."
            if active_query_error
            else "OpenCode active-session status is unavailable."
        )
        return SessionActivity(
            state=SessionActivityState.UNKNOWN,
            last_outcome=outcome,
            active_query_available=False,
            detail=detail,
        )

    active_status = active_sessions.get(session.id)
    if active_status is not None:
        return SessionActivity(
            state=SessionActivityState.RUNNING,
            active_status=active_status,
            last_outcome=outcome,
            active_query_available=True,
            detail=f"OpenCode reports active execution ({active_status})",
        )

    if outcome == "succeeded":
        return SessionActivity(
            state=SessionActivityState.COMPLETED,
            last_outcome=outcome,
            active_query_available=True,
            detail="Last recorded execution succeeded and is not active",
        )
    if outcome == "interrupted":
        return SessionActivity(
            state=SessionActivityState.INTERRUPTED,
            last_outcome=outcome,
            active_query_available=True,
            detail="Last recorded execution was interrupted and is not active",
        )
    if outcome == "failed":
        return SessionActivity(
            state=SessionActivityState.FAILED,
            last_outcome=outcome,
            active_query_available=True,
            detail="Last recorded execution failed and is not active",
        )
    if outcome is None:
        return SessionActivity(
            state=SessionActivityState.IDLE,
            active_query_available=True,
            detail="Session exists and is not in the active-session list",
        )
    return SessionActivity(
        state=SessionActivityState.UNKNOWN,
        last_outcome=outcome,
        active_query_available=True,
        detail=f"Unrecognized recorded session outcome: {outcome}",
    )
