"""Tenant scoped company branding storage; never fetch remote asset URLs."""
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def upload_root() -> Path:
    configured = Path(settings.UPLOAD_DIR)
    return (configured if configured.is_absolute() else PROJECT_ROOT / configured).resolve()


def branding_file(reference: str | None, kind: str) -> Path | None:
    if not reference or kind not in {"logo", "stamp", "signature"}:
        return None
    path = urlsplit(reference).path
    if kind == "logo":
        allowed = ("uploads/logos/", "uploads/onboarding/company_logo/", "uploads/onboarding/companylogo/")
    elif kind == "stamp":
        allowed = ("uploads/onboarding/company_stamp/", "uploads/onboarding/companystamp/")
    else:
        allowed = ("uploads/onboarding/hr_signature/", "uploads/onboarding/hrsignature/", "uploads/signatures/")
    relative = path.lstrip("/")
    if not any(relative.startswith(prefix) for prefix in allowed):
        return None
    root = upload_root()
    target = (PROJECT_ROOT / relative).resolve() if not Path(settings.UPLOAD_DIR).is_absolute() else (root / relative.removeprefix("uploads/")).resolve()
    if not target.is_relative_to(root) or target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None
    return target


def branding_reference(profile: dict, kind: str) -> str | None:
    if kind == "logo":
        keys = ("company_logo_url", "company_logo", "logo_url", "logoUrl", "logo")
    elif kind == "stamp":
        keys = ("company_stamp_url", "company_stamp", "stamp_url", "stampUrl", "stamp")
    else:
        keys = ("hr_signature_url", "hr_signature", "signature_url", "signatureUrl", "signature", "digital_signature_url")
    val = next((str(profile[key]) for key in keys if profile.get(key)), None)
    if val:
        return val
    if kind == "signature" and isinstance(profile.get("admin_profile"), dict):
        admin_prof = profile["admin_profile"]
        return next((str(admin_prof[key]) for key in keys if admin_prof.get(key)), None)
    return None


def branding_bytes(profile: dict, kind: str) -> bytes | None:
    path = branding_file(branding_reference(profile, kind), kind)
    return path.read_bytes() if path and path.is_file() else None


def missing_required_onboarding_fields(profile: dict | None) -> list[str]:
    """Return required HR Admin onboarding fields missing from company_profile."""
    prof = profile if isinstance(profile, dict) else {}
    missing: list[str] = []
    cin = str(prof.get("cin") or prof.get("cin_number") or prof.get("cinNumber") or "").strip()
    gst = str(prof.get("gst_number") or prof.get("gstNumber") or prof.get("gst") or prof.get("gstin") or "").strip()
    if not cin:
        missing.append("cin")
    if not gst:
        missing.append("gst_number")
    if not branding_reference(prof, "signature"):
        missing.append("hr_signature")
    return missing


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
