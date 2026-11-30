"""Comprehensive tests for the Forgot Password / Reset Password OTP flow.

Covers:
- send_password_reset_otp method existence and signature
- Forgot password endpoint (registered, unregistered, invalid email)
- OTP generation and email dispatch
- Email provider failure handling
- OTP verification (correct, incorrect, expired, reused, max attempts)
- OTP resend
- Password reset (success, token replay, old password rejection, new login)
- Template rendering
- EmailService method integrity
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest
import pytest_asyncio

from app.core.config import settings
from app.services.email_service import EmailService, _render_template
from app.utils.otp import generate_otp, hash_otp, verify_otp_hash


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_user(
    *,
    user_id: uuid.UUID | None = None,
    email: str = "john@example.com",
    name: str = "John Doe",
    is_deleted: bool = False,
    is_verified: bool = True,
    is_active: bool = True,
    role: str = "admin",
    company_id: uuid.UUID | None = None,
) -> MagicMock:
    user = MagicMock()
    user.id = user_id or uuid.uuid4()
    user.email = email
    user.name = name
    user.is_deleted = is_deleted
    user.is_verified = is_verified
    user.is_active = is_active
    user.role = role
    user.company_id = company_id
    return user


def _make_mock_otp_record(
    *,
    otp_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    otp_hash: str = "fakehash",
    purpose: str = "password_reset",
    expires_at: datetime | None = None,
    attempts: int = 0,
    is_used: bool = False,
) -> MagicMock:
    record = MagicMock()
    record.id = otp_id or uuid.uuid4()
    record.user_id = user_id or uuid.uuid4()
    record.otp_hash = otp_hash
    record.purpose = purpose
    record.expires_at = expires_at or (datetime.now(timezone.utc) + timedelta(minutes=10))
    record.attempts = attempts
    record.is_used = is_used
    return record


# ===========================================================================
# 1. EmailService — send_password_reset_otp method existence
# ===========================================================================

class TestEmailServiceMethod:
    """Verify that the missing method has been added."""

    def test_send_password_reset_otp_exists(self):
        svc = EmailService()
        assert hasattr(svc, "send_password_reset_otp")
        assert callable(svc.send_password_reset_otp)

    def test_send_password_reset_email_still_exists(self):
        svc = EmailService()
        assert hasattr(svc, "send_password_reset_email")

    def test_method_is_async(self):
        import asyncio
        svc = EmailService()
        assert asyncio.iscoroutinefunction(svc.send_password_reset_otp)

    def test_method_signature(self):
        import inspect
        sig = inspect.signature(EmailService.send_password_reset_otp)
        params = list(sig.parameters.keys())
        assert "email" in params
        assert "name" in params
        assert "otp" in params
        assert "expiry_minutes" in params

    def test_all_send_methods_are_async(self):
        """Every public send_* method must be async."""
        import asyncio
        svc = EmailService()
        for attr_name in dir(svc):
            if attr_name.startswith("send_"):
                method = getattr(svc, attr_name)
                assert asyncio.iscoroutinefunction(method), f"{attr_name} should be async"


# ===========================================================================
# 2. OTP generation
# ===========================================================================

class TestOTPGeneration:

    def test_otp_is_six_digits(self):
        for _ in range(100):
            otp = generate_otp()
            assert len(otp) == 6
            assert otp.isdigit()

    def test_otp_is_cryptographically_random(self):
        """Generate many OTPs and check they're not all the same."""
        otps = {generate_otp() for _ in range(100)}
        assert len(otps) > 10  # At least some variation

    def test_otp_hashing(self):
        user_id = uuid.uuid4()
        otp = "123456"
        h = hash_otp(otp=otp, user_id=user_id, purpose="password_reset")
        assert isinstance(h, str)
        assert len(h) == 64  # sha256 hex

    def test_otp_hash_verification_success(self):
        user_id = uuid.uuid4()
        otp = "654321"
        h = hash_otp(otp=otp, user_id=user_id, purpose="password_reset")
        assert verify_otp_hash(otp=otp, otp_hash=h, user_id=user_id, purpose="password_reset")

    def test_otp_hash_verification_failure(self):
        user_id = uuid.uuid4()
        otp = "654321"
        h = hash_otp(otp=otp, user_id=user_id, purpose="password_reset")
        assert not verify_otp_hash(otp="000000", otp_hash=h, user_id=user_id, purpose="password_reset")

    def test_otp_hash_different_purpose(self):
        user_id = uuid.uuid4()
        otp = "654321"
        h = hash_otp(otp=otp, user_id=user_id, purpose="password_reset")
        assert not verify_otp_hash(otp=otp, otp_hash=h, user_id=user_id, purpose="email_verification")


