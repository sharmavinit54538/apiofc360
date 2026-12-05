"""Centralized Exit State Machine - Canonical statuses and transitions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import FrozenSet


class ExitStatus(str, Enum):
    """Canonical exit statuses."""
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    PENDING_MANAGER_APPROVAL = "PENDING_MANAGER_APPROVAL"
    MANAGER_APPROVED = "MANAGER_APPROVED"
    MANAGER_REJECTED = "MANAGER_REJECTED"
    PENDING_HR_APPROVAL = "PENDING_HR_APPROVAL"
    HR_APPROVED = "HR_APPROVED"
    HR_REJECTED = "HR_REJECTED"
    NOTICE_PERIOD = "NOTICE_PERIOD"
    KNOWLEDGE_TRANSFER_PENDING = "KNOWLEDGE_TRANSFER_PENDING"
    ASSET_RETURN_PENDING = "ASSET_RETURN_PENDING"
    NO_DUES_PENDING = "NO_DUES_PENDING"
    EXIT_INTERVIEW_PENDING = "EXIT_INTERVIEW_PENDING"
    FNF_PENDING = "FNF_PENDING"
    FNF_FINALIZED = "FNF_FINALIZED"
    SETTLED = "SETTLED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


# Rejected exits are inactive for uniqueness purposes. The explicit legacy
# re-application transition remains for compatibility; new applications should
# create a new exit record, and callers must enforce the employment lifecycle.
TERMINAL_STATUSES: FrozenSet[ExitStatus] = frozenset({
    ExitStatus.COMPLETED,
    ExitStatus.CANCELLED,
    ExitStatus.MANAGER_REJECTED,
    ExitStatus.HR_REJECTED,
})

# Keep this partition aligned with the database partial unique index.
ACTIVE_STATUSES: FrozenSet[ExitStatus] = frozenset(ExitStatus) - TERMINAL_STATUSES


# This graph validates status edges only. Authorization, effective-date
# deactivation, checklist completion and financial evidence belong to the
# calling services. Early COMPLETED edges are intentionally retained for the
# existing effective-date deactivation contract, not proof of payment.
# Allowed transitions: from_status -> set of allowed to_statuses
ALLOWED_TRANSITIONS: dict[ExitStatus, FrozenSet[ExitStatus]] = {
    ExitStatus.DRAFT: frozenset({ExitStatus.SUBMITTED, ExitStatus.CANCELLED}),
    ExitStatus.SUBMITTED: frozenset({ExitStatus.PENDING_MANAGER_APPROVAL, ExitStatus.PENDING_HR_APPROVAL, ExitStatus.CANCELLED}),
    # Manager approval is a single business action that advances directly to HR review.
    ExitStatus.PENDING_MANAGER_APPROVAL: frozenset({ExitStatus.MANAGER_APPROVED, ExitStatus.PENDING_HR_APPROVAL, ExitStatus.MANAGER_REJECTED, ExitStatus.CANCELLED}),
    ExitStatus.MANAGER_APPROVED: frozenset({ExitStatus.PENDING_HR_APPROVAL, ExitStatus.CANCELLED}),
    ExitStatus.MANAGER_REJECTED: frozenset({ExitStatus.SUBMITTED}),  # Allow re-application
    ExitStatus.PENDING_HR_APPROVAL: frozenset({ExitStatus.HR_APPROVED, ExitStatus.HR_REJECTED, ExitStatus.CANCELLED}),
    ExitStatus.HR_APPROVED: frozenset({ExitStatus.NOTICE_PERIOD, ExitStatus.KNOWLEDGE_TRANSFER_PENDING, ExitStatus.ASSET_RETURN_PENDING, ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.HR_REJECTED: frozenset({ExitStatus.SUBMITTED}),  # Allow re-application
    ExitStatus.NOTICE_PERIOD: frozenset({ExitStatus.KNOWLEDGE_TRANSFER_PENDING, ExitStatus.ASSET_RETURN_PENDING, ExitStatus.NO_DUES_PENDING, ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.KNOWLEDGE_TRANSFER_PENDING: frozenset({ExitStatus.ASSET_RETURN_PENDING, ExitStatus.NO_DUES_PENDING, ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.ASSET_RETURN_PENDING: frozenset({ExitStatus.NO_DUES_PENDING, ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.NO_DUES_PENDING: frozenset({ExitStatus.EXIT_INTERVIEW_PENDING, ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.EXIT_INTERVIEW_PENDING: frozenset({ExitStatus.FNF_PENDING, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.FNF_PENDING: frozenset({ExitStatus.FNF_FINALIZED, ExitStatus.COMPLETED, ExitStatus.CANCELLED}),
    ExitStatus.FNF_FINALIZED: frozenset({ExitStatus.SETTLED, ExitStatus.COMPLETED}),
    ExitStatus.SETTLED: frozenset({ExitStatus.COMPLETED}),
    ExitStatus.COMPLETED: frozenset(),  # Terminal
    ExitStatus.CANCELLED: frozenset(),  # Terminal
}


@dataclass(frozen=True)
class TransitionResult:
    """Result of a state transition validation; invalid inputs have no enum."""
    allowed: bool
    from_status: ExitStatus | None
    to_status: ExitStatus | None
    reason: str | None = None


def _parse_status(status: object) -> ExitStatus | None:
    """Parse canonical strings/enums without silently normalizing legacy states."""
    if isinstance(status, ExitStatus):
        return status
    if not isinstance(status, str):
        return None
    try:
        return ExitStatus(status.strip().upper())
    except ValueError:
        return None


def validate_transition(from_status: str, to_status: str) -> TransitionResult:
    """Validate a structural status edge, not authorization or prerequisites."""
    from_enum = _parse_status(from_status)
    to_enum = _parse_status(to_status)
    if from_enum is None or to_enum is None:
        return TransitionResult(
            allowed=False,
            from_status=from_enum,
            to_status=to_enum,
            reason="Invalid status value: current and target must be canonical exit statuses.",
        )

    allowed_targets = ALLOWED_TRANSITIONS.get(from_enum, frozenset())
    if to_enum not in allowed_targets:
        reason = (
            f"Cannot transition from terminal status '{from_enum.value}'"
            if from_enum in TERMINAL_STATUSES
            else f"Invalid transition from '{from_enum.value}' to '{to_enum.value}'. "
                 f"Allowed: {sorted(s.value for s in allowed_targets)}"
        )
        return TransitionResult(False, from_enum, to_enum, reason)

    return TransitionResult(True, from_enum, to_enum)


def get_allowed_transitions(from_status: str) -> list[str]:
    """Return deterministic structural targets; callers must enforce guards."""
    from_enum = _parse_status(from_status)
    if from_enum is None:
        return []
    return sorted(s.value for s in ALLOWED_TRANSITIONS.get(from_enum, frozenset()))


def is_terminal(status: str) -> bool:
    """Check whether a canonical status is inactive/terminal."""
    return _parse_status(status) in TERMINAL_STATUSES


def is_active(status: str) -> bool:
    """Check whether a canonical status is active for exit uniqueness."""
    return _parse_status(status) in ACTIVE_STATUSES


def get_status_display_name(status: str) -> str:
    """Get human-readable display name for a status."""
    display_names = {
        ExitStatus.DRAFT: "Draft",
        ExitStatus.SUBMITTED: "Submitted",
        ExitStatus.PENDING_MANAGER_APPROVAL: "Pending Manager Approval",
        ExitStatus.MANAGER_APPROVED: "Manager Approved",
        ExitStatus.MANAGER_REJECTED: "Manager Rejected",
        ExitStatus.PENDING_HR_APPROVAL: "Pending HR Approval",
        ExitStatus.HR_APPROVED: "HR Approved",
        ExitStatus.HR_REJECTED: "HR Rejected",
        ExitStatus.NOTICE_PERIOD: "Notice Period",
        ExitStatus.KNOWLEDGE_TRANSFER_PENDING: "Knowledge Transfer Pending",
        ExitStatus.ASSET_RETURN_PENDING: "Asset Return Pending",
        ExitStatus.NO_DUES_PENDING: "No Dues Pending",
        ExitStatus.EXIT_INTERVIEW_PENDING: "Exit Interview Pending",
        ExitStatus.FNF_PENDING: "F&F Pending",
        ExitStatus.FNF_FINALIZED: "F&F Finalized",
        ExitStatus.SETTLED: "Settled",
        ExitStatus.COMPLETED: "Completed",
        ExitStatus.CANCELLED: "Cancelled",
    }
    parsed = _parse_status(status)
    if parsed is not None:
        return display_names[parsed]
    return status if isinstance(status, str) else "Unknown"


# Legacy status mapping for backward compatibility
LEGACY_STATUS_MAP = {
    "PENDING": ExitStatus.SUBMITTED,
    "APPROVED": ExitStatus.HR_APPROVED,
    "REJECTED": ExitStatus.HR_REJECTED,
    "IN_PROGRESS": ExitStatus.NOTICE_PERIOD,
    "PENDING_CLEARANCE": ExitStatus.NO_DUES_PENDING,
}

def normalize_legacy_status(status: str) -> ExitStatus:
    """Normalize only recognized values; unknown states require reconciliation."""
    parsed = _parse_status(status)
    if parsed is not None:
        return parsed
    if isinstance(status, str):
        legacy = LEGACY_STATUS_MAP.get(status.strip().upper())
        if legacy is not None:
            return legacy
    raise ValueError("Unknown exit status; explicit reconciliation is required.")


__all__ = [
    "ExitStatus",
    "TERMINAL_STATUSES",
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "TransitionResult",
    "validate_transition",
    "get_allowed_transitions",
    "is_terminal",
    "is_active",
    "get_status_display_name",
    "normalize_legacy_status",
]
