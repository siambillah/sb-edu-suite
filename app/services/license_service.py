"""
Commercial Anti-Piracy & Hardware-Locked RSA-2048 Licensing Service for SB EduSuite.

Security Architecture:
- Uses asymmetric RSA-2048 + SHA-256 (PKCS#1 v1.5) digital signatures verified in pure Python
  (zero external dependencies required at runtime).
- ONLY the RSA Public Key (PUBLIC_N, PUBLIC_E) is stored in this source file.
  It is 100% safe to host this codebase publicly or privately on GitHub: nobody can forge
  a valid License Key without the creator's private key (`license_private_key.json`, kept offline).
- Supports:
  1. Hardware-Locked Client Licenses (bound to client PC's Machine ID, optional School Name lock,
     and Expiry Date or LIFETIME).
  2. Creator Cloud/Master Licenses (`mid: "*"`), signable ONLY with the private key, so the creator
     can deploy from GitHub to Render/Railway/VPS or run on any personal PC.
  3. 7-Day / 15-Student Trial Mode when unlicensed (with subtle DEMO/TRIAL watermark on prints).
"""

import base64
import hashlib
import json
import os
import platform
import uuid
from datetime import datetime, date

# Embedded RSA-2048 Public Key (SAFE to publish on GitHub; cannot sign licenses)
PUBLIC_E = 65537
PUBLIC_N = int(
    "0xc065b9839c73f5c19783f4075080c70536e005fdbc6b339fc6ebc15635071913"
    "8e939b3892062f294df4286541b5a3cdb7053fcdf96697a2808263423cec6e2a"
    "27650f19d3eda511685235215db2e0220f6f4ebb9b3150f951c06f8bce93df97"
    "44f138b0a62ca705403b994adeef643d4fa88ed2ec90e7f0ea6a2a68be408c6c"
    "86b680ce5e8837851bfd42bbef4196ea5b917b847fb1ac5fd8b4633e5b685004"
    "314c8aa6958586724c06be9390b229bb2897869c014bd933e1ba5f0744c00be6"
    "dbe9fd3c7998fd319cb94a6f558da0d1350ae1688bfc6296e9abac2cc6e769d2"
    "76d94188de05e59dd2e29015a11e20571237ecc3b40bf7a6a9e1f548ece1d285",
    16,
)

# ASN.1 DigestInfo prefix for SHA-256 (PKCS#1 v1.5)
_SHA256_DIGESTINFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

TRIAL_DAYS = 7
TRIAL_MAX_STUDENTS = 15

_CACHED_MACHINE_ID = None


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def get_machine_id() -> str:
    """Computes a stable, human-readable hardware Machine ID like `SB-A1B2-C3D4-E5F6`."""
    global _CACHED_MACHINE_ID
    if _CACHED_MACHINE_ID:
        return _CACHED_MACHINE_ID

    parts = [platform.system(), platform.machine()]

    if os.name == 'nt':
        # Windows Registry MachineGuid (stable across reboots, unique per OS install)
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
            ) as key:
                val, _ = winreg.QueryValueEx(key, "MachineGuid")
                if val:
                    parts.append(str(val).strip())
        except Exception:
            pass
    else:
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        val = f.read().strip()
                        if val:
                            parts.append(val)
                            break
                except OSError:
                    pass

    parts.append(str(uuid.getnode()))
    parts.append(platform.node())

    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest().upper()
    _CACHED_MACHINE_ID = f"SB-{digest[0:4]}-{digest[4:8]}-{digest[8:12]}"
    return _CACHED_MACHINE_ID


def _verify_rsa_sha256(message: bytes, sig_bytes: bytes) -> bool:
    """Pure-Python PKCS#1 v1.5 RSA-2048 SHA-256 signature verification."""
    k = (PUBLIC_N.bit_length() + 7) // 8
    if len(sig_bytes) != k:
        return False
    sig_int = int.from_bytes(sig_bytes, "big")
    if sig_int >= PUBLIC_N:
        return False
    em_int = pow(sig_int, PUBLIC_E, PUBLIC_N)
    em = em_int.to_bytes(k, "big")

    digest = hashlib.sha256(message).digest()
    t = _SHA256_DIGESTINFO_PREFIX + digest
    ps_len = k - len(t) - 3
    if ps_len < 8:
        return False
    expected = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
    return em == expected


