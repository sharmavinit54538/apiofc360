"""Shift Plans API v2 (/api/v2/shifts/plans) — delegates to canonical RosterService handlers."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from app.attendance.routers.rosters import (
    archive_roster_plan,
    create_roster_plan,
    get_roster_plan,
    list_roster_plans,
    publish_roster_plan,
    require_plan_archive,
    require_plan_create,
    require_plan_publish,
    require_plan_read,
)

router = APIRouter(prefix="/shifts/plans", tags=["Shift Plans v2"])

router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List shift plans",
    dependencies=[Depends(require_plan_read)],
)(list_roster_plans)

router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a new DRAFT shift plan",
    dependencies=[Depends(require_plan_create)],
)(create_roster_plan)

router.get(
    "/{plan_id}",
    status_code=status.HTTP_200_OK,
    summary="Get shift plan details",
    dependencies=[Depends(require_plan_read)],
)(get_roster_plan)

router.post(
    "/{plan_id}/publish",
    status_code=status.HTTP_200_OK,
    summary="Publish a DRAFT shift plan",
    dependencies=[Depends(require_plan_publish)],
)(publish_roster_plan)

router.post(
    "/{plan_id}/archive",
    status_code=status.HTTP_200_OK,
    summary="Archive a shift plan",
    dependencies=[Depends(require_plan_archive)],
)(archive_roster_plan)
