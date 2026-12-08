"""Build an evidence-limited visitor remediation bundle from the audited Git baseline."""

from __future__ import annotations

import hashlib
import json
import subprocess
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUT = Path(__file__).resolve().parent
SOURCE = Path("app/api/v1/visitors.py")
TEST = Path("tests/test_visitors_security.py")
BASELINE = "86eadde763f26ef9bd6fa53997e4f41ec8c435c7"


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def write(name: str, body: str) -> None:
    (OUT / name).write_text(body.rstrip() + "\n", encoding="utf-8")


def build() -> None:
    assert git("rev-parse", "HEAD").decode().strip() == BASELINE, "Audited HEAD changed"
    original = git("show", f"{BASELINE}:{SOURCE.as_posix()}")
    patch = git("diff", "--", SOURCE.as_posix())
    assert patch, "Visitor source patch is empty"
    (OUT / "visitor_remediation.patch").write_bytes(patch)
    assert git("show", f":{SOURCE.as_posix()}") == original, "Visitor index differs from audited HEAD"
    subprocess.run(["git", "apply", "--check", "--cached", str(OUT / "visitor_remediation.patch")],
                   cwd=ROOT, check=True)
    manifest = {
        "audited_git_head": BASELINE,
        "source_path": SOURCE.as_posix(),
        "source_sha256_at_head": hashlib.sha256(original).hexdigest(),
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "compatibility_check": "git apply --check --cached against index verified equal to exact audited HEAD source: PASS",
        "note": "The package includes only visitor-specific changes; existing attendance changes are excluded.",
    }
    write("source_compatibility_manifest.json", json.dumps(manifest, indent=2))

    labels = {
        1: ("Registration fields incomplete; bounded legacy fields exist", "app/api/v1/visitors.py:65", "PARTIALLY FIXED"),
        2: ("Scheduled registration exists; appointment policy absent", "app/api/v1/visitors.py:255", "PARTIALLY FIXED"),
        3: ("Walk-in actor, branch and timestamp fields absent", "app/models/visitor.py:18", "OPEN"),
        4: ("Check-in exists; row lock added, location authorization absent", "app/api/v1/visitors.py:494", "PARTIALLY FIXED"),
        5: ("Checkout exists; row lock added, duration not exposed", "app/api/v1/visitors.py:550", "PARTIALLY FIXED"),
        6: ("Only four statuses implemented; no complete transition matrix", "app/models/visitor.py:18", "OPEN"),
        7: ("Overbroad phone duplicate rule removed; idempotency absent", "app/api/v1/visitors.py:255", "PARTIALLY FIXED"),
        8: ("Tenant and active host checks added; exit-date policy unverified", "app/api/v1/visitors.py:50", "PARTIALLY FIXED"),
        9: ("Approval operations and policy absent", "app/api/v1/visitors.py:151", "OPEN"),
        10: ("Pass generation and verification absent", "app/api/v1/visitors.py:151", "OPEN"),
        11: ("Filtered paginated list exists; department/location/sort absent", "app/api/v1/visitors.py:156", "PARTIALLY FIXED"),
        12: ("Dashboard statistics endpoint absent", "app/api/v1/visitors.py:151", "OPEN"),
        13: ("Configurable category model/API absent", "app/models/visitor.py:18", "OPEN"),
        14: ("Visitor branch/location not modeled", "app/models/visitor.py:18", "OPEN"),
        15: ("Aware timestamp validation added; office timezone unavailable", "app/api/v1/visitors.py:267", "PARTIALLY FIXED"),
        16: ("Overdue query and alert absent", "app/api/v1/visitors.py:151", "OPEN"),
        17: ("Cancellation now preserves record; expiration absent", "app/api/v1/visitors.py:459", "PARTIALLY FIXED"),
        18: ("Visitor notification integration absent", "app/api/v1/visitors.py:151", "OPEN"),
        19: ("Company predicates exist; two-tenant database test absent", "app/api/v1/visitors.py:156", "PARTIALLY FIXED"),
        20: ("Role/claim permission checks added; DB policy resolution absent", "app/api/v1/visitors.py:26", "PARTIALLY FIXED"),
        21: ("Visitor IDs scoped; host scope added; location scope absent", "app/api/v1/visitors.py:329", "PARTIALLY FIXED"),
        22: ("Identity collection disabled; legacy plaintext storage/retention remain", "app/models/visitor.py:18", "PARTIALLY FIXED"),
        23: ("Schema forbids extra fields; no visitor upload routes", "app/api/v1/visitors.py:63", "PARTIALLY FIXED"),
        24: ("Auth exists; visitor rate limit/replay guard absent", "app/api/v1/visitors.py:255", "OPEN"),
        25: ("Row locks added; concurrent PostgreSQL proof absent", "app/api/v1/visitors.py:394", "PARTIALLY FIXED"),
        26: ("Transactional visitor audit trail absent", "app/models/visitor.py:18", "OPEN"),
        27: ("Base table has FKs/indexes; state constraints absent", "alembic/versions/7489259cd72d_create_visitors_table_and_align_model_.py:28", "OPEN"),
        28: ("Seven canonical routes mapped; required routes missing", "app/api/v1/visitors.py:151", "PARTIALLY FIXED"),
        29: ("Report and export routes absent", "app/api/v1/visitors.py:151", "OPEN"),
        30: ("No 100/1k/10k/100k PostgreSQL benchmark run", "app/api/v1/visitors.py:156", "BLOCKED"),
        31: ("Completed visit was physically deleted", "app/api/v1/visitors.py:459", "PARTIALLY FIXED"),
        32: ("All tenant users could read visitor PII", "app/api/v1/visitors.py:26", "PARTIALLY FIXED"),
        33: ("Date-to filter excluded visits after midnight", "app/api/v1/visitors.py:156", "PARTIALLY FIXED"),
    }
    high = {4, 7, 8, 19, 20, 21, 22, 24, 25, 26, 27, 31, 32}
    critical = {19, 20, 21, 32}
    rows = []
    for number, (cause, location, state) in labels.items():
        severity = "Critical" if number in critical else "High" if number in high else "Medium"
        rows.append(f"| V{number:02d} | {severity} | {cause} | `{location}` | {state} |")
    register = """# Visitor complete issue register

Audited source baseline: `86eadde763f26ef9bd6fa53997e4f41ec8c435c7`. These are issue classifications, not claims of production verification. `PARTIALLY FIXED` means a source change exists but required verification or related capability remains incomplete.

| ID | Severity | Root cause / finding | Affected source | Status |
|---|---|---|---|---|
""" + "\n".join(rows) + """

## Reproduction, change and verification

- V19–V21/V32: Authenticate as an ordinary employee, then change a visitor ID or list all visitors. Previously, only company ID restricted the result. The patch adds actor host scope, action permission checks and a platform-admin deny rule. Run `python -m pytest --noconftest -c NUL tests/test_visitors_security.py -q` and two-tenant PostgreSQL API tests. Only source compilation/import were observed; the latter database tests remain unrun.
- V25: Send simultaneous check-in or checkout requests for one ID. The previous read and write were unlocked. The patch uses `SELECT ... FOR UPDATE`; run real parallel PostgreSQL clients to verify exactly one transition commits. That verification remains open.
- V31: Delete a checked-out visit. Previously the row was removed. The route now cancels scheduled visits and rejects other states, retaining history. Run a PostgreSQL API lifecycle test; unrun.
- V33: Filter `date_to` for a visit later on that date. Previously the upper bound was midnight. The patch uses the next day's exclusive midnight in UTC. Organization timezone support remains open.
- All other items: Reproduce by inspecting the named route/model and attempting the specified operation, then add API and PostgreSQL tests before upgrading status. No unobserved test is counted as passed.

## Remaining limitations

Location, approval, audit, notification, idempotency, pass, report, dashboard, retention and performance capabilities are still incomplete. No migration was written because these models and policies need product decisions before a safe schema migration.
"""
    write("VISITOR_COMPLETE_ISSUE_REGISTER.md", register)
    write("VISITOR_MASTER_AUDIT_REPORT.md", "# Visitor master audit report\n\nOne router, one ORM model and one visitor table migration were found. Seven routes exist: list, create, get, patch, delete, check-in, checkout. See `VISITOR_COMPLETE_ISSUE_REGISTER.md` for V01–V33 evidence. The module is not production ready.\n")
    write("VISITOR_REMEDIATION_REPORT.md", "# Visitor remediation report\n\nChanged `app/api/v1/visitors.py`: actor scope, action permissions, host validation, timezone input validation, cancellation preservation, row locks, bounded search and inclusive date-to filtering. Added focused tests. All are partial until database-backed verification. No unrelated source was changed by this package.\n")
    write("VISITOR_DATABASE_MIGRATION_REPORT.md", "# Visitor database migration report\n\nNo migration was added or run. The existing `7489259cd72d` revision creates the visitor table with primary and foreign keys plus three indexes. It lacks status and timestamp check constraints, compound tenant/host relationships and idempotency storage. Disposable PostgreSQL and Alembic execution are required before release. Do not run the existing downgrade against production: it drops the table.\n")
    write("VISITOR_RBAC_MATRIX.md", "# Visitor RBAC matrix\n\n| Actor | Read/create/update/cancel | Check-in/out |\n|---|---|---|\n| Tenant owner, HR admin | Tenant-wide | Tenant-wide |\n| Employee, manager | Own hosted visits | Denied unless explicit action permission |\n| Reception/security | Explicit `visitors:<action>` claim | Explicit `visitors:<action>` claim |\n| Platform super admin | Denied | Denied |\n| Unknown role | Denied | Denied |\n\nLocation scope and database permission resolution remain open.\n")
    write("VISITOR_SECURITY_AUDIT_REPORT.md", "# Visitor security audit report\n\nThe original API accepted any authenticated tenant user for visitor PII and workflow mutations. The patch denies platform admins, scopes employees to their hosted visits, restricts actions, disables new identity document collection and locks state transitions. Existing identity data remains plaintext and visible to authorized readers. No two-tenant, location or penetration test has run. See the register for V19–V26 and V31–V32.\n")
    endpoints = [("GET", "", "read", "VisitorPage"), ("POST", "", "create", "VisitorResponse"), ("GET", "/{visitor_id}", "read", "VisitorResponse"), ("PATCH", "/{visitor_id}", "update", "VisitorResponse"), ("DELETE", "/{visitor_id}", "cancel", "204 empty"), ("POST", "/{visitor_id}/check-in", "check_in", "VisitorCheckInResponse"), ("POST", "/{visitor_id}/check-out", "check_out", "VisitorResponse")]
    api = "# Visitor API mapping\n\nAll paths below are under the canonical `/visitors` router included by `app/api/v1/router.py`; deployment prefixes depend on app configuration. Bearer JWT and company claim required.\n\n| Method | Route suffix | Action | Request | Response |\n|---|---|---|---|---|\n"
    api += "\n".join(f"| {method} | `{path or '/'}` | `{action}` | {'VisitorCreate' if method == 'POST' and not path else 'VisitorUpdate' if method == 'PATCH' else 'none'} | `{response}` |" for method, path, action, response in endpoints)
    api += "\n\nSuccess: 200 except create 201 and cancel 204. Errors include 401 unauthenticated, 403 forbidden, 404 cross-tenant or missing visitor, 409 invalid transition, 422 invalid request. List has page/limit/status/host/date/search filters. Automated API response tests and OpenAPI snapshot remain open.\n"
    write("VISITOR_API_MAPPING.md", api)
    write("VISITOR_REGRESSION_TEST_RESULTS.md", "# Visitor regression test results\n\n`python -m py_compile app/api/v1/visitors.py`: passed. `python -c \"from app.api.v1.visitors import router; print(len(router.routes))\"`: passed, 7 routes. `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q`: **5 passed in 22.02s** after fixing a UUID error revealed by the first run (4 passed, 1 failed). These are unit tests; they do not establish database or API correctness. Real PostgreSQL integration, two-tenant, concurrency and migration tests: not executed.\n")
    write("VISITOR_PERFORMANCE_BENCHMARK.md", "# Visitor performance benchmark\n\nNo measured results. The required 100, 1,000, 10,000 and 100,000 record tests were not run because no disposable PostgreSQL service was available. Registration, check-in, checkout, history and dashboard latency/query counts are unknown.\n")
    write("VISITOR_FRONTEND_INTEGRATION_HANDOFF.md", "# Visitor frontend integration handoff\n\nCanonical seven route shapes and legacy response models are retained. `DELETE /{visitor_id}` now cancels a scheduled visit and retains its row; other states return 409. Contact must be a bounded phone-like string. `scheduled_at` must carry an offset. Identity document fields are rejected on create/update. Employee reads are limited to own hosted visits. Approval, categories, pass, dashboard and export endpoints are unavailable.\n")
    write("VISITOR_PRODUCTION_RELEASE_CHECKLIST.md", "# Visitor production release checklist\n\n- [ ] Complete V01–V30 applicable capabilities and high/critical fixes.\n- [ ] Resolve permissions from the deployed tenant RBAC policy and test all roles.\n- [ ] Run migrations on disposable PostgreSQL and rehearse rollback.\n- [ ] Pass two-tenant, concurrency, lifecycle, privacy and API contract tests.\n- [ ] Measure all four benchmark sizes and inspect query plans.\n- [ ] Review retention, existing identity data, notification and location policies.\n- [ ] Obtain deployment approval. No deployment was performed.\n")
    write("VISITOR_FINAL_SIGNOFF_REPORT.md", "# Visitor final signoff report\n\n**NO-GO.** Seven existing endpoints were audited and a focused source patch produced. No PostgreSQL integration, concurrency, migration, full regression or benchmark gate has passed. Multiple required capabilities remain open. There is no production signoff and nothing was deployed.\n")
    write("README.md", "# OFC360 visitor remediation bundle\n\nThis is a partial remediation package against the exact audited Git HEAD, not a production-ready release. Read `VISITOR_FINAL_SIGNOFF_REPORT.md` first. The patch covers only the visitor router; the test file is new. No migrations were added.\n\nVerify baseline with `git rev-parse HEAD`, then run `git apply --check visitor_remediation.patch`. Apply using `git apply visitor_remediation.patch`; copy `tests/test_visitors_security.py` into the repository. Run `python -m py_compile app/api/v1/visitors.py` and `python -m pytest --noconftest -p no:cacheprovider tests/test_visitors_security.py -q`. Run real PostgreSQL tests before any deployment.\n\nRollback source with `git apply --reverse visitor_remediation.patch` only after verifying no subsequent changes conflict. Do not delete visitor records or run the existing visitor migration downgrade in production.\n")
    write("apply_patch.ps1", "param([switch]$Apply)\n$ErrorActionPreference = 'Stop'\nif ((git rev-parse HEAD).Trim() -ne '" + BASELINE + "') { throw 'Audited Git baseline mismatch' }\ngit apply --check (Join-Path $PSScriptRoot 'visitor_remediation.patch')\nif ($LASTEXITCODE -ne 0) { throw 'Patch incompatible' }\nif ($Apply) { git apply (Join-Path $PSScriptRoot 'visitor_remediation.patch'); if ($LASTEXITCODE -ne 0) { throw 'Patch apply failed' } }\n")
    write("apply_patch.sh", "#!/usr/bin/env sh\nset -eu\n[ \"$(git rev-parse HEAD)\" = '" + BASELINE + "' ]\ngit apply --check \"$(dirname \"$0\")/visitor_remediation.patch\"\nif [ \"${1:-}\" = '--apply' ]; then git apply \"$(dirname \"$0\")/visitor_remediation.patch\"; fi\n")
    archive = ROOT.parent / "OFC360_VISITOR_COMPLETE_REMEDIATION.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(OUT.iterdir()):
            if path.is_file() and path.name != "build_package.py":
                bundle.write(path, path.name)
        bundle.write(ROOT / SOURCE, SOURCE.as_posix())
        bundle.write(ROOT / TEST, TEST.as_posix())
    print(archive)


if __name__ == "__main__":
    build()
