"""Visitor tests on a new loopback-only PostgreSQL 18 cluster; never reads .env."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import payroll_disposable_pg as runner

runner.STATE = runner.ROOT / "scratch" / "visitor-verification-20261208"
runner.PORT = 55443
runner.DATABASES = ("visitor_verify_empty", "visitor_verify_existing", "visitor_verify_perf")

original_environment = runner.environment


def environment(database):
    env = original_environment(database)
    env["VISITOR_TEST_DISPOSABLE"] = "1"
    return env


runner.environment = environment


async def provision_started_cluster():
    """Provision only after checking the server's exact disposable data path."""
    import asyncpg

    credentials = json.loads((runner.STATE / "credentials.json").read_text(encoding="utf-8"))
    connection = await asyncpg.connect(
        host="127.0.0.1", port=runner.PORT, database="postgres",
        user="payroll_verify_admin", password=credentials["admin_password"],
    )
    try:
        data_directory = await connection.fetchval("SELECT current_setting('data_directory')")
        if Path(data_directory).resolve() != (runner.STATE / "pgdata").resolve():
            raise RuntimeError("Connected server is not the visitor disposable cluster")
    finally:
        await connection.close()
    await runner.provision(credentials)

if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "provision-started":
        asyncio.run(provision_started_cluster())
    else:
        raise SystemExit(runner.main())
