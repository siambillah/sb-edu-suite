from contextlib import contextmanager
import os
import re
import sys
import threading

from flask import g, request, session, render_template, abort, current_app, has_app_context
from flask_login import current_user
from sqlalchemy import create_engine, func, select as sa_select
from sqlalchemy.pool import NullPool
from werkzeug.security import generate_password_hash

from app import db, _tenant_engine_ctxvar, ensure_database_schema_for_engine
from app.models import SchoolTenant, Branch, SystemSetting, User
from app.paths import (
    get_tenant_db_path,
    get_tenant_dir,
    get_tenant_uploads_dir,
    sanitize_tenant_slug,
    tenant_db_exists,
)

_tenant_engines_lock = threading.Lock()

_IPV4_RE = re.compile(r'^\d{1,3}(?:\.\d{1,3}){3}$')
_TWO_PART_SLDS = (
    '.com.bd', '.edu.bd', '.ac.bd', '.org.bd', '.net.bd', '.gov.bd',
    '.co.uk', '.org.uk', '.ac.uk', '.com.au', '.net.au',
)


def ensure_default_tenant_and_branch():
    """Idempotently ensures a default SchoolTenant (slug='default') and Main Branch exist."""
    tenant = SchoolTenant.query.filter_by(slug='default').first()
    changed = False
    if not tenant:
        setting = SystemSetting.query.order_by(SystemSetting.id.asc()).first()
        default_name = (
            setting.school_name.strip()
            if setting and setting.school_name and setting.school_name.strip()
            else 'Default School'
        )
        tenant = SchoolTenant(
            name=default_name,
            slug='default',
            plan='PRO',
            status='active',
        )
        db.session.add(tenant)
        db.session.flush()
        changed = True

    branch = (
        Branch.query.filter((Branch.tenant_id == tenant.id) | (Branch.tenant_id.is_(None)))
        .order_by(Branch.is_main.desc(), Branch.id.asc())
        .first()
    )
    if not branch:
        branch = Branch(
            tenant_id=tenant.id,
            name='Main Campus',
            code='MAIN',
            is_main=True,
            is_active=True,
        )
        db.session.add(branch)
        db.session.flush()
        changed = True

    if changed:
        db.session.commit()
    return tenant, branch


def _extract_host():
    fwd_host = request.headers.get('X-Forwarded-Host', '').strip()
    if fwd_host:
        raw_host = fwd_host.split(',')[0].strip()
    else:
        raw_host = (request.host or '').strip()

    if raw_host.startswith('['):
        # Bracketed IPv6 host, e.g. [::1]:5000
        end_idx = raw_host.find(']')
        host = raw_host[1:end_idx] if end_idx != -1 else raw_host
    else:
        host = raw_host.split(':')[0]
    return host.strip().lower()


def _extract_subdomain(host: str):
    if not host or host in ('localhost', '127.0.0.1', '::1') or _IPV4_RE.fullmatch(host):
        return None

    base_domain = os.environ.get('SB_BASE_DOMAIN', '').strip().lower().lstrip('.')
    if base_domain and host.endswith('.' + base_domain):
        prefix = host[:-len(base_domain) - 1]
        sub = prefix.split('.')[0] if prefix else ''
        return sub if (sub and sub != 'www') else None

    # Handle *.localhost for local testing if used
    if host.endswith('.localhost'):
        parts = [p for p in host.split('.') if p]
        if len(parts) >= 2 and parts[0] != 'www':
            return parts[0]
        return None

    for sld in _TWO_PART_SLDS:
        if host.endswith(sld):
            trimmed = host[:-len(sld)]
            parts = [p for p in trimmed.split('.') if p]
            if len(parts) >= 2 and parts[0] != 'www':
                return parts[0]
            return None

    parts = [p for p in host.split('.') if p]
    if len(parts) >= 3 and parts[0] != 'www':
        return parts[0]
    return None


def get_tenant_engine(app, slug: str):
    """Returns (and initializes on first access) a NullPool SQLite engine for an isolated tenant."""
    safe_slug = sanitize_tenant_slug(slug)
    db_path = os.path.abspath(get_tenant_db_path(safe_slug))
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    with _tenant_engines_lock:
        engines = app.extensions.setdefault('tenant_engines', {})
        ready_set = app.extensions.setdefault('tenant_schema_ready', set())

        existing = engines.get(safe_slug)
        if existing is not None:
            existing_db = os.path.abspath(existing.url.database or '') if existing.url.database else ''
            if existing_db == db_path and db_path in ready_set:
                return existing
            existing.dispose()
            engines.pop(safe_slug, None)

        eng = create_engine(
            f"sqlite:///{db_path}",
            poolclass=NullPool,
            connect_args={"timeout": 15, "check_same_thread": False},
        )
        if db_path not in ready_set:
            ensure_database_schema_for_engine(eng)
            ready_set.add(db_path)
        engines[safe_slug] = eng
        return eng


