#!/usr/bin/env python3
"""
Automated Scheduled Backup & Rotation Script for SB EduSuite (cPanel Cron friendly).

Usage:
    python tools/auto_backup.py
    python tools/auto_backup.py --keep-days 14 --output-dir /home/puxingen/sb_app_data/auto_backups
    python tools/auto_backup.py --dry-run

Environment variables:
    SB_DATA_DIR         Base data directory containing school_data.db and tenants/
    SB_BACKUP_KEEP_DAYS Number of daily backup folders to retain (default: 14)
"""

import argparse
from datetime import datetime, timedelta
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def _resolve_data_dir() -> str:
    env_dir = (os.environ.get("SB_DATA_DIR") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return ROOT_DIR


def _snapshot_folder_to_zip(slug: str, db_path: str, uploads_dir: str, out_zip: str) -> int:
    """Writes a WAL-consistent SQLite snapshot + uploads/ tree + manifest into out_zip."""
    os.makedirs(os.path.dirname(out_zip), exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="sb_cron_bk_")
    manifest = {
        "app": "SB EduSuite",
        "tenant": slug,
        "created_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
        "source": "auto_backup_cron",
    }
    try:
        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup_manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
            if os.path.isfile(db_path):
                snap_db = os.path.join(tmp_dir, "school_data.db")
                src = sqlite3.connect(db_path, timeout=20)
                dst = sqlite3.connect(snap_db)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                zf.write(snap_db, arcname="school_data.db")
            if os.path.isdir(uploads_dir):
                for root, _dirs, files in os.walk(uploads_dir):
                    for fname in sorted(files):
                        fpath = os.path.join(root, fname)
                        if os.path.isfile(fpath):
                            rel = os.path.relpath(fpath, uploads_dir).replace(os.sep, "/")
                            zf.write(fpath, arcname=f"uploads/{rel}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return os.path.getsize(out_zip)


def _discover_targets(data_dir: str):
    """Returns list of (slug, db_path, uploads_dir) for primary DB and all isolated tenants."""
    targets = []
    primary_db = os.path.join(data_dir, "school_data.db")
    primary_uploads = os.path.join(data_dir, "uploads")
    if not os.path.isdir(primary_uploads):
        primary_uploads = os.path.join(ROOT_DIR, "app", "static", "uploads")
    if os.path.isfile(primary_db):
        targets.append(("default", primary_db, primary_uploads))

    tenants_root = os.path.join(data_dir, "tenants")
    if os.path.isdir(tenants_root):
        for slug in sorted(os.listdir(tenants_root)):
            t_dir = os.path.join(tenants_root, slug)
            if not os.path.isdir(t_dir):
                continue
            t_db = os.path.join(t_dir, "school_data.db")
            if os.path.isfile(t_db):
                t_uploads = os.path.join(t_dir, "uploads")
                targets.append((slug, t_db, t_uploads))
    return targets


def _rotate_old_backups(base_out_dir: str, keep_days: int, dry_run: bool = False):
    if keep_days <= 0 or not os.path.isdir(base_out_dir):
        return []
    cutoff = datetime.utcnow().date() - timedelta(days=keep_days)
    removed = []
    for entry in sorted(os.listdir(base_out_dir)):
        full = os.path.join(base_out_dir, entry)
        if not os.path.isdir(full):
            continue
        try:
            folder_date = datetime.strptime(entry, "%Y-%m-%d").date()
        except ValueError:
            continue
        if folder_date < cutoff:
            removed.append(entry)
            if not dry_run:
                shutil.rmtree(full, ignore_errors=True)
    return removed


def main():
    parser = argparse.ArgumentParser(description="SB EduSuite Automated Multi-Tenant Backup")
    parser.add_argument("--data-dir", default=None, help="Override SB_DATA_DIR")
    parser.add_argument("--output-dir", default=None, help="Backup destination directory")
    try:
        default_keep_days = int((os.environ.get("SB_BACKUP_KEEP_DAYS") or "14").strip() or "14")
    except ValueError:
        default_keep_days = 14
    parser.add_argument(
        "--keep-days",
        type=int,
        default=default_keep_days,
        help="Days of backups to retain (default: 14)",
    )
    parser.add_argument("--dry-run", action="store_true", help="List targets without writing backups")
    args = parser.parse_args()

    data_dir = os.path.abspath(args.data_dir) if args.data_dir else _resolve_data_dir()
    out_root = os.path.abspath(args.output_dir) if args.output_dir else os.path.join(data_dir, "auto_backups")
    today_str = datetime.utcnow().strftime("%Y-%m-%d")
    day_dir = os.path.join(out_root, today_str)

    targets = _discover_targets(data_dir)
    if not targets:
        print(f"[auto_backup] No databases found under: {data_dir}")
        return 1

    print(f"[auto_backup] Date: {today_str} | Data Dir: {data_dir} | Targets: {len(targets)}")
    failures = 0
    for slug, db_path, uploads_dir in targets:
        zip_name = f"{slug}_{today_str}.zip"
        out_zip = os.path.join(day_dir, zip_name)
        if args.dry_run:
            print(f"  [DRY-RUN] {slug}: {db_path} -> {out_zip}")
            continue
        try:
            size_bytes = _snapshot_folder_to_zip(slug, db_path, uploads_dir, out_zip)
            print(f"  [OK] {slug}: {zip_name} ({size_bytes / 1024:.1f} KB)")
        except Exception as exc:
            failures += 1
            print(f"  [ERROR] {slug}: {exc}")

    removed = _rotate_old_backups(out_root, args.keep_days, dry_run=args.dry_run)
    if removed:
        action = "Would remove" if args.dry_run else "Removed"
        print(f"[auto_backup] {action} {len(removed)} expired backup folder(s): {', '.join(removed)}")

    print(f"[auto_backup] Completed. Failures: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
