"""HMAC-SHA256 webhook signatures.

The signature is computed over the *raw* request body, so the handler must
read the body as bytes and validate before parsing. Comparison is constant
time.
"""

from __future__ import annotations

import hashlib
import hmac


def sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify(body: bytes, secret: str, provided: str | None) -> bool:
    if not provided:
        return False
    # Tolerate the common "sha256=" prefix some vendors send.
    candidate = provided.split("=", 1)[1] if provided.startswith("sha256=") else provided
    return hmac.compare_digest(sign(body, secret), candidate.strip())
