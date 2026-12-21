"""Authentication API routes."""

import logging
import secrets
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User

logger = logging.getLogger(__name__)

from app.middleware.auth import get_current_user_claims, get_current_user_claims_optional
from app.schemas.auth import (
    APIResponse,
    ChangeEmailRequest,
    ChangePasswordRequest,
    ChangePhoneRequest,
    ForgotPasswordRequest,
    GitHubAuthRequest,
    GitHubAuthUrlResponse,
    GoogleAuthRequest,
    GoogleAuthUrlResponse,
    LoginRequest,
    LoginResponse,
    LoginResponseData,
    RegisterRequest,
    RegisterResponse,
    RefreshTokenRequest,
    RefreshTokenResponse,
    RefreshTokenResponseData,
    ResendEmailOtpRequest,
    ResendEmailOtpResponse,
    ResendEmailOtpResponseData,
    ResendOTPRequest,
    ResendOTPResponse,
    ResetPasswordRequest,
    ResendResetOTPRequest,
    ResendResetOTPResponse,
    ResendResetOTPResponseData,
    UserLoginPublic,
    UserProfileData,
    UserProfileResponse,
    VerifyEmailOtpRequest,
    VerifyEmailRequest,
    VerifyEmailResponse,
    VerifyNewEmailRequest,
    VerifyResetOTPRequest,
    VerifyResetOTPResponse,
    VerifyResetOTPResponseData,
)
from app.services.account_service import AccountService, get_account_service
from app.services.auth_service import AuthService, get_auth_service
from app.services.token_service import TokenService, get_token_service
from app.core.rate_limiter import (
    check_forgot_password_rate_limit,
    check_login_rate_limit,
    check_otp_rate_limit,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _browser_session(request: Request) -> bool:
    """
    Detect if the request originates from a browser session that can use HttpOnly cookies.
    
    Uses multiple reliable indicators:
    - Sec-Fetch-Site: cross-site/same-site (modern browsers)
    - Sec-Fetch-Mode: navigate (browser navigation)
    - Sec-Fetch-Dest: document (top-level document load)
    - Origin/Referer headers (traditional)
    - Presence of existing refresh token cookie (strongest indicator)
    - User-Agent fallback for known browsers
    
    Works reliably across Safari, iOS, Chrome, Firefox, Edge, and Incognito modes.
    """
    # Strongest indicator: existing refresh token cookie present
    cookie_names = (settings.COOKIE_NAME, "ofc360_refresh_token", "refresh_token")
    if any(name in request.cookies for name in cookie_names):
        return True
    
    # Modern Fetch Metadata headers (most reliable for modern browsers including Safari/iOS)
    sec_fetch_site = request.headers.get("sec-fetch-site", "").lower()
    sec_fetch_mode = request.headers.get("sec-fetch-mode", "").lower()
    sec_fetch_dest = request.headers.get("sec-fetch-dest", "").lower()
    
    # Browser navigation context
    if sec_fetch_mode == "navigate" and sec_fetch_dest == "document":
        return True
    
    # Cross-site or same-site requests from browser
    if sec_fetch_site in ("cross-site", "same-site", "same-origin", "none"):
        return True
    
    # Traditional headers
    if request.headers.get("origin") or request.headers.get("referer"):
        return True
    
    # User-Agent fallback for known browsers (covers older browsers and some edge cases)
    user_agent = request.headers.get("user-agent", "").lower()
    browser_indicators = (
        "mozilla/", "chrome/", "safari/", "firefox/", "edge/", "opera/",
        "webkit/", "trident/", "msie ", "applewebkit/"
    )
    if any(indicator in user_agent for indicator in browser_indicators):
        return True
    
    return False


def set_auth_cookies(response: Response, refresh_token: str, access_token: str | None = None) -> None:
    """Set HttpOnly, Secure SameSite refresh & media session cookies for browser session recovery."""
    from app.core.config import settings

    is_prod = settings.is_production
    secure = is_prod or bool(settings.COOKIE_SECURE)
    configured_samesite = str(getattr(settings, "COOKIE_SAMESITE", "lax") or "lax").strip().lower()
    # Cross-origin HTTPS frontends (e.g., vercel/app subdomains -> api.ofc360.com)
    # require SameSite=None; Secure for XHR/fetch POST /auth/refresh & <img> cookie delivery.
    samesite = "none" if (secure and configured_samesite == "lax") else configured_samesite
    if samesite == "none" and not secure:
        samesite = "lax"

    kwargs: dict[str, Any] = {
        "key": settings.COOKIE_NAME,
        "value": refresh_token,
        "httponly": True,
        "secure": secure,
        "samesite": samesite,
        "max_age": settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
        "path": "/api/v1/auth",
    }
    if settings.COOKIE_DOMAIN:
        kwargs["domain"] = settings.COOKIE_DOMAIN

    response.set_cookie(**kwargs)

    if access_token:
        media_kwargs: dict[str, Any] = {
            "key": "ofc360_media_token",
            "value": access_token,
            "httponly": True,
            "secure": secure,
            "samesite": samesite,
            "max_age": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            "path": "/api/v1/files",
        }
        if settings.COOKIE_DOMAIN:
            media_kwargs["domain"] = settings.COOKIE_DOMAIN
        response.set_cookie(**media_kwargs)


def clear_auth_cookies(response: Response) -> None:
    """Clear refresh and media cookies across supported names and paths."""
    from app.core.config import settings

    cookie_names = {settings.COOKIE_NAME, "ofc360_refresh_token", "refresh_token"}
    for name in cookie_names:
        for path_val in ("/api/v1/auth", "/"):
            response.delete_cookie(
                key=name,
                path=path_val,
                domain=settings.COOKIE_DOMAIN,
            )
            if settings.COOKIE_DOMAIN:
                response.delete_cookie(key=name, path=path_val)
    response.delete_cookie(key="ofc360_media_token", path="/api/v1/files", domain=settings.COOKIE_DOMAIN)
    if settings.COOKIE_DOMAIN:
        response.delete_cookie(key="ofc360_media_token", path="/api/v1/files")


def _verify_trusted_origin(request: Request) -> None:
    """Verify Origin or Referer against allowed CORS origins to protect cookie endpoints from CSRF."""
    from urllib.parse import urlparse
    import re
    from app.core.config import settings
    from app.core.exceptions import AppException

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    header_val = origin or referer
    if not header_val:
        return

    parsed = urlparse(header_val)
    origin_base = f"{parsed.scheme}://{parsed.netloc}".lower()

    allowed = {o.rstrip("/").lower() for o in settings.CORS_ORIGINS}
    if getattr(settings, "BACKEND_CORS_ORIGINS", None):
        allowed.update(o.rstrip("/").lower() for o in settings.BACKEND_CORS_ORIGINS)
    if not settings.is_production and getattr(settings, "DEV_CORS_ORIGINS", None):
        allowed.update(o.rstrip("/").lower() for o in settings.DEV_CORS_ORIGINS)
    if getattr(settings, "ALLOWED_ORIGINS", None):
        allowed.update(o.rstrip("/").lower() for o in settings.ALLOWED_ORIGINS)

    if not settings.is_production:
        allowed.add("http://testserver")
        allowed.add("https://testserver")

    is_allowed = origin_base in allowed
    if not is_allowed and not settings.is_production:
        dev_regex = r"https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?"
        if re.match(dev_regex, origin_base):
            is_allowed = True

    if not is_allowed:
        logger.warning(
            "Rejected untrusted Origin/Referer on auth endpoint: %s (base=%s)",
            header_val,
            origin_base,
        )
        raise AppException(
            message="Cross-origin request forbidden.",
            status_code=status.HTTP_403_FORBIDDEN,
        )



def _extract_otp_meta(auth_service: AuthService) -> dict[str, Any] | None:
    """Safely read OTP timer metadata when set on AuthService (ignoring mock attributes)."""
    raw = getattr(auth_service, "_last_otp_meta", None)
    return raw if isinstance(raw, dict) else None


async def _resolve_user_login_profile(session: AsyncSession, user: Any) -> UserLoginPublic:
    """Resolve authoritative onboarding status, company metadata, and public user fields."""
    effective_role = user.role.value if hasattr(user.role, "value") else str(user.role)
    user_role_str = str(effective_role).lower()

    if user_role_str == "super_admin":
        onboarding_completed = True
    elif user_role_str == "hr_admin":
        from app.services.company_branding_storage import missing_required_onboarding_fields
        comp_profile = getattr(getattr(user, "company", None), "company_profile", None)
        comp_onboarded = bool(getattr(getattr(user, "company", None), "onboarding_completed", False))
        if comp_profile is None and getattr(user, "company_id", None):
            try:
                from sqlalchemy import select
                from app.models.company import Company
                comp_res = await session.execute(
                    select(Company.onboarding_completed, Company.company_profile)
                    .where(Company.id == user.company_id)
                    .execution_options(bypass_tenant=True)
                )
                comp_row = comp_res.first() if hasattr(comp_res, "first") else None
                if comp_row is not None:
                    comp_onboarded = bool(comp_row[0])
                    comp_profile = comp_row[1]
            except Exception:
                comp_profile = None
        if comp_onboarded and not user.onboarding_completed and not missing_required_onboarding_fields(comp_profile):
            try:
                user.onboarding_completed = True
                user.onboarding_step = 7
                session.add(user)
                await session.commit()
            except Exception as err:
                logger.warning("Failed to sync admin onboarding status: %s", err)
        onboarding_completed = bool(getattr(user, "onboarding_completed", False)) and not missing_required_onboarding_fields(comp_profile)
    elif user_role_str == "employee":
        onboarding_completed = bool(getattr(user, "onboarding_completed", False))
        try:
            from sqlalchemy import select
            from sqlalchemy.orm import load_only
            from app.models.employee import Employee
            stmt = select(Employee).options(
                load_only(Employee.id, Employee.employee_onboarding_completed)
            ).where(
                (Employee.user_id == user.id)
                | (Employee.personal_email == user.email.lower().strip())
                | (Employee.company_email == user.email.lower().strip())
            ).execution_options(bypass_tenant=True)
            emp_res = await session.execute(stmt)
            emp = emp_res.scalars().first()
            if emp and hasattr(emp, "employee_onboarding_completed"):
                onboarding_completed = bool(emp.employee_onboarding_completed)
        except Exception as err:
            logger.warning("Failed to check employee onboarding status: %s", err)
    else:
        onboarding_completed = bool(getattr(user, "onboarding_completed", False))

    company_name = None
    if getattr(user, "company", None):
        try:
            c_name = getattr(user.company, "name", None)
            company_name = str(c_name) if isinstance(c_name, str) else None
        except Exception:
            company_name = None

    if not company_name and getattr(user, "company_id", None):
        try:
            from sqlalchemy import select
            from app.models.company import Company
            comp_res = await session.execute(
                select(Company.name).where(Company.id == user.company_id).execution_options(bypass_tenant=True)
            )
            val = comp_res.scalar_one_or_none() if hasattr(comp_res, "scalar_one_or_none") else None
            company_name = str(val) if isinstance(val, str) else None
        except Exception:
            company_name = None

    is_verified_bool = bool(getattr(user, "is_verified", False))
    verified_at = getattr(user, "email_verified_at", None)
    if verified_at is not None and not hasattr(verified_at, "isoformat"):
        verified_at = None

    return UserLoginPublic(
        id=user.id,
        name=user.name or "User",
        email=user.email,
        phone=user.phone or None,
        role=effective_role,
        is_verified=is_verified_bool,
        email_verified=is_verified_bool,
        is_email_verified=is_verified_bool,
        email_verified_at=verified_at,
        account_status=str(getattr(user, "account_status", "ACTIVE") or "ACTIVE"),
        must_change_password=bool(getattr(user, "must_change_password", False)),
        onboarding_completed=onboarding_completed if (settings.ENABLE_ONBOARDING_FLOW or user_role_str == "hr_admin") else True,
        company_id=getattr(user, "company_id", None),
        company_name=company_name,
    )


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisterResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Validation failed"},
        status.HTTP_409_CONFLICT: {"model": APIResponse[None], "description": "Email or phone already exists"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def register_user(
    payload: RegisterRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> RegisterResponse:
    """Register a new user account."""

    await auth_service.register_user(payload)
    return RegisterResponse(
        success=True,
        message="Registration successful. Welcome to HRMS!",
        data=None,
        errors=None,
        meta=_extract_otp_meta(auth_service),
    )


@router.post(
    "/verify-email",
    status_code=status.HTTP_200_OK,
    response_model=VerifyEmailResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Verification failed"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    token_service: Annotated[TokenService, Depends(get_token_service)],
) -> VerifyEmailResponse:
    """Verify email address using OTP code or token and return authenticated session data."""

    verified_user = await auth_service.verify_email(payload)
    if isinstance(verified_user, User):
        effective_role = verified_user.role.value if hasattr(verified_user.role, "value") else str(verified_user.role)
        access_token, refresh_token, expires_in = await token_service.generate_auth_tokens(
            user_id=verified_user.id,
            role=effective_role,
            company_id=verified_user.company_id,
            email=verified_user.email,
            ip_address=request.client.host if request.client else None,
            device=request.headers.get("User-Agent"),
        )
        await auth_service.session.commit()
        user_data = await _resolve_user_login_profile(auth_service.session, verified_user)
        set_auth_cookies(response, refresh_token, access_token=access_token)
        return VerifyEmailResponse(
            success=True,
            message="Email verified successfully.",
            data=LoginResponseData(
                user=user_data,
                access_token=access_token,
                refresh_token=None if _browser_session(request) else refresh_token,
                token_type="Bearer",
                expires_in=expires_in,
            ),
            errors=None,
        )

    return VerifyEmailResponse(
        success=True,
        message="Email verified successfully.",
        data=None,
        errors=None,
    )


@router.post(
    "/resend-verification",
    status_code=status.HTTP_200_OK,
    response_model=ResendOTPResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Resend failed"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many requests"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
@router.post(
    "/resend-otp",
    status_code=status.HTTP_200_OK,
    response_model=ResendOTPResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Resend failed"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many requests"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def resend_otp(
    payload: ResendOTPRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> ResendOTPResponse:
    """Request a new email verification link and OTP code."""

    await auth_service.resend_otp(payload)
    return ResendOTPResponse(
        success=True,
        message="OTP sent successfully.",
        data=None,
        errors=None,
        meta=_extract_otp_meta(auth_service),
    )


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(check_login_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Login failed"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Invalid credentials"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many requests"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> LoginResponse:
    """Verify credentials and issue access and refresh tokens, or trigger OTP verification for unverified emails."""

    from app.core.proxy import client_ip as resolve_client_ip

    resolved_ip = resolve_client_ip(request)
    ip_address = None if resolved_ip == "unknown" else resolved_ip
    device = request.headers.get("User-Agent")

    user, token_or_vid, refresh_token, expires_in, requires_verification = await auth_service.login(
        payload=payload,
        ip_address=ip_address,
        device=device,
    )

    # --- OTP verification required (email not verified) ---
    if requires_verification:
        # Mask the user email for display (e.g. j***@example.com)
        email_str = user.email or ""
        at_idx = email_str.find("@")
        if at_idx > 1:
            masked_email = email_str[0] + "***" + email_str[at_idx:]
        else:
            masked_email = email_str

        return LoginResponse(
            success=True,
            message="Email verification required. An OTP has been sent to your email.",
            requires_email_verification=True,
            verification_id=token_or_vid,
            data=LoginResponseData(
                user=None,
                access_token=None,
                refresh_token=None,
                token_type="Bearer",
                expires_in=0,
                requires_email_verification=True,
                verification_id=token_or_vid,
                masked_email=masked_email,
                email=email_str,
            ),
            errors=None,
            meta=_extract_otp_meta(auth_service),
        )

    # --- Normal login (email verified) ---
    access_token = token_or_vid
    user_data = await _resolve_user_login_profile(auth_service.session, user)

    set_auth_cookies(response, refresh_token, access_token=access_token)

    return LoginResponse(
        success=True,
        message="Login successful.",
        data=LoginResponseData(
            user=user_data,
            access_token=access_token,
            refresh_token=None if _browser_session(request) else refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
        ),
        errors=None,
    )


@router.post(
    "/verify-email-otp",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid, expired, or exhausted OTP"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many attempts"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def verify_email_otp(
    payload: VerifyEmailOtpRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> LoginResponse:
    """Verify OTP from login email verification and automatically log the user in."""

    ip_address = request.client.host if request.client else None
    device = request.headers.get("User-Agent")

    user, access_token, refresh_token, expires_in = await auth_service.verify_email_otp(
        verification_id=payload.verification_id,
        otp=payload.otp,
        ip_address=ip_address,
        device=device,
    )

    user_data = await _resolve_user_login_profile(auth_service.session, user)

    set_auth_cookies(response, refresh_token, access_token=access_token)

    return LoginResponse(
        success=True,
        message="Email verified and login successful.",
        data=LoginResponseData(
            user=user_data,
            access_token=access_token,
            refresh_token=None if _browser_session(request) else refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
        ),
        errors=None,
    )


@router.post(
    "/resend-email-otp",
    status_code=status.HTTP_200_OK,
    response_model=ResendEmailOtpResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid verification session"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Cooldown active"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def resend_email_otp(
    payload: ResendEmailOtpRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> ResendEmailOtpResponse:
    """Resend login email verification OTP. Returns a new verification ID."""

    new_verification_id = await auth_service.resend_email_otp(
        verification_id=payload.verification_id,
        email=payload.email,
    )

    return ResendEmailOtpResponse(
        success=True,
        message="OTP resent successfully.",
        verification_id=new_verification_id,
        data=ResendEmailOtpResponseData(
            verification_id=new_verification_id,
        ),
        errors=None,
        meta=_extract_otp_meta(auth_service),
    )


@router.get(
    "/google/url",
    status_code=status.HTTP_200_OK,
    response_model=GoogleAuthUrlResponse,
    summary="Get Google OAuth authorization URL",
)
async def get_google_auth_url(redirect_uri: str | None = None) -> GoogleAuthUrlResponse:
    """Generate Google OAuth authorize URL for frontend redirect."""
    from app.core.config import settings
    import urllib.parse

    client_id = settings.GOOGLE_CLIENT_ID
    cb_uri = redirect_uri or settings.GOOGLE_REDIRECT_URI or "postmessage"

    params = {
        "client_id": client_id,
        "response_type": "code",
        "scope": "openid email profile",
        "redirect_uri": cb_uri,
        "access_type": "offline",
        "prompt": "consent",
    }

    query_string = urllib.parse.urlencode(params)
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{query_string}"
    return GoogleAuthUrlResponse(url=auth_url)


@router.post(
    "/google",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    response_model_exclude_none=True,
    summary="Google OAuth SSO Login",
    dependencies=[Depends(check_login_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid Google code or token"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "Admin user not found"},
    },
)
async def google_auth(
    payload: GoogleAuthRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> LoginResponse:
    """Authenticate a user via Google OAuth Single Sign-On."""

    ip_address = request.client.host if request.client else None
    device = request.headers.get("User-Agent")

    user, access_token, refresh_token, expires_in = await auth_service.login_google(
        code=payload.code,
        credential=payload.credential,
        access_token=payload.access_token,
        redirect_uri=payload.redirect_uri,
        email=str(payload.email) if payload.email else None,
        name=payload.name,
        ip_address=ip_address,
        device=device,
    )

    effective_role = user.role.value if hasattr(user.role, "value") else str(user.role)

    company_name = None
    company_profile = None
    if getattr(user, "company", None):
        try:
            company_name = user.company.name
            company_profile = getattr(user.company, "company_profile", None)
        except Exception:
            company_name = None

    if (not company_name or company_profile is None) and user.company_id:
        try:
            from sqlalchemy import select
            from app.models.company import Company
            comp_res = await auth_service.session.execute(
                select(Company.name, Company.company_profile).where(Company.id == user.company_id).execution_options(bypass_tenant=True)
            )
            comp_row = comp_res.first() if hasattr(comp_res, "first") else None
            if comp_row is not None:
                company_name = company_name or comp_row[0]
                if company_profile is None:
                    company_profile = comp_row[1]
        except Exception:
            company_name = company_name or None

    from app.services.company_branding_storage import missing_required_onboarding_fields
    oauth_onboarding_done = bool(getattr(user, "onboarding_completed", False))
    if str(effective_role).lower() == "hr_admin" and missing_required_onboarding_fields(company_profile):
        oauth_onboarding_done = False

    user_data = UserLoginPublic(
        id=user.id,
        name=user.name or "User",
        email=user.email,
        phone=user.phone or None,
        role=effective_role,
        is_verified=bool(user.is_verified),
        email_verified=bool(user.is_verified),
        account_status=str(getattr(user, "account_status", "ACTIVE") or "ACTIVE"),
        must_change_password=bool(getattr(user, "must_change_password", False)),
        onboarding_completed=oauth_onboarding_done if (settings.ENABLE_ONBOARDING_FLOW or str(effective_role).lower() == "hr_admin") else True,
        company_id=user.company_id,
        company_name=company_name,
    )

    set_auth_cookies(response, refresh_token, access_token=access_token)

    return LoginResponse(
        success=True,
        message="Google login successful.",
        data=LoginResponseData(
            user=user_data,
            access_token=access_token,
            refresh_token=None if _browser_session(request) else refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
        ),
        errors=None,
    )



@router.get(
    "/github/url",
    status_code=status.HTTP_200_OK,
    response_model=GitHubAuthUrlResponse,
    summary="Get GitHub OAuth authorization URL",
)
async def get_github_auth_url(redirect_uri: str | None = None) -> GitHubAuthUrlResponse:
    """Generate GitHub OAuth authorize URL for frontend redirect."""
    from app.core.config import settings
    import urllib.parse

    client_id = settings.GITHUB_CLIENT_ID
    cb_uri = redirect_uri or settings.GITHUB_REDIRECT_URI or None

    params = {
        "client_id": client_id,
        "scope": "user:email",
    }
    if cb_uri:
        params["redirect_uri"] = cb_uri

    query_string = urllib.parse.urlencode(params)
    auth_url = f"https://github.com/login/oauth/authorize?{query_string}"
    return GitHubAuthUrlResponse(url=auth_url)


@router.post(
    "/github",
    status_code=status.HTTP_200_OK,
    response_model=LoginResponse,
    response_model_exclude_none=True,
    summary="GitHub OAuth SSO Login",
    dependencies=[Depends(check_login_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid GitHub code or token"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User account not found"},
    },
)
async def github_auth(
    payload: GitHubAuthRequest,
    request: Request,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> LoginResponse:
    """Authenticate a user via GitHub OAuth Single Sign-On."""

    ip_address = request.client.host if request.client else None
    device = request.headers.get("User-Agent")

    user, access_token, refresh_token, expires_in = await auth_service.login_github(
        code=payload.code,
        access_token=payload.access_token,
        redirect_uri=payload.redirect_uri,
        email=str(payload.email) if payload.email else None,
        name=payload.name,
        ip_address=ip_address,
        device=device,
    )

    effective_role = user.role.value if hasattr(user.role, "value") else str(user.role)

    # Safely resolve company name without triggering lazy-load errors
    company_name = None
    if getattr(user, "company", None):
        try:
            company_name = user.company.name
        except Exception:
            company_name = None

    company_name = None
    company_profile = None
    if getattr(user, "company", None):
        try:
            company_name = user.company.name
            company_profile = getattr(user.company, "company_profile", None)
        except Exception:
            company_name = None

    if (not company_name or company_profile is None) and user.company_id:
        try:
            from sqlalchemy import select
            from app.models.company import Company
            comp_res = await auth_service.session.execute(
                select(Company.name, Company.company_profile).where(Company.id == user.company_id).execution_options(bypass_tenant=True)
            )
            comp_row = comp_res.first() if hasattr(comp_res, "first") else None
            if comp_row is not None:
                company_name = company_name or comp_row[0]
                if company_profile is None:
                    company_profile = comp_row[1]
        except Exception:
            company_name = company_name or None

    from app.services.company_branding_storage import missing_required_onboarding_fields
    github_onboarding_done = bool(getattr(user, "onboarding_completed", False))
    if str(effective_role).lower() == "hr_admin" and missing_required_onboarding_fields(company_profile):
        github_onboarding_done = False

    user_data = UserLoginPublic(
        id=user.id,
        name=user.name or "User",
        email=user.email,
        phone=user.phone or None,
        role=effective_role,
        is_verified=bool(user.is_verified),
        email_verified=bool(user.is_verified),
        account_status=str(getattr(user, "account_status", "ACTIVE") or "ACTIVE"),
        must_change_password=bool(getattr(user, "must_change_password", False)),
        onboarding_completed=github_onboarding_done if (settings.ENABLE_ONBOARDING_FLOW or str(effective_role).lower() == "hr_admin") else True,
        company_id=user.company_id,
        company_name=company_name,
    )

    set_auth_cookies(response, refresh_token, access_token=access_token)

    return LoginResponse(
        success=True,
        message="GitHub login successful.",
        data=LoginResponseData(
            user=user_data,
            access_token=access_token,
            refresh_token=None if _browser_session(request) else refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
        ),
        errors=None,
    )




@router.post(
    "/refresh",
    status_code=status.HTTP_200_OK,
    response_model=RefreshTokenResponse,
    response_model_exclude_none=True,
    summary="Rotate an active refresh token for a new access and refresh token pair.",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Invalid or expired token"},
        status.HTTP_403_FORBIDDEN: {"model": APIResponse[None], "description": "Cross-origin request forbidden"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
@router.post(
    "/refresh-token",
    status_code=status.HTTP_200_OK,
    response_model=RefreshTokenResponse,
    response_model_exclude_none=True,
    include_in_schema=False,
)
async def refresh(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    token_service: Annotated[TokenService, Depends(get_token_service)] = None,
) -> RefreshTokenResponse:
    """Rotate an active refresh token for a new access and refresh token pair."""
    _verify_trusted_origin(request)

    ip_address = request.client.host if request.client else None
    device = request.headers.get("User-Agent")

    from app.core.config import settings

    raw_token = (
        (payload.refresh_token.strip() if payload and payload.refresh_token else None)
        or (getattr(payload, "refreshToken", "").strip() if payload and getattr(payload, "refreshToken", None) else None)
        or request.cookies.get(settings.COOKIE_NAME)
        or request.cookies.get("ofc360_refresh_token")
        or request.cookies.get("refresh_token")
    )
    if not raw_token:
        from app.core.exceptions import AppException
        raise AppException(
            message="Invalid or missing refresh token.",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    access_token, new_refresh_token, expires_in = await token_service.rotate_refresh_token(
        refresh_token=raw_token,
        ip_address=ip_address,
        device=device,
    )

    set_auth_cookies(response, new_refresh_token, access_token=access_token)

    return RefreshTokenResponse(
        success=True,
        message="Token refreshed successfully.",
        data=RefreshTokenResponseData(
            access_token=access_token,
            refresh_token=None if _browser_session(request) else new_refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
        ),
        errors=None,
    )


@router.post(
    "/logout",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    responses={
        status.HTTP_200_OK: {"model": APIResponse[None], "description": "Logged out successfully"},
        status.HTTP_403_FORBIDDEN: {"model": APIResponse[None], "description": "Cross-origin request forbidden"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def logout(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    auth_service: Annotated[AuthService, Depends(get_auth_service)] = None,
    claims: Annotated[dict | None, Depends(get_current_user_claims_optional)] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> APIResponse[None]:
    """Revoke user session and blacklist access token without failing if access token has expired.
    
    Request body is optional - frontend may call without a body using cookies.
    """
    _verify_trusted_origin(request)

    # Extract raw access token from authorization header
    access_token = ""
    if authorization and authorization.lower().startswith("bearer "):
        access_token = authorization.split(" ", 1)[1]

    # Extract refresh token from body or cookies if provided
    from app.core.config import settings
    refresh_token = (
        (payload.refresh_token.strip() if payload and payload.refresh_token else None)
        or (getattr(payload, "refreshToken", "").strip() if payload and getattr(payload, "refreshToken", None) else None)
        or request.cookies.get(settings.COOKIE_NAME)
        or request.cookies.get("ofc360_refresh_token")
        or request.cookies.get("refresh_token")
    )

    await auth_service.logout(
        access_token=access_token,
        refresh_token=refresh_token,
    )

    clear_auth_cookies(response)

    return APIResponse[None](
        success=True,
        message="Logged out successfully.",
        data=None,
        errors=None,
    )


@router.post(
    "/forgot-password",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[dict],
    dependencies=[Depends(check_forgot_password_rate_limit)],
    responses={
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many requests"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": APIResponse[None], "description": "Database service unavailable"},
    },
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> APIResponse[dict]:
    """Send a password reset OTP to user's email if the account exists."""

    meta = await auth_service.forgot_password(payload)
    return APIResponse[dict](
        success=True,
        message="If the account exists, an OTP will be sent.",
        data=None,
        errors=None,
        meta=meta,
    )


@router.post(
    "/verify-reset-otp",
    status_code=status.HTTP_200_OK,
    response_model=VerifyResetOTPResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid or expired OTP"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many attempts"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def verify_reset_otp(
    payload: VerifyResetOTPRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> VerifyResetOTPResponse:
    """Verify password reset OTP and return a reset token for the reset-password step."""

    result = await auth_service.verify_reset_otp(payload)
    return VerifyResetOTPResponse(
        success=True,
        message="OTP verified successfully.",
        data=VerifyResetOTPResponseData(
            email=payload.email,
            resetToken=result.get("reset_token", ""),
            expires_in=result.get("expires_in", 600),
        ),
        errors=None,
    )


@router.post(
    "/resend-reset-otp",
    status_code=status.HTTP_200_OK,
    response_model=ResendResetOTPResponse,
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid request or cooldown active"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Too many resend attempts"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def resend_reset_otp(
    payload: ResendResetOTPRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> ResendResetOTPResponse:
    """Resend password reset OTP after validating the resend cooldown and rate limits. Invalidates the previous OTP."""

    meta = await auth_service.resend_reset_otp(payload)
    return ResendResetOTPResponse(
        success=True,
        message="OTP resent successfully.",
        data=ResendResetOTPResponseData(
            expires_in=meta.get("expires_in", 300),
            resend_after=meta.get("resend_after", meta.get("resend_cooldown_seconds", 60)),
        ),
        errors=None,
    )


@router.post(
    "/reset-password",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Reset failed / invalid token"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def reset_password(
    payload: ResetPasswordRequest,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> APIResponse[None]:
    """Reset password credentials using the verified reset token or OTP."""

    await auth_service.reset_password(payload)
    return APIResponse[None](
        success=True,
        message="Password reset successfully. Please login again.",
        data=None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Auth Status Check
# ---------------------------------------------------------------------------


@router.get(
    "/status",
    status_code=status.HTTP_200_OK,
    summary="Check auth status",
)
async def get_auth_status(request: Request) -> APIResponse[dict]:
    """Check if current session has valid authentication without throwing 401."""
    auth_header = request.headers.get("authorization") or request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.strip().lower().startswith("bearer "):
        token = auth_header.strip().split(" ", 1)[1].strip()

    if not token:
        return APIResponse[dict](
            success=True,
            message="Unauthenticated",
            data={"authenticated": False, "user": None},
            errors=None,
        )

    try:
        from app.utils.jwt import decode_token
        from app.core.redis_client import redis_client

        if await redis_client.is_token_blacklisted(token):
            return APIResponse[dict](
                success=True,
                message="Token blacklisted",
                data={"authenticated": False, "user": None},
                errors=None,
            )

        claims = decode_token(token)
        if claims.get("type") != "access":
            return APIResponse[dict](
                success=True,
                message="Invalid token type",
                data={"authenticated": False, "user": None},
                errors=None,
            )

        return APIResponse[dict](
            success=True,
            message="Authenticated",
            data={
                "authenticated": True,
                "user_id": claims.get("sub"),
                "email": claims.get("email"),
                "role": claims.get("role"),
                "company_id": claims.get("company_id"),
            },
            errors=None,
        )
    except Exception:
        return APIResponse[dict](
            success=True,
            message="Invalid or expired token",
            data={"authenticated": False, "user": None},
            errors=None,
        )


# ---------------------------------------------------------------------------
# Account Management Routes (JWT required)
# ---------------------------------------------------------------------------



@router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    response_model=UserProfileResponse,
    summary="Get current user profile",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Invalid or expired token"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def get_me(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    account_service: Annotated[AccountService, Depends(get_account_service)],
    request: Request = None,
) -> UserProfileResponse:
    """Return the profile of the currently authenticated user."""

    user_id = uuid.UUID(claims["sub"])
    preloaded_user = getattr(request.state, "_validated_user", None) if request is not None else None
    profile = await account_service.get_profile(user_id, preloaded_user=preloaded_user)
    return UserProfileResponse(
        success=True,
        message="Profile retrieved successfully.",
        data=profile,
        errors=None,
    )


@router.post(
    "/change-password",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Change account password",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Passwords don't match or same password"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Current password incorrect or token invalid"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
@router.patch(
    "/change-password",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Change account password (PATCH compatibility)",
    include_in_schema=False,
)
async def change_password(
    payload: ChangePasswordRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    account_service: Annotated[AccountService, Depends(get_account_service)],
) -> APIResponse[None]:
    """Update the authenticated user's password after verifying the current one."""

    user_id = uuid.UUID(claims["sub"])
    await account_service.change_password(user_id, payload)
    return APIResponse[None](
        success=True,
        message="Password changed successfully.",
        data=None,
        errors=None,
    )


@router.patch(
    "/change-email",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Initiate email change",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Validation failed or cooldown active"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Password incorrect or token invalid"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_409_CONFLICT: {"model": APIResponse[None], "description": "Email already in use"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": APIResponse[None], "description": "Max resend attempts reached"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def change_email(
    payload: ChangeEmailRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    account_service: Annotated[AccountService, Depends(get_account_service)],
) -> APIResponse[None]:
    """Verify password and send a 6-digit OTP to the new email address to initiate the change."""

    user_id = uuid.UUID(claims["sub"])
    await account_service.change_email(user_id, payload)
    return APIResponse[None](
        success=True,
        message="OTP sent to your new email address. Please verify within 10 minutes.",
        data=None,
        errors=None,
    )


@router.post(
    "/verify-new-email",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Verify new email OTP",
    dependencies=[Depends(check_otp_rate_limit)],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Invalid, expired, or exhausted OTP"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Invalid or expired token"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User or pending email not found"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def verify_new_email(
    payload: VerifyNewEmailRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    account_service: Annotated[AccountService, Depends(get_account_service)],
) -> APIResponse[None]:
    """Submit the OTP received on the new email to complete the email change."""

    user_id = uuid.UUID(claims["sub"])
    await account_service.verify_new_email(user_id, payload)
    return APIResponse[None](
        success=True,
        message="Email updated successfully.",
        data=None,
        errors=None,
    )


@router.patch(
    "/change-phone",
    status_code=status.HTTP_200_OK,
    response_model=APIResponse[None],
    summary="Change phone number",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": APIResponse[None], "description": "Same phone or validation failed"},
        status.HTTP_401_UNAUTHORIZED: {"model": APIResponse[None], "description": "Password incorrect or token invalid"},
        status.HTTP_404_NOT_FOUND: {"model": APIResponse[None], "description": "User not found"},
        status.HTTP_409_CONFLICT: {"model": APIResponse[None], "description": "Phone already in use"},
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"model": APIResponse[None], "description": "Invalid input"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": APIResponse[None], "description": "Internal server error"},
    },
)
async def change_phone(
    payload: ChangePhoneRequest,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    account_service: Annotated[AccountService, Depends(get_account_service)],
) -> APIResponse[None]:
    """Verify password and immediately update the authenticated user's phone number."""

    user_id = uuid.UUID(claims["sub"])
    await account_service.change_phone(user_id, payload)
    return APIResponse[None](
        success=True,
        message="Phone number updated successfully.",
        data=None,
        errors=None,
    )


# ---------------------------------------------------------------------------
# Batch 6: Enterprise Google Workspace / Microsoft Entra OIDC and SAML ACS
# ---------------------------------------------------------------------------
from app.api.v2.enterprise_dependencies import translate as _translate_enterprise
from app.db.database import get_db_session
from app.repositories.auth_repository import AuthRepository
from app.services.sso_service import SSOService


def _enterprise_sso_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(settings.SECRET_KEY.get_secret_value(), salt="enterprise-sso-state-v1")


def _enterprise_oidc_provider(provider: str) -> str:
    mapping = {"google": "GOOGLE_OIDC", "microsoft": "MICROSOFT_OIDC"}
    if provider.lower() not in mapping:
        raise HTTPException(status_code=404, detail="Unsupported enterprise OIDC provider.")
    return mapping[provider.lower()]


async def _issue_enterprise_sso_session(*, user, request: Request, response: Response, db: AsyncSession) -> dict[str, Any]:
    service = TokenService(session=db, auth_repository=AuthRepository(db))
    access_token, refresh_token, expires_in = await service.generate_auth_tokens(
        user_id=user.id, role=user.role, company_id=user.company_id, email=user.email,
        ip_address=request.client.host if request.client else None,
        device=request.headers.get("user-agent"),
    )
    await db.commit()
    set_auth_cookies(response, refresh_token, access_token=access_token)
    data = {"access_token": access_token, "token_type": "bearer", "expires_in": expires_in, "user_id": str(user.id)}
    if not _browser_session(request):
        data["refresh_token"] = refresh_token
    return data


@router.get("/sso/{provider}/url", name="enterprise_oidc_url")
async def enterprise_oidc_url(provider: str, company_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db_session)):
    """Return a nonce/state-bound Google Workspace or Microsoft Entra login URL."""
    provider_type = _enterprise_oidc_provider(provider)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = str(request.url_for("enterprise_oidc_callback", provider=provider.lower()))
    state = _enterprise_sso_serializer().dumps({
        "company_id": str(company_id), "provider_type": provider_type,
        "redirect_uri": redirect_uri, "nonce": nonce,
    })
    try:
        url = await SSOService(db).authorization_url(
            company_id=company_id, provider_type=provider_type,
            redirect_uri=redirect_uri, state=state, nonce=nonce,
        )
        return APIResponse[Any](success=True, data={"authorization_url": url, "state": state, "redirect_uri": redirect_uri}, message="Enterprise SSO URL generated", errors=None)
    except (ValueError, LookupError) as exc:
        _translate_enterprise(exc)


@router.get("/sso/{provider}/callback", name="enterprise_oidc_callback")
async def enterprise_oidc_callback(provider: str, code: str, state: str, request: Request, response: Response, db: AsyncSession = Depends(get_db_session)):
    from itsdangerous import BadSignature, SignatureExpired
    provider_type = _enterprise_oidc_provider(provider)
    try:
        data = _enterprise_sso_serializer().loads(state, max_age=600)
        redirect_uri = str(request.url_for("enterprise_oidc_callback", provider=provider.lower()))
        if data.get("provider_type") != provider_type or data.get("redirect_uri") != redirect_uri:
            raise PermissionError("OIDC state does not match the callback.")
        user = await SSOService(db).authenticate_oidc(
            company_id=uuid.UUID(data["company_id"]), provider_type=provider_type,
            code=code, redirect_uri=redirect_uri, expected_nonce=data["nonce"],
        )
        tokens = await _issue_enterprise_sso_session(user=user, request=request, response=response, db=db)
        return APIResponse[Any](success=True, data=tokens, message="Enterprise SSO login successful", errors=None)
    except (BadSignature, SignatureExpired, KeyError, ValueError, LookupError, PermissionError) as exc:
        _translate_enterprise(exc)


@router.post("/saml/acs", name="enterprise_saml_acs")
async def enterprise_saml_acs(request: Request, response: Response, SAMLResponse: str = Form(...), RelayState: str = Form(...), db: AsyncSession = Depends(get_db_session)):
    """Validate a signed SAML 2.0 assertion, consume it once, and create a session."""
    from itsdangerous import BadSignature, SignatureExpired
    try:
        state = _enterprise_sso_serializer().loads(RelayState, max_age=600)
        if state.get("provider_type") != "SAML":
            raise PermissionError("Invalid SAML relay state.")
        recipient = str(request.url_for("enterprise_saml_acs"))
        if state.get("recipient") != recipient:
            raise PermissionError("SAML relay recipient does not match.")
        user = await SSOService(db).authenticate_saml(
            company_id=uuid.UUID(state["company_id"]), encoded_response=SAMLResponse,
            recipient_url=recipient,
        )
        tokens = await _issue_enterprise_sso_session(user=user, request=request, response=response, db=db)
        return APIResponse[Any](success=True, data=tokens, message="SAML SSO login successful", errors=None)
    except (BadSignature, SignatureExpired, KeyError, ValueError, LookupError, PermissionError) as exc:
        _translate_enterprise(exc)
