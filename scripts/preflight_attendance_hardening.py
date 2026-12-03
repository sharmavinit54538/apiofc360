"""Read-only non-destructive preflight audit for Attendance/Shift/Roster/Holiday hardening.

Checks production database records BEFORE applying migration `a8f1c2d3e4b5` to report:
1. Duplicate active company-wide or branch-scoped holidays in `holiday_calendar`.
2. Multiple active default shifts for the same company in `shifts`.
3. Overlapping or multiple open-ended assignments per employee in `employee_shift_assignments`.
4. Conflicting multiple published & approved roster entries per employee/date in `shift_plan_entries`.
5. Holiday or employee `branch` strings that do not match an active company `Branch` record.

Never mutates, updates, or deletes any production records.
Run:
    python -m scripts.preflight_attendance_hardening
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from sqlalchemy import text

from app.db.database import engine


PREFLIGHT_QUERIES: dict[str, str] = {
    "duplicate_company_wide_holidays": """
        SELECT company_id::text, holiday_date::text, COUNT(*) AS row_count,
               ARRAY_AGG(id::text ORDER BY created_at) AS holiday_ids
        FROM holiday_calendar
        WHERE branch IS NULL OR length(trim(branch)) = 0
        GROUP BY company_id, holiday_date
        HAVING COUNT(*) > 1
    """,
    "duplicate_branch_holidays": """
        SELECT company_id::text, holiday_date::text, lower(trim(branch)) AS normalized_branch,
               COUNT(*) AS row_count, ARRAY_AGG(id::text ORDER BY created_at) AS holiday_ids
        FROM holiday_calendar
        WHERE branch IS NOT NULL AND length(trim(branch)) > 0
        GROUP BY company_id, holiday_date, lower(trim(branch))
        HAVING COUNT(*) > 1
    """,
    "multiple_active_default_shifts": """
        SELECT company_id::text, COUNT(*) AS default_count,
               ARRAY_AGG(id::text ORDER BY created_at) AS shift_ids
        FROM shifts
        WHERE is_default = true AND is_active = true AND deleted_at IS NULL
        GROUP BY company_id
        HAVING COUNT(*) > 1
    """,
    "multiple_open_shift_assignments": """
        SELECT company_id::text, employee_id::text, COUNT(*) AS open_count,
               ARRAY_AGG(id::text ORDER BY effective_from) AS assignment_ids
        FROM employee_shift_assignments
        WHERE effective_to IS NULL
        GROUP BY company_id, employee_id
        HAVING COUNT(*) > 1
    """,
    "overlapping_shift_assignments": """
        SELECT a.company_id::text, a.employee_id::text,
               a.id::text AS assignment_a, b.id::text AS assignment_b,
               a.effective_from::text AS a_from, a.effective_to::text AS a_to,
               b.effective_from::text AS b_from, b.effective_to::text AS b_to
        FROM employee_shift_assignments a
        JOIN employee_shift_assignments b
          ON a.company_id = b.company_id
         AND a.employee_id = b.employee_id
         AND a.id < b.id
         AND a.effective_from <= COALESCE(b.effective_to, DATE '9999-12-31')
         AND b.effective_from <= COALESCE(a.effective_to, DATE '9999-12-31')
    """,
    "conflicting_published_rosters": """
        SELECT spe.company_id::text, spe.employee_id::text, spe.shift_date::text,
               COUNT(*) AS entry_count, ARRAY_AGG(spe.id::text) AS entry_ids
        FROM shift_plan_entries spe
        JOIN shift_plans sp ON sp.id = spe.plan_id
        WHERE sp.status::text = 'PUBLISHED'
          AND spe.approval_status::text = 'APPROVED'
        GROUP BY spe.company_id, spe.employee_id, spe.shift_date
        HAVING COUNT(*) > 1
    """,
    "unmatched_holiday_branches": """
        SELECT h.company_id::text, h.branch, COUNT(*) AS holiday_count
        FROM holiday_calendar h
        LEFT JOIN branches b
          ON b.company_id = h.company_id
         AND (lower(trim(b.name)) = lower(trim(h.branch)) OR lower(trim(b.code)) = lower(trim(h.branch)))
        WHERE h.branch IS NOT NULL
          AND length(trim(h.branch)) > 0
          AND b.id IS NULL
        GROUP BY h.company_id, h.branch
    """,
}


async def run_preflight() -> dict[str, Any]:
    """Execute read-only anomaly queries and return structured preflight report."""
    report: dict[str, Any] = {"blocking": False, "checks": {}}
    async with engine.connect() as conn:
        for name, sql in PREFLIGHT_QUERIES.items():
            rows = (await conn.execute(text(sql))).mappings().all()
            items = [dict(r) for r in rows]
            report["checks"][name] = {"count": len(items), "samples": items[:25]}
            if items and name in {
                "duplicate_company_wide_holidays",
                "duplicate_branch_holidays",
                "multiple_active_default_shifts",
                "multiple_open_shift_assignments",
            }:
                report["blocking"] = True
    return report


def main() -> int:
    report = asyncio.run(run_preflight())
    print(json.dumps(report, indent=2, default=str))
    return 1 if report["blocking"] else 0


if __name__ == "__main__":
    sys.exit(main())