def verify_license_key(license_key: str, machine_id: str = None):
    """
    Validates an SB1.<payload>.<signature> license key.
    Returns (is_valid: bool, payload_or_none: dict | None, message: str).
    """
    raw = (license_key or "").strip()
    if not raw:
        return False, None, "No license key entered."

    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "SB1":
        return False, None, "Invalid license key format (must start with SB1.)."

    try:
        payload_bytes = _b64url_decode(parts[1])
        sig_bytes = _b64url_decode(parts[2])
    except Exception:
        return False, None, "Corrupted license key encoding."

    if not _verify_rsa_sha256(payload_bytes, sig_bytes):
        return False, None, "Invalid license signature! This key is not authentic."

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return False, None, "Invalid license payload."

    cur_mid = machine_id or get_machine_id()
    lic_mid = str(payload.get("mid", "")).strip().upper()
    if lic_mid != "*" and lic_mid != cur_mid.upper():
        return False, payload, f"This license key is locked to another computer ({lic_mid}). Your Machine ID is {cur_mid}."

    exp = str(payload.get("exp", "LIFETIME")).strip().upper()
    if exp != "LIFETIME":
        try:
            exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
            if date.today() > exp_date:
                return False, payload, f"License expired on {exp}. Please renew with the software creator."
        except ValueError:
            return False, payload, "Invalid expiry format in license."

    return True, payload, "License verified successfully."


def get_license_status(setting=None, db_ext=None) -> dict:
    """
    Computes complete license & trial status for the running application.
    Checks env var `SB_LICENSE_KEY` first (ideal for cloud/GitHub deployments),
    then `SystemSetting.license_key`, then falls back to 7-day / 15-student Trial Mode.
    """
    mid = get_machine_id()
    env_key = os.environ.get("SB_LICENSE_KEY", "").strip()
    db_key = (setting.license_key or "").strip() if setting else ""
    active_key = env_key or db_key

    if active_key:
        ok, payload, msg = verify_license_key(active_key, machine_id=mid)
        if ok:
            exp_str = str(payload.get("exp", "LIFETIME"))
            days_left = None
            if exp_str.upper() != "LIFETIME":
                try:
                    days_left = max(0, (datetime.strptime(exp_str, "%Y-%m-%d").date() - date.today()).days)
                except ValueError:
                    days_left = None
            return {
                "licensed": True,
                "is_trial": False,
                "trial_expired": False,
                "days_left": days_left,
                "max_students": None,
                "machine_id": mid,
                "school_locked": bool(payload.get("lock_school", False)),
                "locked_school_name": payload.get("school") or "",
                "plan": payload.get("plan", "PRO"),
                "expiry": exp_str,
                "issued": payload.get("issued", ""),
                "modules": payload.get("modules"),
                "is_cloud_master": str(payload.get("mid", "")) == "*",
                "message": msg,
            }

    # Unlicensed -> Trial Mode (7 days, max 15 students unless demo mode is active)
    now_iso = datetime.utcnow().strftime("%Y-%m-%d")
    trial_start_str = (setting.trial_started_at or "").strip() if setting else ""
    if not trial_start_str and setting and db_ext:
        setting.trial_started_at = now_iso
        try:
            db_ext.session.commit()
        except Exception:
            db_ext.session.rollback()
        trial_start_str = now_iso

    try:
        start_dt = datetime.strptime(trial_start_str[:10], "%Y-%m-%d").date() if trial_start_str else date.today()
    except ValueError:
        start_dt = date.today()

    is_demo = bool(setting and getattr(setting, "is_demo_mode", False))
    elapsed = max(0, (date.today() - start_dt).days)
    days_left = TRIAL_DAYS if is_demo else max(0, TRIAL_DAYS - elapsed)
    trial_expired = False if is_demo else (elapsed >= TRIAL_DAYS)

    return {
        "licensed": False,
        "is_trial": True,
        "trial_expired": trial_expired,
        "days_left": days_left,
        "max_students": TRIAL_MAX_STUDENTS,
        "machine_id": mid,
        "school_locked": False,
        "locked_school_name": "",
        "plan": "TRIAL",
        "expiry": f"{days_left} days left" if not trial_expired else "EXPIRED",
        "issued": trial_start_str,
        "modules": None,
        "is_cloud_master": False,
        "message": (
            f"Trial Mode Active ({days_left} days remaining, max {TRIAL_MAX_STUDENTS} students)"
            if not trial_expired
            else "7-Day Trial Expired! Please activate a valid License Key."
        ),
    }