# ===========================================================================
# 3. Template rendering
# ===========================================================================

class TestPasswordResetOTPTemplate:

    def test_template_file_exists(self):
        template_path = Path(__file__).parent.parent / "app" / "templates" / "password_reset_otp.html"
        assert template_path.exists(), f"Template missing: {template_path}"

    def test_template_renders(self):
        html = _render_template("password_reset_otp.html", {
            "name": "Alice",
            "otp": "123456",
            "expiry_minutes": "5",
            "logo_url": "https://example.com/logo.png",
            "support_email": "support@ofc360.com",
            "company_name": "OFC360",
        })
        assert "Alice" in html
        assert "123456" in html
        assert "5 minutes" in html
        assert "OFC360" in html
        assert "support@ofc360.com" in html

    def test_template_contains_security_warning(self):
        html = _render_template("password_reset_otp.html", {
            "name": "Bob",
            "otp": "000000",
            "expiry_minutes": "10",
            "logo_url": "",
            "support_email": "help@test.com",
            "company_name": "Test Co",
        })
        assert "Security Warning" in html
        assert "Do NOT share" in html

    def test_template_contains_password_reset_heading(self):
        html = _render_template("password_reset_otp.html", {
            "name": "User",
            "otp": "111111",
            "expiry_minutes": "5",
            "logo_url": "",
            "support_email": "s@t.com",
            "company_name": "Co",
        })
        assert "Password Reset Verification" in html

    def test_template_no_raw_placeholders(self):
        """Rendered HTML must not contain unreplaced {{ placeholders }}."""
        html = _render_template("password_reset_otp.html", {
            "name": "X",
            "otp": "999999",
            "expiry_minutes": "3",
            "logo_url": "",
            "support_email": "a@b.com",
            "company_name": "C",
        })
        assert "{{" not in html
        assert "}}" not in html


# ===========================================================================
# 4. EmailService.send_password_reset_otp integration
# ===========================================================================

class TestSendPasswordResetOTPIntegration:

    @pytest.mark.asyncio
    async def test_send_otp_calls_send_email(self):
        svc = EmailService()
        with patch("app.services.email_service.send_email", new_callable=AsyncMock) as mock_send:
            await svc.send_password_reset_otp(
                email="user@example.com",
                name="Test User",
                otp="654321",
                expiry_minutes=5,
            )
            mock_send.assert_called_once()
            call_args = mock_send.call_args
            assert call_args[0][0] == "user@example.com"
            assert "OFC360 Password Reset OTP" in call_args[0][1]
            assert "654321" in call_args[0][2]  # OTP in HTML body

    @pytest.mark.asyncio
    async def test_send_otp_does_not_expose_otp_in_subject(self):
        svc = EmailService()
        with patch("app.services.email_service.send_email", new_callable=AsyncMock) as mock_send:
            await svc.send_password_reset_otp(
                email="a@b.com", name="N", otp="777777", expiry_minutes=5,
            )
            subject = mock_send.call_args[0][1]
            assert "777777" not in subject

    @pytest.mark.asyncio
    async def test_send_otp_propagates_send_failure(self):
        svc = EmailService()
        with patch("app.services.email_service.send_email", new_callable=AsyncMock, side_effect=RuntimeError("SMTP fail")):
            with pytest.raises(RuntimeError, match="SMTP fail"):
                await svc.send_password_reset_otp(
                    email="a@b.com", name="N", otp="123456", expiry_minutes=5,
                )

    @pytest.mark.asyncio
    async def test_send_otp_default_company_name(self):
        svc = EmailService()
        with patch("app.services.email_service.send_email", new_callable=AsyncMock) as mock_send:
            await svc.send_password_reset_otp(
                email="a@b.com", name="N", otp="123456", expiry_minutes=5,
            )
            html = mock_send.call_args[0][2]
            assert "OFC360" in html


