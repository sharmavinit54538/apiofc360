"""Biometric embedding encryption, rotation, and controlled migration utilities.

Ensures 128-dimensional facial biometric vectors are encrypted at rest using a
dedicated BIOMETRIC_ENCRYPTION_KEY (no hardcoded fallback secret), versioned
with key fingerprints, never leaked in API responses/logs, and safely migratable
from legacy encrypted payloads.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
from typing import Any, List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

logger = logging.getLogger(__name__)

CURRENT_PAYLOAD_ENCODING = "fernet_aes256_v2"
LEGACY_PAYLOAD_ENCODING = "fernet_aes256"


class BiometricEncryptionError(RuntimeError):
    """Raised when biometric encryption key configuration or ciphertext integrity fails."""


class BiometricDecryptionError(BiometricEncryptionError):
    """Raised when stored encrypted biometric data cannot be decrypted with configured keys."""


def _unwrap_secret(value: Any) -> str:
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return str(value or "").strip()


def _parse_key_list(raw: str) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return [part.strip() for part in text.split(",") if part.strip()]


def _validate_fernet_key(key_text: str) -> Fernet:
    try:
        return Fernet(key_text.encode("ascii"))
    except Exception as exc:
        raise BiometricEncryptionError(
            "BIOMETRIC_ENCRYPTION_KEY must be a valid URL-safe base64 32-byte Fernet key."
        ) from exc


def _key_fingerprint(key_text: str) -> str:
    return hashlib.sha256(b"ofc360:bio-key-id:v2\x00" + key_text.encode("ascii")).hexdigest()[:12]


def _configured_primary_keys() -> list[str]:
    raw = _unwrap_secret(getattr(settings, "BIOMETRIC_ENCRYPTION_KEY", ""))
    if not raw:
        raw = os.getenv("BIOMETRIC_ENCRYPTION_KEY", "").strip()
    return _parse_key_list(raw)


def _get_fernet() -> Fernet:
    """Return the active Fernet cipher from BIOMETRIC_ENCRYPTION_KEY. Fail closed if missing."""
    keys = _configured_primary_keys()
    if not keys:
        raise BiometricEncryptionError("Biometric encryption key is not configured.")
    return _validate_fernet_key(keys[0])


def _get_active_ring() -> list[Tuple[str, Fernet]]:
    keys = _configured_primary_keys()
    if not keys:
        raise BiometricEncryptionError("Biometric encryption key is not configured.")
    ring: list[Tuple[str, Fernet]] = []
    for key_text in keys:
        ring.append((_key_fingerprint(key_text), _validate_fernet_key(key_text)))
    return ring


def _derive_legacy_secret_fernet(secret_text: str) -> Fernet:
    """Derive legacy SHA-256 Fernet cipher strictly from an explicitly supplied legacy secret."""
    key_bytes = hashlib.sha256(secret_text.encode("utf-8")).digest()
    url_safe_key = base64.urlsafe_b64encode(key_bytes)
    return Fernet(url_safe_key)


def _get_legacy_fernets(extra_legacy_keys: Optional[list[str]] = None) -> list[Fernet]:
    """Build configured legacy read ciphers strictly from explicit settings/arguments."""
    candidates: list[str] = []
    raw_legacy = _unwrap_secret(getattr(settings, "BIOMETRIC_LEGACY_ENCRYPTION_KEYS", ""))
    if not raw_legacy:
        raw_legacy = os.getenv("BIOMETRIC_LEGACY_ENCRYPTION_KEYS", "").strip()
    candidates.extend(_parse_key_list(raw_legacy))

    if extra_legacy_keys:
        candidates.extend([str(k).strip() for k in extra_legacy_keys if str(k).strip()])

    # If the environment's app SECRET_KEY was explicitly configured (>=32 chars), allow
    # controlled read-fallback for pre-A09 rows encrypted under SECRET_KEY. Never use hardcoded literals.
    app_secret = _unwrap_secret(getattr(settings, "SECRET_KEY", ""))
    if app_secret and len(app_secret) >= 32:
        candidates.append(f"secret_sha256:{app_secret}")

    fernets: list[Fernet] = []
    for item in candidates:
        if item.startswith("secret_sha256:"):
            fernets.append(_derive_legacy_secret_fernet(item[len("secret_sha256:"):]))
            continue
        try:
            fernets.append(Fernet(item.encode("ascii")))
        except Exception:
            if len(item.encode("utf-8")) >= 32:
                fernets.append(_derive_legacy_secret_fernet(item))
    return fernets


def active_biometric_key_id() -> str:
    """Return the safe 12-character fingerprint for the active biometric write key."""
    return _get_active_ring()[0][0]


def encrypt_face_embedding(embedding: List[float]) -> dict:
    """Encrypt a 128-dimensional face embedding into a versioned encrypted wrapper.

    Structure (v2):
    {
        "_enc": "fernet_aes256_v2",
        "v": 2,
        "key_id": "<12-char key fingerprint>",
        "data": "<ciphertext_token>"
    }
    """
    if not embedding or not isinstance(embedding, list):
        raise ValueError("Valid face embedding list of floats is required.")

    clean_floats: list[float] = []
    for val in embedding:
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("Face embedding contains non-finite numeric values.")
        clean_floats.append(num)

    ring = _get_active_ring()
    key_id, fernet = ring[0]
    raw_json = json.dumps(clean_floats)
    encrypted_token = fernet.encrypt(raw_json.encode("utf-8")).decode("utf-8")

    return {
        "_enc": CURRENT_PAYLOAD_ENCODING,
        "v": 2,
        "key_id": key_id,
        "data": encrypted_token,
    }


def _extract_vector_from_list(items: list[Any]) -> Optional[List[float]]:
    try:
        vec = [float(x) for x in items]
    except (ValueError, TypeError) as exc:
        raise BiometricDecryptionError("Legacy biometric embedding contains invalid numbers.") from exc
    if any(not math.isfinite(x) for x in vec):
        raise BiometricDecryptionError("Legacy biometric embedding contains non-finite numbers.")
    return vec


def decrypt_face_embedding(
    payload: Any,
    *,
    legacy_keys: Optional[list[str]] = None,
) -> Optional[List[float]]:
    """Decrypt stored face embedding payload. Fail closed when configured key is missing.

    Supports:
    - Versioned v2 wrapper: {"_enc": "fernet_aes256_v2", "v": 2, "key_id": "...", "data": "..."}
    - Legacy v1 wrapper: {"_enc": "fernet_aes256", "data": "..."}
    - Ciphertext wrapper / raw Fernet token string
    - Legacy unencrypted list of floats (read-only backward compatibility)
    """
    if not payload:
        return None

    # Always verify active key configuration first so a missing key fails closed even before reading rows.
    active_ring = _get_active_ring()

    if isinstance(payload, list):
        return _extract_vector_from_list(payload)

    ciphertext: Optional[str] = None
    if isinstance(payload, dict):
        enc_kind = payload.get("_enc")
        if enc_kind in (CURRENT_PAYLOAD_ENCODING, LEGACY_PAYLOAD_ENCODING) and "data" in payload:
            ciphertext = str(payload["data"])
        elif "ciphertext" in payload:
            ciphertext = str(payload["ciphertext"])
        elif "data" in payload:
            ciphertext = str(payload["data"])
    elif isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict) and ("data" in parsed or "ciphertext" in parsed):
                ciphertext = str(parsed.get("data") or parsed.get("ciphertext"))
            elif isinstance(parsed, list):
                return _extract_vector_from_list(parsed)
        except Exception:
            ciphertext = payload

    if not ciphertext:
        raise BiometricDecryptionError("Stored biometric payload has unrecognized format.")

    token_bytes = ciphertext.encode("utf-8")
    for _, fernet in active_ring:
        try:
            decrypted_bytes = fernet.decrypt(token_bytes)
            embedding_list = json.loads(decrypted_bytes.decode("utf-8"))
            if isinstance(embedding_list, list):
                return _extract_vector_from_list(embedding_list)
        except InvalidToken:
            continue
        except BiometricDecryptionError:
            raise
        except Exception as exc:
            logger.error("Corrupted decrypted biometric payload: %s", type(exc).__name__)
            raise BiometricDecryptionError("Stored biometric embedding is corrupted.") from exc

    for legacy_fernet in _get_legacy_fernets(legacy_keys):
        try:
            decrypted_bytes = legacy_fernet.decrypt(token_bytes)
            embedding_list = json.loads(decrypted_bytes.decode("utf-8"))
            if isinstance(embedding_list, list):
                return _extract_vector_from_list(embedding_list)
        except InvalidToken:
            continue
        except BiometricDecryptionError:
            raise
        except Exception as exc:
            logger.error("Corrupted legacy decrypted biometric payload: %s", type(exc).__name__)
            raise BiometricDecryptionError("Stored biometric embedding is corrupted.") from exc

    logger.error("Failed to decrypt biometric embedding with active or configured legacy keys.")
    raise BiometricDecryptionError("Enrolled biometric template cannot be decrypted with the configured keys.")


def needs_biometric_reencryption(payload: Any) -> bool:
    """Return True if the biometric payload is legacy or encrypted under a non-active key."""
    if not payload:
        return False
    if not isinstance(payload, dict):
        return True
    if payload.get("_enc") != CURRENT_PAYLOAD_ENCODING or payload.get("v") != 2:
        return True
    return payload.get("key_id") != active_biometric_key_id()


def migrate_biometric_payload(
    payload: Any,
    *,
    legacy_keys: Optional[list[str]] = None,
) -> Tuple[Optional[dict], bool]:
    """Idempotently re-encrypt a legacy/rotated embedding payload under active v2 key and verify round-trip.

    Returns (new_payload, changed). Raises BiometricEncryptionError on missing key or undecryptable payload;
    never discards undecryptable embeddings.
    """
    if not payload:
        return None, False

    if not needs_biometric_reencryption(payload):
        # Verify existing v2 payload still decrypts cleanly with active key.
        vec = decrypt_face_embedding(payload, legacy_keys=legacy_keys)
        if not vec:
            raise BiometricDecryptionError("Encrypted embedding decrypted to empty vector.")
        return payload, False

    plain_vector = decrypt_face_embedding(payload, legacy_keys=legacy_keys)
    if not plain_vector:
        raise BiometricDecryptionError("Cannot migrate empty or undecryptable embedding.")

    migrated = encrypt_face_embedding(plain_vector)
    verified = decrypt_face_embedding(migrated)
    if not verified or len(verified) != len(plain_vector):
        raise BiometricEncryptionError("Migrated embedding failed post-write decrypt verification.")
    for a, b in zip(plain_vector, verified):
        if abs(a - b) > 1e-9:
            raise BiometricEncryptionError("Migrated embedding round-trip mismatch.")

    return migrated, True
