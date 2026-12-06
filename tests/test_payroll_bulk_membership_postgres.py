from uuid import UUID
import pytest
from sqlalchemy import select, literal, Uuid
from app.services.payroll.bulk_membership import bulk_membership
from test_financial_registry_postgres import registry_session


@pytest.mark.asyncio
async def test_actual_100000_uuid_membership(registry_session):
    db = registry_session
    ids = [UUID(int=i+1) for i in range(100000)]
    yes = literal(ids[-1], type_=Uuid())
    no = literal(UUID(int=100001), type_=Uuid())
    result = (await db.execute(select(bulk_membership(db, yes, ids), bulk_membership(db, no, ids)))).one()
    assert tuple(result) == (True, False)