def dispose_tenant_engines(app, slug: str | None = None):
    """Disposes cached tenant SQLite engines (all or a specific slug)."""
    if app is None:
        return
    with _tenant_engines_lock:
        engines = app.extensions.get('tenant_engines')
        ready_set = app.extensions.get('tenant_schema_ready')
        if not isinstance(engines, dict):
            return
        if slug is None:
            for eng in list(engines.values()):
                try:
                    eng.dispose()
                except Exception:
                    pass
            engines.clear()
            if isinstance(ready_set, set):
                ready_set.clear()
        else:
            safe_slug = sanitize_tenant_slug(slug)
            eng = engines.pop(safe_slug, None)
            if eng is not None:
                try:
                    eng.dispose()
                except Exception:
                    pass
            if isinstance(ready_set, set):
                try:
                    ready_set.discard(os.path.abspath(get_tenant_db_path(safe_slug)))
                except ValueError:
                    pass


def sync_tenant_mirror_row(tenant_engine, tenant: SchoolTenant):
    """
    Upserts the mirror SchoolTenant row inside an isolated tenant DB via SQLAlchemy Core
    (bypassing db.session's identity map so PRAGMA foreign_keys=ON always succeeds).
    """
    if tenant_engine is None or tenant is None:
        return
    tbl = SchoolTenant.__table__
    row_values = {
        'id': tenant.id,
        'name': tenant.name,
        'slug': tenant.slug,
        'custom_domain': tenant.custom_domain,
        'plan': tenant.plan,
        'status': tenant.status,
        'max_students': tenant.max_students,
        'expires_at': tenant.expires_at,
        'contact_phone': tenant.contact_phone,
        'enabled_modules': tenant.enabled_modules,
        'monthly_rate': tenant.monthly_rate,
        'rate_override': bool(tenant.rate_override) if tenant.rate_override is not None else False,
        'module_rates': tenant.module_rates,
        'storage_quota_mb': float(tenant.storage_quota_mb) if getattr(tenant, 'storage_quota_mb', None) is not None else 500.0,
        'created_at': tenant.created_at,
    }
    with tenant_engine.begin() as conn:
        existing = conn.execute(sa_select(tbl.c.id).where(tbl.c.id == tenant.id)).first()
        if existing:
            upd_values = {k: v for k, v in row_values.items() if k != 'id'}
            conn.execute(tbl.update().where(tbl.c.id == tenant.id).values(**upd_values))
        else:
            conn.execute(tbl.insert().values(**row_values))


