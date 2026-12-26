from datetime import datetime, timedelta
import io
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import flask
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, session, g, current_app, send_file, jsonify
)
from flask_login import current_user, login_required, login_user
from sqlalchemy import func

from app import db
from app.models import (
    SchoolTenant, TenantInvoice, Branch, SystemSetting, User, Student, log_activity
)
from app.paths import (
    get_data_dir, get_db_path, get_tenant_db_path, get_tenant_dir,
    get_tenant_uploads_dir, get_token_path, get_uploads_dir, tenant_db_exists,
)
from app.services.auth_service import admin_required, superadmin_required
from app.services.backup_service import create_backup_zip_bytes, create_raw_sqlite_snapshot_bytes, restore_backup_zip
from app.services.governance_service import (
    get_platform_setting,
    invalidate_platform_setting_cache,
    sanitize_safe_url,
)
from app.services.i18n import translate as _
from app.services.module_service import (
    ALL_MODULE_KEYS, MODULES, PLAN_PRESETS, calculate_monthly_rate,
    invalidate_module_cache, module_required,
    parse_enabled_modules, parse_module_rates,
)
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_engine,
    provision_tenant_database,
    sync_tenant_mirror_row,
    tenant_db_context,
)

superadmin_bp = Blueprint('superadmin', __name__)

VALID_PLANS = ('TRIAL', 'STARTER', 'STANDARD', 'PRO', 'ENTERPRISE', 'CUSTOM', 'LIFETIME')


def _safe_int(value, default=None):
    try:
        if value is None or str(value).strip() == '':
            return default
        parsed = float(value)
        if not math.isfinite(parsed):
            return default
        return int(parsed)
    except (ValueError, TypeError, OverflowError):
        return default


def _normalize_slug(raw_slug: str) -> str:
    s = re.sub(r'[^a-z0-9-]+', '-', (raw_slug or '').strip().lower())
    return re.sub(r'-+', '-', s).strip('-')


def _extract_module_pricing_inputs(form, plan: str, existing_tenant=None):
    """
    Parses enabled_modules, module_rates, rate_override, and monthly_rate from a form.
    Raises ValueError on invalid/non-finite numeric values.
    """
    raw_mod_list = form.getlist('enabled_modules')
    modules_submitted = form.get('modules_submitted') in ('1', 'true', 'on', 'yes')

    if len(raw_mod_list) > 1:
        modules_provided = True
        parsed_mods = parse_enabled_modules(raw_mod_list)
    elif len(raw_mod_list) == 1:
        single = (raw_mod_list[0] or '').strip()
        modules_provided = True
        if single == '':
            parsed_mods = ['core'] if modules_submitted else None
        else:
            parsed_mods = parse_enabled_modules(single)
    elif modules_submitted:
        modules_provided = True
        parsed_mods = ['core']
    else:
        modules_provided = False
        parsed_mods = None

    rates_provided = ('module_rates' in form) or any(f'rate_{k}' in form for k in MODULES)
    raw_rates_json = (form.get('module_rates') or '').strip()
    parsed_rates = parse_module_rates(raw_rates_json) if raw_rates_json else {}
    rate_field_updates = {}
    for k in MODULES:
        field_key = f'rate_{k}'
        if field_key in form:
            val_str = (form.get(field_key) or '').strip()
            if val_str != '':
                rate_field_updates[k] = val_str
    if rate_field_updates:
        parsed_rates.update(parse_module_rates(rate_field_updates))

    override_flag_present = ('rate_override' in form) or ('rate_override_present' in form)
    rate_override = form.get('rate_override') in ('1', 'true', 'on', 'yes')
    raw_monthly = (form.get('monthly_rate') or '').strip()
    parsed_manual_rate = None
    if raw_monthly != '':
        try:
            m_val = float(raw_monthly)
        except (ValueError, TypeError) as exc:
            raise ValueError('Monthly rate must be a valid number.') from exc
        if not math.isfinite(m_val) or m_val < 0:
            raise ValueError('Monthly rate must be a finite non-negative number.')
        parsed_manual_rate = round(m_val, 2)

    if existing_tenant is None:
        if modules_provided:
            eff_mods = parsed_mods
        elif plan in ('STARTER', 'STANDARD', 'PRO', 'ENTERPRISE'):
            eff_mods = list(PLAN_PRESETS[plan]['modules'])
        elif plan == 'CUSTOM':
            eff_mods = ['core']
        else:
            eff_mods = None

        eff_override = bool(rate_override and parsed_manual_rate is not None)
        manual_arg = parsed_manual_rate if eff_override else None
        eff_monthly_rate = calculate_monthly_rate(
            eff_mods,
            plan=plan,
            custom_rates=parsed_rates,
            manual_override=manual_arg,
        )
        return {
            'enabled_modules_json': json.dumps(eff_mods) if eff_mods is not None else None,
            'module_rates_json': json.dumps(parsed_rates) if parsed_rates else None,
            'rate_override': eff_override,
            'monthly_rate': eff_monthly_rate,
        }

    # Update path
    plan_changed = (plan != (existing_tenant.plan or '').upper())
    if modules_provided:
        eff_mods = parsed_mods
    elif plan_changed:
        if plan in ('STARTER', 'STANDARD', 'PRO', 'ENTERPRISE') and existing_tenant.slug != 'default':
            eff_mods = list(PLAN_PRESETS[plan]['modules'])
        elif plan in ('TRIAL', 'LIFETIME'):
            eff_mods = None
        else:
            eff_mods = parse_enabled_modules(existing_tenant.enabled_modules)
    else:
        eff_mods = parse_enabled_modules(existing_tenant.enabled_modules)

    if rates_provided:
        eff_rates = parsed_rates
    else:
        eff_rates = parse_module_rates(existing_tenant.module_rates)

    if override_flag_present:
        eff_override = bool(rate_override)
        if eff_override and parsed_manual_rate is not None:
            manual_arg = parsed_manual_rate
        elif eff_override and existing_tenant.monthly_rate is not None and math.isfinite(float(existing_tenant.monthly_rate)):
            manual_arg = float(existing_tenant.monthly_rate)
        else:
            eff_override = False
            manual_arg = None
    else:
        eff_override = bool(existing_tenant.rate_override)
        if eff_override and parsed_manual_rate is not None:
            manual_arg = parsed_manual_rate
        elif eff_override and existing_tenant.monthly_rate is not None:
            manual_arg = float(existing_tenant.monthly_rate)
        else:
            manual_arg = None

    eff_monthly_rate = calculate_monthly_rate(
        eff_mods,
        plan=plan,
        custom_rates=eff_rates,
        manual_override=manual_arg,
    )
    return {
        'enabled_modules_json': json.dumps(eff_mods) if eff_mods is not None else None,
        'module_rates_json': json.dumps(eff_rates) if eff_rates else None,
        'rate_override': eff_override,
        'monthly_rate': eff_monthly_rate,
    }


