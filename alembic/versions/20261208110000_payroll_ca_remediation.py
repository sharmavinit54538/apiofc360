"""Payroll CA remediation columns and effective-dated global state statutory rule alignment.

Revision ID: 20261208110000
Revises: 20261208100000
Create Date: 2026-12-08 11:00:00
"""

from __future__ import annotations

from datetime import date
import json
import sys
import uuid
from pathlib import Path
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

_ALEMBIC_DIR = str(Path(__file__).resolve().parents[1])
if _ALEMBIC_DIR not in sys.path:
    sys.path.insert(0, _ALEMBIC_DIR)

from helpers import safe_add_column, safe_create_index, safe_drop_column, table_exists  # noqa: E402


revision: str = "20261208110000"
down_revision: Union[str, None] = "20261208100000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Privacy-preserving PwD certification metadata + ESI wage-basis classification on employees
    if table_exists("employees"):
        safe_add_column("employees", sa.Column("disability_percent", sa.Integer(), nullable=True))
        safe_add_column("employees", sa.Column("pwd_certificate_ref", sa.String(length=500), nullable=True))
        safe_add_column(
            "employees",
            sa.Column(
                "pwd_exemption_status",
                sa.String(length=30),
                nullable=False,
                server_default=sa.text("'NONE'"),
            ),
        )
        safe_add_column("employees", sa.Column("pwd_exemption_valid_from", sa.Date(), nullable=True))
        safe_add_column("employees", sa.Column("pwd_exemption_valid_to", sa.Date(), nullable=True))
        safe_add_column(
            "employees",
            sa.Column(
                "pwd_verified_by",
                sa.dialects.postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
        safe_add_column("employees", sa.Column("pwd_verified_at", sa.DateTime(timezone=True), nullable=True))
        safe_add_column("employees", sa.Column("esi_wage_basis", sa.String(length=30), nullable=True))
        safe_add_column("employees", sa.Column("esi_daily_rate_paise", sa.BigInteger(), nullable=True))

    # 2. Tax regime attribution on payslips
    if table_exists("payslips"):
        safe_add_column("payslips", sa.Column("tax_regime", sa.String(length=20), nullable=True))
        safe_add_column("payslips", sa.Column("tax_regime_source", sa.String(length=40), nullable=True))

    # 3. Statutory governance metadata on state_statutory_rules
    if table_exists("state_statutory_rules"):
        safe_add_column(
            "state_statutory_rules",
            sa.Column("rule_version", sa.String(length=50), nullable=False, server_default=sa.text("'2026.1'")),
        )
        safe_add_column("state_statutory_rules", sa.Column("source_reference", sa.String(length=255), nullable=True))
        safe_add_column(
            "state_statutory_rules",
            sa.Column(
                "verification_status",
                sa.String(length=40),
                nullable=False,
                server_default=sa.text("'PENDING_CA_REVIEW'"),
            ),
        )
        safe_add_column(
            "state_statutory_rules",
            sa.Column("rule_origin", sa.String(length=30), nullable=False, server_default=sa.text("'TENANT_CONFIG'")),
        )
        safe_create_index(
            "ix_state_statutory_rules_origin_state",
            "state_statutory_rules",
            ["company_id", "state_code", "effective_from"],
        )

        # Preserve historical rows and tenant-specific rules cleanly; close superseded 907a global seeds
        op.execute(
            sa.text(
                """
                UPDATE state_statutory_rules
                   SET rule_origin = 'LEGACY_2020_SEED',
                       rule_version = '2020.0',
                       source_reference = COALESCE(source_reference, '907a_step4 initial seed (historical/superseded)')
                 WHERE company_id IS NULL
                   AND effective_from = DATE '2020-01-01'
                   AND rule_origin IN ('TENANT_CONFIG', 'LEGACY_2020_SEED')
                """
            )
        )
        close_dates = {
            "KA": "2025-01-09",
            "MH": "2023-03-31",
            "HR": "2023-12-31",
            "WB": "2023-12-31",
            "TN": "2026-03-31",
            "TS": "2026-03-31",
            "DL": "2026-03-31",
            "GJ": "2026-03-31",
            "MP": "2024-12-31",
            "RJ": "2026-03-31",
            "UP": "2026-03-31",
        }
        for st_code, close_dt in close_dates.items():
            op.execute(
                sa.text(
                    """
                    UPDATE state_statutory_rules
                       SET effective_to = :close_dt
                     WHERE company_id IS NULL
                       AND state_code = :st_code
                       AND effective_from = DATE '2020-01-01'
                       AND effective_to IS NULL
                    """
                ).bindparams(close_dt=date.fromisoformat(close_dt), st_code=st_code)
            )

        # Insert idempotent effective-dated authoritative global rows (without overwriting tenant rules)
        global_rows = [
            # Karnataka: 2025 rate update (50 emp), Apr 2025 PT adjustment, Jan 2026 threshold 50 -> 10 (Act 05/2026)
            (
                "KA", "Karnataka", "2025-01-10", "2025-03-31",
                5000, 10000, "ANNUAL", [12],
                [{"min_gross_paise": 0, "max_gross_paise": 2499999, "amount_paise": 0},
                 {"min_gross_paise": 2500000, "max_gross_paise": None, "amount_paise": 20000}],
                "2025.1", "Karnataka Act 05/2025 Sec 7A(2) & Karnataka Act 14/2023",
            ),
            (
                "KA", "Karnataka", "2025-04-01", "2026-01-06",
                5000, 10000, "ANNUAL", [12],
                [{"min_gross_paise": 0, "max_gross_paise": 2499999, "amount_paise": 0},
                 {"min_gross_paise": 2500000, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}}],
                "2025.2", "Karnataka Act 33/2025 PT Feb Rs.300 & Act 05/2025 LWF Rs.50/100 (>=50 emp)",
            ),
            (
                "KA", "Karnataka", "2026-01-07", None,
                5000, 10000, "ANNUAL", [12],
                [{"min_gross_paise": 0, "max_gross_paise": 2499999, "amount_paise": 0},
                 {"min_gross_paise": 2500000, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}}],
                "2026.1", "Karnataka LWF Amendment Act (Act 05/2026 pub. 2026-01-07 >=10 emp) & KA PT Act 33/2025",
            ),
            # Maharashtra
            (
                "MH", "Maharashtra", "2023-04-01", "2024-03-17",
                1200, 3600, "SEMI_ANNUAL", [6, 12],
                [{"min_gross_paise": 0, "max_gross_paise": 750000, "amount_paise": 0, "gender": "MALE"},
                 {"min_gross_paise": 750001, "max_gross_paise": 1000000, "amount_paise": 17500, "gender": "MALE"},
                 {"min_gross_paise": 1000001, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}, "gender": "MALE"},
                 {"min_gross_paise": 0, "max_gross_paise": 2500000, "amount_paise": 0, "gender": "FEMALE"},
                 {"min_gross_paise": 2500001, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}, "gender": "FEMALE"}],
                "2023.1", "Maharashtra PT Amendment eff. 2023-04-01 (Women <=25k exempt); Bombay LWF pre-Mar-2024",
            ),
            (
                "MH", "Maharashtra", "2024-03-18", None,
                2500, 7500, "SEMI_ANNUAL", [6, 12],
                [{"min_gross_paise": 0, "max_gross_paise": 750000, "amount_paise": 0, "gender": "MALE"},
                 {"min_gross_paise": 750001, "max_gross_paise": 1000000, "amount_paise": 17500, "gender": "MALE"},
                 {"min_gross_paise": 1000001, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}, "gender": "MALE"},
                 {"min_gross_paise": 0, "max_gross_paise": 2500000, "amount_paise": 0, "gender": "FEMALE"},
                 {"min_gross_paise": 2500001, "max_gross_paise": None, "amount_paise": 20000, "monthly_amounts": {"2": 30000}, "gender": "FEMALE"}],
                "2026.1", "Maharashtra LWF Amendment eff. 2024-03-18 (Rs.25/75); MH PT Act Women <=25k exempt",
            ),
            # West Bengal
            (
                "WB", "West Bengal", "2024-01-01", "2026-09-30",
                300, 3000, "SEMI_ANNUAL", [6, 12],
                [{"min_gross_paise": 0, "max_gross_paise": 1000000, "amount_paise": 0},
                 {"min_gross_paise": 1000001, "max_gross_paise": 1500000, "amount_paise": 11000},
                 {"min_gross_paise": 1500001, "max_gross_paise": 2500000, "amount_paise": 13000},
                 {"min_gross_paise": 2500001, "max_gross_paise": 4000000, "amount_paise": 15000},
                 {"min_gross_paise": 4000001, "max_gross_paise": None, "amount_paise": 20000}],
                "2024.1", "WB LWF rev. eff. 2024-01-01 (Rs.3/30); WB PT pre-Oct-2026 slabs",
            ),
            (
                "WB", "West Bengal", "2026-10-01", None,
                300, 3000, "SEMI_ANNUAL", [6, 12],
                [{"min_gross_paise": 0, "max_gross_paise": 2000000, "amount_paise": 0},
                 {"min_gross_paise": 2000001, "max_gross_paise": 3000000, "amount_paise": 10000},
                 {"min_gross_paise": 3000001, "max_gross_paise": 5000000, "amount_paise": 14000},
                 {"min_gross_paise": 5000001, "max_gross_paise": 10000000, "amount_paise": 17000},
                 {"min_gross_paise": 10000001, "max_gross_paise": None, "amount_paise": 20800}],
                "2026.2", "Kolkata Gazette 1607-F.T. (16-Sep-2026 eff. 2026-10-01); WB LWF Rs.3/30",
            ),
            # Haryana CPI-indexed caps
            ("HR", "Haryana", "2024-01-01", "2024-12-31", 3100, 6200, "MONTHLY", list(range(1, 13)), [], "2024.1", "Haryana LWF CPI Revision 2024 (0.2% cap Rs.31/62)"),
            ("HR", "Haryana", "2025-01-01", "2025-12-31", 3400, 6800, "MONTHLY", list(range(1, 13)), [], "2025.1", "Haryana LWF CPI Revision 2025 (0.2% cap Rs.34/68)"),
            ("HR", "Haryana", "2026-01-01", None, 3500, 7000, "MONTHLY", list(range(1, 13)), [], "2026.1", "HLWB/REV/2026/3436 eff. 2026-01-01 (0.2% cap Rs.35/70)"),
            # Madhya Pradesh LWF revision
            ("MP", "Madhya Pradesh", "2025-01-01", None, 1000, 5000, "SEMI_ANNUAL", [6, 12], [], "2025.1", "MP Shram Kalyan Nidhi Adhiniyam revision: Rs.10/50 semi-annual (employer min Rs.2500 floor)"),
            # Telangana, Tamil Nadu, Delhi, Gujarat, Andhra Pradesh, Chhattisgarh, Goa, Chandigarh, Odisha PT repeal
            (
                "TN", "Tamil Nadu", "2026-04-01", None,
                2000, 4000, "ANNUAL", [12],
                [],
                "2026.1", "TN LWF Rule 11-A (Rs.20/40 annual Dec); TN ULB PT evaluated via 25-Corp catalog",
            ),
            (
                "TS", "Telangana", "2026-04-01", None,
                200, 500, "ANNUAL", [12],
                [{"min_gross_paise": 0, "max_gross_paise": 1500000, "amount_paise": 0},
                 {"min_gross_paise": 1500001, "max_gross_paise": 2000000, "amount_paise": 15000},
                 {"min_gross_paise": 2000001, "max_gross_paise": None, "amount_paise": 20000}],
                "2026.1", "Telangana LWF Act 1987 Sec 8 (Rs.2/5 Dec); Telangana PT Act 1987",
            ),
            (
                "DL", "Delhi", "2026-04-01", None,
                75, 225, "SEMI_ANNUAL", [6, 12],
                [],
                "2026.1", "Bombay LWF Act 1953 (NCT Delhi Extension): Rs.0.75/2.25 Jun/Dec; No PT",
            ),
            (
                "GJ", "Gujarat", "2026-04-01", None,
                1200, 2400, "SEMI_ANNUAL", [6, 12],
                [{"min_gross_paise": 0, "max_gross_paise": 1200000, "amount_paise": 0},
                 {"min_gross_paise": 1200001, "max_gross_paise": None, "amount_paise": 20000}],
                "2026.1", "Gujarat LWF Rules (<=Rs.3k: 6/12; >Rs.3k: 12/24 Jun/Dec); Gujarat PT Act 1976",
            ),
            (
                "AP", "Andhra Pradesh", "2026-04-01", None,
                3000, 7000, "ANNUAL", [12],
                [{"min_gross_paise": 0, "max_gross_paise": 1500000, "amount_paise": 0},
                 {"min_gross_paise": 1500100, "max_gross_paise": 2000000, "amount_paise": 15000},
                 {"min_gross_paise": 2000100, "max_gross_paise": None, "amount_paise": 20000}],
                "2026.1", "AP LWF Act 1987 (Rs.30/70 Dec); AP PT Act 1987",
            ),
            ("CG", "Chhattisgarh", "2026-04-01", None, 1500, 4500, "SEMI_ANNUAL", [6, 12], [], "2026.1", "CG Shram Kalyan Nidhi 1982 (Rs.15/45 Jun/Dec); CG PT salaried exempt"),
            ("GA", "Goa", "2015-01-01", None, 6000, 18000, "SEMI_ANNUAL", [6, 12], [], "2015.1", "Goa LWF (Amendment) Act 2015 (Rs.60/180 Jun/Dec); No PT"),
            ("CH", "Chandigarh", "2026-04-01", None, 500, 2000, "MONTHLY", list(range(1, 13)), [], "2026.1", "Punjab LWF Act extended to Chandigarh (Rs.5/20 monthly); No PT"),
            ("RJ", "Rajasthan", "2026-04-01", None, 0, 0, "NONE", [], [], "2026.1", "No PT & No LWF Act enacted in Rajasthan"),
            ("UP", "Uttar Pradesh", "2026-04-01", None, 0, 0, "NONE", [], [], "2026.1", "No PT & No LWF Act enacted in Uttar Pradesh"),
        ]
        for code, name, eff_from, eff_to, lwf_ee, lwf_er, freq, months, slabs, ver, src_ref in global_rows:
            rid = uuid.uuid5(uuid.NAMESPACE_URL, f"apiofc360:statutory-global:{code}:{eff_from}")
            slabs_sql = json.dumps(slabs).replace("'", "''")
            months_sql = json.dumps(months).replace("'", "''")
            src_sql = src_ref.replace("'", "''")
            eff_to_sql = f"DATE '{eff_to}'" if eff_to else "NULL"
            op.execute(
                sa.text(
                    f"""
                    INSERT INTO state_statutory_rules
                        (id, company_id, state_code, state_name, effective_from, effective_to,
                         pt_slabs_json, lwf_employee_paise, lwf_employer_paise, lwf_frequency,
                         lwf_applicable_months, needs_ca_validation, is_active,
                         rule_version, source_reference, verification_status, rule_origin)
                    VALUES
                        ('{rid}', NULL, '{code}', '{name}', DATE '{eff_from}', {eff_to_sql},
                         '{slabs_sql}'::json, {lwf_ee}, {lwf_er}, '{freq}',
                         '{months_sql}'::json, true, true,
                         '{ver}', '{src_sql}', 'PENDING_CA_REVIEW', 'STATUTORY_CATALOG_SEED')
                    ON CONFLICT (id) DO NOTHING
                    """
                )
            )

    # 4. Statutory governance metadata on financial_year_tax_rules
    if table_exists("financial_year_tax_rules"):
        safe_add_column(
            "financial_year_tax_rules",
            sa.Column("rule_version", sa.String(length=50), nullable=False, server_default=sa.text("'2026.1'")),
        )
        safe_add_column("financial_year_tax_rules", sa.Column("source_reference", sa.String(length=255), nullable=True))
        safe_add_column(
            "financial_year_tax_rules",
            sa.Column(
                "verification_status",
                sa.String(length=40),
                nullable=False,
                server_default=sa.text("'PENDING_CA_REVIEW'"),
            ),
        )
        safe_add_column(
            "financial_year_tax_rules",
            sa.Column("rule_origin", sa.String(length=30), nullable=False, server_default=sa.text("'TENANT_CONFIG'")),
        )


def downgrade() -> None:
    if table_exists("financial_year_tax_rules"):
        for col in ("rule_origin", "verification_status", "source_reference", "rule_version"):
            safe_drop_column("financial_year_tax_rules", col)
    if table_exists("state_statutory_rules"):
        for col in ("rule_origin", "verification_status", "source_reference", "rule_version"):
            safe_drop_column("state_statutory_rules", col)
    if table_exists("payslips"):
        for col in ("tax_regime_source", "tax_regime"):
            safe_drop_column("payslips", col)
    if table_exists("employees"):
        for col in (
            "esi_daily_rate_paise",
            "esi_wage_basis",
            "pwd_verified_at",
            "pwd_verified_by",
            "pwd_exemption_valid_to",
            "pwd_exemption_valid_from",
            "pwd_exemption_status",
            "pwd_certificate_ref",
            "disability_percent",
        ):
            safe_drop_column("employees", col)
