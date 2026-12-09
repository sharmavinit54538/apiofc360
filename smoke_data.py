import asyncio
import os
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres:Bindu%40134366@localhost:5432/equnixsphere_prod"
os.environ["ENVIRONMENT"] = "testing"
import app.db.database as db_mod  # noqa: E402
from sqlalchemy import select, text

async def main():
    async with db_mod.AsyncSessionLocal() as s:
        for t in ["companies", "employees", "users", "branches", "departments", "legal_entities"]:
            try:
                cnt = await s.execute(select(text(f"count(*) from {t}")))
                print(t, cnt.scalar())
            except Exception as e:
                print(t, "ERR", e)
        # sample company
        r = await s.execute(select(text("id, name, status from companies limit 5")))
        for row in r:
            print("COMPANY:", row)

asyncio.run(main())