# =========================================================
# SUPERADMIN SAAS TENANT MANAGER
# =========================================================
@superadmin_bp.route('/superadmin/tenants', methods=['GET', 'POST'])
@login_required
@superadmin_required
def tenants():
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        raw_slug = (request.form.get('slug') or name).strip()
        slug = _normalize_slug(raw_slug)
        raw_domain = (request.form.get('custom_domain') or '').strip().lower()
        custom_domain = raw_domain or None
        plan = (request.form.get('plan') or 'PRO').strip().upper()
        if plan not in VALID_PLANS:
            plan = 'PRO'
        expires_at = (request.form.get('expires_at') or '').strip() or None
        max_students = _safe_int(request.form.get('max_students'))
        contact_phone = (request.form.get('contact_phone') or '').strip() or None
        raw_quota = (request.form.get('storage_quota_mb') or '').strip()
        storage_quota_mb = 500.0
        if raw_quota:
            try:
                q_val = float(raw_quota)
                if math.isfinite(q_val) and q_val >= 1.0:
                    storage_quota_mb = round(q_val, 2)
            except (ValueError, TypeError):
                pass

        try:
            pricing_cfg = _extract_module_pricing_inputs(request.form, plan=plan, existing_tenant=None)
        except ValueError as exc:
            flash(f'❌ {exc}', 'danger')
            return redirect(url_for('superadmin.tenants'))

        admin_name = (request.form.get('admin_name') or '').strip() or f"{name} Admin"
        admin_username = (request.form.get('admin_username') or '').strip() or (f"{slug}_admin" if slug else '')
        admin_password = (request.form.get('admin_password') or '').strip() or 'admin123'

        if not name or not slug:
            flash('⚠️ School Name and valid Slug are required.', 'warning')
            return redirect(url_for('superadmin.tenants'))

        if SchoolTenant.query.filter(func.lower(SchoolTenant.slug) == slug).first():
            flash(f'❌ Slug "{slug}" is already in use. Please choose another.', 'danger')
            return redirect(url_for('superadmin.tenants'))

        if custom_domain and SchoolTenant.query.filter(func.lower(SchoolTenant.custom_domain) == custom_domain).first():
            flash(f'❌ Custom domain "{custom_domain}" is already assigned to another tenant.', 'danger')
            return redirect(url_for('superadmin.tenants'))

        if not admin_username:
            flash('⚠️ Tenant admin username is required.', 'warning')
            return redirect(url_for('superadmin.tenants'))

        if slug == 'default' and User.query.filter(func.lower(User.username) == admin_username.lower()).first():
            flash(
                f'❌ Username "{admin_username}" already exists! Please choose a unique admin username.',
                'danger',
            )
            return redirect(url_for('superadmin.tenants'))

        tenant = SchoolTenant(
            name=name[:150],
            slug=slug[:80],
            custom_domain=custom_domain[:150] if custom_domain else None,
            plan=plan,
            status='trial' if plan == 'TRIAL' else 'active',
            max_students=max_students,
            expires_at=expires_at[:20] if expires_at else None,
            contact_phone=contact_phone[:30] if contact_phone else None,
            enabled_modules=pricing_cfg['enabled_modules_json'],
            monthly_rate=pricing_cfg['monthly_rate'],
            rate_override=pricing_cfg['rate_override'],
            module_rates=pricing_cfg['module_rates_json'],
            storage_quota_mb=storage_quota_mb,
        )
        db.session.add(tenant)
        db.session.commit()

        provision_tenant_database(
            current_app,
            tenant,
            admin_name=admin_name,
            admin_username=admin_username,
            admin_password=admin_password,
            contact_phone=contact_phone,
        )

        log_activity(
            'TENANT_CREATED',
            'SchoolTenant',
            tenant.id,
            f'Created tenant {tenant.name} ({tenant.slug}), admin: {admin_username}',
        )
        flash(
            f'✅ Tenant "{tenant.name}" ({tenant.slug}) created with admin "{admin_username}"!',
            'success',
        )
        return redirect(url_for('superadmin.tenants'))

    tenant_rows = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    tenant_stats = {}
    for t in tenant_rows:
        is_def = (t.slug == 'default') or (t.id == 1)
        is_isolated = (not is_def) and tenant_db_exists(t.slug)
        if is_def:
            with tenant_db_context(current_app, t):
                st_cnt = Student.query.filter((Student.tenant_id == t.id) | (Student.tenant_id.is_(None))).count()
                br_cnt = Branch.query.filter((Branch.tenant_id == t.id) | (Branch.tenant_id.is_(None))).count()
                adm_user = User.query.filter(
                    ((User.tenant_id == t.id) | (User.tenant_id.is_(None))),
                    User.role.in_(['admin', 'superadmin']),
                ).first()
        elif is_isolated:
            with tenant_db_context(current_app, t):
                st_cnt = Student.query.count()
                br_cnt = Branch.query.count()
                adm_user = User.query.filter_by(role='admin').first()
        else:
            st_cnt = Student.query.filter_by(tenant_id=t.id).count()
            br_cnt = Branch.query.filter_by(tenant_id=t.id).count()
            adm_user = User.query.filter_by(tenant_id=t.id, role='admin').first()
        tenant_stats[t.id] = {
            'students': st_cnt,
            'branches': br_cnt,
            'admin_username': adm_user.username if adm_user else '-',
            'is_isolated': is_isolated,
            'enabled_list': parse_enabled_modules(t.enabled_modules) or list(ALL_MODULE_KEYS),
            'module_rates_dict': parse_module_rates(t.module_rates),
        }

    return render_template(
        'superadmin/tenants.html',
        tenants=tenant_rows,
        tenant_stats=tenant_stats,
        modules_json=json.dumps(list(MODULES.values())),
        presets_json=json.dumps(PLAN_PRESETS),
    )


@superadmin_bp.route('/superadmin/tenants/<int:id>/toggle-status', methods=['POST'])
@login_required
@superadmin_required
def toggle_tenant_status(id):
    tenant = SchoolTenant.query.get_or_404(id)
    if tenant.slug == 'default' or tenant.id == 1:
        flash('⚠️ The primary default school tenant cannot be suspended.', 'warning')
        return redirect(url_for('superadmin.tenants'))

    if tenant.status == 'suspended':
        tenant.status = 'active'
    else:
        tenant.status = 'suspended'
    db.session.commit()
    if tenant.slug != 'default' and tenant.id != 1 and tenant_db_exists(tenant.slug):
        sync_tenant_mirror_row(get_tenant_engine(current_app, tenant.slug), tenant)
    log_activity(
        'TENANT_STATUS_TOGGLED',
        'SchoolTenant',
        tenant.id,
        f'Tenant {tenant.slug} status set to {tenant.status}',
    )
    flash(f'✅ Tenant "{tenant.name}" status changed to {tenant.status}.', 'success')
    return redirect(url_for('superadmin.tenants'))


