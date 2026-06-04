from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any


PBKDF2_ITERATIONS = 390_000
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations_raw, salt_raw, digest_raw = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_raw)
        salt = base64.urlsafe_b64decode(salt_raw.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_raw.encode("ascii"))
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def sign_session(payload: dict[str, Any], secret_key: str) -> str:
    body = dict(payload)
    body.setdefault("iat", int(time.time()))
    encoded = _b64(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(secret_key.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256)
    return f"{encoded}.{_b64(signature.digest())}"


def verify_session(token: str, secret_key: str) -> dict[str, Any] | None:
    try:
        encoded, signature_raw = token.split(".", 1)
        expected = hmac.new(
            secret_key.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
        ).digest()
        actual = _unb64(signature_raw)
        if not hmac.compare_digest(actual, expected):
            return None
        payload = json.loads(_unb64(encoded).decode("utf-8"))
        issued_at = int(payload.get("iat", 0))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if issued_at <= 0 or int(time.time()) - issued_at > SESSION_MAX_AGE_SECONDS:
        return None
    return payload