@contextmanager
def tenant_db_context(app, tenant):
    """
    Temporarily routes db.session & get_uploads_dir() to `tenant`'s isolated DB/uploads.
    Removes db.session on BOTH entry and exit to avoid stale identity-map state.
    """
    entered_ctx = None
    if not has_app_context():
        entered_ctx = app.app_context()
        entered_ctx.__enter__()
    try:
        prev_login_uid = None
        try:
            _lu = getattr(g, '_login_user', None)
            if _lu is not None and getattr(_lu, 'is_authenticated', False):
                prev_login_uid = getattr(_lu, 'id', None)
        except Exception:
            prev_login_uid = None
        db.session.remove()
        prev_g_eng = getattr(g, '_tenant_db_engine', None)
        prev_g_up = getattr(g, '_tenant_uploads_dir', None)
        prev_g_tenant = getattr(g, 'current_tenant', None)
        prev_g_tid = getattr(g, 'current_tenant_id', None)
        prev_g_branch = getattr(g, 'current_branch', None)
        prev_g_bid = getattr(g, 'current_branch_id', None)
        has_prev_avail = hasattr(g, 'available_branches')
        prev_g_avail_branches = getattr(g, 'available_branches', None)

        is_default = (tenant is None) or (tenant.slug == 'default') or (tenant.id == 1)
        target_eng = None
        target_up = None
        if not is_default and tenant_db_exists(tenant.slug):
            target_eng = get_tenant_engine(app, tenant.slug)
            target_up = get_tenant_uploads_dir(tenant.slug)

        token = _tenant_engine_ctxvar.set(target_eng)
        g._tenant_db_engine = target_eng
        g._tenant_uploads_dir = target_up
        g.current_tenant = tenant
        g.current_tenant_id = tenant.id if tenant else None
        from app.services.module_service import invalidate_module_cache
        invalidate_module_cache()

        try:
            if tenant is not None:
                if is_default:
                    br = Branch.query.filter(
                        (Branch.tenant_id == tenant.id) | (Branch.tenant_id.is_(None))
                    ).order_by(Branch.is_main.desc(), Branch.id.asc()).first()
                else:
                    br = Branch.query.filter(Branch.tenant_id == tenant.id).order_by(
                        Branch.is_main.desc(), Branch.id.asc()
                    ).first()
                g.current_branch = br
                g.current_branch_id = br.id if br else None
            yield
        finally:
            db.session.remove()
            _tenant_engine_ctxvar.reset(token)
            g._tenant_db_engine = prev_g_eng
            g._tenant_uploads_dir = prev_g_up
            g.current_tenant_id = prev_g_tid
            g.current_branch_id = prev_g_bid
            try:
                g.current_tenant = db.session.get(SchoolTenant, prev_g_tid) if prev_g_tid is not None else prev_g_tenant
            except Exception:
                g.current_tenant = prev_g_tenant
            try:
                g.current_branch = db.session.get(Branch, prev_g_bid) if prev_g_bid is not None else prev_g_branch
            except Exception:
                g.current_branch = prev_g_branch
            if prev_login_uid is not None:
                try:
                    reloaded_u = db.session.get(User, prev_login_uid)
                    if reloaded_u is not None:
                        g._login_user = reloaded_u
                except Exception:
                    pass
            if has_prev_avail:
                try:
                    if prev_g_tid is not None:
                        is_prev_def = (g.current_tenant is not None and g.current_tenant.slug == 'default') or (prev_g_tid == 1)
                        bq = Branch.query
                        if is_prev_def:
                            bq = bq.filter((Branch.tenant_id == prev_g_tid) | (Branch.tenant_id.is_(None)))
                        else:
                            bq = bq.filter(Branch.tenant_id == prev_g_tid)
                        g.available_branches = (
                            bq.filter((Branch.is_active == True) | (Branch.is_active.is_(None)))  # noqa: E712
                            .order_by(Branch.is_main.desc(), Branch.id.asc())
                            .all()
                        )
                    else:
                        g.available_branches = prev_g_avail_branches
                except Exception:
                    g.available_branches = prev_g_avail_branches
            elif hasattr(g, 'available_branches'):
                delattr(g, 'available_branches')
            invalidate_module_cache()
    finally:
        if entered_ctx is not None:
            entered_ctx.__exit__(*sys.exc_info())


def provision_tenant_database(
    app,
    tenant: SchoolTenant,
    admin_name: str | None = None,
    admin_username: str | None = None,
    admin_password: str | None = None,
    contact_phone: str | None = None,
):
    """
    Creates an isolated SQLite DB (`tenants/<slug>/school_data.db`) and uploads directory,
    initializes schema, upserts the mirror SchoolTenant row, and seeds Branch, SystemSetting,
    optional admin User, and default AccountHeads.
    """
    if tenant is None or tenant.slug == 'default' or tenant.id == 1:
        return None

    t_dir = get_tenant_dir(tenant.slug)
    t_up = get_tenant_uploads_dir(tenant.slug)
    os.makedirs(t_dir, exist_ok=True)
    os.makedirs(t_up, exist_ok=True)

    tenant_engine = get_tenant_engine(app, tenant.slug)
    sync_tenant_mirror_row(tenant_engine, tenant)

    phone_val = (contact_phone or tenant.contact_phone or '').strip()[:30] or None

    with tenant_db_context(app, tenant):
        main_branch = (
            Branch.query.filter_by(tenant_id=tenant.id)
            .order_by(Branch.is_main.desc(), Branch.id.asc())
            .first()
        )
        if not main_branch:
            main_branch = Branch(
                tenant_id=tenant.id,
                name='Main Campus',
                code='MAIN',
                phone=phone_val,
                is_main=True,
                is_active=True,
            )
            db.session.add(main_branch)
            db.session.flush()

        setting = SystemSetting.query.filter_by(tenant_id=tenant.id).first()
        if not setting:
            setting = SystemSetting(
                tenant_id=tenant.id,
                branch_id=main_branch.id,
                school_name=(tenant.name or 'School')[:150],
                phone=phone_val,
                active_session='2026',
                setup_completed=True,
                results_published=True,
            )
            db.session.add(setting)

        if admin_username:
            clean_uname = admin_username.strip()[:50]
            existing_adm = User.query.filter(func.lower(User.username) == clean_uname.lower()).first()
            if not existing_adm:
                adm = User(
                    tenant_id=tenant.id,
                    branch_id=main_branch.id,
                    name=(admin_name or f"{tenant.name} Admin")[:100],
                    username=clean_uname,
                    password_hash=generate_password_hash(admin_password or 'admin123'),
                    role='admin',
                    phone=phone_val,
                )
                db.session.add(adm)

        db.session.commit()

        try:
            from app.services.accounting_service import ensure_default_account_heads
            ensure_default_account_heads(tenant_id=tenant.id, branch_id=main_branch.id)
        except Exception:
            pass

        branch_id = main_branch.id

    return branch_id