@superadmin_bp.route('/superadmin/tenants/<int:id>/update', methods=['POST'])
@login_required
@superadmin_required
def update_tenant(id):
    tenant = SchoolTenant.query.get_or_404(id)
    name = (request.form.get('name') or '').strip()
    plan = (request.form.get('plan') or tenant.plan or 'PRO').strip().upper()
    expires_at = (request.form.get('expires_at') or '').strip() or None
    raw_domain = (request.form.get('custom_domain') or '').strip().lower()
    custom_domain = raw_domain or None
    max_students = _safe_int(request.form.get('max_students'))
    contact_phone = (request.form.get('contact_phone') or '').strip() or None

    if custom_domain:
        conflict = SchoolTenant.query.filter(
            func.lower(SchoolTenant.custom_domain) == custom_domain,
            SchoolTenant.id != tenant.id,
        ).first()
        if conflict:
            flash(f'❌ Custom domain "{custom_domain}" is already used by "{conflict.name}".', 'danger')
            return redirect(url_for('superadmin.tenants'))

    if name:
        tenant.name = name[:150]
    effective_plan = plan if plan in VALID_PLANS else (tenant.plan or 'PRO')

    try:
        pricing_cfg = _extract_module_pricing_inputs(
            request.form, plan=effective_plan, existing_tenant=tenant
        )
    except ValueError as exc:
        flash(f'❌ {exc}', 'danger')
        return redirect(url_for('superadmin.tenants'))

    tenant.plan = effective_plan

    tenant.expires_at = expires_at[:20] if expires_at else None
    tenant.custom_domain = custom_domain[:150] if custom_domain else None
    tenant.max_students = max_students
    if 'contact_phone' in request.form:
        tenant.contact_phone = contact_phone[:30] if contact_phone else None
    tenant.enabled_modules = pricing_cfg['enabled_modules_json']
    tenant.monthly_rate = pricing_cfg['monthly_rate']
    tenant.rate_override = pricing_cfg['rate_override']
    tenant.module_rates = pricing_cfg['module_rates_json']
    raw_quota = (request.form.get('storage_quota_mb') or '').strip()
    if raw_quota:
        try:
            q_val = float(raw_quota)
            if math.isfinite(q_val) and q_val >= 1.0:
                tenant.storage_quota_mb = round(q_val, 2)
        except (ValueError, TypeError):
            pass

    db.session.commit()
    if tenant.slug != 'default' and tenant.id != 1 and tenant_db_exists(tenant.slug):
        sync_tenant_mirror_row(get_tenant_engine(current_app, tenant.slug), tenant)
    invalidate_module_cache()
    log_activity(
        'TENANT_UPDATED',
        'SchoolTenant',
        tenant.id,
        f'Updated tenant {tenant.slug}: plan={tenant.plan}, domain={tenant.custom_domain}',
    )
    flash(f'✅ Tenant "{tenant.name}" updated.', 'success')
    return redirect(url_for('superadmin.tenants'))


@superadmin_bp.route('/superadmin/tenants/<int:id>/backup', methods=['GET'])
@login_required
@superadmin_required
def backup_tenant(id):
    tenant = SchoolTenant.query.get_or_404(id)
    fmt = (request.args.get('format') or 'zip').strip().lower()
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')

    if fmt == 'db':
        raw_bytes = create_raw_sqlite_snapshot_bytes(current_app, tenant=tenant)
        buf = io.BytesIO(raw_bytes)
        buf.seek(0)
        log_activity(
            'TENANT_BACKUP_DOWNLOADED',
            'SchoolTenant',
            tenant.id,
            f'Downloaded raw SQLite DB backup for {tenant.slug}',
        )
        return send_file(
            buf,
            mimetype='application/x-sqlite3',
            as_attachment=True,
            download_name=f"{tenant.slug}_school_data_{ts}.db",
        )

    buf = create_backup_zip_bytes(current_app, tenant=tenant)
    log_activity(
        'TENANT_BACKUP_DOWNLOADED',
        'SchoolTenant',
        tenant.id,
        f'Downloaded ZIP backup for {tenant.slug}',
    )
    return send_file(
        buf,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f"{tenant.slug}_backup_{ts}.zip",
    )


@superadmin_bp.route('/superadmin/tenants/<int:id>/restore', methods=['POST'])
@login_required
@superadmin_required
def restore_tenant_backup(id):
    tenant = SchoolTenant.query.get_or_404(id)
    backup_file = request.files.get('backup_zip')
    if not backup_file or not backup_file.filename:
        flash('⚠️ অনুগ্রহ করে একটি `.zip` ব্যাকআপ ফাইল নির্বাচন করুন।', 'warning')
        return redirect(url_for('superadmin.tenants'))

    with tenant_db_context(current_app, tenant):
        ok, msg = restore_backup_zip(current_app, db, backup_file)

    if ok:
        log_activity(
            'TENANT_BACKUP_RESTORED',
            'SchoolTenant',
            tenant.id,
            f'SuperAdmin restored ZIP backup for {tenant.slug}: {msg}',
        )
        flash(f'✅ Tenant "{tenant.name}" restored: {msg}', 'success')
    else:
        flash(f'❌ Restore ব্যর্থ হয়েছে ({tenant.name}): {msg}', 'danger')
    return redirect(url_for('superadmin.tenants'))


# =========================================================
# PHASE 6.1: SUPERADMIN IMPERSONATION ("LOGIN AS INSTITUTION ADMIN")
# =========================================================
@superadmin_bp.route('/superadmin/tenants/<int:id>/impersonate', methods=['POST'])
@login_required
@superadmin_required
def impersonate_tenant(id):
    from app.services.password_service import compute_password_fingerprint

    tenant = SchoolTenant.query.get_or_404(id)
    orig_uid = current_user.id
    orig_uname = current_user.username
    orig_name = current_user.name
    orig_tenant = getattr(g, 'current_tenant', None)
    orig_slug = orig_tenant.slug if orig_tenant else 'default'

    is_def = (tenant.slug == 'default') or (tenant.id == 1)
    target_admin = None
    with tenant_db_context(current_app, tenant):
        if is_def:
            target_admin = (
                User.query.filter(
                    (User.tenant_id == tenant.id) | (User.tenant_id.is_(None)),
                    User.role == 'admin',
                    (User.is_active == True) | (User.is_active.is_(None)),  # noqa: E712
                )
                .order_by(User.id.asc())
                .first()
            )
        else:
            target_admin = (
                User.query.filter(
                    User.role == 'admin',
                    (User.is_active == True) | (User.is_active.is_(None)),  # noqa: E712
                )
                .order_by(User.id.asc())
                .first()
            )
        if target_admin is None:
            flash(f'⚠️ "{tenant.name}" প্রতিষ্ঠানে কোনো সক্রিয় Admin অ্যাকাউন্ট পাওয়া যায়নি।', 'warning')
            return redirect(url_for('superadmin.tenants'))

        target_uid = target_admin.id
        target_uname = target_admin.username
        target_name = target_admin.name
        target_pw_fp = compute_password_fingerprint(target_admin.password_hash)

        if not is_def:
            log_activity(
                'SUPERADMIN_IMPERSONATE_START',
                'User',
                target_uid,
                f'SuperAdmin {orig_uname} started impersonating {target_uname} on tenant {tenant.slug}',
                user_id_override=orig_uid,
                username_override=orig_uname,
            )

    # Audit in master DB as well
    log_activity(
        'SUPERADMIN_IMPERSONATE_START',
        'SchoolTenant',
        tenant.id,
        f'SuperAdmin {orig_uname} impersonated {target_uname} ({tenant.slug})',
        user_id_override=orig_uid,
        username_override=orig_uname,
    )

    session['_impersonator'] = {
        'user_id': orig_uid,
        'username': orig_uname,
        'name': orig_name,
        'origin_slug': orig_slug,
        'tenant_id': tenant.id,
        'tenant_slug': tenant.slug,
        'tenant_name': tenant.name,
        'target_username': target_uname,
        'target_name': target_name,
    }
    session['preview_tenant_slug'] = tenant.slug
    session['_user_id'] = str(target_uid)
    session['_fresh'] = True
    session['_pw_fp'] = target_pw_fp
    session['_auth_tenant_slug'] = tenant.slug
    session.pop('active_branch_id', None)

    flash(f'🛡️ Impersonation চালু হয়েছে: {tenant.name} ({target_uname})। কাজ শেষে উপরের লাল ব্যানার থেকে Exit করুন।', 'warning')
    return redirect(url_for('main.index'))


