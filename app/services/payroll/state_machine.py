"""Centralized State Machines for Payroll Run, Legacy PayCycle, and FnF Settlement (P-02 / P-04).

All V1 and V2 routes and services MUST validate lifecycle transitions through
this module to prevent bypasses (e.g., direct DRAFT -> APPROVED, unprocessed
finalization, payment prior to finalization, or mutation after finalization/paid).
"""

from __future__ import annotations

from fastapi import HTTPException, status


class _BaseStateMachine:
    """Generic validated state machine enforcing fail-closed status transitions."""

    ENTITY_NAME: str = "Entity"
    TRANSITIONS: dict[str, frozenset[str]] = {}
    MUTATION_LOCKED_STATUSES: frozenset[str] = frozenset()
    TERMINAL_STATUSES: frozenset[str] = frozenset()

    @classmethod
    def normalize(cls, value: str | None) -> str:
        return str(value or "").strip().upper()

    @classmethod
    def assert_transition(
        cls,
        current_status: str | None,
        target_status: str,
        *,
        context: str | None = None,
    ) -> str:
        cur = cls.normalize(current_status)
        tgt = cls.normalize(target_status)
        allowed = cls.TRANSITIONS.get(cur, frozenset())
        if tgt not in allowed:
            ctx = f" ({context})" if context else ""
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Invalid {cls.ENTITY_NAME} status transition from '{cur or 'UNKNOWN'}' "
                    f"to '{tgt}'{ctx}. Allowed targets: {sorted(allowed) if allowed else ['NONE (terminal)']}."
                ),
            )
        return tgt

    @classmethod
    def assert_mutable(cls, current_status: str | None, *, is_locked: bool = False) -> None:
        cur = cls.normalize(current_status)
        if is_locked or cur in cls.MUTATION_LOCKED_STATUSES or cur in cls.TERMINAL_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{cls.ENTITY_NAME} in status '{cur}' is immutable and cannot be modified or reprocessed.",
            )


