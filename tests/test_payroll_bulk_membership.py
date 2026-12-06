from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import Uuid, String, column, select, literal
from sqlalchemy.dialects.postgresql import asyncpg
from sqlalchemy.dialects import sqlite

from app.services.payroll.bulk_membership import bulk_membership


def session_for(name):
    return SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name=name)))


@pytest.mark.parametrize("count", [1000, 32768, 50000, 100000])
def test_large_uuid_list_is_one_typed_bind(count):
    ids = [UUID(int=i+1) for i in range(count)]
    expr = bulk_membership(session_for("postgresql"), column("employee_id", Uuid()), ids)
    stmt = select(expr).compile(dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
    assert "ANY" in str(stmt) and "UUID[]" in str(stmt)
    assert len(stmt.params) == 1 and next(iter(stmt.params.values())) == ids


def test_large_reference_list_is_one_typed_bind():
    refs = [str(i) for i in range(50000)]
    expr = bulk_membership(session_for("postgresql"), column("reference", String(100)), refs)
    stmt = select(expr).compile(dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
    assert "ANY" in str(stmt) and len(stmt.params) == 1
    assert next(iter(stmt.params.values())) == refs


@pytest.mark.parametrize("name, count", [("postgresql",0),("postgresql",999),("sqlite",2)])
def test_small_or_empty_in_semantics(name,count):
    ids = [UUID(int=i+1) for i in range(count)]
    expr = bulk_membership(session_for(name), column("employee_id", Uuid()), ids)
    dialect = asyncpg.dialect() if name == "postgresql" else sqlite.dialect()
    stmt = select(expr).compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    assert "ANY" not in str(stmt) and "IN" in str(stmt)