@superadmin_bp.route('/superadmin/exit-impersonation', methods=['POST'])
@login_required
def exit_impersonation():
    from app.services.password_service import compute_password_fingerprint

    imp = session.get('_impersonator')
    if not isinstance(imp, dict) or not imp.get('user_id'):
        flash('ℹ️ কোনো Impersonation সেশন সক্রিয় নেই।', 'info')
        return redirect(url_for('main.index'))

    orig_uid = int(imp['user_id'])
    target_slug = imp.get('tenant_slug', '')
    target_uname = imp.get('target_username', '')

    default_t = SchoolTenant.query.filter_by(slug='default').first()
    with tenant_db_context(current_app, default_t):
        orig_user = db.session.get(User, orig_uid)
        if orig_user is None:
            session.pop('_impersonator', None)
            session.pop('preview_tenant_slug', None)
            flash('⚠️ মূল SuperAdmin অ্যাকাউন্ট পাওয়া যায়নি। অনুগ্রহ করে পুনরায় লগইন করুন।', 'warning')
            return redirect(url_for('main.login'))

        orig_pw_fp = compute_password_fingerprint(orig_user.password_hash)
        orig_uname = orig_user.username
        log_activity(
            'SUPERADMIN_IMPERSONATE_END',
            'SchoolTenant',
            imp.get('tenant_id'),
            f'SuperAdmin {orig_uname} exited impersonation of {target_uname} ({target_slug})',
            user_id_override=orig_uid,
            username_override=orig_uname,
        )

    session.pop('_impersonator', None)
    session.pop('preview_tenant_slug', None)
    session.pop('active_branch_id', None)
    session['_user_id'] = str(orig_uid)
    session['_fresh'] = True
    session['_pw_fp'] = orig_pw_fp
    session['_auth_tenant_slug'] = 'default'

    flash(f'✅ Impersonation শেষ হয়েছে। আপনি আবার SuperAdmin ({orig_uname}) সেশনে ফিরে এসেছেন।', 'success')
    return redirect(url_for('superadmin.tenants'))


# =========================================================
# BRANCH MANAGER & SWITCHER (TENANT-SCOPED)
# =========================================================
def _tenant_branches_query():
    tenant = getattr(g, 'current_tenant', None)
    tenant_id = getattr(g, 'current_tenant_id', None)
    is_default = (tenant is not None and tenant.slug == 'default') or (tenant_id == 1)
    q = Branch.query
    if tenant_id is not None:
        if is_default:
            q = q.filter((Branch.tenant_id == tenant_id) | (Branch.tenant_id.is_(None)))
        else:
            q = q.filter(Branch.tenant_id == tenant_id)
    return q