def _resolve_tenant_with_match(host: str):
    if host:
        candidates = [host]
        if host.startswith('www.'):
            candidates.append(host[4:])
        else:
            candidates.append('www.' + host)

        tenant = SchoolTenant.query.filter(
            func.lower(SchoolTenant.custom_domain).in_(candidates)
        ).first()
        if tenant:
            return tenant, True

        sub = _extract_subdomain(host)
        if sub:
            tenant = SchoolTenant.query.filter(
                func.lower(SchoolTenant.slug) == sub.lower()
            ).first()
            if tenant:
                return tenant, True

    tenant = SchoolTenant.query.filter_by(slug='default').first()
    if not tenant:
        tenant = SchoolTenant.query.order_by(SchoolTenant.id.asc()).first()
    return tenant, False


def _resolve_tenant_from_host(host: str):
    tenant, _ = _resolve_tenant_with_match(host)
    return tenant


def resolve_tenant_and_branch():
    """Before-request middleware: resolves g.current_tenant, isolated DB engine, g.current_branch, and enforces suspension."""
    from app.services.module_service import invalidate_module_cache

    g._tenant_db_engine = None
    g._tenant_uploads_dir = None
    invalidate_module_cache()

    host = _extract_host()
    tenant, matched_explicit = _resolve_tenant_with_match(host)

    # SuperAdmin Impersonation or Localhost preview support
    is_impersonating = bool(session.get('_impersonator'))
    if (not matched_explicit) or is_impersonating:
        preview_slug = (session.get('preview_tenant_slug') or '').strip().lower()
        if preview_slug and preview_slug != 'default':
            preview_tenant = SchoolTenant.query.filter(
                func.lower(SchoolTenant.slug) == preview_slug
            ).first()
            if preview_tenant and (preview_tenant.status != 'suspended' or is_impersonating):
                tenant = preview_tenant

    g.current_tenant = tenant
    g.current_tenant_id = tenant.id if tenant else None

    # Switch to isolated tenant SQLite engine & uploads dir BEFORE accessing Branch.query or current_user
    if tenant is not None:
        is_default_t = (tenant.slug == 'default') or (tenant.id == 1)
        if not is_default_t and tenant_db_exists(tenant.slug):
            g._tenant_db_engine = get_tenant_engine(current_app, tenant.slug)
            g._tenant_uploads_dir = get_tenant_uploads_dir(tenant.slug)

    # Cross-tenant session auth guard (prevents user id=1 collision across isolated DBs)
    auth_slug = session.get('_auth_tenant_slug')
    cur_slug = tenant.slug if tenant else 'default'
    if auth_slug and auth_slug != cur_slug:
        session.pop('_user_id', None)
        session.pop('_fresh', None)
        session.pop('_auth_tenant_slug', None)

    if tenant:
        is_default = (tenant.slug == 'default') or (tenant.id == 1)
        branch_q = Branch.query
        if is_default:
            branch_q = branch_q.filter((Branch.tenant_id == tenant.id) | (Branch.tenant_id.is_(None)))
        else:
            branch_q = branch_q.filter(Branch.tenant_id == tenant.id)
        available_branches = (
            branch_q.filter((Branch.is_active == True) | (Branch.is_active.is_(None)))  # noqa: E712
            .order_by(Branch.is_main.desc(), Branch.id.asc())
            .all()
        )
    else:
        available_branches = []

    g.available_branches = available_branches

    # Branch resolution
    selected_branch = None
    selected_branch_id = None

    is_auth = bool(getattr(current_user, 'is_authenticated', False))
    user_branch_id = getattr(current_user, 'branch_id', None) if is_auth else None
    user_role = getattr(current_user, 'role', None) if is_auth else None

    if is_auth and user_branch_id is not None and user_role not in ('admin', 'superadmin'):
        selected_branch_id = int(user_branch_id)
        selected_branch = next((b for b in available_branches if b.id == selected_branch_id), None)
        if not selected_branch:
            selected_branch = Branch.query.get(selected_branch_id)
    else:
        active_pref = session.get('active_branch_id')
        if active_pref == 'all':
            selected_branch = None
            selected_branch_id = None
        else:
            if active_pref is not None:
                try:
                    pref_id = int(active_pref)
                    selected_branch = next((b for b in available_branches if b.id == pref_id), None)
                except (ValueError, TypeError):
                    selected_branch = None

            if not selected_branch and available_branches:
                selected_branch = next((b for b in available_branches if b.is_main), available_branches[0])

            selected_branch_id = selected_branch.id if selected_branch else None

    g.current_branch = selected_branch
    g.current_branch_id = selected_branch_id

    # Suspension enforcement
    if tenant and tenant.status == 'suspended' and not session.get('_impersonator'):
        ep = request.endpoint or ''
        allowed_eps = {
            'static',
            'main.login',
            'main.logout',
            'main.set_lang',
            'main.pwa_manifest',
            'main.pwa_icon',
            'main.pwa_sw',
            'serve_writable_uploads',
        }
        if (
            ep in allowed_eps
            or ep.startswith('superadmin.')
            or request.path.startswith('/static/')
        ):
            return None
        return render_template('suspended.html', tenant=tenant), 503

    return None


