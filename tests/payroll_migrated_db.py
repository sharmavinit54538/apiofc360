"""Optional migrated PostgreSQL fixture; never creates application tables."""
from contextlib import asynccontextmanager
import os
import uuid
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool


def _alembic_scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    )


async def verify_migrated_schema_contract(
    connection_or_session,
    *,
    required_revisions: tuple[str, ...] = ("e1f2a3b4c5d6", "20261208110000"),
    require_head: bool = True,
) -> str:
    """Validate live Alembic head/lineage and PostgreSQL schema contracts without hardcoded version lists."""
    scripts = _alembic_scripts()
    heads = scripts.get_heads()
    assert len(heads) == 1, f"Expected a single Alembic head, found: {heads}"
    head_rev = heads[0]

    revision = await connection_or_session.scalar(text("SELECT version_num FROM alembic_version"))
    assert revision, "Missing row in alembic_version table"
    lineage = {item.revision for item in scripts.iterate_revisions(revision, "base")}
    for req in required_revisions:
        assert req in lineage, f"Migration {req} missing from DB revision {revision} lineage"
    if require_head:
        assert revision == head_rev, f"DB is at {revision}, expected Alembic head {head_rev}"

    # Verify live PostgreSQL columns & indexes required by remediation + financial registry
    expected_columns = {
        ("employees", "disability_percent"),
        ("employees", "pwd_certificate_ref"),
        ("employees", "pwd_exemption_status"),
        ("employees", "pwd_exemption_valid_from"),
        ("employees", "pwd_exemption_valid_to"),
        ("employees", "esi_wage_basis"),
        ("employees", "esi_daily_rate_paise"),
        ("payslips", "tax_regime"),
        ("payslips", "tax_regime_source"),
        ("state_statutory_rules", "rule_version"),
        ("state_statutory_rules", "source_reference"),
        ("state_statutory_rules", "verification_status"),
        ("state_statutory_rules", "rule_origin"),
        ("financial_year_tax_rules", "rule_version"),
        ("financial_year_tax_rules", "source_reference"),
        ("financial_year_tax_rules", "verification_status"),
        ("financial_year_tax_rules", "rule_origin"),
    }
    col_rows = (
        await connection_or_session.execute(
            text(
                """
                SELECT table_name, column_name
                  FROM information_schema.columns
                 WHERE table_schema = 'public'
                   AND table_name IN ('employees', 'payslips', 'state_statutory_rules', 'financial_year_tax_rules')
                """
            )
        )
    ).all()
    present_cols = {(r[0], r[1]) for r in col_rows}
    missing_cols = sorted(expected_columns - present_cols)
    assert not missing_cols, f"PostgreSQL schema missing required columns: {missing_cols}"

    idx_names = {
        r[0]
        for r in (
            await connection_or_session.execute(
                text(
                    """
                    SELECT indexname
                      FROM pg_indexes
                     WHERE schemaname = 'public'
                       AND tablename IN ('payroll_financial_reservations', 'state_statutory_rules', 'scheduled_job_executions')
                    """
                )
            )
        ).all()
    }
    assert "uq_pfr_active_source" in idx_names, "Missing uq_pfr_active_source unique index"
    assert "ix_state_statutory_rules_origin_state" in idx_names, "Missing ix_state_statutory_rules_origin_state index"
    return revision


async def seed_payroll_actor(session, company_id):
    """Persist the authenticated actor used by FK-backed audit/filing writes."""
    from app.models.user import User, UserRole
    actor_id = uuid.uuid4()
    session.add(User(id=actor_id, company_id=company_id, name="Payroll Test Admin",
                     email=f"{actor_id.hex}@example.test", phone=actor_id.hex[:10],
                     password_hash="unused-test-credential", role=UserRole.HR_ADMIN,
                     account_status="ACTIVE", is_active=True, is_verified=True))
    await session.commit()
    return actor_id


@asynccontextmanager
async def migrated_session():
    raw = os.environ["PAYROLL_POSTGRES_TEST_URL"]
    url = make_url(raw)
    if (os.environ.get("PAYROLL_TEST_DISPOSABLE") != "1"
            or url.host not in {"127.0.0.1", "localhost", "::1"}
            or not (url.database or "").startswith("payroll_verify_")):
        raise RuntimeError("An explicitly disposable local payroll database is required")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            await verify_migrated_schema_contract(connection)
            try:
                async with AsyncSession(bind=connection, expire_on_commit=False, autoflush=False,
                                        join_transaction_mode="create_savepoint") as session:
                    yield session
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