@superadmin_bp.route('/superadmin/branches', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('multi_branch')
def branches():
    tenant_id = getattr(g, 'current_tenant_id', None)

    if request.method == 'POST':
        action = (request.form.get('action') or 'create').strip()
        if action == 'toggle':
            bid = _safe_int(request.form.get('branch_id'))
            if bid:
                br = get_scoped_or_404(Branch, bid, include_branch=False)
                br.is_active = not bool(br.is_active)
                db.session.commit()
                flash(f'✅ Branch "{br.name}" status updated.', 'success')
            return redirect(url_for('superadmin.branches'))

        name = (request.form.get('name') or '').strip()
        code = (request.form.get('code') or '').strip().upper() or None
        address = (request.form.get('address') or '').strip() or None
        phone = (request.form.get('phone') or '').strip() or None
        is_main = request.form.get('is_main') in ('1', 'true', 'on', 'yes')

        if not name:
            flash('⚠️ Branch name is required.', 'warning')
            return redirect(url_for('superadmin.branches'))

        if is_main:
            for existing in _tenant_branches_query().all():
                existing.is_main = False

        br = Branch(
            tenant_id=tenant_id,
            name=name[:100],
            code=code[:20] if code else None,
            address=address[:250] if address else None,
            phone=phone[:30] if phone else None,
            is_main=is_main,
            is_active=True,
        )
        db.session.add(br)
        db.session.commit()
        log_activity('BRANCH_CREATED', 'Branch', br.id, f'Created branch {br.name}')
        flash(f'✅ Branch "{br.name}" added!', 'success')
        return redirect(url_for('superadmin.branches'))

    branch_list = _tenant_branches_query().order_by(Branch.is_main.desc(), Branch.id.asc()).all()
    branch_meta = {}
    for b in branch_list:
        parsed_mods = parse_enabled_modules(b.enabled_modules)
        try:
            flags = json.loads(b.feature_flags) if b.feature_flags else {}
            if not isinstance(flags, dict):
                flags = {}
        except (ValueError, TypeError):
            flags = {}
        branch_meta[b.id] = {
            'modules': parsed_mods,
            'flags': flags,
        }
    return render_template(
        'superadmin/branches.html',
        branches=branch_list,
        branch_meta=branch_meta,
        all_modules_meta=MODULES,
    )


@superadmin_bp.route('/superadmin/branches/<int:id>/toggle', methods=['POST'])
@login_required
@admin_required
@module_required('multi_branch')
def toggle_branch(id):
    br = get_scoped_or_404(Branch, id, include_branch=False)
    br.is_active = not bool(br.is_active)
    db.session.commit()
    log_activity(
        'BRANCH_TOGGLED',
        'Branch',
        br.id,
        f'Branch {br.name} active={br.is_active}',
    )
    flash(f'✅ Branch "{br.name}" {"activated" if br.is_active else "deactivated"}.', 'success')
    return redirect(url_for('superadmin.branches'))


@superadmin_bp.route('/superadmin/branches/<int:id>/modules', methods=['POST'])
@login_required
@admin_required
@module_required('multi_branch')
def update_branch_modules(id):
    br = get_scoped_or_404(Branch, id, include_branch=False)
    mode = (request.form.get('rollout_mode') or 'custom').strip().lower()
    if mode == 'inherit':
        br.enabled_modules = None
    else:
        raw_mods = request.form.getlist('enabled_modules')
        parsed = parse_enabled_modules(raw_mods) or ['core']
        br.enabled_modules = json.dumps(parsed)

    beta_updates = request.form.get('flag_beta_updates') in ('1', 'true', 'on', 'yes')
    try:
        existing_flags = json.loads(br.feature_flags) if br.feature_flags else {}
        if not isinstance(existing_flags, dict):
            existing_flags = {}
    except (ValueError, TypeError):
        existing_flags = {}
    existing_flags['beta_updates'] = beta_updates
    br.feature_flags = json.dumps(existing_flags)

    db.session.commit()
    invalidate_module_cache()
    log_activity(
        'BRANCH_MODULES_UPDATED',
        'Branch',
        br.id,
        f'Branch {br.name} mode={mode} beta={beta_updates}',
    )
    flash(f'✅ Branch "{br.name}" rollout & module settings updated.', 'success')
    return redirect(url_for('superadmin.branches'))


@superadmin_bp.route('/superadmin/switch-branch', methods=['POST'])
@login_required
@admin_required
@module_required('multi_branch')
def switch_branch():
    raw_val = (request.form.get('branch_id') or request.args.get('branch_id') or '').strip()
    if raw_val == 'all':
        session['active_branch_id'] = 'all'
        flash('✅ Switched to All Branches (Consolidated View).', 'info')
    else:
        bid = _safe_int(raw_val)
        if bid:
            branch = _tenant_branches_query().filter(
                Branch.id == bid,
                (Branch.is_active == True) | (Branch.is_active.is_(None)),  # noqa: E712
            ).first()
            if branch:
                session['active_branch_id'] = branch.id
                flash(f'✅ Active branch switched to "{branch.name}".', 'success')
            else:
                flash('❌ Invalid or inactive branch selected.', 'danger')
        else:
            flash('⚠️ Please select a valid branch.', 'warning')

    from urllib.parse import urlparse
    raw_next = (request.form.get('next') or request.referrer or '').strip()
    next_url = url_for('main.index')
    if raw_next:
        parsed = urlparse(raw_next)
        if not parsed.scheme and not parsed.netloc and raw_next.startswith('/') and not raw_next.startswith('//'):
            next_url = raw_next
        elif parsed.netloc and parsed.netloc == request.host:
            next_url = parsed.path + (f'?{parsed.query}' if parsed.query else '')
    return redirect(next_url)


# =========================================================
# SUPERADMIN SAAS BILLING & SUBSCRIPTION INVOICES
# =========================================================
def _generate_invoice_no(billing_month: str) -> str:
    ym = (billing_month or datetime.utcnow().strftime('%Y-%m')).replace('-', '')
    prefix = f'INV-{ym}-'
    existing = (
        TenantInvoice.query
        .filter(TenantInvoice.invoice_no.like(f'{prefix}%'))
        .order_by(TenantInvoice.id.desc())
        .first()
    )
    seq = 1
    if existing and existing.invoice_no:
        tail = existing.invoice_no.rsplit('-', 1)[-1]
        if tail.isdigit():
            seq = int(tail) + 1
    while TenantInvoice.query.filter_by(invoice_no=f'{prefix}{seq:04d}').first():
        seq += 1
    return f'{prefix}{seq:04d}'


def _days_until(date_str):
    if not date_str:
        return None
    try:
        dt = datetime.strptime(str(date_str).strip()[:10], '%Y-%m-%d').date()
        return (dt - datetime.utcnow().date()).days
    except (ValueError, TypeError):
        return None


@superadmin_bp.route('/superadmin/billing', methods=['GET'])
@login_required
@superadmin_required
def billing():
    month_filter = (request.args.get('month') or datetime.utcnow().strftime('%Y-%m')).strip()
    status_filter = (request.args.get('status') or '').strip().lower()

    all_tenants = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    tenants_map = {t.id: t for t in all_tenants}

    q = TenantInvoice.query
    if month_filter and month_filter != 'all':
        q = q.filter(TenantInvoice.billing_month == month_filter)
    if status_filter in ('unpaid', 'paid', 'cancelled'):
        q = q.filter(TenantInvoice.status == status_filter)
    invoices = q.order_by(TenantInvoice.created_at.desc(), TenantInvoice.id.desc()).all()

    total_mrr = sum(
        float(t.monthly_rate or 0)
        for t in all_tenants
        if (t.status or '').lower() == 'active' and (t.plan or '').upper() not in ('TRIAL', 'LIFETIME')
    )
    month_invs = TenantInvoice.query.filter_by(billing_month=month_filter).all() if month_filter != 'all' else TenantInvoice.query.all()
    billed_total = sum(float(i.amount or 0) for i in month_invs if i.status != 'cancelled')
    collected_total = sum(float(i.amount or 0) for i in month_invs if i.status == 'paid')
    unpaid_total = sum(float(i.amount or 0) for i in month_invs if i.status == 'unpaid')

    expiring_soon = []
    for t in all_tenants:
        if (t.status or '').lower() == 'suspended' or (t.plan or '').upper() == 'LIFETIME':
            continue
        d_left = _days_until(t.expires_at)
        if d_left is not None and d_left <= 30:
            expiring_soon.append({'tenant': t, 'days_left': d_left})

    month_rows = db.session.query(TenantInvoice.billing_month).distinct().order_by(TenantInvoice.billing_month.desc()).all()
    available_months = sorted({r[0] for r in month_rows if r[0]} | {datetime.utcnow().strftime('%Y-%m')}, reverse=True)

    return render_template(
        'superadmin/billing.html',
        invoices=invoices,
        tenants=all_tenants,
        tenants_map=tenants_map,
        month_filter=month_filter,
        status_filter=status_filter,
        available_months=available_months,
        total_mrr=total_mrr,
        billed_total=billed_total,
        collected_total=collected_total,
        unpaid_total=unpaid_total,
        expiring_soon=expiring_soon,
    )


@superadmin_bp.route('/superadmin/billing/generate', methods=['POST'])
@login_required
@superadmin_required
def generate_invoices():
    billing_month = (request.form.get('billing_month') or datetime.utcnow().strftime('%Y-%m')).strip()
    if not re.fullmatch(r'\d{4}-\d{2}', billing_month):
        flash(_('Invalid billing month format. Use YYYY-MM.'), 'danger')
        return redirect(url_for('superadmin.billing'))

    due_date = (request.form.get('due_date') or '').strip()
    if not due_date:
        due_date = (datetime.utcnow() + timedelta(days=10)).strftime('%Y-%m-%d')

    tenants_list = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    created_count = 0
    skipped_count = 0
    for t in tenants_list:
        plan_up = (t.plan or 'PRO').upper()
        status_lo = (t.status or 'active').lower()
        if status_lo == 'suspended' or plan_up in ('LIFETIME', 'TRIAL'):
            continue
        rate = float(t.monthly_rate or 0)
        if rate <= 0:
            continue
        exists = TenantInvoice.query.filter_by(tenant_id=t.id, billing_month=billing_month).first()
        if exists:
            skipped_count += 1
            continue
        inv = TenantInvoice(
            tenant_id=t.id,
            invoice_no=_generate_invoice_no(billing_month),
            billing_month=billing_month,
            plan=plan_up,
            amount=round(rate, 2),
            status='unpaid',
            due_date=due_date[:20],
        )
        db.session.add(inv)
        db.session.flush()
        created_count += 1

    db.session.commit()
    log_activity(
        'INVOICES_GENERATED',
        'TenantInvoice',
        billing_month,
        f'Generated {created_count} invoices for {billing_month} (skipped {skipped_count})',
    )
    flash(
        _('Generated {created} invoice(s) for {month} (skipped {skipped} existing).', created=created_count, month=billing_month, skipped=skipped_count),
        'success',
    )
    return redirect(url_for('superadmin.billing', month=billing_month))


@superadmin_bp.route('/superadmin/billing/invoice/<int:inv_id>/mark-paid', methods=['POST'])
@login_required
@superadmin_required
def mark_invoice_paid(inv_id):
    inv = TenantInvoice.query.get_or_404(inv_id)
    method = (request.form.get('payment_method') or 'bKash').strip()[:40]
    ref = (request.form.get('payment_ref') or '').strip()[:100] or None
    notes = (request.form.get('notes') or '').strip() or None
    extend_30 = request.form.get('extend_expiry') in ('1', 'true', 'on', 'yes')

    inv.status = 'paid'
    inv.paid_at = datetime.utcnow()
    inv.payment_method = method
    inv.payment_ref = ref
    if notes:
        inv.notes = notes

    if extend_30:
        tenant = SchoolTenant.query.get(inv.tenant_id)
        if tenant:
            base_date = datetime.utcnow().date()
            if tenant.expires_at:
                try:
                    parsed = datetime.strptime(str(tenant.expires_at).strip()[:10], '%Y-%m-%d').date()
                    if parsed > base_date:
                        base_date = parsed
                except (ValueError, TypeError):
                    pass
            tenant.expires_at = (base_date + timedelta(days=30)).strftime('%Y-%m-%d')
            if tenant.status == 'suspended':
                tenant.status = 'active'
            if tenant.slug != 'default' and tenant.id != 1 and tenant_db_exists(tenant.slug):
                sync_tenant_mirror_row(get_tenant_engine(current_app, tenant.slug), tenant)

    db.session.commit()
    log_activity('INVOICE_PAID', 'TenantInvoice', inv.id, f'Marked {inv.invoice_no} paid via {method}')
    flash(_('Invoice {no} marked as paid.', no=inv.invoice_no), 'success')
    return redirect(url_for('superadmin.billing', month=inv.billing_month))


@superadmin_bp.route('/superadmin/billing/invoice/<int:inv_id>/status', methods=['POST'])
@login_required
@superadmin_required
def update_invoice_status(inv_id):
    inv = TenantInvoice.query.get_or_404(inv_id)
    new_status = (request.form.get('status') or '').strip().lower()
    if new_status not in ('unpaid', 'paid', 'cancelled'):
        flash(_('Invalid invoice status.'), 'danger')
        return redirect(url_for('superadmin.billing', month=inv.billing_month))
    inv.status = new_status
    if new_status == 'paid' and not inv.paid_at:
        inv.paid_at = datetime.utcnow()
    elif new_status != 'paid':
        inv.paid_at = None
    db.session.commit()
    log_activity('INVOICE_STATUS_UPDATED', 'TenantInvoice', inv.id, f'Status set to {new_status}')
    flash(_('Invoice {no} status updated to {status}.', no=inv.invoice_no, status=new_status), 'info')
    return redirect(url_for('superadmin.billing', month=inv.billing_month))


@superadmin_bp.route('/superadmin/billing/invoice/<int:inv_id>/print', methods=['GET'])
@login_required
@superadmin_required
def print_invoice(inv_id):
    inv = TenantInvoice.query.get_or_404(inv_id)
    tenant = SchoolTenant.query.get(inv.tenant_id)
    return render_template('superadmin/invoice_print.html', invoice=inv, tenant=tenant)


# =========================================================
# SUPERADMIN SYSTEM HEALTH MONITOR
# =========================================================
def _dir_size_bytes(path: str) -> int:
    total = 0
    if not path or not os.path.isdir(path):
        return 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def _sqlite_quick_check(db_path: str) -> str:
    if not db_path or not os.path.isfile(db_path):
        return 'missing'
    try:
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=3)
        cur = conn.execute('PRAGMA quick_check(1)')
        row = cur.fetchone()
        conn.close()
        return str(row[0]) if row else 'unknown'
    except Exception as exc:
        return f'error: {exc}'


