"""Update OFC360 subscription plans (Free Trial, Starter, Professional, Enterprise) and usage/limit columns.

Revision ID: 20261228163000
Revises: 20261228151500
Create Date: 2026-12-28 16:30:00.000000
"""

from __future__ import annotations

from decimal import Decimal
import json
import sys
from pathlib import Path
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa

_ROOT_DIR = str(Path(__file__).resolve().parents[2])
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from app.services.billing_plans_catalog import OFC360_PLAN_CATALOG, LIMIT_KEYS  # noqa: E402

revision: str = "20261228163000"
down_revision: Union[str, None] = "20261228151500"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _db_id(value: object, bind: sa.engine.Connection) -> object:
    return str(value) if bind.dialect.name == "sqlite" else value


def _cast(param: str, pg_type: str, bind: sa.engine.Connection) -> str:
    return f"CAST(:{param} AS {pg_type})" if bind.dialect.name == "postgresql" else f":{param}"


def _paise_to_rupees_str(paise: int) -> str:
    return f"{(Decimal(paise) / Decimal('100')):.2f}"


def _add_col_if_missing(bind: sa.engine.Connection, table: str, col: sa.Column) -> None:
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns(table)}
    if col.name not in cols:
        op.add_column(table, col)


def _drop_col_if_exists(bind: sa.engine.Connection, table: str, col_name: str) -> None:
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns(table)}
    if col_name in cols:
        op.drop_column(table, col_name)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    # 1. Add granular limit and usage columns.
    json_default = sa.text("'{}'")
    _add_col_if_missing(
        bind,
        "billing_entitlements",
        sa.Column("limits_json", sa.JSON(), nullable=False, server_default=json_default),
    )
    for col_name in (
        "ai_jd_generations_count",
        "ai_interviews_count",
        "ai_hr_messages_count",
        "api_requests_count",
    ):
        _add_col_if_missing(
            bind,
            "billing_usage",
            sa.Column(col_name, sa.Integer(), nullable=False, server_default=sa.text("0")),
        )

    # 2. Upsert legacy subscription_plans catalog when present.
    if "subscription_plans" in tables:
        for spec in OFC360_PLAN_CATALOG:
            existing_id = bind.execute(
                sa.text(
                    "SELECT id FROM subscription_plans WHERE plan_id = :pid OR plan_code = :pcode LIMIT 1"
                ),
                {"pid": spec["legacy_plan_id"], "pcode": spec["code"]},
            ).scalar()
            params = {
                "id": _db_id(existing_id or spec["id"], bind),
                "plan_id": spec["legacy_plan_id"],
                "plan_code": spec["code"],
                "name": spec["name"],
                "description": spec["description"],
                "currency": spec["currency"],
                "base_monthly_price": _paise_to_rupees_str(spec["base_monthly_paise"]),
                "included_employees": spec["included_employees"],
                "per_employee_monthly_price": _paise_to_rupees_str(spec["per_employee_amount_paise"]),
                "yearly_discount_percent": spec["yearly_discount_percent"],
                "tax_rate_percent": spec["tax_rate_percent"],
                "min_employees": spec["min_employees"],
                "max_employees": spec["max_employees"],
                "is_active": spec["is_active"],
                "is_popular": spec["is_popular"],
                "is_custom": spec["is_custom"],
                "display_order": spec["display_order"],
                "features": json.dumps(spec["features"]),
            }
            if existing_id is None:
                id_expr = _cast("id", "uuid", bind)
                base_expr = _cast("base_monthly_price", "numeric", bind)
                per_emp_expr = _cast("per_employee_monthly_price", "numeric", bind)
                ydisc_expr = _cast("yearly_discount_percent", "numeric", bind)
                tax_expr = _cast("tax_rate_percent", "numeric", bind)
                feat_expr = _cast("features", "json", bind)
                bind.execute(
                    sa.text(
                        f"""
                        INSERT INTO subscription_plans (
                            id, plan_id, plan_code, name, description, currency,
                            base_monthly_price, included_employees, per_employee_monthly_price,
                            yearly_discount_percent, tax_rate_percent, min_employees, max_employees,
                            is_active, is_popular, is_custom, display_order, features
                        ) VALUES (
                            {id_expr}, :plan_id, :plan_code, :name, :description, :currency,
                            {base_expr}, :included_employees, {per_emp_expr},
                            {ydisc_expr}, {tax_expr}, :min_employees, :max_employees,
                            :is_active, :is_popular, :is_custom, :display_order, {feat_expr}
                        )
                        """
                    ),
                    params,
                )
            else:
                id_expr = _cast("id", "uuid", bind)
                base_expr = _cast("base_monthly_price", "numeric", bind)
                per_emp_expr = _cast("per_employee_monthly_price", "numeric", bind)
                ydisc_expr = _cast("yearly_discount_percent", "numeric", bind)
                tax_expr = _cast("tax_rate_percent", "numeric", bind)
                feat_expr = _cast("features", "json", bind)
                bind.execute(
                    sa.text(
                        f"""
                        UPDATE subscription_plans
                        SET name = :name,
                            description = :description,
                            currency = :currency,
                            base_monthly_price = {base_expr},
                            included_employees = :included_employees,
                            per_employee_monthly_price = {per_emp_expr},
                            yearly_discount_percent = {ydisc_expr},
                            tax_rate_percent = {tax_expr},
                            min_employees = :min_employees,
                            max_employees = :max_employees,
                            is_active = :is_active,
                            is_popular = :is_popular,
                            is_custom = :is_custom,
                            display_order = :display_order,
                            features = {feat_expr}
                        WHERE id = {id_expr}
                        """
                    ),
                    params,
                )

    # 3. Upsert billing_plans and billing_plan_prices.
    if {"billing_plans", "billing_plan_prices"}.issubset(tables):
        for spec in OFC360_PLAN_CATALOG:
            existing_bp_id = bind.execute(
                sa.text(
                    "SELECT id FROM billing_plans WHERE legacy_plan_id = :pid OR code = :pcode LIMIT 1"
                ),
                {"pid": spec["legacy_plan_id"], "pcode": spec["code"]},
            ).scalar()
            bp_id = _db_id(existing_bp_id or spec["id"], bind)
            bp_params = {
                "id": bp_id,
                "legacy_plan_id": spec["legacy_plan_id"],
                "code": spec["code"],
                "name": spec["name"],
                "description": spec["description"],
                "plan_type": spec["plan_type"],
                "is_active": spec["is_active"],
                "is_popular": spec["is_popular"],
                "is_custom": spec["is_custom"],
                "is_trial_eligible": spec["is_trial_eligible"],
                "trial_days": spec["trial_days"],
                "included_employees": spec["included_employees"],
                "min_employees": spec["min_employees"],
                "max_employees": spec["max_employees"],
                "display_order": spec["display_order"],
                "entitlements_json": json.dumps(spec["entitlements"]),
                "features_json": json.dumps(spec["features"]),
                "metadata_json": json.dumps(spec["metadata_json"]),
            }
            id_expr = _cast("id", "uuid", bind)
            ent_expr = _cast("entitlements_json", "json", bind)
            feat_expr = _cast("features_json", "json", bind)
            meta_expr = _cast("metadata_json", "json", bind)
            if existing_bp_id is None:
                bind.execute(
                    sa.text(
                        f"""
                        INSERT INTO billing_plans (
                            id, legacy_plan_id, code, name, description, plan_type,
                            is_active, is_popular, is_custom, is_trial_eligible, trial_days,
                            included_employees, min_employees, max_employees, display_order,
                            entitlements_json, features_json, metadata_json, is_deleted
                        ) VALUES (
                            {id_expr}, :legacy_plan_id, :code, :name, :description, :plan_type,
                            :is_active, :is_popular, :is_custom, :is_trial_eligible, :trial_days,
                            :included_employees, :min_employees, :max_employees, :display_order,
                            {ent_expr}, {feat_expr}, {meta_expr}, false
                        )
                        """
                    ),
                    bp_params,
                )
            else:
                bind.execute(
                    sa.text(
                        f"""
                        UPDATE billing_plans
                        SET name = :name,
                            description = :description,
                            plan_type = :plan_type,
                            is_active = :is_active,
                            is_popular = :is_popular,
                            is_custom = :is_custom,
                            is_trial_eligible = :is_trial_eligible,
                            trial_days = :trial_days,
                            included_employees = :included_employees,
                            min_employees = :min_employees,
                            max_employees = :max_employees,
                            display_order = :display_order,
                            entitlements_json = {ent_expr},
                            features_json = {feat_expr},
                            metadata_json = {meta_expr},
                            is_deleted = false
                        WHERE id = {id_expr}
                        """
                    ),
                    bp_params,
                )

            plan_id_expr = _cast("plan_id", "uuid", bind)
            for cycle, y_disc in (("monthly", "0.00"), ("yearly", spec["yearly_discount_percent"])):
                existing_price_id = bind.execute(
                    sa.text(
                        f"""
                        SELECT id FROM billing_plan_prices
                        WHERE plan_id = {plan_id_expr} AND gateway_mode = 'all' AND billing_cycle = :cycle
                        LIMIT 1
                        """
                    ),
                    {"plan_id": bp_id, "cycle": cycle},
                ).scalar()
                price_params = {
                    "id": _db_id(existing_price_id or uuid.uuid4(), bind),
                    "plan_id": bp_id,
                    "currency": spec["currency"],
                    "billing_cycle": cycle,
                    "base_amount_paise": spec["base_monthly_paise"],
                    "per_employee_amount_paise": spec["per_employee_amount_paise"],
                    "yearly_discount_percent": y_disc,
                    "tax_rate_percent": spec["tax_rate_percent"],
                }
                p_id_expr = _cast("id", "uuid", bind)
                ydisc_expr = _cast("yearly_discount_percent", "numeric", bind)
                tax_expr = _cast("tax_rate_percent", "numeric", bind)
                if existing_price_id is None:
                    bind.execute(
                        sa.text(
                            f"""
                            INSERT INTO billing_plan_prices (
                                id, plan_id, gateway_mode, currency, billing_cycle,
                                base_amount_paise, per_employee_amount_paise,
                                yearly_discount_percent, tax_rate_percent, is_active
                            ) VALUES (
                                {p_id_expr}, {plan_id_expr}, 'all', :currency, :billing_cycle,
                                :base_amount_paise, :per_employee_amount_paise,
                                {ydisc_expr}, {tax_expr}, true
                            )
                            """
                        ),
                        price_params,
                    )
                else:
                    bind.execute(
                        sa.text(
                            f"""
                            UPDATE billing_plan_prices
                            SET currency = :currency,
                                base_amount_paise = :base_amount_paise,
                                per_employee_amount_paise = :per_employee_amount_paise,
                                yearly_discount_percent = {ydisc_expr},
                                tax_rate_percent = {tax_expr},
                                is_active = true
                            WHERE id = {p_id_expr}
                            """
                        ),
                        price_params,
                    )

    # 4. Backfill limits_json on existing billing_entitlements rows matching catalog plans.
    if "billing_entitlements" in tables:
        lim_expr = _cast("limits_json", "json", bind)
        for spec in OFC360_PLAN_CATALOG:
            ent = spec["entitlements"]
            limits_payload = {k: ent.get(k) for k in LIMIT_KEYS}
            limits_payload["is_trial"] = spec["code"] == "free_trial"
            bind.execute(
                sa.text(
                    f"""
                    UPDATE billing_entitlements
                    SET limits_json = {lim_expr},
                        max_active_jobs = :max_active_jobs,
                        max_ai_requests_monthly = :max_ai_requests_monthly,
                        max_storage_mb = :max_storage_mb
                    WHERE plan_code = :plan_code
                    """
                ),
                {
                    "limits_json": json.dumps(limits_payload),
                    "max_active_jobs": ent.get("max_active_jobs"),
                    "max_ai_requests_monthly": ent.get("max_ai_requests_monthly"),
                    "max_storage_mb": ent.get("max_storage_mb"),
                    "plan_code": spec["code"],
                },
            )


def downgrade() -> None:
    bind = op.get_bind()
    for col_name in (
        "api_requests_count",
        "ai_hr_messages_count",
        "ai_interviews_count",
        "ai_jd_generations_count",
    ):
        _drop_col_if_exists(bind, "billing_usage", col_name)
    _drop_col_if_exists(bind, "billing_entitlements", "limits_json")