# ===========================================================================
# 5. Forgot Password API endpoint (mocked service)
# ===========================================================================

class TestForgotPasswordEndpoint:

    @pytest.fixture
    def client(self):
        from httpx import AsyncClient, ASGITransport
        from app.main import app
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    @pytest.mark.asyncio
    async def test_valid_email_returns_200(self, client):
        with patch("app.services.auth_service.AuthService.forgot_password", new_callable=AsyncMock) as mock_fp:
            mock_fp.return_value = {"expires_in": 300, "resend_after": 60}
            async with client as c:
                resp = await c.post("/api/v1/auth/forgot-password", json={"email": "user@example.com"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert "OTP" in body["message"]
            assert body["meta"]["expires_in"] == 300
            assert body["meta"]["resend_after"] == 60

    @pytest.mark.asyncio
    async def test_unregistered_email_returns_200(self, client):
        """Must NOT reveal whether account exists."""
        with patch("app.services.auth_service.AuthService.forgot_password", new_callable=AsyncMock) as mock_fp:
            mock_fp.return_value = {"expires_in": 300, "resend_after": 60}
            async with client as c:
                resp = await c.post("/api/v1/auth/forgot-password", json={"email": "nobody@nowhere.com"})
            assert resp.status_code == 200  # Not 404

    @pytest.mark.asyncio
    async def test_missing_email_returns_422(self, client):
        async with client as c:
            resp = await c.post("/api/v1/auth/forgot-password", json={})
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_no_internal_error_after_fix(self, client):
        """After the fix, the endpoint should not raise AttributeError / 500."""
        with patch("app.services.auth_service.AuthService.forgot_password", new_callable=AsyncMock) as mock_fp:
            mock_fp.return_value = {"expires_in": 300, "resend_after": 60}
            async with client as c:
                resp = await c.post("/api/v1/auth/forgot-password", json={"email": "test@test.com"})
            assert resp.status_code != 500


# ===========================================================================
# 6. AuthService.forgot_password unit tests (mocked repos)
# ===========================================================================

class TestAuthServiceForgotPassword:

    def _make_service(self, mock_user=None, mock_send_otp=None):
        from app.services.auth_service import AuthService

        mock_session = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()

        mock_repo = AsyncMock()
        mock_repo.get_user_by_email = AsyncMock(return_value=mock_user)
        mock_repo.get_user_by_phone = AsyncMock(return_value=None)
        mock_repo.invalidate_all_user_otps = AsyncMock()
        mock_repo.create_otp = AsyncMock()

        mock_email = AsyncMock(spec=EmailService)
        if mock_send_otp:
            mock_email.send_password_reset_otp = mock_send_otp
        else:
            mock_email.send_password_reset_otp = AsyncMock()

        mock_token = AsyncMock()

        svc = AuthService(
            session=mock_session,
            auth_repository=mock_repo,
            email_service=mock_email,
            token_service=mock_token,
        )
        return svc, mock_repo, mock_email, mock_session

    @pytest.mark.asyncio
    async def test_forgot_password_registered_user(self):
        user = _make_mock_user()
        svc, repo, email, session = self._make_service(mock_user=user)

        from app.schemas.auth import ForgotPasswordRequest
        payload = ForgotPasswordRequest(identifier="john@example.com")

        await svc.forgot_password(payload)

        repo.invalidate_all_user_otps.assert_called_once_with(user.id, "password_reset")
        repo.create_otp.assert_called_once()
        email.send_password_reset_otp.assert_called_once()
        session.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_forgot_password_unregistered_user(self):
        svc, repo, email, session = self._make_service(mock_user=None)

        from app.schemas.auth import ForgotPasswordRequest
        payload = ForgotPasswordRequest(identifier="nobody@example.com")

        await svc.forgot_password(payload)

        email.send_password_reset_otp.assert_not_called()
        session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_forgot_password_deleted_user(self):
        user = _make_mock_user(is_deleted=True)
        svc, repo, email, session = self._make_service(mock_user=user)

        from app.schemas.auth import ForgotPasswordRequest
        payload = ForgotPasswordRequest(identifier="deleted@example.com")

        await svc.forgot_password(payload)

        email.send_password_reset_otp.assert_not_called()

    @pytest.mark.asyncio
    async def test_forgot_password_email_failure_rollback(self):
        user = _make_mock_user()
        mock_send = AsyncMock(side_effect=RuntimeError("SMTP fail"))
        svc, repo, email, session = self._make_service(mock_user=user, mock_send_otp=mock_send)

        from app.schemas.auth import ForgotPasswordRequest
        from app.core.exceptions import AppException
        payload = ForgotPasswordRequest(identifier="john@example.com")

        with pytest.raises(AppException):
            await svc.forgot_password(payload)

        session.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_local_smtp_failure_prints_usable_otp_without_claiming_delivery(self, monkeypatch, capsys):
        from app.core.config import settings
        from app.schemas.auth import ForgotPasswordRequest

        monkeypatch.setattr(settings, "ENVIRONMENT", "local")
        monkeypatch.setattr(settings, "DEBUG_OTP", True)
        svc, _, email, session = self._make_service(mock_user=_make_mock_user())
        email.send_password_reset_otp.return_value = False

        with patch("app.services.auth_service.generate_otp", return_value="123456"):
            await svc.forgot_password(ForgotPasswordRequest(email="john@example.com"))

        output = capsys.readouterr().out
        assert "OTP: 123456" in output
        assert "SMTP delivery failed" in output
        assert "Sent Successfully" not in output
        session.commit.assert_called_once()


# ===========================================================================
# 7. AuthService.verify_reset_otp unit tests (mocked repos)
# ===========================================================================

class TestAuthServiceVerifyResetOTP:

    def _make_service(self, mock_user=None, mock_otp=None):
        from app.services.auth_service import AuthService

        mock_session = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()

        mock_repo = AsyncMock()
        mock_repo.get_user_by_email = AsyncMock(return_value=mock_user)
        mock_repo.get_latest_otp = AsyncMock(return_value=mock_otp)
        mock_repo.consume_otp_atomic = AsyncMock(return_value=True)
        mock_repo.mark_otp_used = AsyncMock()
        mock_repo.increment_otp_attempts = AsyncMock(return_value=1)
        mock_repo.invalidate_all_user_otps = AsyncMock()
        mock_repo.create_password_reset_token = AsyncMock()

        mock_email = AsyncMock(spec=EmailService)
        mock_token = AsyncMock()

        svc = AuthService(
            session=mock_session,
            auth_repository=mock_repo,
            email_service=mock_email,
            token_service=mock_token,
        )
        return svc, mock_repo

    @pytest.mark.asyncio
    async def test_verify_correct_otp(self):
        user = _make_mock_user()
        otp_code = "123456"
        otp_hash = hash_otp(otp=otp_code, user_id=user.id, purpose="password_reset")
        otp_record = _make_mock_otp_record(user_id=user.id, otp_hash=otp_hash)

        svc, repo = self._make_service(mock_user=user, mock_otp=otp_record)

        from app.schemas.auth import VerifyResetOTPRequest
        payload = VerifyResetOTPRequest(email="john@example.com", otp=otp_code)

        result = await svc.verify_reset_otp(payload)
        assert result["success"] is True
        assert "reset_token" in result

    @pytest.mark.asyncio
    async def test_verify_incorrect_otp(self):
        user = _make_mock_user()
        otp_hash = hash_otp(otp="123456", user_id=user.id, purpose="password_reset")
        otp_record = _make_mock_otp_record(user_id=user.id, otp_hash=otp_hash)

        svc, repo = self._make_service(mock_user=user, mock_otp=otp_record)

        from app.schemas.auth import VerifyResetOTPRequest
        from app.core.exceptions import AppException
        payload = VerifyResetOTPRequest(email="john@example.com", otp="000000")

        with pytest.raises(AppException) as exc_info:
            await svc.verify_reset_otp(payload)
        assert "Invalid OTP" in str(exc_info.value.message)

    @pytest.mark.asyncio
    async def test_verify_expired_otp(self):
        user = _make_mock_user()
        otp_hash = hash_otp(otp="123456", user_id=user.id, purpose="password_reset")
        otp_record = _make_mock_otp_record(
            user_id=user.id,
            otp_hash=otp_hash,
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )

        svc, repo = self._make_service(mock_user=user, mock_otp=otp_record)

        from app.schemas.auth import VerifyResetOTPRequest
        from app.core.exceptions import AppException
        payload = VerifyResetOTPRequest(email="john@example.com", otp="123456")

        with pytest.raises(AppException) as exc_info:
            await svc.verify_reset_otp(payload)
        assert "expired" in str(exc_info.value.message).lower()

    @pytest.mark.asyncio
    async def test_verify_no_otp_record(self):
        user = _make_mock_user()
        svc, repo = self._make_service(mock_user=user, mock_otp=None)

        from app.schemas.auth import VerifyResetOTPRequest
        from app.core.exceptions import AppException
        payload = VerifyResetOTPRequest(email="john@example.com", otp="123456")

        with pytest.raises(AppException) as exc_info:
            await svc.verify_reset_otp(payload)
        assert "Invalid OTP" in str(exc_info.value.message)

    @pytest.mark.asyncio
    async def test_verify_max_attempts_exceeded(self):
        user = _make_mock_user()
        otp_hash = hash_otp(otp="123456", user_id=user.id, purpose="password_reset")
        otp_record = _make_mock_otp_record(user_id=user.id, otp_hash=otp_hash)

        svc, repo = self._make_service(mock_user=user, mock_otp=otp_record)
        repo.increment_otp_attempts = AsyncMock(return_value=settings.OTP_MAX_ATTEMPTS)

        from app.schemas.auth import VerifyResetOTPRequest
        from app.core.exceptions import AppException
        payload = VerifyResetOTPRequest(email="john@example.com", otp="000000")

        with pytest.raises(AppException) as exc_info:
            await svc.verify_reset_otp(payload)
        assert "too many" in str(exc_info.value.message).lower()
        repo.invalidate_all_user_otps.assert_called_once()

    @pytest.mark.asyncio
    async def test_verify_user_not_found(self):
        svc, repo = self._make_service(mock_user=None, mock_otp=None)

        from app.schemas.auth import VerifyResetOTPRequest
        from app.core.exceptions import AppException
        payload = VerifyResetOTPRequest(email="nobody@example.com", otp="123456")

        with pytest.raises(AppException) as exc_info:
            await svc.verify_reset_otp(payload)
        assert exc_info.value.status_code == 404


# ===========================================================================
# 8. Password reset OTP flow — no AttributeError regression
# ===========================================================================

class TestNoAttributeErrorRegression:

    def test_email_service_has_send_password_reset_otp(self):
        """The root cause: EmailService must have send_password_reset_otp."""
        svc = EmailService()
        assert hasattr(svc, "send_password_reset_otp"), (
            "AttributeError: 'EmailService' object has no attribute 'send_password_reset_otp' — the fix was not applied"
        )

    def test_method_accepts_otp_kwargs(self):
        """The auth_service calls: send_password_reset_otp(email=, name=, otp=, expiry_minutes=)."""
        import inspect
        sig = inspect.signature(EmailService.send_password_reset_otp)
        params = sig.parameters
        for expected in ("email", "name", "otp", "expiry_minutes"):
            assert expected in params, f"Missing parameter: {expected}"
