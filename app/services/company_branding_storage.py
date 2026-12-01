"""Tenant scoped company branding storage; never fetch remote asset URLs."""
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def upload_root() -> Path:
    configured = Path(settings.UPLOAD_DIR)
    return (configured if configured.is_absolute() else PROJECT_ROOT / configured).resolve()


def branding_file(reference: str | None, kind: str) -> Path | None:
    if not reference or kind not in {"logo", "stamp"}:
        return None
    path = urlsplit(reference).path
    if kind == "logo":
        allowed = ("uploads/logos/", "uploads/onboarding/company_logo/", "uploads/onboarding/companylogo/")
    else:
        allowed = ("uploads/onboarding/company_stamp/", "uploads/onboarding/companystamp/")
    relative = path.lstrip("/")
    if not any(relative.startswith(prefix) for prefix in allowed):
        return None
    root = upload_root()
    target = (PROJECT_ROOT / relative).resolve() if not Path(settings.UPLOAD_DIR).is_absolute() else (root / relative.removeprefix("uploads/")).resolve()
    if not target.is_relative_to(root) or target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None
    return target


def branding_reference(profile: dict, kind: str) -> str | None:
    keys = ("company_logo_url", "company_logo", "logo_url", "logoUrl", "logo") if kind == "logo" else ("company_stamp_url", "company_stamp", "stamp_url", "stampUrl", "stamp")
    return next((str(profile[key]) for key in keys if profile.get(key)), None)


def branding_bytes(profile: dict, kind: str) -> bytes | None:
    path = branding_file(branding_reference(profile, kind), kind)
    return path.read_bytes() if path and path.is_file() else None


def pdf_branding(company) -> dict:
    """Read only the authenticated tenant's stored image bytes for PDF rendering."""
    profile = company.company_profile or {}
    address = profile.get("registered_address") or profile.get("address") or ""
    return {
        "display_name": company.name,
        "pdf_header": {"text": str(address)},
        "logo_bytes": branding_bytes(profile, "logo"),
        "stamp_bytes": branding_bytes(profile, "stamp"),
    }
