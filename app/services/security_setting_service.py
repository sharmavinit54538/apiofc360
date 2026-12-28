"""Service layer for Enterprise Payroll Security Management System."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import uuid

from fastapi import HTTPException
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.permissions import (
    ALL_PAYROLL_PERMISSIONS,
    ROLE_DEFAULT_PAYROLL_PERMISSIONS,
)
from app.models.security_setting import (
    SecurityRole,
    SecurityPermission,
    RolePermission,
    SecurityPolicy,
    UserSession,
    IPWhitelist,
    SecurityAuditLog,
    SecurityAlert,
)


def _payroll_action_name(code: str) -> str:
    """Derive action label (e.g. APPROVE, PAYMENT_RECONCILE) from a payroll permission code."""
    return code.removeprefix("payroll.").replace(".", "_").replace(":", "_").upper()


def _default_payroll_perms_for_role_code(role_code: str) -> list[str]:
    """Return canonical payroll permissions from ROLE_DEFAULT_PAYROLL_PERMISSIONS."""
    norm = str(role_code or "").strip().lower().replace("-", "_").replace(" ", "_")
    return sorted(ROLE_DEFAULT_PAYROLL_PERMISSIONS.get(norm, frozenset()))


def _require_company_id(company_id: Optional[uuid.UUID]) -> uuid.UUID:
    """Enforce mandatory non-null UUID company tenant scope."""
    if company_id is None:
        raise HTTPException(status_code=403, detail="Company tenant scope is required.")
    if isinstance(company_id, uuid.UUID):
        return company_id
    try:
        return uuid.UUID(str(company_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=403, detail="Invalid company tenant scope.") from exc


def _serialize_policy(policy: SecurityPolicy) -> Dict[str, Any]:
    return {
        "id": str(policy.id),
        "company_id": str(policy.company_id) if policy.company_id else None,
        "session_timeout_minutes": policy.session_timeout_minutes,
        "idle_timeout_minutes": policy.idle_timeout_minutes,
        "max_concurrent_sessions": policy.max_concurrent_sessions,
        "min_password_length": policy.min_password_length,
        "require_uppercase": policy.require_uppercase,
        "require_lowercase": policy.require_lowercase,
        "require_numbers": policy.require_numbers,
        "require_special_chars": policy.require_special_chars,
        "mfa_enabled": policy.mfa_enabled,
        "aes_256_encryption_enabled": policy.aes_256_encryption_enabled,
        "mask_salary_non_payroll": policy.mask_salary_non_payroll,
    }


class SecuritySettingService:
    @staticmethod
    async def list_roles(db: AsyncSession, company_id: Optional[uuid.UUID] = None) -> List[Dict[str, Any]]:
        """Fetch all RBAC security roles with permission mappings for a company."""
        tenant_id = _require_company_id(company_id)
        stmt = select(SecurityRole).where(
            SecurityRole.company_id == tenant_id
        ).order_by(SecurityRole.created_at.asc())
        res = await db.execute(stmt)
        roles = res.scalars().all()

        if not roles:
            # Seed Default Enterprise Roles for this company
            default_roles = [
                ("Super Admin", "SUPER_ADMIN", "Full unrestricted enterprise access to all modules and system settings", True),
                ("HR Admin", "HR_ADMIN", "Complete management of employees, leaves, attendance, and HR policies", True),
                ("Manager", "MANAGER", "Team management, leave approvals, attendance tracking, and performance reviews", True),
                ("Employee", "EMPLOYEE", "Self-service access to view personal payslips, tax sheets, and leave requests", True),
                ("Executive", "EXECUTIVE", "Executive dashboard access, financial overview, and high-level approval sign-offs", True),
                ("IT Admin", "IT_ADMIN", "System configuration, user accounts, and technical administration", True),
            ]

            for r_name, r_code, r_desc, is_sys in default_roles:
                r_obj = SecurityRole(
                    role_name=r_name,
                    role_code=r_code,
                    description=r_desc,
                    is_system_role=is_sys,
                    is_active=True,
                    company_id=tenant_id,
                )
                db.add(r_obj)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()

            res = await db.execute(stmt)
            roles = res.scalars().all()

            # Seed canonical payroll role_permissions for newly provisioned tenant roles.
            perm_res = await db.execute(
                select(SecurityPermission).where(
                    SecurityPermission.permission_code.in_(ALL_PAYROLL_PERMISSIONS)
                )
            )
            perm_by_code = {p.permission_code: p for p in perm_res.scalars().all()}
            for code in ALL_PAYROLL_PERMISSIONS:
                if code not in perm_by_code:
                    perm = SecurityPermission(
                        module_name="PAYROLL",
                        action_name=_payroll_action_name(code),
                        permission_code=code,
                        description=f"Payroll permission: {code}",
                    )
                    db.add(perm)
                    perm_by_code[code] = perm
            try:
                await db.flush()
                role_ids = [r.id for r in roles]
                existing_pairs = set(
                    (
                        await db.execute(
                            select(RolePermission.role_id, RolePermission.permission_id).where(
                                RolePermission.role_id.in_(role_ids)
                            )
                        )
                    ).all()
                ) if role_ids else set()
                for r in roles:
                    for code in _default_payroll_perms_for_role_code(r.role_code):
                        perm = perm_by_code.get(code)
                        if perm is not None and (r.id, perm.id) not in existing_pairs:
                            db.add(RolePermission(role_id=r.id, permission_id=perm.id))
                            existing_pairs.add((r.id, perm.id))
                await db.commit()
            except IntegrityError:
                await db.rollback()

        role_ids = [r.id for r in roles]
        perms_by_role: Dict[uuid.UUID, List[str]] = {}
        if role_ids:
            rp_rows = (
                await db.execute(
                    select(RolePermission.role_id, SecurityPermission.permission_code)
                    .join(SecurityPermission, SecurityPermission.id == RolePermission.permission_id)
                    .where(RolePermission.role_id.in_(role_ids))
                )
            ).all()
            for role_id, perm_code in rp_rows:
                perms_by_role.setdefault(role_id, []).append(perm_code)

        return [
            {
                "id": str(r.id),
                "role_name": r.role_name,
                "role_code": r.role_code,
                "description": r.description or "",
                "is_system_role": r.is_system_role,
                "is_active": r.is_active,
                "permissions": (
                    sorted(set(perms_by_role[r.id]))
                    if r.id in perms_by_role
                    else _default_payroll_perms_for_role_code(r.role_code)
                ),
            }
            for r in roles
        ]

    @staticmethod
    async def get_security_policy(db: AsyncSession, company_id: Optional[uuid.UUID] = None) -> Dict[str, Any]:
        """Fetch enterprise security policy configuration for a company."""
        tenant_id = _require_company_id(company_id)
        stmt = select(SecurityPolicy).where(SecurityPolicy.company_id == tenant_id)
        res = await db.execute(stmt)
        policy = res.scalars().first()

        if not policy:
            policy = SecurityPolicy(
                company_id=tenant_id,
                session_timeout_minutes=30,
                idle_timeout_minutes=15,
                max_concurrent_sessions=3,
                min_password_length=12,
                require_uppercase=True,
                require_lowercase=True,
                require_numbers=True,
                require_special_chars=True,
                mfa_enabled=True,
                aes_256_encryption_enabled=True,
                mask_salary_non_payroll=True,
            )
            db.add(policy)
            try:
                await db.commit()
                await db.refresh(policy)
            except IntegrityError:
                await db.rollback()
                res = await db.execute(stmt)
                policy = res.scalars().first()

        return _serialize_policy(policy)

    @staticmethod
    async def update_security_policy(
        db: AsyncSession,
        company_id: Optional[uuid.UUID],
        payload: Dict[str, Any],
        actor_email: str,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update enterprise security policy configuration for a company."""
        tenant_id = _require_company_id(company_id)
        stmt = select(SecurityPolicy).where(SecurityPolicy.company_id == tenant_id)
        res = await db.execute(stmt)
        policy = res.scalars().first()

        if not policy:
            policy = SecurityPolicy(company_id=tenant_id)
            db.add(policy)

        for key, val in payload.items():
            if hasattr(policy, key) and val is not None:
                setattr(policy, key, val)

        policy.updated_at = datetime.now(timezone.utc)

        # Add Tenant-Scoped Audit Entry
        audit = SecurityAuditLog(
            company_id=tenant_id,
            action="SECURITY_POLICY_UPDATE",
            actor=actor_email or "System Admin",
            details="Updated security and password policy configuration",
            ip_address=(ip_address or "unknown")[:50],
            browser=(browser or "Dashboard Web")[:255],
        )
        db.add(audit)

        await db.commit()
        await db.refresh(policy)
        return _serialize_policy(policy)

    @staticmethod
    async def list_active_sessions(db: AsyncSession, company_id: Optional[uuid.UUID], user_id=None):
        tenant_id = _require_company_id(company_id)
        from app.services.security_sessions import list_sessions
        return await list_sessions(db, tenant_id, user_id)

    @staticmethod
    async def revoke_session(
        db: AsyncSession,
        session_id: uuid.UUID,
        actor_email: str,
        company_id: Optional[uuid.UUID] = None,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
    ):
        tenant_id = _require_company_id(company_id)
        from app.services.security_sessions import revoke_sessions
        count = await revoke_sessions(db, tenant_id, session_id)
        if count:
            db.add(
                SecurityAuditLog(
                    company_id=tenant_id,
                    action="SESSION_REVOKED",
                    actor=actor_email or "System Admin",
                    details=f"Revoked active user session {session_id}",
                    ip_address=(ip_address or "unknown")[:50],
                    browser=(browser or "Dashboard Web")[:255],
                )
            )
        await db.commit()
        return bool(count)

    @staticmethod
    async def logout_all_sessions(
        db: AsyncSession,
        actor_email: str,
        company_id: Optional[uuid.UUID] = None,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
    ):
        tenant_id = _require_company_id(company_id)
        from app.services.security_sessions import revoke_sessions
        count = await revoke_sessions(db, tenant_id)
        if count:
            db.add(
                SecurityAuditLog(
                    company_id=tenant_id,
                    action="FORCE_LOGOUT_ALL",
                    actor=actor_email or "System Admin",
                    details=f"Force logged out {count} active user session(s)",
                    ip_address=(ip_address or "unknown")[:50],
                    browser=(browser or "Dashboard Web")[:255],
                )
            )
        await db.commit()
        return count

    @staticmethod
    async def list_ip_whitelist(db: AsyncSession, company_id: Optional[uuid.UUID] = None) -> List[Dict[str, Any]]:
        """Fetch list of whitelisted corporate IP ranges for a company."""
        tenant_id = _require_company_id(company_id)
        stmt = select(IPWhitelist).where(
            IPWhitelist.company_id == tenant_id
        ).order_by(IPWhitelist.created_at.desc())
        res = await db.execute(stmt)
        items = res.scalars().all()

        return [
            {
                "id": str(i.id),
                "ip_address_or_range": i.ip_address_or_range,
                "description": i.description or "",
                "created_by": i.created_by or "System Admin",
                "created_at": i.created_at.isoformat() if i.created_at else "",
            }
            for i in items
        ]

    @staticmethod
    async def add_ip_whitelist(
        db: AsyncSession,
        company_id: Optional[uuid.UUID],
        ip: str,
        desc: str,
        actor_email: str,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add new whitelisted IP range for a company."""
        tenant_id = _require_company_id(company_id)
        item = IPWhitelist(
            company_id=tenant_id,
            ip_address_or_range=ip,
            description=desc,
            created_by=actor_email or "System Admin",
        )
        db.add(item)

        audit = SecurityAuditLog(
            company_id=tenant_id,
            action="IP_WHITELIST_ADD",
            actor=actor_email or "System Admin",
            details=f"Whitelisted IP address/range: {ip}",
            ip_address=(ip_address or "unknown")[:50],
            browser=(browser or "Dashboard Web")[:255],
        )
        db.add(audit)

        await db.commit()
        await db.refresh(item)
        return {
            "id": str(item.id),
            "ip_address_or_range": item.ip_address_or_range,
            "description": item.description or "",
            "created_by": item.created_by or "System Admin",
            "created_at": item.created_at.isoformat() if item.created_at else "",
        }

    @staticmethod
    async def delete_ip_whitelist(
        db: AsyncSession,
        company_id: Optional[uuid.UUID],
        ip_id: uuid.UUID,
        actor_email: str,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None,
    ) -> bool:
        """Remove IP whitelist entry for a company."""
        tenant_id = _require_company_id(company_id)
        stmt = select(IPWhitelist).where(
            IPWhitelist.id == ip_id,
            IPWhitelist.company_id == tenant_id,
        )
        res = await db.execute(stmt)
        item = res.scalars().first()

        if not item:
            return False

        await db.delete(item)
        audit = SecurityAuditLog(
            company_id=tenant_id,
            action="IP_WHITELIST_REMOVE",
            actor=actor_email or "System Admin",
            details=f"Removed whitelisted IP range: {item.ip_address_or_range}",
            ip_address=(ip_address or "unknown")[:50],
            browser=(browser or "Dashboard Web")[:255],
        )
        db.add(audit)

        await db.commit()
        return True

    @staticmethod
    async def list_audit_logs(
        db: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fetch security audit trail logs for a company."""
        tenant_id = _require_company_id(company_id)
        safe_limit = max(1, min(int(limit or 50), 200))
        safe_offset = max(0, int(offset or 0))
        stmt = (
            select(SecurityAuditLog)
            .where(SecurityAuditLog.company_id == tenant_id)
            .order_by(SecurityAuditLog.created_at.desc())
            .offset(safe_offset)
            .limit(safe_limit)
        )
        res = await db.execute(stmt)
        logs = res.scalars().all()

        return [
            {
                "id": str(l.id),
                "company_id": str(l.company_id) if l.company_id else None,
                "action": l.action,
                "actor": l.actor,
                "details": l.details,
                "ip_address": l.ip_address or "unknown",
                "browser": l.browser or "Dashboard Web",
                "timestamp": l.created_at.isoformat() if l.created_at else "",
            }
            for l in logs
        ]
