"""Settings password: PBKDF2 hashes only, the plain password is never stored (the repository is public)."""

from __future__ import annotations

import hashlib
import hmac
import os
import time

ITERATIONS = 300_000
# Hash of the default settings password (given by the owner, not written in the source).
DEFAULT_PASSWORD_HASH = "5e0baf40b05ffcffc15f59d2adaf0849$4354079da95c698190abb47ec9ab2e8fa05f0e376ddd425f3dfe3e80ea45304b"
MAX_FAILURES = 5
LOCKOUT_SECONDS = 60


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    candidate = hash_password(password, salt).split("$", 1)[1]
    return hmac.compare_digest(candidate, digest_hex)


class PasswordGate:
    """Counts wrong passwords and blocks further tries for a minute after MAX_FAILURES."""

    def __init__(self) -> None:
        self.failures = 0
        self.locked_until = 0.0

    def seconds_locked(self) -> int:
        return max(0, round(self.locked_until - time.monotonic()))

    def check(self, password: str, stored_hash: str) -> bool:
        if self.seconds_locked():
            return False
        if verify_password(password, stored_hash or DEFAULT_PASSWORD_HASH):
            self.failures = 0
            return True
        self.failures += 1
        if self.failures >= MAX_FAILURES:
            self.failures = 0
            self.locked_until = time.monotonic() + LOCKOUT_SECONDS
        return False
