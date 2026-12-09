"""Exercise the shift request migration SQL against a disposable PostgreSQL DB.

Run only with SHIFT_DISPOSABLE_PG_PORT set to a private test cluster's port.
The database name is fixed to prevent accidental use against application data.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from datetime import date, timedelta
from pathlib import Path
import uuid

import asyncpg


async def main() -> None:
    port = int(os.environ["SHIFT_DISPOSABLE_PG_PORT"])
    if not (1 <= port <= 65535):
        raise ValueError("Invalid disposable PostgreSQL port")
    settings = dict(
        host=os.environ.get("SHIFT_DISPOSABLE_PG_HOST", "127.0.0.1"),
        port=port,
        user=os.environ.get("SHIFT_DISPOSABLE_PG_USER", "postgres"),
        database="shift_guard_disposable",
    )
    connection = await asyncpg.connect(**settings)
    try:
        await connection.execute("DROP TABLE IF EXISTS shift_change_requests CASCADE")
        await connection.execute("DROP FUNCTION IF EXISTS guard_pending_shift_change_range() CASCADE")
        await connection.execute("""
            CREATE TABLE shift_change_requests (
                id uuid PRIMARY KEY,
                company_id uuid NOT NULL,
                employee_id uuid NOT NULL,
                effective_date date NOT NULL,
                end_date date,
                status text NOT NULL
            )
        """)
        migration_path = Path(__file__).resolve().parents[1] / "alembic/versions/20261209100000_shift_pending_overlap_guard.py"
        spec = importlib.util.spec_from_file_location("shift_guard_migration", migration_path)
        assert spec and spec.loader
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        class _Result:
            def scalar_one(self) -> int:
                return 0

        class _Bind:
            def execute(self, _statement):
                return _Result()

        class _Op:
            def __init__(self):
                self.statements = []

            def get_bind(self):
                return _Bind()

            def execute(self, statement):
                self.statements.append(statement)

        operation = _Op()
        migration.op = operation
        migration.upgrade()
        for statement in operation.statements:
            await connection.execute(statement)

        async def submit(company: uuid.UUID, employee: uuid.UUID, offset: int, end_date=None) -> str:
            independent = await asyncpg.connect(**settings)
            try:
                await independent.execute(
                    """INSERT INTO shift_change_requests
                       (id, company_id, employee_id, effective_date, end_date, status)
                       VALUES ($1, $2, $3, $4, $5, 'PENDING')""",
                    uuid.uuid4(), company, employee,
                    date(2027, 1, 1) + timedelta(days=offset), end_date,
                )
                return "created"
            except asyncpg.ExclusionViolationError:
                return "conflict"
            finally:
                await independent.close()

        for count in (10, 50, 100):
            company = uuid.uuid4()
            employee = uuid.uuid4()
            results = await asyncio.gather(*(submit(company, employee, i) for i in range(count)))
            assert results.count("created") == 1, results
            assert results.count("conflict") == count - 1, results
            print(f"{count} independent PostgreSQL sessions: 1 created, {count - 1} overlap conflicts")

        company = uuid.uuid4()
        employee = uuid.uuid4()
        assert await submit(company, employee, 5, date(2027, 1, 10)) == "created"
        assert await submit(company, employee, 9, None) == "conflict"
        assert await submit(company, employee, 10, None) == "created"
        assert await submit(uuid.uuid4(), employee, 5, None) == "created"
        print("Inclusive boundary, non-overlap, and cross-tenant cases passed")
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(main())
