"""
One-Click Full Backup & Safe Restore Service for SB EduSuite.
Bundles school_data.db + uploads/* + backup_manifest.json into a portable ZIP,
supporting both primary/default DB and per-tenant isolated SQLite databases.
"""

import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime


def _resolve_target_tenant(tenant=None):
    if tenant is not None:
        return tenant
    try:
        from flask import g, has_app_context
        if has_app_context():
            return getattr(g, 'current_tenant', None)
    except Exception:
        pass
    return None


def _is_isolated_tenant(tenant) -> bool:
    if tenant is None:
        return False
    if getattr(tenant, 'slug', None) == 'default' or getattr(tenant, 'id', None) == 1:
        return False
    from app.paths import tenant_db_exists
    return tenant_db_exists(tenant.slug)


def get_project_paths(app, tenant=None):
    from app.paths import (
        get_data_dir,
        get_db_path,
        get_tenant_db_path,
        get_tenant_dir,
        get_tenant_uploads_dir,
        get_uploads_dir,
    )
    target = _resolve_target_tenant(tenant)
    if _is_isolated_tenant(target):
        t_dir = get_tenant_dir(target.slug)
        t_db = get_tenant_db_path(target.slug)
        t_up = get_tenant_uploads_dir(target.slug)
        os.makedirs(t_dir, exist_ok=True)
        os.makedirs(t_up, exist_ok=True)
        return t_dir, t_db, t_up
    return get_data_dir(), get_db_path(), get_uploads_dir()


def _checkpoint_sqlite_wal(app, engine=None):
    """Checkpoints SQLite WAL directly on target engine without mutating ORM session."""
    try:
        from flask import g, has_app_context
        from app import db

        def _do_checkpoint():
            target_engine = engine
            if target_engine is None and has_app_context():
                target_engine = getattr(g, '_tenant_db_engine', None)
            if target_engine is None:
                target_engine = db.engine
            if target_engine.dialect.name == "sqlite":
                with target_engine.connect() as conn:
                    conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")

        if has_app_context():
            _do_checkpoint()
        elif app is not None:
            with app.app_context():
                _do_checkpoint()
    except Exception:
        pass


