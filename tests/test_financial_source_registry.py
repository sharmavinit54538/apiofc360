"""Focused schema tests; no app DB connection, no real employee data.

These tests verify SQL constraints only, not concurrent payroll/FnF execution.
Run separately with --noconftest and a blocked DATABASE_URL after source review.
"""
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable, CreateIndex

from app.models.payroll_models import PayrollFinancialSource, PayrollFinancialReservation, PayrollFinancialReversal
from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService

MODELS = (PayrollFinancialSource, PayrollFinancialReservation, PayrollFinancialReversal)


@pytest.fixture
def ledger():
    meta = sa.MetaData()
    names = ("companies", "employees", "legal_entities", "payroll_periods", "payroll_runs", "full_and_final_settlements", "users")
    refs = {n: sa.Table(n, meta, sa.Column("id", sa.Uuid, primary_key=True)) for n in names}
    # Copy only the new schema. No unrelated app tables or production settings.
    tables = [m.__table__.to_metadata(meta) for m in MODELS]
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            meta.create_all(conn)
            ids = {name: uuid.uuid4() for name in names}
            for name, table in refs.items():
                conn.execute(table.insert().values(id=ids[name]))
            other_company = uuid.uuid4()
            conn.execute(refs["companies"].insert().values(id=other_company))
            source, res, reversal = tables
            source_id = uuid.uuid4()
            conn.execute(source.insert().values(id=source_id, company_id=ids["companies"], employee_id=ids["employees"], payroll_period_id=ids["payroll_periods"], source_type="ARREAR", source_id=uuid.uuid4(), amount_paise=-2000, currency="INR", source_version="v1", source_snapshot={}))
            base = dict(id=uuid.uuid4(), financial_source_id=source_id, company_id=ids["companies"], employee_id=ids["employees"], owner_type="PAYROLL_RUN", payroll_run_id=ids["payroll_runs"], reserved_amount_paise=-2000, consumed_amount_paise=0, currency="INR", status="RESERVED", idempotency_key="one", reserved_by=ids["users"])
            yield conn, res, base, ids, other_company
    finally:
        engine.dispose()


def test_postgresql_ddl_compiles():
    dialect = postgresql.dialect()
    for model in MODELS:
        assert str(CreateTable(model.__table__).compile(dialect=dialect))
    active = next(i for i in PayrollFinancialReservation.__table__.indexes if i.name == "uq_pfr_active_source")
    sql = str(CreateIndex(active).compile(dialect=dialect))
    assert "UNIQUE" in sql and "WHERE" in sql and "CONSUMED" in sql


def test_duplicate_active_source_rejected(ledger):
    conn, res, base, ids, _ = ledger
    conn.execute(res.insert().values(**base))
    duplicate = {**base, "id": uuid.uuid4(), "owner_type": "FNF_SETTLEMENT", "payroll_run_id": None, "fnf_settlement_id": ids["full_and_final_settlements"], "idempotency_key": "two"}
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(res.insert().values(**duplicate))


@pytest.mark.parametrize("patch", [{"reserved_amount_paise": -2001}, {"currency": "USD"}, {"status": "CONSUMED"}, {"payroll_run_id": None}])
def test_invalid_reservation_rejected(ledger, patch):
    conn, res, base, _, _ = ledger
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(res.insert().values(**{**base, **patch}))


def test_cross_tenant_source_rejected(ledger):
    conn, res, base, _, other_company = ledger
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(res.insert().values(**{**base, "company_id": other_company}))


@pytest.mark.parametrize("invalid", [True, 1.5, 0, 2**63, -(2**63)-1, "10"])
def test_invalid_amount_rejected(invalid):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        FinancialReconciliationService.amount(invalid)


def test_signed_paise_and_stable_digest():
    assert FinancialReconciliationService.amount(-42) == -42
    assert FinancialReconciliationService.digest({"b": 2, "a": 1}) == FinancialReconciliationService.digest({"a": 1, "b": 2})
