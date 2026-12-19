import hashlib
import hmac
import secrets


def new_management_token() -> str:
    """Random secret given to whoever creates a link; proves ownership later."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Store only a hash. Tokens are 256-bit random values, so a fast hash is
    fine (unlike human passwords, they can't be brute-forced)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str, stored_hash: str | None) -> bool:
    if not stored_hash:
        return False
    return hmac.compare_digest(hash_token(token), stored_hash)


def api_key_matches(provided: str, expected: str | None) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