def create_raw_sqlite_snapshot_bytes(app, tenant=None) -> bytes:
    """Returns a WAL-consistent raw SQLite snapshot of the target tenant/primary database."""
    target = _resolve_target_tenant(tenant)
    _, db_path, _ = get_project_paths(app, tenant=target)

    target_eng = None
    if _is_isolated_tenant(target):
        from app.services.tenant_service import get_tenant_engine
        target_eng = get_tenant_engine(app, target.slug)

    _checkpoint_sqlite_wal(app, engine=target_eng)

    if not os.path.exists(db_path):
        return b""

    tmp_snapshot_dir = tempfile.mkdtemp(prefix="sb_raw_bk_")
    try:
        snapshot_db_path = os.path.join(tmp_snapshot_dir, "school_data.db")
        src_conn = sqlite3.connect(db_path, timeout=15)
        dst_conn = sqlite3.connect(snapshot_db_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        with open(snapshot_db_path, "rb") as f:
            return f.read()
    finally:
        if os.path.isdir(tmp_snapshot_dir):
            shutil.rmtree(tmp_snapshot_dir, ignore_errors=True)


def create_backup_zip_bytes(app, stats=None, tenant=None):
    """Creates an in-memory ZIP archive containing a WAL-consistent school_data.db, uploads, and manifest."""
    target = _resolve_target_tenant(tenant)
    _, db_path, uploads_dir = get_project_paths(app, tenant=target)
    buf = io.BytesIO()

    manifest = {
        "app": "SB EduSuite",
        "tenant": target.slug if target else "default",
        "created_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
        "stats": stats or {},
    }

    target_eng = None
    if _is_isolated_tenant(target):
        from app.services.tenant_service import get_tenant_engine
        target_eng = get_tenant_engine(app, target.slug)

    _checkpoint_sqlite_wal(app, engine=target_eng)

    tmp_snapshot_dir = None
    try:
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup_manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
            if os.path.exists(db_path):
                tmp_snapshot_dir = tempfile.mkdtemp(prefix="sb_bk_")
                snapshot_db_path = os.path.join(tmp_snapshot_dir, "school_data.db")
                src_conn = sqlite3.connect(db_path, timeout=15)
                dst_conn = sqlite3.connect(snapshot_db_path)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                zf.write(snapshot_db_path, arcname="school_data.db")

            if os.path.isdir(uploads_dir):
                for root, _dirs, files in os.walk(uploads_dir):
                    for fname in sorted(files):
                        fpath = os.path.join(root, fname)
                        if os.path.isfile(fpath):
                            rel = os.path.relpath(fpath, uploads_dir).replace(os.sep, "/")
                            zf.write(fpath, arcname=f"uploads/{rel}")
    finally:
        if tmp_snapshot_dir and os.path.isdir(tmp_snapshot_dir):
            shutil.rmtree(tmp_snapshot_dir, ignore_errors=True)

    buf.seek(0)
    return buf


def restore_backup_zip(app, db_ext, uploaded_file, tenant=None):
    """
    Safely validates and restores school_data.db and uploads/ from a backup ZIP.
    Creates a pre-restore safety backup `school_data.db.pre_restore.bak` before overwriting.
    Returns (success: bool, message: str).
    """
    from app.services.tenant_service import (
        dispose_tenant_engines,
        get_tenant_engine,
        sync_tenant_mirror_row,
    )

    target = _resolve_target_tenant(tenant)
    isolated = _is_isolated_tenant(target)
    target_slug = target.slug if target is not None else None
    target_id = target.id if target is not None else None
    _, db_path, uploads_dir = get_project_paths(app, tenant=target)

    raw = uploaded_file.read()
    if not raw:
        return False, "আপলোড করা ফাইলটি খালি!"

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), "r")
    except zipfile.BadZipFile:
        return False, "সঠিক .zip ব্যাকআপ ফাইল নির্বাচন করুন!"

    with zf:
        names = zf.namelist()
        if "school_data.db" not in names:
            return False, "এই ZIP ফাইলে `school_data.db` পাওয়া যায়নি!"

        info_db = zf.getinfo("school_data.db")
        if info_db.file_size > 250 * 1024 * 1024:
            return False, "ব্যাকআপ ডাটাবেজ ফাইলটি অনুমোদিত সীমার (250MB) চেয়ে বড়!"

        db_bytes = zf.read("school_data.db")
        if len(db_bytes) < 100 or not db_bytes.startswith(b"SQLite format 3\x00"):
            return False, "ব্যাকআপের ডাটাবেজ ফাইলটি বৈধ SQLite ফরম্যাটে নেই!"

        # Validate SQLite structural integrity in a temp file before touching the live DB
        tmp_check_dir = tempfile.mkdtemp(prefix="sb_restore_chk_")
        try:
            chk_path = os.path.join(tmp_check_dir, "check.db")
            with open(chk_path, "wb") as chk_f:
                chk_f.write(db_bytes)
            chk_conn = sqlite3.connect(chk_path, timeout=5)
            try:
                row = chk_conn.execute("PRAGMA quick_check(1)").fetchone()
                if not row or str(row[0]).lower() != "ok":
                    return False, "ব্যাকআপ ডাটাবেজ ফাইলটি ক্ষতিগ্রস্ত (corrupted SQLite)!"
            finally:
                chk_conn.close()
        except sqlite3.DatabaseError:
            return False, "ব্যাকআপ ডাটাবেজ ফাইলটি ক্ষতিগ্রস্ত (invalid SQLite database)!"
        finally:
            shutil.rmtree(tmp_check_dir, ignore_errors=True)

        target_eng = get_tenant_engine(app, target_slug) if isolated else None
        _checkpoint_sqlite_wal(app, engine=target_eng)
        db_ext.session.remove()
        if isolated:
            dispose_tenant_engines(app, slug=target_slug)
        else:
            dispose_tenant_engines(app)
            db_ext.engine.dispose()

        # Pre-restore safety snapshot
        if os.path.exists(db_path):
            safety_copy = db_path + ".pre_restore.bak"
            shutil.copy2(db_path, safety_copy)

        # Remove stale WAL/SHM/journal sidecars so they never shadow or corrupt the restored DB
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = db_path + suffix
            if os.path.exists(sidecar):
                try:
                    os.remove(sidecar)
                except OSError:
                    pass

        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        with open(db_path, "wb") as f:
            f.write(db_bytes)

        # Restore uploads safely (preserve subdirectories while blocking path traversal & ZIP bombs)
        os.makedirs(uploads_dir, exist_ok=True)
        abs_uploads = os.path.abspath(uploads_dir)
        restored_files = 0
        total_upload_bytes = 0
        max_upload_bytes = 300 * 1024 * 1024
        for member in names:
            if not member.startswith("uploads/") or member.endswith("/"):
                continue
            rel_sub = member[len("uploads/"):].replace("\\", "/").lstrip("/")
            if not rel_sub:
                continue
            parts = [p for p in rel_sub.split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                continue
            target_path = os.path.abspath(os.path.join(abs_uploads, *parts))
            if not target_path.startswith(abs_uploads + os.sep):
                continue
            m_info = zf.getinfo(member)
            if total_upload_bytes + m_info.file_size > max_upload_bytes:
                break
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            data = zf.read(member)
            total_upload_bytes += len(data)
            with open(target_path, "wb") as out_f:
                out_f.write(data)
            restored_files += 1

    # Ensure schema matches current models even if restoring an older backup
    if isolated:
        from flask import g, has_app_context
        from app.models import SchoolTenant
        restored_eng = get_tenant_engine(app, target_slug)
        if has_app_context():
            g._tenant_db_engine = restored_eng
        fresh_target = db_ext.session.get(SchoolTenant, target_id) if target_id is not None else None
        if fresh_target is not None:
            sync_tenant_mirror_row(restored_eng, fresh_target)
    else:
        from app import ensure_database_schema
        ensure_database_schema(app)

    return True, f"ডাটাবেজ এবং {restored_files}টি আপলোড ফাইল সফলভাবে রিস্টোর হয়েছে! (পূর্বের ব্যাকআপ `.pre_restore.bak` হিসেবে সংরক্ষিত আছে)"


def create_local_auto_backup(app, keep_last=7, tenant=None):
    """
    Creates a timestamped ZIP snapshot in `<tenant_dir>/backups/` (or `<data_dir>/backups/`),
    prunes older snapshots beyond `keep_last`, and safely triggers Google sync if enabled.
    """
    from app.services.tenant_service import tenant_db_context

    # Capture active tenant BEFORE entering a fresh app_context()
    target = _resolve_target_tenant(tenant)
    isolated = _is_isolated_tenant(target)
    data_dir, _, _ = get_project_paths(app, tenant=target)
    backups_dir = os.path.join(data_dir, "backups")
    os.makedirs(backups_dir, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    fname = f"sb_auto_backup_{ts}.zip"
    dest_path = os.path.join(backups_dir, fname)

    stats = {}
    google_synced = False
    google_message = None

    ctx = tenant_db_context(app, target) if isolated else app.app_context()
    with ctx:
        try:
            from app.models import Student, Mark, Attendance, FeePayment
            stats = {
                "students": Student.query.count(),
                "marks": Mark.query.count(),
                "attendance": Attendance.query.count(),
                "fees": FeePayment.query.count(),
            }
        except Exception:
            stats = {}

        buf = create_backup_zip_bytes(app, stats=stats, tenant=target)
        with open(dest_path, "wb") as out_f:
            out_f.write(buf.getvalue())

        # Prune older backups beyond keep_last
        pruned = 0
        if keep_last is not None and int(keep_last) > 0:
            zips = sorted(
                [
                    f for f in os.listdir(backups_dir)
                    if f.endswith(".zip") and os.path.isfile(os.path.join(backups_dir, f))
                ],
                key=lambda name: (os.path.getmtime(os.path.join(backups_dir, name)), name),
                reverse=True,
            )
            for old_name in zips[int(keep_last):]:
                try:
                    os.remove(os.path.join(backups_dir, old_name))
                    pruned += 1
                except OSError:
                    pass

        # Chain Google sync safely if enabled and token exists (primary/default tenant only)
        if not isolated:
            try:
                from app.paths import get_token_path
                from app.services.tenant_service import get_tenant_setting
                setting = get_tenant_setting()
                if setting and setting.enable_google_sync and os.path.isfile(get_token_path()):
                    from app.services.gsheets import run_google_sync
                    ok, msg, _ = run_google_sync()
                    google_synced = bool(ok)
                    google_message = msg
            except Exception as exc:
                google_synced = False
                google_message = str(exc)

    return {
        "ok": True,
        "filename": fname,
        "path": dest_path,
        "pruned": pruned,
        "google_synced": google_synced,
        "google_message": google_message,
        "stats": stats,
    }
