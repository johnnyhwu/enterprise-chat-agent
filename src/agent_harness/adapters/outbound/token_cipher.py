"""AES-256-GCM AEAD credential cipher with key rotation support (Phase 2, spec §21.5).

Stored SSO tokens for scheduled timers are NEVER written in plaintext. Each encryption
uses a fresh 96-bit cryptographic random nonce and binds ``AAD = f"{user_id}:{timer_id}"``
so ciphertext cannot be transplanted across tenants or rows.
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Mapping

from agent_harness.domain.errors import AuthenticationError, ValidationError
from agent_harness.domain.runtime import EncryptedTokenBlob

__all__ = ["AesGcmTokenCipher", "build_timer_aad", "derive_dev_key"]


def build_timer_aad(user_id: str, timer_id: str) -> str:
    if not user_id or not timer_id:
        raise ValidationError("user_id and timer_id are required to build AAD")
    return f"{user_id}:{timer_id}"


def derive_dev_key(secret: str) -> bytes:
    """Derive a 32-byte AES-256 key from a secret string (env var / K8s Secret)."""
    if not secret:
        raise ValidationError("cipher key secret must be non-empty")
    try:
        raw = base64.urlsafe_b64decode(secret.encode("ascii"))
        if len(raw) == 32:
            return raw
    except Exception:
        pass
    return hashlib.sha256(secret.encode("utf-8")).digest()


class AesGcmTokenCipher:
    """``TokenCipherPort`` backed by ``cryptography`` AES-256-GCM with multi-key rotation."""

    def __init__(
        self,
        keys: Mapping[str, bytes],
        *,
        active_key_version: str | None = None,
    ) -> None:
        if not keys:
            raise ValidationError("AesGcmTokenCipher requires at least one 32-byte key")
        for ver, key in keys.items():
            if not ver or len(key) != 32:
                raise ValidationError(f"key {ver!r} must be 32 bytes for AES-256-GCM")
        self._keys = dict(keys)
        self._active = active_key_version or next(iter(keys))
        if self._active not in self._keys:
            raise ValidationError(f"active_key_version {self._active!r} not in keyring")

    @classmethod
    def from_secret(cls, secret: str, *, key_version: str = "v1") -> AesGcmTokenCipher:
        return cls({key_version: derive_dev_key(secret)}, active_key_version=key_version)

    def encrypt(self, plaintext: str, *, aad: str) -> EncryptedTokenBlob:
        if not isinstance(plaintext, str) or not plaintext:
            raise ValidationError("token plaintext must be non-empty")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = os.urandom(12)
        aesgcm = AESGCM(self._keys[self._active])
        ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
        return EncryptedTokenBlob(
            ciphertext=ciphertext,
            nonce=nonce,
            key_version=self._active,
        )

    def decrypt(self, blob: EncryptedTokenBlob, *, aad: str) -> str:
        key = self._keys.get(blob.key_version)
        if key is None:
            raise AuthenticationError(f"unknown token encryption key_version {blob.key_version!r}")
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        aesgcm = AESGCM(key)
        try:
            raw = aesgcm.decrypt(blob.nonce, blob.ciphertext, aad.encode("utf-8"))
            return raw.decode("utf-8")
        except (InvalidTag, ValueError, TypeError) as exc:
            # a malformed / truncated nonce or ciphertext (corrupt row) is an unusable
            # credential exactly like a failed tag: callers pause for re-auth instead of
            # retrying a token that can never decrypt (UnicodeDecodeError is a ValueError)
            raise AuthenticationError("encrypted token failed AEAD verification") from exc
