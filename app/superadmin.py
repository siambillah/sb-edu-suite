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
    flash, session, g, current_app, send_file
)
from flask_login import login_required
from sqlalchemy import func

from app import db
from app.models import (
    SchoolTenant, TenantInvoice, Branch, User, Student, log_activity
)
from app.paths import get_data_dir, get_db_path, get_tenant_db_path, tenant_db_exists
from app.services.auth_service import admin_required, superadmin_required
from app.services.backup_service import create_backup_zip_bytes, create_raw_sqlite_snapshot_bytes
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


def _inspect_backups(data_dir: str) -> dict:
    backups_dir = os.path.join(data_dir, 'backups')
    if not os.path.isdir(backups_dir):
        return {'exists': False, 'count': 0, 'total_mb': 0.0, 'latest_name': None, 'latest_time': None}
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
    return {
        'exists': True,
        'count': len(items),
        'total_mb': round(_dir_size_bytes(backups_dir) / (1024 * 1024), 2),
        'latest_name': latest_name,
        'latest_time': latest_time,
    }


def _try_is_dev_all_modules() -> bool:
    try:
        from app.services.module_service import is_dev_all_modules_enabled
        return bool(is_dev_all_modules_enabled())
    except Exception:
        return os.environ.get('SB_DEV_ALL_MODULES', '1').strip().lower() not in ('0', 'false', 'no', 'off')


@superadmin_bp.route('/superadmin/health', methods=['GET'])
@login_required
@superadmin_required
def health_monitor():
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

    tenant_rows = SchoolTenant.query.order_by(SchoolTenant.id.asc()).all()
    tenant_health = []
    for t in tenant_rows:
        is_def = (t.slug == 'default') or (t.id == 1)
        db_p = primary_db_path if is_def else get_tenant_db_path(t.slug)
        exists = os.path.isfile(db_p)
        integrity = primary_check if is_def else (_sqlite_quick_check(db_p) if exists else 'missing')
        db_mb = _file_mb(db_p)
        wal_mb = _file_mb(db_p + '-wal')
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

        tenant_health.append({
            'tenant': t,
            'is_default': is_def,
            'db_exists': exists,
            'db_mb': db_mb,
            'wal_mb': wal_mb,
            'integrity': integrity,
            'students': st_cnt,
            'users': usr_cnt,
            'days_left': _days_until(t.expires_at),
        })

    sys_info = {
        'python_version': sys.version.split()[0],
        'flask_version': getattr(flask, '__version__', 'unknown'),
        'sqlite_version': sqlite3.sqlite_version,
        'data_dir': data_dir,
        'data_dir_mb': data_dir_mb,
        'dev_all_modules': _try_is_dev_all_modules(),
    }

    return render_template(
        'superadmin/health.html',
        sys_info=sys_info,
        disk_info=disk_info,
        backup_info=backup_info,
        primary_db_mb=primary_mb,
        primary_wal_mb=primary_wal_mb,
        primary_check=primary_check,
        tenant_health=tenant_health,
    )
