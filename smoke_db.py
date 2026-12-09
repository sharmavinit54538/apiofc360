import asyncio
import os
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres:Bindu%40134366@localhost:5432/equnixsphere_prod"
os.environ["ENVIRONMENT"] = "testing"

import app.db.database as db_mod  # noqa: E402

async def main():
    async with db_mod.AsyncSessionLocal() as s:
        from sqlalchemy import select, text
        r = await s.execute(select(text("1")))
        print("DB PING:", r.scalar())
        for t in ["shifts", "employee_shift_assignments", "shift_change_requests", "shift_versions"]:
            try:
                cnt = await s.execute(select(text(f"count(*) from {t}")))
                print(t, cnt.scalar())
            except Exception as e:
                print(t, "ERR", e)

asyncio.run(main())
