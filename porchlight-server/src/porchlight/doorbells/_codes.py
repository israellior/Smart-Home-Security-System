"""The two codes a person types to get onto a doorbell: the claim code on new
hardware, which makes them its owner, and a share code its owner hands out,
which makes others members. Node's utils/claimCode.js and utils/shareCode.js:
the same alphabet, the same shapes, the same forgiving way of reading what
was typed.

A claim code is stored only as an HMAC of it under the server's key (Node's
CLAIM_CODE_PEPPER), so a copy of the database can't be turned back into
codes, and Python and Node hash the same code the same way.
"""

import hashlib
import hmac
import re
import secrets

from porchlight.shared.database import js_length, js_string

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
"""No 0 or O, no 1, I or L: nothing to misread off a label."""

CODE_LENGTH = 6
SHARE_PREFIX = "PORCH"

KEY_LENGTH = 16
"""The shortest claim-code key Node accepts."""

_NOT_CODE = re.compile(r"[^A-Z0-9]")


def _typed(value: object) -> str:
    """Node's String(value ?? '') in upper case, with all but A-Z and 0-9 gone,
    so "porch-k3j 9xq" and "PORCHK3J9XQ" are the same."""
    text = "" if value is None else js_string(value)
    return _NOT_CODE.sub("", text.upper())


def new_share_code() -> str:
    """PORCH- and six random letters and digits."""
    return f"{SHARE_PREFIX}-" + "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def share_code(typed: object) -> str:
    """What was typed as a share code, as it's stored (PORCH-XXXXXX), or ""
    when nothing is left of it. Typing the PORCH part is optional."""
    cleaned = _typed(typed)
    body = cleaned.removeprefix(SHARE_PREFIX)
    return f"{SHARE_PREFIX}-{body}" if body else ""


def claim_code(typed: object) -> str:
    """What was typed as a claim code, tidied: upper case, letters and digits only."""
    return _typed(typed)


def is_claim_code(typed: object) -> bool:
    """Whether it has a claim code's shape: six of the alphabet's characters."""
    code = claim_code(typed)
    return len(code) == CODE_LENGTH and all(character in ALPHABET for character in code)


def usable_key(key: str | None) -> str | None:
    """The key, if it's long enough to hash claim codes with (Node's
    claimCodeConfigured); otherwise None, and claiming is off."""
    return key if key is not None and js_length(key) >= KEY_LENGTH else None


def claim_hash(key: str, typed: object) -> str:
    """The code as stored: HMAC-SHA256 under the key, in hex, as Node's hashClaimCode."""
    return hmac.new(key.encode("utf-8"), claim_code(typed).encode("utf-8"), hashlib.sha256).hexdigest()