def scope_model_query(query, model, include_branch=True):
    """Applies tenant_id and (optionally) branch_id filters with legacy NULL fallback on default tenant/main branch."""
    if not has_app_context():
        return query

    tenant = getattr(g, 'current_tenant', None)
    tenant_id = getattr(g, 'current_tenant_id', None)
    branch = getattr(g, 'current_branch', None)
    branch_id = getattr(g, 'current_branch_id', None)

    if hasattr(model, 'tenant_id') and tenant_id is not None:
        is_default_tenant = (tenant is not None and tenant.slug == 'default') or (tenant_id == 1)
        if is_default_tenant:
            query = query.filter((model.tenant_id == tenant_id) | (model.tenant_id.is_(None)))
        else:
            query = query.filter(model.tenant_id == tenant_id)

    if include_branch and hasattr(model, 'branch_id') and branch_id is not None:
        is_main_branch = (branch is not None and bool(branch.is_main)) or (branch_id == 1)
        if is_main_branch:
            query = query.filter((model.branch_id == branch_id) | (model.branch_id.is_(None)))
        else:
            query = query.filter(model.branch_id == branch_id)

    return query


def get_scoped_or_404(model, record_id, include_branch=True):
    """Fetches a record scoped by current tenant/branch or aborts with 404 (IDOR guard)."""
    rec = scope_model_query(
        model.query.filter(model.id == record_id),
        model,
        include_branch=include_branch,
    ).first()
    if rec is None:
        abort(404)
    return rec


def get_tenant_setting(tenant_id=None):
    """Returns SystemSetting scoped to tenant_id (with NULL fallback only on default tenant)."""
    tid = tenant_id
    tenant_obj = None
    if tid is None and has_app_context():
        tid = getattr(g, 'current_tenant_id', None)
        tenant_obj = getattr(g, 'current_tenant', None)

    if tid is not None:
        setting = SystemSetting.query.filter(SystemSetting.tenant_id == tid).order_by(SystemSetting.id.asc()).first()
        if setting:
            return setting
        is_default = (tid == 1) or (tenant_obj is not None and tenant_obj.slug == 'default')
        if is_default:
            return SystemSetting.query.filter(SystemSetting.tenant_id.is_(None)).order_by(SystemSetting.id.asc()).first()
        return None

    return SystemSetting.query.order_by(SystemSetting.id.asc()).first()


def inject_tenant_context():
    """Template context processor exposing current_tenant, current_branch, and available_branches."""
    return {
        'current_tenant': getattr(g, 'current_tenant', None),
        'current_branch': getattr(g, 'current_branch', None),
        'available_branches': getattr(g, 'available_branches', []),
    }
