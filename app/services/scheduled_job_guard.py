"""Transaction-scoped overlap protection and durable cycle claims.

A claim MUST be inserted in the same transaction/savepoint as all mutations.
The caller owns commit/rollback. No TTL can expire while a write is running.
Polling jobs use overlap locks, not permanent time-bucket claims, so a failed
poll does not discard due work. Their domain row claims remain authoritative.
"""
import hashlib
import logging
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

logger = logging.getLogger(__name__)


def lock_key(job_name: str, scope_key: str) -> int:
    if not job_name or not scope_key or len(job_name) > 80 or len(scope_key) > 100 or '\x00' in job_name + scope_key:
        raise ValueError('Invalid scheduled job identity')
    return int.from_bytes(hashlib.sha256(f'ofc360:scheduled:v1\0{job_name}\0{scope_key}'.encode()).digest()[:8], 'big', signed=True)


async def try_job_lock(session, job_name: str, scope_key: str) -> bool:
    acquired = bool(await session.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': lock_key(job_name, scope_key)}))
    if not acquired:
        logger.warning('Scheduled job overlap skipped: job=%s scope=%s', job_name, scope_key)
    return acquired


async def claim_cycle(session, job_name: str, scope_key: str, run_window: str) -> bool:
    from app.models.scheduled_job_execution import ScheduledJobExecution
    if not run_window or len(run_window) > 32:
        raise ValueError('Invalid scheduled job window')
    if not await try_job_lock(session, job_name, scope_key):
        return False
    stmt = insert(ScheduledJobExecution.__table__).values(job_name=job_name, scope_key=scope_key, run_window=run_window)
    stmt = stmt.on_conflict_do_nothing(index_elements=['job_name','scope_key','run_window']).returning(ScheduledJobExecution.job_name)
    claimed = (await session.scalar(stmt)) is not None
    if not claimed:
        logger.warning('Scheduled job cycle already completed: job=%s scope=%s window=%s', job_name, scope_key, run_window)
    return claimed


async def guarded_poll(session_factory, job_name, execute, skipped):
    # Separate connection intentionally: some pollers commit per domain row.
    # Transaction lock remains held until all work finishes or fails.
    async with session_factory() as lock_session, lock_session.begin():
        if not await try_job_lock(lock_session, job_name, 'global'):
            return skipped
        return await execute()