def _file_mb(path: str) -> float:
    try:
        if path and os.path.isfile(path):
            return round(os.path.getsize(path) / (1024 * 1024), 2)
    except OSError:
        pass
    return 0.0


def _inspect_backups(base_dir: str) -> dict:
    backups_dir = os.path.join(base_dir, 'backups')
    if not os.path.isdir(backups_dir):
        return {
            'exists': False,
            'count': 0,
            'total_mb': 0.0,
            'latest_name': None,
            'latest_time': None,
            'age_days': None,
        }
    items = []
    for entry in os.listdir(backups_dir):
        full = os.path.join(backups_dir, entry)
        try:
            if os.path.isdir(full) or entry.endswith('.zip') or entry.endswith('.db'):
                items.append((os.path.getmtime(full), entry))
        except OSError:
            pass
    items.sort(reverse=True)
    latest_name = items[0][1] if items else None
    latest_time = datetime.fromtimestamp(items[0][0]).strftime('%Y-%m-%d %H:%M') if items else None
    age_days = round(max(0.0, (datetime.now().timestamp() - items[0][0]) / 86400.0), 1) if items else None
    return {
        'exists': True,
        'count': len(items),
        'total_mb': round(_dir_size_bytes(backups_dir) / (1024 * 1024), 2),
        'latest_name': latest_name,
        'latest_time': latest_time,
        'age_days': age_days,
    }


