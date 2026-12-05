"""Enterprise Geofence Validation Service for Face Attendance.

Performs:
- Authoritative office location resolution from database (OfficeLocation & Company tables)
- Geodesic Haversine distance calculations (in meters)
- GPS accuracy verification and spoofing / low-accuracy rejection
- Backend enforcement: never trusts client-supplied inside/outside assertions
- Company-specific geofencing policies (office, remote, field-work, exceptions)
"""

from __future__ import annotations

import logging
import math
import uuid
from typing import Any, Dict, Optional, Tuple, Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.office_location import OfficeLocation
from app.models.company import Company
from app.models.employee import Employee

logger = logging.getLogger(__name__)

# Earth radius in meters
EARTH_RADIUS_METERS = 6371000.0

# Maximum allowed GPS horizontal accuracy uncertainty in meters
MAX_PERMISSIBLE_GPS_ACCURACY_METERS = 500.0

# Geofence policy modes
GeofenceMode = Literal["strict", "flexible", "disabled", "remote_allowed"]


def haversine_distance_meters(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    """Calculates great-circle distance between two GPS coordinates using the Haversine formula."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(EARTH_RADIUS_METERS * c, 2)


def _coerce_finite_float(value: Any, *, field_name: str = "value") -> Optional[float]:
    """Strictly parse a numeric value and verify finiteness (rejects bool, NaN, Inf, non-numeric strings)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric, not boolean.")
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field_name} cannot be empty.")
        num = float(text)
    else:
        raise TypeError(f"{field_name} must be a valid number.")
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be a finite number.")
    return num


def _sanitize_accuracy_for_json(value: Any) -> Optional[float]:
    """Return a JSON-safe finite float for accuracy or None when invalid/non-finite."""
    try:
        num = _coerce_finite_float(value, field_name="accuracy")
    except (ValueError, TypeError, OverflowError):
        return None
    return num


