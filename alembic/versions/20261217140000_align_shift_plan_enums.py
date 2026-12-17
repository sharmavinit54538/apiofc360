"""Align shift_plans and shift_plan_entries ENUM column types with canonical production schema.

Production (equnixsphere_prod) uses:
- shift_plans.status -> shift_plan_status ENUM (DRAFT, SUBMITTED, APPROVED, PUBLISHED, LOCKED, REVISED, ARCHIVED)
- shift_plans.source -> shift_plan_source ENUM (AI, MANUAL)
- shift_plan_entries.approval_status -> entry_approval_status ENUM (APPROVED, PENDING, REJECTED)
- shift_plan_entries.shift_type -> VARCHAR(30)

Squashed baseline migrations created CamelCase-concatenated types (shiftplanstatus, shiftplansource,
entryapprovalstatus, shifttype). This idempotent migration aligns any legacy/fresh database to match
production without rewriting already-aligned tables or losing any row data.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261217140000"
down_revision = "20261217120000"
branch_labels = None
depends_on = None


_ENUM_DEFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "shift_plan_status",
        ("DRAFT", "SUBMITTED", "APPROVED", "PUBLISHED", "LOCKED", "REVISED", "ARCHIVED"),
    ),
    ("shift_plan_source", ("AI", "MANUAL")),
    ("entry_approval_status", ("APPROVED", "PENDING", "REJECTED")),
)


def _column_udt(bind: sa.Connection, table_name: str, column_name: str) -> str | None:
    return bind.execute(
        sa.text(
            "SELECT udt_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "  AND table_name = :tbl "
            "  AND column_name = :col"
        ),
        {"tbl": table_name, "col": column_name},
    ).scalar()


def _column_default(bind: sa.Connection, table_name: str, column_name: str) -> str | None:
    return bind.execute(
        sa.text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "  AND table_name = :tbl "
            "  AND column_name = :col"
        ),
        {"tbl": table_name, "col": column_name},
    ).scalar()


def _ensure_enum_type(bind: sa.Connection, enum_name: str, values: tuple[str, ...]) -> None:
    exists = bind.execute(
        sa.text("SELECT 1 FROM pg_type WHERE typname = :t AND typtype = 'e'"),
        {"t": enum_name},
    ).scalar()
    if not exists:
        quoted_vals = ", ".join(f"'{v}'" for v in values)
        op.execute(sa.text(f'CREATE TYPE "{enum_name}" AS ENUM ({quoted_vals})'))
        return
    with op.get_context().autocommit_block():
        for val in values:
            op.execute(sa.text(f'ALTER TYPE "{enum_name}" ADD VALUE IF NOT EXISTS \'{val}\''))


def _align_enum_column(
    bind: sa.Connection,
    table_name: str,
    column_name: str,
    target_enum: str,
    default_literal: str,
) -> None:
    udt = _column_udt(bind, table_name, column_name)
    if udt is None or udt == target_enum:
        return
    had_default = _column_default(bind, table_name, column_name) is not None
    if had_default:
        op.execute(sa.text(f'ALTER TABLE "{table_name}" ALTER COLUMN "{column_name}" DROP DEFAULT'))
    op.execute(
        sa.text(
            f'ALTER TABLE "{table_name}" '
            f'ALTER COLUMN "{column_name}" TYPE "{target_enum}" '
            f'USING "{column_name}"::text::"{target_enum}"'
        )
    )
    op.execute(
        sa.text(
            f'ALTER TABLE "{table_name}" '
            f'ALTER COLUMN "{column_name}" SET DEFAULT \'{default_literal}\'::"{target_enum}"'
        )
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Ensure canonical snake_case enum types exist with every required value.
    for enum_name, values in _ENUM_DEFS:
        _ensure_enum_type(bind, enum_name, values)

    # 2. Align shift_plans.status / shift_plans.source / shift_plan_entries.approval_status (no-op if already aligned).
    _align_enum_column(bind, "shift_plans", "status", "shift_plan_status", "DRAFT")
    _align_enum_column(bind, "shift_plans", "source", "shift_plan_source", "MANUAL")
    _align_enum_column(bind, "shift_plan_entries", "approval_status", "entry_approval_status", "APPROVED")

    # 3. Align shift_plan_entries.shift_type to VARCHAR(30) if currently a PG enum (no-op on production).
    st_udt = _column_udt(bind, "shift_plan_entries", "shift_type")
    if st_udt is not None and st_udt not in ("varchar", "text", "bpchar"):
        had_default = _column_default(bind, "shift_plan_entries", "shift_type") is not None
        if had_default:
            op.execute(sa.text('ALTER TABLE "shift_plan_entries" ALTER COLUMN "shift_type" DROP DEFAULT'))
        op.execute(
            sa.text(
                'ALTER TABLE "shift_plan_entries" '
                'ALTER COLUMN "shift_type" TYPE VARCHAR(30) '
                'USING "shift_type"::text'
            )
        )


def downgrade() -> None:
    # Intentional non-destructive no-op: reverting canonical enum types or dropping enum labels
    # (SUBMITTED, APPROVED, LOCKED, REVISED) would risk data loss on populated production databases.
    pass
