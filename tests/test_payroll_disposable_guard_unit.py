import pytest
from payroll_disposable_guard import require_disposable_postgres


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_disposable_loopback_allowed(host):
    url = require_disposable_postgres(f"postgresql+asyncpg://test:unused@{host}:5432/payroll_verify_p0", "1")
    assert url.database == "payroll_verify_p0"


@pytest.mark.parametrize("url,flag", [
    ("postgresql+asyncpg://localhost/payroll_verify_p0", None),
    ("postgresql+asyncpg://localhost/payroll_verify_p0", "0"),
    ("postgresql+asyncpg://localhost/ofc360", "1"),
    ("postgresql+asyncpg://localhost/payroll_verify_", "1"),
    ("postgresql+asyncpg://prod.example/payroll_verify_p0", "1"),
    ("postgresql+asyncpg:///payroll_verify_p0", "1"),
    ("postgresql://localhost/payroll_verify_p0", "1"),
    ("postgresql+asyncpg://localhost/payroll_verify_p0?host=prod.example", "1"),
    ("postgresql+asyncpg://localhost/payroll_verify_p0?database=production", "1"),
    ("not a url", "1"),
])
def test_unsafe_targets_refused(url, flag):
    with pytest.raises(ValueError):
        require_disposable_postgres(url, flag)
