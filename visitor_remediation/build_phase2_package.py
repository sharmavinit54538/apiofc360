"""Build the Phase 2 visitor-only evidence bundle; never package local secrets."""

import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORTS = Path(__file__).resolve().parent
OUT = ROOT / "visitor_phase2_remediation"
ZIP = ROOT.parent / "OFC360_VISITOR_PHASE2_FINAL_REMEDIATION.zip"
SOURCE = "app/api/v1/visitors.py"
NEW = ["tests/test_visitors_security.py", "scripts/visitor_disposable_pg.py"]
REPORT_NAMES = [
    "VISITOR_MASTER_AUDIT_REPORT.md", "VISITOR_COMPLETE_ISSUE_REGISTER.md",
    "VISITOR_REMEDIATION_REPORT.md", "VISITOR_DATABASE_MIGRATION_REPORT.md",
    "VISITOR_RBAC_MATRIX.md", "VISITOR_SECURITY_AUDIT_REPORT.md",
    "VISITOR_API_MAPPING.md", "VISITOR_REGRESSION_TEST_RESULTS.md",
    "VISITOR_PERFORMANCE_BENCHMARK.md", "VISITOR_FRONTEND_INTEGRATION_HANDOFF.md",
    "VISITOR_PRODUCTION_RELEASE_CHECKLIST.md", "VISITOR_FINAL_SIGNOFF_REPORT.md",
]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def build():
    OUT.mkdir(exist_ok=True)
    head = git("rev-parse", "HEAD").decode().strip()
    baseline = git("show", f"{head}:{SOURCE}")
    assert git("show", f":{SOURCE}") == baseline, "Visitor index differs from HEAD"
    patch = git("diff", "--binary", "--", SOURCE)
    assert patch, "Visitor patch missing"
    patch_path = OUT / "visitor_phase2_remediation.patch"
    patch_path.write_bytes(patch)
    subprocess.run(["git", "apply", "--check", "--cached", str(patch_path)], cwd=ROOT, check=True)
    manifest = {
        "git_head": head,
        "baseline_source_sha256": hashlib.sha256(baseline).hexdigest(),
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "compatibility": "git apply --check --cached passed after index matched audited HEAD source",
        "changed_source": [SOURCE],
        "new_files": NEW,
        "excluded": "Unrelated attendance, asset, payroll, environment and personal data files",
    }
    (OUT / "source_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    for relative in [SOURCE, *NEW]:
        destination = OUT / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    addendum = (
        "\n## Phase 2 closeout update — 2026-12-08\n\n"
        "Current visitor source checks database tenant membership and assigned permissions, "
        "uses organization timezone for date filters, and exposes core database-backed statistics. "
        "Eight focused unit tests passed. A disposable native PostgreSQL 18 cluster was verified "
        "at 127.0.0.1:55443 with a non-superuser runner. Empty-database migration failed at the "
        "pre-existing `20261205140000` safety guard because 12 tables were missing. "
        "No visitor migration or PostgreSQL integration test passed. Approval, branch scope, "
        "passes, notifications, audit, retention, exports, full metrics and benchmarks remain open. "
        "Production decision remains **NO-GO**.\n"
    )
    for name in REPORT_NAMES:
        body = (REPORTS / name).read_text(encoding="utf-8")
        if name == "VISITOR_API_MAPPING.md":
            body += "\nPhase 2 route: `GET /visitors/statistics`, bearer authentication, `visitors.read` or own-host scope, tenant predicate, no request body, `APIResponse[VisitorStatistics]`, 200/401/403/422 responses. Eight routes now import. Remaining metrics and API contract tests are open.\n"
        elif name == "VISITOR_REGRESSION_TEST_RESULTS.md":
            body += "\nPhase 2 final focused command: `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q` — 8 passed, 0 failed, 0 skipped. `python -m py_compile app/api/v1/visitors.py scripts/visitor_disposable_pg.py` passed. Router import returned eight routes. No real visitor PostgreSQL integration test passed.\n"
        elif name == "VISITOR_DATABASE_MIGRATION_REPORT.md":
            body += "\nNative PostgreSQL 18 disposable identity: database `visitor_verify_empty`, 127.0.0.1:55443, non-superuser. Empty migration command: `python scripts/visitor_disposable_pg.py run --database visitor_verify_empty -- C:\\Python314\\python.exe -m alembic upgrade head`. Exit 1 at `20261205140000_repair_missing_registered_tables.py`: 12 missing tables, guard refused broad repair. No visitor migration added or executed. `pg_ctl` start failed with restricted-token error 87; direct `postgres.exe` started the isolated cluster.\n"
        elif name == "VISITOR_PERFORMANCE_BENCHMARK.md":
            body += "\nPhase 2: no 100/1,000/10,000/100,000 visitor benchmark was run because the disposable empty migration failed before reaching head. No latency or query-count value is reported.\n"
        (OUT / name).write_text(body + addendum, encoding="utf-8")
    (OUT / "README.md").write_text(
        "# OFC360 Visitor Phase 2 remediation\n\nThis is a partial, NO-GO bundle. "
        "The approved Phase 2 product scope is not complete. Read the issue register and final signoff.\n\n"
        "Against the audited Git HEAD, verify with `git apply --check --cached visitor_phase2_remediation.patch`. "
        "Apply the patch with `git apply visitor_phase2_remediation.patch` and copy the two new files "
        "at their packaged paths. Run `python -m pytest --noconftest -p no:cacheprovider "
        "tests/test_visitors_security.py -q`. The native disposable runner supports `init`, "
        "`provision-started`, `run`, and `stop`; see its source and the existing payroll runner. "
        "On this host `pg_ctl start` failed with restricted-token error 87; direct `postgres.exe` "
        "startup worked. Empty Alembic upgrade stopped at an existing safety guard. "
        "Do not deploy before all release gates pass.\n\n"
        "Rollback the visitor source patch with `git apply --reverse visitor_phase2_remediation.patch` "
        "after compatibility review. No visitor migration was created, so there is no database rollback.\n",
        encoding="utf-8",
    )
    (OUT / "apply_patch.ps1").write_text(
        f"param([switch]$Apply)\nif ((git rev-parse HEAD).Trim() -ne '{head}') {{ throw 'Baseline mismatch' }}\n"
        "git apply --check (Join-Path $PSScriptRoot 'visitor_phase2_remediation.patch')\n"
        "if ($LASTEXITCODE -ne 0) { throw 'Patch incompatible' }\n"
        "if ($Apply) { git apply (Join-Path $PSScriptRoot 'visitor_phase2_remediation.patch') }\n",
        encoding="utf-8",
    )
    (OUT / "apply_patch.sh").write_text(
        f"#!/bin/sh\nset -eu\n[ \"$(git rev-parse HEAD)\" = '{head}' ]\n"
        "git apply --check \"$(dirname \"$0\")/visitor_phase2_remediation.patch\"\n"
        "if [ \"${1:-}\" = '--apply' ]; then git apply \"$(dirname \"$0\")/visitor_phase2_remediation.patch\"; fi\n",
        encoding="utf-8",
    )
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(OUT.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(OUT).as_posix())
    with zipfile.ZipFile(ZIP) as bundle:
        assert bundle.testzip() is None
        assert all(name in bundle.namelist() for name in REPORT_NAMES)
    print(ZIP)


if __name__ == "__main__":
    build()
