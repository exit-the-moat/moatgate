"""RFC 6238 TOTP 2FA & single-use recovery codes (pure Python stdlib)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse


def generate_secret(n_bytes: int = 20) -> str:
    """Return an unpadded Base32 secret suitable for Google Authenticator / Authy / Bitwarden."""
    return base64.b32encode(secrets.token_bytes(n_bytes)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    norm = secret.strip().replace(" ", "").upper()
    pad = (-len(norm)) % 8
    return base64.b32decode(norm + ("=" * pad), casefold=True)


def hotp_code(secret: str, counter: int, digits: int = 6) -> str:
    key = _decode_secret(secret)
    msg = struct.pack(">Q", int(counter))
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp_code(secret: str, ts: float | None = None, period: int = 30, digits: int = 6) -> str:
    t = time.time() if ts is None else float(ts)
    return hotp_code(secret, int(t // period), digits=digits)


def verify_totp(secret: str, code: str, *, window: int = 1, last_step: int | None = None,
                ts: float | None = None, period: int = 30, digits: int = 6) -> int | None:
    """Verify a 6-digit TOTP code within ``+-window`` time steps, rejecting replay of ``last_step`` or earlier."""
    clean = "".join(ch for ch in (code or "") if ch in "0123456789")
    if len(clean) != digits:
        return None
    clean_bytes = clean.encode("utf-8")
    t = time.time() if ts is None else float(ts)
    now_step = int(t // period)
    for offset in range(-window, window + 1):
        step = now_step + offset
        if step < 0:
            continue
        if last_step is not None and step <= last_step:
            continue
        expected = hotp_code(secret, step, digits=digits)
        if hmac.compare_digest(clean_bytes, expected.encode("utf-8")):
            return step
    return None


def provisioning_uri(secret: str, username: str, issuer: str = "Moatgate") -> str:
    label = urllib.parse.quote(f"{issuer}:{username}")
    q = urllib.parse.urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": 30})
    return f"otpauth://totp/{label}?{q}"


def generate_recovery_codes(count: int = 8) -> list[str]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    out = []
    for _ in range(count):
        raw = "".join(secrets.choice(alphabet) for _ in range(8))
        out.append(f"{raw[:4]}-{raw[4:]}")
    return out


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def hash_recovery_code(code: str) -> str:
    return hashlib.sha256(normalize_recovery_code(code).encode("utf-8")).hexdigest()
