"""
SB Result App — Creator's Private License Key Generator Tool
============================================================
KEEP `license_private_key.json` STRICTLY PRIVATE ON YOUR OWN PC!
NEVER share `license_private_key.json` with clients or commit it to GitHub.

Usage examples:
  1. Interactive mode:
     python tools/license_keygen.py

  2. Client Lifetime License (Hardware-Locked + School Name Locked):
     python tools/license_keygen.py --mid SB-XXXX-XXXX-XXXX --school "ABC Ideal School" --lifetime --lock-school

  3. Client 1-Year License:
     python tools/license_keygen.py --mid SB-XXXX-XXXX-XXXX --school "ABC Ideal School" --days 365 --lock-school

  4. Creator's Cloud / GitHub Master License (for your own online Render/VPS deployments):
     python tools/license_keygen.py --cloud-master --school "Creator Master" --lifetime
"""

import argparse
import base64
import hashlib
import json
import os
import sys
from datetime import date, timedelta

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app.services.module_service import MODULES, parse_enabled_modules  # noqa: E402

DEFAULT_PRIV_KEY_PATH = os.path.join(ROOT_DIR, 'license_private_key.json')
_SHA256_DIGESTINFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64url_encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def load_private_key(path: str):
    if not os.path.isfile(path):
        print(f"ERROR: Private key file not found at: {path}")
        print("Keep your `license_private_key.json` safely in the project root on your creator PC.")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return int(data["n"], 16), int(data["e"]), int(data["d"], 16)


def sign_license_payload(payload: dict, priv_key_path: str = DEFAULT_PRIV_KEY_PATH) -> str:
    n, _, d = load_private_key(priv_key_path)
    k = (n.bit_length() + 7) // 8
    payload_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(payload_bytes).digest()
    t = _SHA256_DIGESTINFO_PREFIX + digest
    ps_len = k - len(t) - 3
    em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
    em_int = int.from_bytes(em, "big")
    sig_int = pow(em_int, d, n)
    sig_bytes = sig_int.to_bytes(k, "big")
    return f"SB1.{_b64url_encode(payload_bytes)}.{_b64url_encode(sig_bytes)}"


def main():
    parser = argparse.ArgumentParser(description="SB Result App — Official License Key Generator")
    parser.add_argument("--mid", help="Client Machine ID (e.g. SB-A1B2-C3D4-E5F6)")
    parser.add_argument("--cloud-master", action="store_true", help="Generate Creator Cloud/Wildcard key (mid='*')")
    parser.add_argument("--school", default="", help="School Name to bind")
    parser.add_argument("--lock-school", action="store_true", help="Lock School Name in Settings to this name")
    parser.add_argument("--days", type=int, default=365, help="Validity in days (ignored if --lifetime is set)")
    parser.add_argument("--lifetime", action="store_true", help="Issue Lifetime License")
    parser.add_argument("--plan", default="PRO", help="Plan name (STARTER / STANDARD / PRO / ENTERPRISE / CUSTOM / LIFETIME)")
    parser.add_argument("--modules", default="", help="Optional comma-separated enabled module keys (e.g. core,results_cards,fees_accounting)")
    parser.add_argument("--keyfile", default=DEFAULT_PRIV_KEY_PATH, help="Path to license_private_key.json")
    args = parser.parse_args()

    raw_modules = (args.modules or "").strip()

    if not args.mid and not args.cloud_master:
        print("=== SB Result App — Creator License Key Generator ===")
        mid = input("Enter Client Machine ID (or '*' for Cloud Master): ").strip().upper()
        school = input("Enter School Name (optional): ").strip()
        lock_ans = input("Lock School Name in Settings? (y/N): ").strip().lower() == "y"
        life_ans = input("Lifetime License? (Y/n): ").strip().lower() != "n"
        if life_ans:
            exp = "LIFETIME"
            plan = "LIFETIME"
        else:
            days = int(input("Validity in days (e.g. 365): ").strip() or "365")
            exp = (date.today() + timedelta(days=days)).strftime("%Y-%m-%d")
            plan = "PRO"
        if not raw_modules:
            raw_modules = input(
                "Restrict Modules (comma-separated, leave blank for all): "
            ).strip()
    else:
        mid = "*" if args.cloud_master else args.mid.strip().upper()
        school = args.school.strip()
        lock_ans = bool(args.lock_school)
        if args.lifetime:
            exp = "LIFETIME"
            plan = "LIFETIME" if args.plan == "PRO" else args.plan
        else:
            exp = (date.today() + timedelta(days=args.days)).strftime("%Y-%m-%d")
            plan = args.plan

    payload = {
        "mid": mid,
        "school": school,
        "lock_school": lock_ans,
        "plan": plan,
        "exp": exp,
        "issued": date.today().strftime("%Y-%m-%d"),
    }

    parsed_modules = None
    if raw_modules:
        tokens = [m.strip().lower() for m in raw_modules.split(",") if m.strip()]
        invalid = [m for m in tokens if m not in MODULES]
        if invalid:
            print(f"ERROR: Unknown module key(s): {', '.join(invalid)}")
            print(f"Valid module keys: {', '.join(MODULES.keys())}")
            sys.exit(1)
        parsed_modules = parse_enabled_modules(tokens)
        if parsed_modules is not None:
            payload["modules"] = parsed_modules

    key = sign_license_payload(payload, priv_key_path=args.keyfile)
    print("\n" + "=" * 68)
    print("SIGNED LICENSE KEY GENERATED SUCCESSFULLY")
    print("=" * 68)
    print(f"Machine ID  : {mid}")
    print(f"School Name : {school or '(Any)'} {'[LOCKED]' if lock_ans else ''}")
    print(f"Plan/Expiry : {plan} | {exp}")
    print(f"Modules     : {', '.join(parsed_modules) if parsed_modules else '(All / Unrestricted)'}")
    print("-" * 68)
    print(key)
    print("=" * 68 + "\n")


if __name__ == "__main__":
    main()
