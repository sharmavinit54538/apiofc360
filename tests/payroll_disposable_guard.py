"""Fail closed before connecting a write-capable payroll test fixture."""
from sqlalchemy.engine import make_url


def require_disposable_postgres(raw: str, disposable: str | None):
    if disposable != "1":
        raise ValueError("PAYROLL_TEST_DISPOSABLE=1 is required")
    try:
        url = make_url(raw)
    except Exception:
        raise ValueError("Invalid disposable PostgreSQL URL") from None
    if (url.drivername != "postgresql+asyncpg"
            or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").startswith("payroll_verify_")
            or len(url.database) <= len("payroll_verify_")
            or url.query):
        raise ValueError("Require direct loopback asyncpg URL, payroll_verify_ database, and no URL query overrides")
    return url
