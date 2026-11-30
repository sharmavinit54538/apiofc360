"""Read/write verification of probation dates in a PostgreSQL temporary table."""

import asyncio
from datetime import date

from sqlalchemy import text

from app.db.database import engine
from app.utils.calendar_dates import add_calendar_months


async def main() -> None:
    cases = [
        (date(2026, 11, 30), 3, date(2027, 2, 28)),
        (date(2027, 11, 30), 3, date(2028, 2, 29)),
        (date(2027, 1, 31), 1, date(2027, 2, 28)),
        (date(2027, 3, 31), 1, date(2027, 4, 30)),
        (date(2026, 12, 31), 1, date(2027, 1, 31)),
        (date(2026, 11, 15), 3, date(2027, 2, 15)),
    ]
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text("CREATE TEMP TABLE probation_date_check (joining_date date, probation_end_date date) ON COMMIT DROP"))
            for joining, months, expected in cases:
                calculated = add_calendar_months(joining, months)
                assert calculated == expected
                await connection.execute(
                    text("INSERT INTO probation_date_check (joining_date, probation_end_date) VALUES (:joining, :ending)"),
                    {"joining": joining, "ending": calculated},
                )
            rows = (await connection.execute(text("SELECT joining_date, probation_end_date FROM probation_date_check ORDER BY joining_date"))).all()
            assert sorted((joining, expected) for joining, _, expected in cases) == rows
            print(f"PostgreSQL DATE round trip passed: {len(rows)} cases")
        finally:
            await transaction.rollback()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
