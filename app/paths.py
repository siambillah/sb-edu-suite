"""
Unified Path Resolver for SB EduSuite.
Works seamlessly in:
1. Local / GitHub Source Mode (`python run.py`) -> uses workspace `school_data.db` & `app/static/uploads`
2. Packaged Standalone `.exe` / Installed Mode (`sys.frozen`) -> stores writable data in
   `%LOCALAPPDATA%\\SBResultApp` (Windows) or `~/.sb_result_app` (Linux/macOS), so updating
   the executable in `Program Files` never loses school data or fails on write permissions.
3. Custom Cloud / Server Mode -> respects `SB_DATA_DIR` environment variable if set.
"""

import os
import re
import shutil
import sys

_TENANT_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9_-]*$')


def is_frozen() -> bool:
    return bool(getattr(sys, 'frozen', False))


def get_bundle_root() -> str:
    """Directory containing bundled read-only templates/static resources."""
    if is_frozen() and hasattr(sys, '_MEIPASS'):
        return os.path.abspath(sys._MEIPASS)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def get_data_dir() -> str:
    """Writable directory for school_data.db, uploads, Google OAuth credentials, and license state."""
    env_dir = os.environ.get('SB_DATA_DIR', '').strip()
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)
        return os.path.abspath(env_dir)

    if is_frozen():
        if os.name == 'nt':
            base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
            data_dir = os.path.join(base, 'SBResultApp')
        else:
            data_dir = os.path.join(os.path.expanduser('~'), '.sb_result_app')
        os.makedirs(data_dir, exist_ok=True)
        return os.path.abspath(data_dir)

    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def get_db_path() -> str:
    return os.path.join(get_data_dir(), 'school_data.db')


def sanitize_tenant_slug(slug: str) -> str:
    """Validates and normalizes a tenant slug to prevent path traversal."""
    clean_slug = (slug or '').strip().lower()
    if not clean_slug or '..' in clean_slug or '/' in clean_slug or '\\' in clean_slug:
        raise ValueError(f"Invalid tenant slug: {slug!r}")
    if not _TENANT_SLUG_RE.fullmatch(clean_slug):
        raise ValueError(f"Invalid tenant slug: {slug!r}")
    return clean_slug


def get_tenants_root_dir() -> str:
    return os.path.join(get_data_dir(), 'tenants')


def get_tenant_dir(slug: str) -> str:
    safe_slug = sanitize_tenant_slug(slug)
    return os.path.join(get_tenants_root_dir(), safe_slug)


def get_tenant_db_path(slug: str) -> str:
    return os.path.join(get_tenant_dir(slug), 'school_data.db')


def get_tenant_uploads_dir(slug: str) -> str:
    return os.path.join(get_tenant_dir(slug), 'uploads')


def tenant_db_exists(slug: str) -> bool:
    try:
        db_path = get_tenant_db_path(slug)
    except ValueError:
        return False
    return os.path.isfile(db_path)


def get_uploads_dir() -> str:
    try:
        from flask import g, has_app_context
        if has_app_context():
            tenant_up = getattr(g, '_tenant_uploads_dir', None)
            if tenant_up:
                os.makedirs(tenant_up, exist_ok=True)
                return tenant_up
    except Exception:
        pass

    if is_frozen() or os.environ.get('SB_DATA_DIR', '').strip():
        up = os.path.join(get_data_dir(), 'uploads')
    else:
        up = os.path.join(get_bundle_root(), 'app', 'static', 'uploads')
    os.makedirs(up, exist_ok=True)
    return up


def get_client_secret_path() -> str:
    return os.path.join(get_data_dir(), 'client_secret.json')


def get_token_path() -> str:
    return os.path.join(get_data_dir(), 'token.json')


def ensure_default_uploads():
    """Copies default placeholder image(s) into writable uploads dir on first run in frozen mode."""
    uploads = get_uploads_dir()
    bundled_uploads = os.path.join(get_bundle_root(), 'app', 'static', 'uploads')
    if os.path.isdir(bundled_uploads) and os.path.abspath(uploads) != os.path.abspath(bundled_uploads):
        for fname in ('default.png',):
            src = os.path.join(bundled_uploads, fname)
            dst = os.path.join(uploads, fname)
            if os.path.isfile(src) and not os.path.isfile(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass
