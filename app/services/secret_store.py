"""Lightweight at-rest encryption for user-configured API keys stored in SQLite."""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

_PREFIX = "enc:v1:"


def _fernet() -> Fernet:
    from app.config import config

    seed = f"{config.auth.jwt_secret}|{config.storage.db_path}|matrix-secret-v1".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a non-empty secret string for database storage."""
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    token = _fernet().encrypt(clean.encode("utf-8")).decode("ascii")
    return f"{_PREFIX}{token}"


def decrypt_secret(stored: str | None) -> str | None:
    """Decrypt a stored secret; raw plaintext values are ignored for safety."""
    if not stored or not isinstance(stored, str) or not stored.startswith(_PREFIX):
        return None
    token = stored[len(_PREFIX) :].encode("ascii")
    try:
        value = _fernet().decrypt(token).decode("utf-8").strip()
        return value or None
    except (InvalidToken, ValueError):
        return None
