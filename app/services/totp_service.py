"""
Phase 7.5: 100% Offline Pure-Python RFC 6238 TOTP (2FA Authenticator App) Service.
Compatible with Google Authenticator, Microsoft Authenticator, Authy & FreeOTP.
Zero external dependencies!
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Generates a random Base32-encoded TOTP secret (160-bit RFC 6238 standard)."""
    raw = secrets.token_bytes(num_bytes)
    return base64.b32encode(raw).decode('ascii').rstrip('=')


def _decode_b32(secret: str) -> bytes:
    clean = ''.join(ch for ch in (secret or '').strip().upper() if ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567')
    if not clean:
        raise ValueError('Invalid Base32 TOTP secret')
    pad_len = (-len(clean)) % 8
    return base64.b32decode(clean + ('=' * pad_len), casefold=True)


def generate_totp_code(secret: str, *, for_time: int | None = None, step: int = 30, digits: int = 6) -> str:
    """Computes a 6-digit RFC 6238 TOTP code for `for_time` (defaults to current UNIX timestamp)."""
    key = _decode_b32(secret)
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step
    msg = struct.pack('>Q', counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f"{code_int:0{digits}d}"


def verify_totp_code(secret: str, code: str, *, for_time: int | None = None, step: int = 30, window: int = 1) -> bool:
    """Verifies a 6-digit TOTP code allowing ±`window` time steps for clock skew."""
    clean_code = ''.join(ch for ch in str(code or '').strip() if ch.isdigit())
    if len(clean_code) != 6:
        return False
    ts = int(time.time()) if for_time is None else int(for_time)
    try:
        for delta in range(-window, window + 1):
            expected = generate_totp_code(secret, for_time=ts + (delta * step), step=step)
            if hmac.compare_digest(clean_code, expected):
                return True
    except Exception:
        return False
    return False


def build_otpauth_uri(secret: str, account_name: str, issuer: str = 'SB EduSuite') -> str:
    """Builds standard `otpauth://totp/...` URI for QR scanning by Authenticator apps."""
    safe_issuer = (issuer or 'SB EduSuite').strip()[:60]
    safe_acct = (account_name or 'user').strip()[:80]
    label = quote(f"{safe_issuer}:{safe_acct}")
    return f"otpauth://totp/{label}?secret={quote(secret)}&issuer={quote(safe_issuer)}&algorithm=SHA1&digits=6&period=30"
