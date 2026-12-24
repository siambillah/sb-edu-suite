from datetime import datetime
import io
import json
import math
import re
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, session, g, current_app, send_file
)
from flask_login import login_required
from sqlalchemy import func

from app import db
from app.models import (
    SchoolTenant, Branch, User, Student, log_activity
)
from app.paths import tenant_db_exists
from app.services.auth_service import admin_required, superadmin_required
from app.services.backup_service import create_backup_zip_bytes, create_raw_sqlite_snapshot_bytes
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
