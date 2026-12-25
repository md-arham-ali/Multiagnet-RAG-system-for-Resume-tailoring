"""
Secret handling for the auth stores: token hashes and password hashes.
Batch B2 of `backend/user_admin_batches.md` (S1, S2, S3). No FastAPI import, no
database access, no tables: pure functions, written once here before any
password principal exists, so B4 (admin) and B5 (users) reuse them rather
than each growing a copy.

Two kinds of secret, two kinds of hash, on purpose:

- **Bearer tokens and session ids** (`hash_secret`): 256 random bits made by
  `secrets.token_urlsafe(32)`. Nobody can guess one, so a plain SHA-256 is the
  right hash - one fast call per request. A slow KDF here would cost every API
  call and protect nothing, because there is no dictionary to attack.
- **Passwords** (`hash_password`): chosen by people, so guessable. PBKDF2-HMAC-
  SHA256, 600,000 iterations (OWASP's 2023 floor for this function), a fresh
  16-byte salt per password. Slow on purpose: a leaked database costs an
  attacker that much per guess.

The stored password string carries its own algorithm, iteration count and
salt (`pbkdf2_sha256$600000$<salt hex>$<hash hex>`). `verify_password` reads the
count back from the string, so raising `PASSWORD_ITERATIONS` later never locks
anyone out: old hashes verify at their own count, new ones use the new count.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

TOKEN_PREFIX_LEN = 6            # display only, never authenticates (see token_prefix)

PASSWORD_ALGORITHM = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 600_000
PASSWORD_SALT_BYTES = 16
# Ceiling on an iteration count READ from a stored hash (see _parse).
MAX_STORED_ITERATIONS = 10 * PASSWORD_ITERATIONS
# Provisional (B0 has not decided): the Frontend lane's proposal in
# backend/bugs.md "2026-11-17 (B2 spec)". The maximum is a CPU bound, not a
# security rule: every character goes through 600k HMAC rounds' input, and an
# unbounded password field is a cheap way to burn server time.
PASSWORD_MIN = 10
PASSWORD_MAX = 128


class PasswordError(ValueError):
    """A password that cannot be accepted (too short / too long). The message
    is shown to the user, so it is a plain sentence naming the limit."""


def hash_secret(raw: str) -> str:
    """SHA-256 hex of a token or session id - the only form ever stored.

    UTF-8 bytes, so any presented string hashes (a non-ASCII paste is simply a
    hash nothing matches: a 401, never a 500 - bug#63 item 1, DEC-164).
    `surrogatepass` so even a lone surrogate from a malformed client hashes
    instead of raising.
    """
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def token_prefix(raw: str) -> str:
    """The first few characters of a raw token, kept beside its hash so an
    admin can tell two tokens apart in a list. Only ever taken at issue time
    (the raw value exists nowhere afterwards), and never used to authenticate:
    6 url-safe characters are 36 of the token's 256 bits."""
    return raw[:TOKEN_PREFIX_LEN]


def check_password_policy(password: str) -> None:
    """Raise PasswordError if `password` is outside the length limits.
    Length only: composition rules push people to predictable patterns."""
    if not isinstance(password, str) or len(password) < PASSWORD_MIN:
        raise PasswordError(f"Password must be at least {PASSWORD_MIN} characters.")
    if len(password) > PASSWORD_MAX:
        raise PasswordError(f"Password must be {PASSWORD_MAX} characters or fewer.")


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8", "surrogatepass"),
                               salt, iterations)


def hash_password(password: str) -> str:
    """A storable hash of `password`, after the policy check (S1)."""
    check_password_policy(password)
    salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
    digest = _derive(password, salt, PASSWORD_ITERATIONS)
    return f"{PASSWORD_ALGORITHM}${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def _parse(stored: str) -> tuple[int, bytes, bytes] | None:
    """(iterations, salt, digest) from a stored string, or None if it is not
    one this module wrote. Never raises: a damaged row must read as "wrong
    password", not as a 500 that tells the caller the row is special.

    The iteration count is bounded on both ends (review 2026-11-22): above
    2**31 `pbkdf2_hmac` raises OverflowError (a 500 at login), and anything
    merely huge would pin a worker for minutes per attempt. Up to 10x the
    current cost still verifies, so a hash made under an older or modestly
    raised count keeps working. A non-str row (a BLOB) reads as damaged too.
    """
    if not isinstance(stored, str):
        return None
    try:
        algorithm, iterations, salt_hex, digest_hex = stored.split("$")
        if algorithm != PASSWORD_ALGORITHM:
            return None
        rounds = int(iterations)
        if not 1 <= rounds <= MAX_STORED_ITERATIONS:
            return None
        return rounds, bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
    except (AttributeError, TypeError, ValueError):
        return None


def verify_password(password: str, stored: str) -> bool:
    """True when `password` matches `stored`. Constant-time comparison.

    No policy check here: a password set under older limits must still verify.
    Only an oversized input is refused before hashing, for the CPU reason above.
    """
    parsed = _parse(stored)
    if parsed is None or not isinstance(password, str) or len(password) > PASSWORD_MAX:
        return False
    iterations, salt, digest = parsed
    try:
        derived = _derive(password, salt, iterations)
    except (OverflowError, ValueError):
        return False
    return hmac.compare_digest(derived, digest)


# A real hash of a random string nobody knows, made once per process, at the
# current iteration count. `check_password` verifies against it when there is
# no account, so "no such name" costs the same full KDF as "wrong password".
_DUMMY_HASH: str | None = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(24))
    return _DUMMY_HASH


def check_password(password: str, stored: str | None) -> bool:
    """The one function a login route calls (S3).

    `stored` is the account's hash, or None when the name has no account. Both
    paths run one PBKDF2 at the current cost, so the response time does not
    tell a caller whether a name exists. (The very first unknown-name call in a
    process also builds the dummy hash, a second KDF, once.) Returns a bool and nothing else:
    the route answers every failure with the same message.

    Extracted here, before any login route exists, because this is the guard
    that silently disappears when login code is copied for a second kind of
    account: forget the dummy pass and an unknown name answers in microseconds.
    """
    if stored is None:
        verify_password(password, _dummy_hash())
        return False
    return verify_password(password, stored)
