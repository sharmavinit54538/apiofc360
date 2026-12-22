"""Read-only schema and dependency admission checks. Never performs DDL."""
import asyncio
import logging
from functools import lru_cache
from pathlib import Path
from sqlalchemy import text
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.core.config import settings

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def expected_revisions():
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    return set(ScriptDirectory.from_config(config).get_heads())


async def inspect_schema_drift(engine) -> dict:
    """Compare Alembic revision and live ORM table/column presence cleanly (read-only)."""
    import app.models  # noqa: F401
    from app.db.base import Base

    async with engine.connect() as connection:
        has_alembic_tbl = (
            await connection.execute(text("SELECT to_regclass('public.alembic_version')"))
        ).scalar()
        if has_alembic_tbl is not None:
            revisions = set(
                (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalars()
            )
        else:
            revisions = set()
        rows = (
            await connection.execute(
                text(
                    "SELECT table_name, column_name "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            )
        ).fetchall()

    db_columns: dict[str, set[str]] = {}
    for table_name, column_name in rows:
        db_columns.setdefault(table_name, set()).add(column_name)

    missing_table_names = []
    missing_column_names = []
    for table_name, table in Base.metadata.tables.items():
        if table_name not in db_columns:
            missing_table_names.append(table_name)
            continue
        existing = db_columns[table_name]
        for col in table.columns:
            if col.name not in existing:
                missing_column_names.append(f"{table_name}.{col.name}")

    expected = expected_revisions()
    missing_table_names.sort()
    missing_column_names.sort()
    return {
        "revision_match": revisions == expected,
        "database_revisions": sorted(revisions),
        "expected_revisions": sorted(expected),
        "missing_tables": len(missing_table_names),
        "missing_columns": len(missing_column_names),
        "missing_table_names": missing_table_names,
        "missing_column_names": missing_column_names,
        "schema_drift": (revisions != expected) or bool(missing_table_names) or bool(missing_column_names),
    }


_cached_drift_summary: dict | None = None


async def check_schema(engine):
    global _cached_drift_summary
    report = await inspect_schema_drift(engine)
    _cached_drift_summary = report
    if report["schema_drift"]:
        logger.error("Schema drift: revisions=%s expected=%s missing_tables=%s missing_columns=%s",
                     report["database_revisions"], report["expected_revisions"],
                     report["missing_table_names"], report["missing_column_names"])
    if not report["revision_match"]:
        raise RuntimeError("Database migrations must be applied before release")
    if report["missing_tables"] > 0 or report["missing_columns"] > 0:
        raise RuntimeError(
            f"Database schema drift detected (missing_tables={report['missing_tables']}, missing_columns={report['missing_columns']})"
        )


async def readiness(engine):
    global _cached_drift_summary
    checks = {"database": False, "schema": False, "redis": False, "celery_broker": False}
    drift_summary = _cached_drift_summary or {
        "schema_drift": True,
        "missing_tables": 0,
        "missing_columns": 0,
        "database_revisions": [],
        "expected_revisions": sorted(expected_revisions()),
    }
    try:
        async def _ping_db():
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        await asyncio.wait_for(_ping_db(), timeout=3)
        checks["database"] = True
        if _cached_drift_summary is None:
            _cached_drift_summary = await asyncio.wait_for(inspect_schema_drift(engine), timeout=5)
        drift_summary = _cached_drift_summary
        checks["schema"] = not drift_summary["schema_drift"]
        if drift_summary["schema_drift"]:
            logger.error("Readiness schema drift: revisions=%s expected=%s missing_tables=%s missing_columns=%s",
                         drift_summary["database_revisions"], drift_summary["expected_revisions"],
                         drift_summary["missing_table_names"], drift_summary["missing_column_names"])
    except Exception:
        pass
    try:
        from app.core.redis_client import redis_client
        if redis_client.is_connected and redis_client._redis:
            checks["redis"] = bool(await asyncio.wait_for(redis_client._redis.ping(), timeout=2))
    except Exception:
        pass
    if settings.USE_CELERY:
        try:
            from app.workers.celery_app import check_celery_broker_connectivity
            broker_res = await asyncio.to_thread(check_celery_broker_connectivity, 1.5)
            checks["celery_broker"] = bool(broker_res.get("broker_reachable"))
        except Exception:
            checks["celery_broker"] = False
    required = [checks["database"], checks["schema"]]
    if settings.is_production or settings.USE_CELERY:
        required.append(checks["redis"])
    if settings.USE_CELERY:
        required.append(checks["celery_broker"])
    return {
        "ready": all(required),
        **checks,
        "schema_drift": drift_summary["schema_drift"],
        "database_revisions": drift_summary.get("database_revisions", []),
        "expected_revisions": drift_summary.get("expected_revisions", []),
    }
