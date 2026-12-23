"""Operator passwords: Argon2id hashing and length rules (docs/internals/authentication.md)."""

import threading
from collections.abc import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# argon2-cffi's defaults: RFC 9106's low-memory profile (64 MiB, t=3, p=4), above
# OWASP's minimum for Argon2id.
_HASHER = PasswordHasher()
MIN_PASSWORD_LENGTH = 15
# Bounds the hashing work an unauthenticated request can ask for.
MAX_PASSWORD_LENGTH = 256
# Each hash takes 64 MiB: at most this many run at once, whatever the number of
# clients, so memory stays bounded. Beyond it, HashingBusy (answered with 503).
MAX_CONCURRENT_HASHES = 4
HASH_WAIT_SECONDS = 2.0
_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_HASHES)


class HashingBusy(RuntimeError):
    """Every hashing slot stayed busy: try again later."""


def _with_slot[T](work: Callable[[], T]) -> T:
    if not _SLOTS.acquire(timeout=HASH_WAIT_SECONDS):
        raise HashingBusy("Too many sign-ins at once.")
    try:
        return work()
    finally:
        _SLOTS.release()


# Verified against when the account does not exist, so that a login takes the same
# time whether or not the email is registered.
_DUMMY_HASH = _HASHER.hash("swairm-dummy-password-for-timing")


def check_password_rules(password: str) -> None:
    """Raise ValueError if the password is too short or too long."""
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(
            f"The password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters long."
        )


def hash_password(password: str) -> str:
    check_password_rules(password)
    return _with_slot(lambda: _HASHER.hash(password))


def verify_password(password_hash: str | None, password: str) -> bool:
    """True if the password matches; with no hash, spend the same time and return False."""
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        matches = _with_slot(lambda: _HASHER.verify(password_hash or _DUMMY_HASH, password))
        return matches and password_hash is not None
    except VerificationError, InvalidHashError:
        return False


def needs_rehash(password_hash: str) -> bool:
    return _HASHER.check_needs_rehash(password_hash)