def _try_is_dev_all_modules() -> bool:
    try:
        from app.services.module_service import is_dev_all_modules_enabled
        return bool(is_dev_all_modules_enabled())
    except Exception:
        return os.environ.get('SB_DEV_ALL_MODULES', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _collect_health_snapshot():
    ps = get_platform_setting()
    warn_pct = int(getattr(ps, 'storage_warn_pct', None) or 80)
    backup_alert_days = int(getattr(ps, 'backup_alert_days', None) or 7)

    data_dir = get_data_dir()
    try:
        disk = shutil.disk_usage(data_dir)
        disk_info = {
            'total_gb': round(disk.total / (1024 ** 3), 2),
            'used_gb': round(disk.used / (1024 ** 3), 2),
            'free_gb': round(disk.free / (1024 ** 3), 2),
            'used_pct': round((disk.used / disk.total) * 100.0, 1) if disk.total else 0.0,
        }
    except Exception:
        disk_info = {'total_gb': 0, 'used_gb': 0, 'free_gb': 0, 'used_pct': 0}

    data_dir_mb = round(_dir_size_bytes(data_dir) / (1024 * 1024), 2)
    backup_info = _inspect_backups(data_dir)
    primary_db_path = get_db_path()
    primary_check = _sqlite_quick_check(primary_db_path)
    primary_mb = _file_mb(primary_db_path)
    primary_wal_mb = _file_mb(primary_db_path + '-wal')
    offsite_google_connected = os.path.isfile(get_token_path())

    tenant_rows = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    tenant_health = []
    storage_alerts = []
    backup_alerts = []

    for t in tenant_rows:
        is_def = (t.slug == 'default') or (t.id == 1)
        db_p = primary_db_path if is_def else get_tenant_db_path(t.slug)
        exists = os.path.isfile(db_p)
        integrity = primary_check if is_def else (_sqlite_quick_check(db_p) if exists else 'missing')
        db_mb = _file_mb(db_p)
        wal_mb = _file_mb(db_p + '-wal')

        uploads_path = get_uploads_dir() if is_def else get_tenant_uploads_dir(t.slug)
        uploads_mb = round(_dir_size_bytes(uploads_path) / (1024 * 1024), 2)
        storage_used_mb = round(db_mb + wal_mb + uploads_mb, 2)
        quota_mb = float(getattr(t, 'storage_quota_mb', None) or 500.0)
        if quota_mb <= 0:
            quota_mb = 500.0
        storage_pct = round((storage_used_mb / quota_mb) * 100.0, 1)
        if storage_pct >= 95.0:
            storage_status = 'critical'
        elif storage_pct >= warn_pct:
            storage_status = 'warning'
        else:
            storage_status = 'ok'

        t_backup_info = backup_info if is_def else _inspect_backups(get_tenant_dir(t.slug))
        bk_age = t_backup_info.get('age_days')
        backup_stale = (t_backup_info.get('count', 0) == 0) or (bk_age is not None and bk_age > backup_alert_days)

        try:
            if is_def:
                with tenant_db_context(current_app, t):
                    st_cnt = Student.query.filter((Student.tenant_id == t.id) | (Student.tenant_id.is_(None))).count()
                    usr_cnt = User.query.filter((User.tenant_id == t.id) | (User.tenant_id.is_(None))).count()
            elif exists:
                with tenant_db_context(current_app, t):
                    st_cnt = Student.query.count()
                    usr_cnt = User.query.count()
            else:
                st_cnt = 0
                usr_cnt = 0
        except Exception:
            st_cnt = 0
            usr_cnt = 0

        row = {
            'tenant': t,
            'is_default': is_def,
            'db_exists': exists,
            'db_mb': db_mb,
            'wal_mb': wal_mb,
            'uploads_mb': uploads_mb,
            'storage_used_mb': storage_used_mb,
            'storage_quota_mb': quota_mb,
            'storage_pct': storage_pct,
            'storage_status': storage_status,
            'backup_info': t_backup_info,
            'backup_stale': backup_stale,
            'integrity': integrity,
            'students': st_cnt,
            'users': usr_cnt,
            'days_left': _days_until(t.expires_at),
        }
        tenant_health.append(row)

        if storage_status in ('warning', 'critical'):
            storage_alerts.append({
                'tenant_id': t.id,
                'tenant_name': t.name,
                'slug': t.slug,
                'used_mb': storage_used_mb,
                'quota_mb': quota_mb,
                'pct': storage_pct,
                'level': storage_status,
            })
        if backup_stale:
            backup_alerts.append({
                'tenant_id': t.id,
                'tenant_name': t.name,
                'slug': t.slug,
                'backup_count': t_backup_info.get('count', 0),
                'latest_time': t_backup_info.get('latest_time'),
                'age_days': bk_age,
                'threshold_days': backup_alert_days,
            })

    sys_info = {
        'python_version': sys.version.split()[0],
        'flask_version': getattr(flask, '__version__', 'unknown'),
        'sqlite_version': sqlite3.sqlite_version,
        'data_dir': data_dir,
        'data_dir_mb': data_dir_mb,
        'dev_all_modules': _try_is_dev_all_modules(),
        'offsite_google_connected': offsite_google_connected,
        'storage_warn_pct': warn_pct,
        'backup_alert_days': backup_alert_days,
    }
    return {
        'sys_info': sys_info,
        'disk_info': disk_info,
        'backup_info': backup_info,
        'primary_db_mb': primary_mb,
        'primary_wal_mb': primary_wal_mb,
        'primary_check': primary_check,
        'tenant_health': tenant_health,
        'storage_alerts': storage_alerts,
        'backup_alerts': backup_alerts,
    }


@superadmin_bp.route('/superadmin/health', methods=['GET'])
@login_required
@superadmin_required
def health_monitor():
    snap = _collect_health_snapshot()
    return render_template('superadmin/health.html', **snap)


@superadmin_bp.route('/superadmin/health.json', methods=['GET'])
@login_required
@superadmin_required
def health_monitor_json():
    snap = _collect_health_snapshot()
    return jsonify({
        'ok': True,
        'disk': snap['disk_info'],
        'primary_db': {
            'mb': snap['primary_db_mb'],
            'wal_mb': snap['primary_wal_mb'],
            'integrity': snap['primary_check'],
        },
        'offsite_google_connected': snap['sys_info']['offsite_google_connected'],
        'storage_warn_pct': snap['sys_info']['storage_warn_pct'],
        'backup_alert_days': snap['sys_info']['backup_alert_days'],
        'storage_alerts': snap['storage_alerts'],
        'backup_alerts': snap['backup_alerts'],
        'tenants': [
            {
                'id': r['tenant'].id,
                'slug': r['tenant'].slug,
                'name': r['tenant'].name,
                'storage_used_mb': r['storage_used_mb'],
                'storage_quota_mb': r['storage_quota_mb'],
                'storage_pct': r['storage_pct'],
                'storage_status': r['storage_status'],
                'backup_stale': r['backup_stale'],
                'integrity': r['integrity'],
            }
            for r in snap['tenant_health']
        ],
    })


# =========================================================
# PHASE 5.1 & 5.2: SUPERADMIN PLATFORM GOVERNANCE & DELEGATION
# =========================================================
def _get_or_create_setting_for_tenant(tenant):
    is_def = (tenant.slug == 'default') or (tenant.id == 1)
    st = SystemSetting.query.filter_by(tenant_id=tenant.id).order_by(SystemSetting.id.asc()).first()
    if not st and is_def:
        st = SystemSetting.query.filter(SystemSetting.tenant_id.is_(None)).order_by(SystemSetting.id.asc()).first()
    if not st:
        st = SystemSetting(
            tenant_id=tenant.id,
            school_name=(tenant.name or 'School')[:150],
            setup_completed=True,
        )
        db.session.add(st)
        db.session.flush()
    return st


@superadmin_bp.route('/superadmin/platform-settings', methods=['GET', 'POST'])
@login_required
@superadmin_required
def platform_settings():
    ps = get_platform_setting()

    if request.method == 'POST':
        section = (request.form.get('section') or 'all').strip().lower()

        if section in ('all', 'footer'):
            mode = (request.form.get('copyright_year_mode') or 'auto').strip().lower()
            ps.copyright_year_mode = mode if mode in ('auto', 'manual') else 'auto'
            ps.copyright_year_text = (request.form.get('copyright_year_text') or '').strip()[:30] or None
            ps.footer_copyright_text = (request.form.get('footer_copyright_text') or '').strip()[:250] or None
            ps.footer_copyright_text_bn = (request.form.get('footer_copyright_text_bn') or '').strip()[:250] or None
            ps.show_powered_by = bool(request.form.get('show_powered_by'))
            ps.powered_by_name = (request.form.get('powered_by_name') or 'SB EduSuite').strip()[:100] or 'SB EduSuite'
            ps.powered_by_url = sanitize_safe_url(request.form.get('powered_by_url'))
            ps.show_platform_link = bool(request.form.get('show_platform_link'))
            ps.show_developer_credit = bool(request.form.get('show_developer_credit'))
            ps.developer_name = (request.form.get('developer_name') or 'Siam Billah').strip()[:100] or 'Siam Billah'
            ps.developer_url = sanitize_safe_url(request.form.get('developer_url')) or 'https://github.com/siambillah'

        if section in ('all', 'maintenance'):
            ps.maintenance_enabled = bool(request.form.get('maintenance_enabled'))
            ps.maintenance_title = (request.form.get('maintenance_title') or '').strip()[:160] or None
            ps.maintenance_title_bn = (request.form.get('maintenance_title_bn') or '').strip()[:160] or None
            ps.maintenance_message = (request.form.get('maintenance_message') or '').strip() or None
            ps.maintenance_message_bn = (request.form.get('maintenance_message_bn') or '').strip() or None
            ps.maintenance_eta = (request.form.get('maintenance_eta') or '').strip()[:80] or None

        if section in ('all', 'announcement'):
            ps.announcement_enabled = bool(request.form.get('announcement_enabled'))
            lvl = (request.form.get('announcement_level') or 'info').strip().lower()
            ps.announcement_level = lvl if lvl in ('info', 'warning', 'danger', 'success') else 'info'
            ps.announcement_text = (request.form.get('announcement_text') or '').strip()[:300] or None
            ps.announcement_text_bn = (request.form.get('announcement_text_bn') or '').strip()[:300] or None
            ps.announcement_link_url = sanitize_safe_url(request.form.get('announcement_link_url'))
            ps.announcement_link_label = (request.form.get('announcement_link_label') or '').strip()[:80] or None

        if section in ('all', 'alerts'):
            w_pct = _safe_int(request.form.get('storage_warn_pct'), ps.storage_warn_pct or 80)
            ps.storage_warn_pct = max(50, min(99, w_pct or 80))
            b_days = _safe_int(request.form.get('backup_alert_days'), ps.backup_alert_days or 7)
            ps.backup_alert_days = max(1, min(90, b_days or 7))

        ps.updated_at = datetime.utcnow()
        db.session.commit()
        invalidate_platform_setting_cache()
        log_activity(
            'PLATFORM_SETTINGS_UPDATED',
            'PlatformSetting',
            ps.id,
            f'Updated platform governance (section={section}, year_mode={ps.copyright_year_mode}, maintenance={ps.maintenance_enabled}, announcement={ps.announcement_enabled})',
        )
        flash(_('Platform settings updated successfully!'), 'success')
        return redirect(url_for('superadmin.platform_settings'))

    all_tenants = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    tenant_governance = []
    for t in all_tenants:
        cfg_dict = {
            'footer_override_enabled': False,
            'copyright_year_mode': '',
            'copyright_year_text': '',
            'footer_custom_text': '',
            'footer_custom_text_bn': '',
            'hide_powered_by': False,
            'hide_platform_link': False,
            'hide_developer_credit': False,
            'maintenance_enabled': False,
            'maintenance_message': '',
            'maintenance_message_bn': '',
            'allow_admin_technical_seo': False,
            'allow_admin_integrations': False,
            'allow_admin_nav_json': False,
            'allow_admin_backup_restore': False,
        }
        try:
            with tenant_db_context(current_app, t):
                st = _get_or_create_setting_for_tenant(t)
                for key in list(cfg_dict.keys()):
                    val = getattr(st, key, None)
                    if isinstance(cfg_dict[key], bool):
                        cfg_dict[key] = bool(val)
                    else:
                        cfg_dict[key] = val or ''
        except Exception:
            pass
        tenant_governance.append({'tenant': t, 'cfg': cfg_dict})

    return render_template(
        'superadmin/platform_settings.html',
        ps=ps,
        tenant_governance=tenant_governance,
        current_year=datetime.now().year,
    )


@superadmin_bp.route('/superadmin/platform-settings/tenant/<int:tenant_id>', methods=['POST'])
@login_required
@superadmin_required
def update_tenant_governance(tenant_id):
    tenant = SchoolTenant.query.get_or_404(tenant_id)
    with tenant_db_context(current_app, tenant):
        st = _get_or_create_setting_for_tenant(tenant)
        st.footer_override_enabled = bool(request.form.get('footer_override_enabled'))
        t_mode = (request.form.get('copyright_year_mode') or '').strip().lower()
        st.copyright_year_mode = t_mode if t_mode in ('auto', 'manual') else None
        st.copyright_year_text = (request.form.get('copyright_year_text') or '').strip()[:30] or None
        st.footer_custom_text = (request.form.get('footer_custom_text') or '').strip()[:250] or None
        st.footer_custom_text_bn = (request.form.get('footer_custom_text_bn') or '').strip()[:250] or None
        st.hide_powered_by = bool(request.form.get('hide_powered_by'))
        st.hide_platform_link = bool(request.form.get('hide_platform_link'))
        st.hide_developer_credit = bool(request.form.get('hide_developer_credit'))

        st.maintenance_enabled = bool(request.form.get('maintenance_enabled'))
        st.maintenance_message = (request.form.get('maintenance_message') or '').strip() or None
        st.maintenance_message_bn = (request.form.get('maintenance_message_bn') or '').strip() or None

        st.allow_admin_technical_seo = bool(request.form.get('allow_admin_technical_seo'))
        st.allow_admin_integrations = bool(request.form.get('allow_admin_integrations'))
        st.allow_admin_nav_json = bool(request.form.get('allow_admin_nav_json'))
        st.allow_admin_backup_restore = bool(request.form.get('allow_admin_backup_restore'))
        db.session.commit()

        summary = (
            f'Tenant {tenant.slug}: maint={st.maintenance_enabled}, '
            f'footer_ov={st.footer_override_enabled}, wl_powered={st.hide_powered_by}, '
            f'del_seo={st.allow_admin_technical_seo}, del_int={st.allow_admin_integrations}, '
            f'del_nav={st.allow_admin_nav_json}, del_restore={st.allow_admin_backup_restore}'
        )

    log_activity('TENANT_GOVERNANCE_UPDATED', 'SchoolTenant', tenant.id, summary)
    flash(f'✅ Tenant "{tenant.name}" governance & delegation settings updated.', 'success')
    return redirect(url_for('superadmin.platform_settings') + f'#tenantGov{tenant.id}')