class PayrollRunStateMachine(_BaseStateMachine):
    """Canonical PayrollRun lifecycle:

    DRAFT -> VALIDATED -> PROCESSING -> PROCESSED -> UNDER_REVIEW / PENDING_APPROVAL
    -> APPROVED -> FINALIZED / LOCKED -> PAYMENT_PENDING -> PARTIALLY_PAID / PAID
    (with FAILED retry and REJECTED / DRAFT correction paths).
    """

    ENTITY_NAME = "PayrollRun"

    REVIEW_STATUSES = frozenset({"UNDER_REVIEW", "PENDING_APPROVAL"})
    FINALIZED_STATUSES = frozenset({"FINALIZED", "LOCKED"})
    PAYMENT_ELIGIBLE_STATUSES = frozenset({"FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID"})
    MUTATION_LOCKED_STATUSES = frozenset(
        {"APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID"}
    )
    TERMINAL_STATUSES = frozenset({"PAID", "CANCELLED", "VOID"})

    TRANSITIONS: dict[str, frozenset[str]] = {
        "DRAFT": frozenset({"VALIDATED", "CANCELLED"}),
        "VALIDATED": frozenset({"PROCESSING", "DRAFT", "CANCELLED"}),
        "PROCESSING": frozenset({"PROCESSED", "FAILED"}),
        "FAILED": frozenset({"VALIDATED", "DRAFT", "CANCELLED"}),
        "PROCESSED": frozenset({"UNDER_REVIEW", "PENDING_APPROVAL", "DRAFT", "VALIDATED", "REJECTED", "CANCELLED"}),
        "CALCULATED": frozenset({"UNDER_REVIEW", "PENDING_APPROVAL", "DRAFT", "VALIDATED", "REJECTED", "CANCELLED"}),
        "UNDER_REVIEW": frozenset({"PENDING_APPROVAL", "APPROVED", "REJECTED", "DRAFT", "VALIDATED", "CANCELLED"}),
        "PENDING_APPROVAL": frozenset({"APPROVED", "REJECTED", "DRAFT", "VALIDATED", "CANCELLED"}),
        "REJECTED": frozenset({"DRAFT", "VALIDATED", "CANCELLED"}),
        "APPROVED": frozenset({"FINALIZED", "LOCKED", "REJECTED", "DRAFT", "REVERSED", "CANCELLED"}),
        "FINALIZED": frozenset({"LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "REVERSED", "CANCELLED"}),
        "LOCKED": frozenset({"FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "REVERSED", "CANCELLED"}),
        "PAYMENT_PENDING": frozenset({"PARTIALLY_PAID", "PAID", "FINALIZED", "LOCKED"}),
        "PARTIALLY_PAID": frozenset({"PAYMENT_PENDING", "PAID"}),
        "PAID": frozenset(),
        "REVERSED": frozenset(),
        "CANCELLED": frozenset(),
        "VOID": frozenset(),
    }


class PayCycleStateMachine(_BaseStateMachine):
    """Unified state machine for legacy V1 PayCycle records enforcing P-02 safeguards."""

    ENTITY_NAME = "PayCycle"

    REVIEW_STATUSES = frozenset({"UNDER_REVIEW", "PENDING_APPROVAL"})
    FINALIZED_STATUSES = frozenset({"FINALIZED", "LOCKED"})
    PAYMENT_ELIGIBLE_STATUSES = frozenset({"FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID"})
    MUTATION_LOCKED_STATUSES = frozenset(
        {"APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED"}
    )
    TERMINAL_STATUSES = frozenset({"DISBURSED", "PAID", "CLOSED", "VOID", "CANCELLED"})

    TRANSITIONS: dict[str, frozenset[str]] = {
        "DRAFT": frozenset({"VALIDATED", "VOID", "CANCELLED"}),
        "VALIDATED": frozenset({"PROCESSING", "DRAFT", "VOID", "CANCELLED"}),
        "PROCESSING": frozenset({"PROCESSED", "FAILED"}),
        "FAILED": frozenset({"VALIDATED", "DRAFT", "VOID"}),
        "PROCESSED": frozenset({"UNDER_REVIEW", "PENDING_APPROVAL", "DRAFT", "VALIDATED", "REJECTED"}),
        "UNDER_REVIEW": frozenset({"PENDING_APPROVAL", "APPROVED", "REJECTED", "DRAFT", "VALIDATED"}),
        "PENDING_APPROVAL": frozenset({"APPROVED", "REJECTED", "DRAFT", "VALIDATED"}),
        "REJECTED": frozenset({"DRAFT", "VALIDATED", "VOID"}),
        "APPROVED": frozenset({"FINALIZED", "LOCKED", "REJECTED", "DRAFT"}),
        "FINALIZED": frozenset({"LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED"}),
        "LOCKED": frozenset({"FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED"}),
        "PAYMENT_PENDING": frozenset({"PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED", "FINALIZED", "LOCKED"}),
        "PARTIALLY_PAID": frozenset({"PAYMENT_PENDING", "DISBURSED", "PAID", "CLOSED"}),
        "DISBURSED": frozenset(),
        "PAID": frozenset(),
        "CLOSED": frozenset(),
        "VOID": frozenset(),
        "CANCELLED": frozenset(),
    }


class FnFStateMachine(_BaseStateMachine):
    """Canonical Full & Final Settlement lifecycle (P-04):

    DRAFT -> CALCULATED -> UNDER_REVIEW -> APPROVED -> FINALIZED -> PAYMENT_PENDING -> PAID / SETTLED
    """

    ENTITY_NAME = "FullAndFinalSettlement"

    REVIEW_STATUSES = frozenset({"UNDER_REVIEW", "PENDING_APPROVAL"})
    FINALIZED_STATUSES = frozenset({"FINALIZED"})
    PAYMENT_ELIGIBLE_STATUSES = frozenset({"FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID"})
    MUTATION_LOCKED_STATUSES = frozenset({"APPROVED", "FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED"})
    # PAID locks financial mutation but settlement close remains a separate,
    # idempotent workflow transition used for exit documents and audit.
    TERMINAL_STATUSES = frozenset({"SETTLED", "CANCELLED"})

    TRANSITIONS: dict[str, frozenset[str]] = {
        "DRAFT": frozenset({"CALCULATED", "CANCELLED"}),
        "CALCULATED": frozenset({"UNDER_REVIEW", "PENDING_APPROVAL", "DRAFT", "CANCELLED"}),
        "UNDER_REVIEW": frozenset({"PENDING_APPROVAL", "APPROVED", "REJECTED", "CALCULATED", "DRAFT", "CANCELLED"}),
        "PENDING_APPROVAL": frozenset({"APPROVED", "REJECTED", "CALCULATED", "DRAFT", "CANCELLED"}),
        "REJECTED": frozenset({"DRAFT", "CALCULATED", "CANCELLED"}),
        "APPROVED": frozenset({"FINALIZED", "REJECTED"}),
        "FINALIZED": frozenset({"PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED"}),
        "PAYMENT_PENDING": frozenset({"PARTIALLY_PAID", "PAID", "SETTLED", "FINALIZED"}),
        "PARTIALLY_PAID": frozenset({"PAYMENT_PENDING", "PAID", "SETTLED"}),
        "PAID": frozenset({"SETTLED"}),
        "SETTLED": frozenset(),
        "CANCELLED": frozenset(),
    }