class GeofenceService:
    """Handles location resolution, distance calculation, and geofence boundary checks."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_assigned_office(
        self, employee: Employee, company_id: uuid.UUID
    ) -> Optional[Dict[str, Any]]:
        """Resolves the authorized office location for an employee from the database.
        
        Checks:
        1. Specific OfficeLocation matching employee's branch or work_location
        2. Any active OfficeLocation for the company
        3. Fallback to Company office_latitude / office_longitude columns
        """
        # 1. Match branch or work location in office_locations
        branch_name = getattr(employee, "branch", None)
        work_loc = getattr(employee, "work_location", None)

        if branch_name or work_loc:
            filters = []
            if branch_name:
                filters.append(OfficeLocation.branch.ilike(branch_name.strip()))
                filters.append(OfficeLocation.name.ilike(branch_name.strip()))
            if work_loc:
                filters.append(OfficeLocation.name.ilike(work_loc.strip()))
                filters.append(OfficeLocation.branch.ilike(work_loc.strip()))

            stmt = select(OfficeLocation).where(
                and_(
                    OfficeLocation.company_id == company_id,
                    OfficeLocation.is_active == True,
                    or_(*filters),
                )
            )
            res = await self.db.execute(stmt)
            matched = res.scalars().first()
            if matched:
                return {
                    "office_id": matched.id,
                    "office_name": matched.name,
                    "latitude": matched.latitude,
                    "longitude": matched.longitude,
                    "radius_meters": matched.radius_meters or 200.0,
                    "source": "office_locations_branch",
                }

        # 2. General active office location for company
        gen_stmt = select(OfficeLocation).where(
            and_(
                OfficeLocation.company_id == company_id,
                OfficeLocation.is_active == True,
            )
        )
        gen_res = await self.db.execute(gen_stmt)
        gen_office = gen_res.scalars().first()
        if gen_office:
            return {
                "office_id": gen_office.id,
                "office_name": gen_office.name,
                "latitude": gen_office.latitude,
                "longitude": gen_office.longitude,
                "radius_meters": gen_office.radius_meters or 200.0,
                "source": "office_locations_default",
            }

        # 3. Fallback to Company level geofence fields
        company = await self.db.get(Company, company_id)
        if (
            company
            and company.office_latitude is not None
            and company.office_longitude is not None
        ):
            return {
                "office_id": None,
                "office_name": f"{company.name} Headquarters",
                "latitude": company.office_latitude,
                "longitude": company.office_longitude,
                "radius_meters": company.geofence_radius_meters or 200.0,
                "source": "company_settings",
            }

        return None

    async def _get_company_geofence_policy(self, company: Company) -> Dict[str, Any]:
        """Get company geofence policy from hr_settings or company_profile JSON fields."""
        policy: Dict[str, Any] = {}
        hr = company.hr_settings if isinstance(company.hr_settings, dict) else {}
        profile = company.company_profile if isinstance(company.company_profile, dict) else {}
        hr_cfg = hr.get("hr_config") if isinstance(hr.get("hr_config"), dict) else {}

        # Merge from lowest to highest precedence (attendance/geofence sections across profile & hr_settings)
        for src in (
            profile.get("attendance"),
            profile.get("geofence"),
            hr_cfg.get("attendance"),
            hr_cfg.get("geofence"),
            hr.get("attendance"),
            hr.get("geofence"),
        ):
            if isinstance(src, dict):
                policy.update(src)

        if policy.get("geofence_enabled") is False or policy.get("enabled") is False:
            raw_mode = "disabled"
        else:
            raw_mode = policy.get("mode") or policy.get("geofence_mode") or hr.get("geofence_mode") or "flexible"
        mode = str(raw_mode or "flexible").strip().lower()
        if mode not in ("strict", "flexible", "disabled", "remote_allowed"):
            mode = "flexible"

        return {
            "mode": mode,
            "require_geofence_for_office": policy.get("require_geofence_for_office", True),
            "require_gps_accuracy": bool(policy.get("require_gps_accuracy", policy.get("require_accuracy", False))),
            "allow_remote_work": bool(policy.get("allow_remote_work", False)),
            "allow_field_work": bool(policy.get("allow_field_work", False)),
            "authorized_exceptions": policy.get("authorized_exceptions", []) or [],
            "max_distance_meters": policy.get("max_distance_meters", None),
        }

    async def _has_approved_wfh_roster_entry(self, employee: Employee, company_id: uuid.UUID) -> bool:
        """Check whether an active published & approved ShiftPlanEntry grants WFH/remote for today."""
        try:
            from app.models.shift_plan import EntryApprovalStatus, ShiftPlan, ShiftPlanEntry, ShiftPlanStatus, ShiftType
            from app.attendance.utils.timezone import company_today, get_company_tz

            tz = await get_company_tz(self.db, str(company_id))
            today = company_today(tz)
            stmt = (
                select(ShiftPlanEntry)
                .join(ShiftPlan, ShiftPlanEntry.plan_id == ShiftPlan.id)
                .where(
                    and_(
                        ShiftPlan.company_id == company_id,
                        ShiftPlan.status == ShiftPlanStatus.PUBLISHED,
                        ShiftPlanEntry.employee_id == employee.id,
                        ShiftPlanEntry.shift_date == today,
                        ShiftPlanEntry.approval_status == EntryApprovalStatus.APPROVED,
                    )
                )
            )
            entry = (await self.db.execute(stmt)).scalars().first()
            if not entry:
                return False
            if getattr(entry, "shift_type", None) == ShiftType.WFH:
                return True
            loc = str(getattr(entry, "work_location", None) or "").strip().lower()
            return loc in ("remote", "wfh", "work_from_home", "work from home")
        except Exception:
            return False

    async def verify_geofence(
        self,
        employee: Employee,
        company_id: uuid.UUID,
        latitude: Optional[float],
        longitude: Optional[float],
        accuracy: Optional[float] = None,
        work_mode: Optional[str] = None,  # "office", "remote", "field"
    ) -> Dict[str, Any]:
        """Independently verifies whether the employee's coordinates are inside the authorized geofence.

        Execution order:
        1. Resolve authenticated employee and company (fail closed if settings cannot be loaded).
        2. Resolve organization geofence policy.
        3. Handle disabled mode before GPS coordinate/accuracy validation.
        4. Resolve authorized exceptions & DB-backed remote/field work-mode arrangements.
        5. Validate required coordinates & finite numeric accuracy.
        6. Calculate Haversine distance and enforce strict vs flexible geofence rules.
        """
        safe_accuracy = _sanitize_accuracy_for_json(accuracy)

        # 1. Resolve authenticated employee and company (never silently disable geofencing if company cannot be loaded)
        if not employee or getattr(employee, "company_id", None) != company_id:
            return {
                "inside_geofence": False,
                "distance": None,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "TENANT_MISMATCH",
                "office_name": "Unauthorized",
                "message": "Employee does not belong to the authenticated organization.",
                "geofence_required": True,
            }

        company = await self.db.get(Company, company_id)
        if not company:
            logger.error("Geofence verification failed closed: company %s settings could not be loaded.", company_id)
            return {
                "inside_geofence": False,
                "distance": None,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "GEOFENCE_SETTINGS_UNAVAILABLE",
                "office_name": "Unavailable",
                "message": "Organization geofence settings could not be loaded.",
                "geofence_required": True,
            }

        # 2. Resolve organization geofence policy
        policy = await self._get_company_geofence_policy(company)
        mode = policy["mode"]

        # 3. Handle disabled mode BEFORE coordinate/accuracy validation
        if mode == "disabled":
            return {
                "inside_geofence": True,
                "distance": 0.0,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "GEOFENCE_DISABLED",
                "office_name": "Geofencing Disabled",
                "message": "Geofencing is disabled for this organization.",
                "geofence_required": False,
            }

        # 4. Validate requested work_mode and resolve authorized exceptions from DB
        requested_work_mode: Optional[str] = None
        if work_mode is not None:
            if not isinstance(work_mode, str) or not work_mode.strip():
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": safe_accuracy,
                    "status": "INVALID_WORK_MODE",
                    "office_name": "Unknown",
                    "message": "Invalid work_mode supplied.",
                    "geofence_required": True,
                }
            requested_work_mode = work_mode.strip().lower()
            if requested_work_mode not in ("office", "remote", "field"):
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": safe_accuracy,
                    "status": "INVALID_WORK_MODE",
                    "office_name": "Unknown",
                    "message": f"Unsupported work_mode '{requested_work_mode}'.",
                    "geofence_required": True,
                }

        # Check explicit authorized exceptions list
        employee_id_str = str(employee.id)
        authorized_exceptions = {str(x) for x in policy.get("authorized_exceptions", [])}
        if employee_id_str in authorized_exceptions:
            return {
                "inside_geofence": True,
                "distance": 0.0,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "AUTHORIZED_EXCEPTION",
                "office_name": "Exception Granted",
                "message": "Employee has authorized geofence exception.",
                "geofence_required": False,
            }

        # Resolve employee's authoritative work-mode arrangement from trusted DB records
        db_work_mode = str(getattr(employee, "work_mode", None) or "").strip().lower()
        role_meta = getattr(employee, "role_metadata", None)
        meta_dict = role_meta if isinstance(role_meta, dict) else {}
        approved_meta_mode = str(meta_dict.get("approved_work_mode") or "").strip().lower()
        has_wfh_roster = await self._has_approved_wfh_roster_entry(employee, company_id)

        employee_remote_eligible = (
            db_work_mode in ("remote", "wfh", "work_from_home")
            or meta_dict.get("remote_work_approved") is True
            or approved_meta_mode == "remote"
            or has_wfh_roster
        )
        employee_field_eligible = (
            db_work_mode in ("field", "field_work", "on_field")
            or meta_dict.get("field_work_approved") is True
            or approved_meta_mode == "field"
        )

        remote_authorized = (
            policy.get("allow_remote_work") is True
            and employee_remote_eligible
        )
        field_authorized = (
            policy.get("allow_field_work") is True
            and employee_field_eligible
        )

        if requested_work_mode == "remote":
            if not (remote_authorized and mode in ("flexible", "remote_allowed")):
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": safe_accuracy,
                    "status": "UNAUTHORIZED_REMOTE_WORK",
                    "office_name": "Remote Work Unauthorized",
                    "message": "Remote work attendance is not authorized for your employee profile or organization policy.",
                    "geofence_required": True,
                }
            resolved_work_mode = "remote"
        elif requested_work_mode == "field":
            if not (field_authorized and mode in ("flexible", "remote_allowed")):
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": safe_accuracy,
                    "status": "UNAUTHORIZED_FIELD_WORK",
                    "office_name": "Field Work Unauthorized",
                    "message": "Field-work geofence exception is not authorized for your employee profile or organization policy.",
                    "geofence_required": True,
                }
            resolved_work_mode = "field"
        elif requested_work_mode == "office":
            resolved_work_mode = "office"
        else:
            if remote_authorized and mode in ("flexible", "remote_allowed"):
                resolved_work_mode = "remote"
            elif field_authorized and mode in ("flexible", "remote_allowed"):
                resolved_work_mode = "field"
            else:
                resolved_work_mode = "office"

        if (
            resolved_work_mode == "remote"
            and remote_authorized
            and mode in ("flexible", "remote_allowed")
        ):
            return {
                "inside_geofence": True,
                "distance": 0.0,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "REMOTE_WORK_ALLOWED",
                "office_name": "Remote Work",
                "message": "Authorized remote work arrangement - geofence not required.",
                "geofence_required": False,
            }

        if (
            resolved_work_mode == "field"
            and field_authorized
            and mode in ("flexible", "remote_allowed")
        ):
            return {
                "inside_geofence": True,
                "distance": 0.0,
                "allowed_radius": 0.0,
                "accuracy": safe_accuracy,
                "status": "FIELD_WORK_ALLOWED",
                "office_name": "Field Work",
                "message": "Authorized field work arrangement - geofence not required.",
                "geofence_required": False,
            }

        # 5. Validate required coordinates & finite accuracy (preserving valid 0.0 lat/lng)
        if latitude is None or longitude is None:
            return {
                "inside_geofence": False,
                "distance": None,
                "allowed_radius": 200.0,
                "accuracy": safe_accuracy,
                "status": "LOCATION_MISSING",
                "office_name": "Unknown",
                "message": "GPS coordinates are missing.",
                "geofence_required": True,
            }

        try:
            lat_val = _coerce_finite_float(latitude, field_name="latitude")
            lng_val = _coerce_finite_float(longitude, field_name="longitude")
        except (ValueError, TypeError, OverflowError):
            return {
                "inside_geofence": False,
                "distance": None,
                "allowed_radius": 200.0,
                "accuracy": safe_accuracy,
                "status": "INVALID_COORDINATES",
                "office_name": "Unknown",
                "message": "GPS coordinates are invalid.",
                "geofence_required": True,
            }

        if (
            lat_val is None
            or lng_val is None
            or not math.isfinite(lat_val)
            or not math.isfinite(lng_val)
            or not (-90.0 <= lat_val <= 90.0)
            or not (-180.0 <= lng_val <= 180.0)
        ):
            return {
                "inside_geofence": False,
                "distance": None,
                "allowed_radius": 200.0,
                "accuracy": safe_accuracy,
                "status": "INVALID_COORDINATES",
                "office_name": "Unknown",
                "message": "GPS coordinates are invalid.",
                "geofence_required": True,
            }

        # Validate GPS accuracy (reject missing under strict accuracy policy, non-finite, negative, invalid types, > threshold)
        acc_val: Optional[float] = None
        if accuracy is None:
            if policy.get("require_gps_accuracy"):
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": None,
                    "status": "ACCURACY_LOW",
                    "office_name": "Unknown",
                    "message": "GPS accuracy is required under the configured location policy.",
                    "geofence_required": True,
                }
        else:
            try:
                acc_val = _coerce_finite_float(accuracy, field_name="accuracy")
            except (ValueError, TypeError, OverflowError):
                logger.warning("Invalid non-numeric or non-finite GPS accuracy reported.")
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": None,
                    "status": "ACCURACY_LOW",
                    "office_name": "Unknown",
                    "message": "GPS accuracy value is invalid.",
                    "geofence_required": True,
                }

            if (
                acc_val is None
                or not math.isfinite(acc_val)
                or acc_val < 0
                or acc_val > MAX_PERMISSIBLE_GPS_ACCURACY_METERS
            ):
                logger.warning("Suspicious GPS accuracy reported: %s meters", acc_val)
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 200.0,
                    "accuracy": safe_accuracy,
                    "status": "ACCURACY_LOW",
                    "office_name": "Unknown",
                    "message": (
                        f"GPS accuracy invalid or too low ({acc_val:.0f}m). "
                        f"Must be between 0m and {MAX_PERMISSIBLE_GPS_ACCURACY_METERS:.0f}m."
                        if acc_val is not None and math.isfinite(acc_val)
                        else f"GPS accuracy must be a valid finite number between 0m and {MAX_PERMISSIBLE_GPS_ACCURACY_METERS:.0f}m."
                    ),
                    "geofence_required": True,
                }

        # 6. Calculate distance and enforce strict vs flexible boundary policy
        if (
            mode == "strict"
            or requested_work_mode == "office"
            or (resolved_work_mode == "office" and mode == "remote_allowed")
        ):
            # Must have geofence configured when strict or non-exempt office in remote_allowed mode
            office = await self.get_assigned_office(employee, company_id)
            if not office:
                logger.warning("Mandatory geofence mode (%s) but no geofence configured for company %s", mode, company_id)
                return {
                    "inside_geofence": False,
                    "distance": None,
                    "allowed_radius": 0.0,
                    "accuracy": acc_val,
                    "status": "GEOFENCE_REQUIRED_NOT_CONFIGURED",
                    "office_name": "Not Configured",
                    "message": "Strict geofence mode requires office location configuration. Contact administrator.",
                    "geofence_required": True,
                }

            office_lat = office["latitude"]
            office_lon = office["longitude"]
            allowed_radius = office["radius_meters"]
            office_name = office["office_name"]

            if policy.get("max_distance_meters") is not None:
                allowed_radius = min(allowed_radius, policy["max_distance_meters"])

            distance = haversine_distance_meters(lat_val, lng_val, office_lat, office_lon)
            inside = distance <= allowed_radius

            status_code = "INSIDE_GEOFENCE" if inside else "OUTSIDE_GEOFENCE"
            msg = (
                f"Inside designated office zone ({office_name})."
                if inside
                else f"Outside designated office zone ({office_name}). Distance: {distance:.0f}m (Allowed: {allowed_radius:.0f}m)."
            )

            return {
                "inside_geofence": inside,
                "distance": distance,
                "allowed_radius": allowed_radius,
                "accuracy": acc_val,
                "status": status_code,
                "office_name": office_name,
                "message": msg,
                "geofence_required": True,
            }

        # Flexible mode with geofence configured - verify distance and flag warning
        office = await self.get_assigned_office(employee, company_id)
        if office:
            office_lat = office["latitude"]
            office_lon = office["longitude"]
            allowed_radius = office["radius_meters"]
            office_name = office["office_name"]

            if policy.get("max_distance_meters") is not None:
                allowed_radius = min(allowed_radius, policy["max_distance_meters"])

            distance = haversine_distance_meters(lat_val, lng_val, office_lat, office_lon)
            inside = distance <= allowed_radius

            status_code = "INSIDE_GEOFENCE" if inside else "OUTSIDE_GEOFENCE_FLEXIBLE"
            msg = (
                f"Inside designated office zone ({office_name})."
                if inside
                else f"Outside designated office zone ({office_name}). Distance: {distance:.0f}m (Allowed: {allowed_radius:.0f}m). Flexible mode: punch allowed but flagged."
            )

            return {
                "inside_geofence": True,
                "distance": distance,
                "allowed_radius": allowed_radius,
                "accuracy": acc_val,
                "status": status_code,
                "office_name": office_name,
                "message": msg,
                "geofence_required": True,
                "flexible_mode_warning": not inside,
            }

        # Flexible mode without geofence configured - allow with finite coordinates
        logger.info("Flexible geofence mode: no geofence configured for company %s, allowing punch", company_id)
        return {
            "inside_geofence": True,
            "distance": 0.0,
            "allowed_radius": 200.0,
            "accuracy": acc_val,
            "status": "NO_GEOFENCE_CONFIGURED_FLEXIBLE",
            "office_name": "Unrestricted (Flexible Mode)",
            "message": "No geofence policy configured. Punch allowed in flexible mode.",
            "geofence_required": False,
        }
