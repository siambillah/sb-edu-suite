"""
HR, Staff Attendance, Biometric ADMS Integration, Leave Management & Payroll Blueprint.
"""

import calendar
import math
import os
import re
from datetime import datetime, timedelta

from flask import (
    Blueprint, Response, flash, g, jsonify, redirect,
    render_template, request, send_file, session, url_for,
)
from flask_login import current_user, login_required

from app import db
from app.models import (
    BiometricDevice, SalaryPayment, StaffAttendance,
    StaffLeave, StaffProfile, User, log_activity,
)
from app.services.auth_service import accountant_or_admin_required, admin_required
from app.services.biometric_sync import (
    _normalize_date_str,
    _normalize_time_str,
    _parse_time_to_minutes,
    apply_biometric_punches,
    parse_adms_attlog,
    parse_biometric_log_file,
)
from app.paths import get_uploads_dir
from app.services.excel_handler import generate_xlsx_bytes
from app.services.media_service import save_compressed_image
from app.services.module_service import module_required
from app.services.share_service import amount_to_words
from app.services.tenant_service import get_scoped_or_404, get_tenant_setting, scope_model_query
import uuid
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename

hr_bp = Blueprint('hr', __name__)


def _make_unique_teacher_username(name: str, staff_code: str, custom_username: str | None = None) -> str:
    base = (custom_username or '').strip().lower()
    if not base:
        slug = re.sub(r'[^a-z0-9]+', '_', (name or '').strip().lower()).strip('_')
        if len(slug) < 3:
            slug = re.sub(r'[^a-z0-9]+', '', (staff_code or 'teacher').strip().lower()) or 'teacher'
        base = slug[:24]
    base = re.sub(r'\s+', '', base)[:44] or 'teacher'
    candidate = base
    idx = 1
    while User.query.filter(db.func.lower(User.username) == candidate.lower()).first():
        suffix = str(idx)
        candidate = f"{base[:50 - len(suffix)]}{suffix}"
        idx += 1
    return candidate


def _create_teacher_user_for_staff(name: str, staff_code: str, tid, bid, custom_username: str | None = None, custom_password: str | None = None):
    uname = _make_unique_teacher_username(name, staff_code, custom_username=custom_username)
    raw_pw = (custom_password or '').strip() or '123456'
    user = User(
        tenant_id=tid,
        branch_id=bid,
        name=name[:100],
        username=uname,
        password_hash=generate_password_hash(raw_pw),
        role='teacher',
    )
    db.session.add(user)
    db.session.flush()
    return user, raw_pw


def _save_staff_photo(file_obj):
    if not file_obj or not getattr(file_obj, 'filename', ''):
        return None
    orig = secure_filename(file_obj.filename)
    ext = os.path.splitext(orig)[1].lower()
    if ext not in ('.png', '.jpg', '.jpeg', '.webp'):
        return None
    fname = f"staff_{uuid.uuid4().hex[:12]}{ext}"
    dest = os.path.join(get_uploads_dir(), 'staff', fname)
    save_compressed_image(file_obj, dest, max_size=(800, 800), quality=85)
    return f"uploads/staff/{fname}"


def _safe_int(val, default=None):
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return int(num)
    except (ValueError, TypeError, OverflowError):
        return default


def _safe_float(val, default=0.0):
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return num
    except (ValueError, TypeError, OverflowError):
        return default


def _resolve_write_tenant_branch():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    if bid is None:
        branches = getattr(g, 'available_branches', []) or []
        if branches:
            main_b = next((b for b in branches if b.is_main), branches[0])
            bid = main_b.id
    return tid, bid


def _generate_staff_code(tenant_id):
    prefix = f"T{int(tenant_id)}-STF-" if (tenant_id is not None and int(tenant_id) > 1) else "STF-"
    existing_codes = {
        row[0]
        for row in db.session.query(StaffProfile.staff_code)
        .filter(StaffProfile.staff_code.like(f"{prefix}%"))
        .all()
        if row[0]
    }
    seq = 1
    while True:
        candidate = f"{prefix}{seq:03d}"
        if candidate not in existing_codes and not StaffProfile.query.filter_by(staff_code=candidate).first():
            return candidate
        seq += 1


def _compute_late_minutes(staff: StaffProfile, in_time_str: str | None) -> int:
    norm_in = _normalize_time_str(in_time_str)
    if not norm_in:
        return 0
    shift_start_min = _parse_time_to_minutes(staff.shift_start or '08:00', default=8 * 60)
    grace = int(staff.late_grace_minutes if staff.late_grace_minutes is not None else 15)
    in_min = _parse_time_to_minutes(norm_in, default=shift_start_min)
    return max(0, in_min - (shift_start_min + grace))


def _is_valid_month(month_str: str) -> bool:
    if not month_str or len(month_str) != 7 or month_str[4] != '-':
        return False
    try:
        datetime.strptime(month_str + '-01', '%Y-%m-%d')
        return True
    except ValueError:
        return False


# =========================================================
# 1. BIOMETRIC ADMS ENDPOINTS (NO @login_required)
# =========================================================
@hr_bp.route('/iclock/cdata', methods=['GET'])
@module_required('hr_biometric')
def iclock_cdata_handshake():
    """ZKTeco / eSSL ADMS device handshake endpoint."""
    sn = (request.args.get('SN') or '').strip()
    if not sn:
        return Response("Forbidden: Missing SN", status=403, mimetype='text/plain')

    device = scope_model_query(BiometricDevice.query, BiometricDevice, include_branch=False).filter_by(serial_number=sn, is_active=True).first()
    if not device:
        return Response("Forbidden: Unknown or inactive device", status=403, mimetype='text/plain')

    device.last_sync_at = datetime.utcnow()
    db.session.commit()

    body = (
        f"GET OPTION FROM: {sn}\n"
        f"Stamp=9999\n"
        f"OpStamp=9999\n"
        f"Realtime=1\n"
    )
    return Response(body, status=200, mimetype='text/plain')


@hr_bp.route('/iclock/getrequest', methods=['GET'])
@module_required('hr_biometric')
def iclock_getrequest():
    """ZKTeco / eSSL ADMS command polling endpoint."""
    sn = (request.args.get('SN') or '').strip()
    if sn:
        device = scope_model_query(BiometricDevice.query, BiometricDevice, include_branch=False).filter_by(serial_number=sn, is_active=True).first()
        if device:
            device.last_sync_at = datetime.utcnow()
            db.session.commit()
    return Response("OK", status=200, mimetype='text/plain')


@hr_bp.route('/iclock/cdata', methods=['POST'])
@module_required('hr_biometric')
def iclock_cdata_push():
    """ZKTeco / eSSL ADMS attendance push endpoint (ATTLOG TSV or JSON)."""
    sn = (request.args.get('SN') or '').strip()
    if not sn:
        return Response("Forbidden: Missing SN", status=403, mimetype='text/plain')

    device = scope_model_query(BiometricDevice.query, BiometricDevice, include_branch=False).filter_by(serial_number=sn, is_active=True).first()
    if not device:
        return Response("Forbidden: Unknown or inactive device", status=403, mimetype='text/plain')

    if device.api_key and device.api_key.strip():
        auth_header = (request.headers.get('Authorization') or '').strip()
        if auth_header.lower().startswith('bearer '):
            auth_header = auth_header[7:].strip()
        req_key = (
            request.headers.get('X-API-Key')
            or auth_header
            or request.args.get('api_key')
            or ''
        ).strip()
        if req_key != device.api_key.strip():
            return Response("Forbidden: Invalid API key", status=403, mimetype='text/plain')

    table = (request.args.get('table') or 'ATTLOG').strip().upper()
    if table != 'ATTLOG':
        device.last_sync_at = datetime.utcnow()
        db.session.commit()
        return Response("OK: 0", status=200, mimetype='text/plain')

    payload_text = request.get_data(as_text=True) or ''
    punches = parse_adms_attlog(payload_text)
    result = apply_biometric_punches(
        punches,
        tenant_id=device.tenant_id,
        branch_id=device.branch_id,
        device_sn=device.serial_number,
        source='biometric',
    )
    device.last_sync_at = datetime.utcnow()
    db.session.commit()

    return Response(f"OK: {result['processed']}", status=200, mimetype='text/plain')


# =========================================================
# 2. STAFF DIRECTORY CRUD (/hr/staff)
# =========================================================
@hr_bp.route('/hr/staff', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def staff_list():
    tid, bid = _resolve_write_tenant_branch()

    if request.method == 'POST':
        action = (request.form.get('action') or 'create').strip().lower()

        if action == 'toggle_active':
            staff_id = _safe_int(request.form.get('staff_id'))
            staff = get_scoped_or_404(StaffProfile, staff_id)
            staff.is_active = not bool(staff.is_active)
            db.session.commit()
            log_activity("STAFF_TOGGLE_ACTIVE", "StaffProfile", staff.id, f"Active={staff.is_active}")
            flash("Staff status updated.", "success")
            return redirect(url_for('hr.staff_list'))

        if action == 'create_login':
            staff_id = _safe_int(request.form.get('staff_id'))
            staff = get_scoped_or_404(StaffProfile, staff_id)
            if staff.user_id:
                flash(f"Staff '{staff.name}' already has a linked login account.", "info")
                return redirect(url_for('hr.staff_list'))
            user, raw_pw = _create_teacher_user_for_staff(
                staff.name,
                staff.staff_code or f"stf{staff.id}",
                tid,
                bid,
                custom_username=request.form.get('login_username'),
                custom_password=request.form.get('login_password'),
            )
            if staff.email:
                from app.services.password_service import sync_user_and_staff_email
                sync_user_and_staff_email(user, staff.email, staff=staff)
            if staff.phone and not user.phone:
                user.phone = staff.phone
            staff.user_id = user.id
            db.session.commit()
            log_activity("TEACHER_CREATED", "User", user.id, f"Created teacher login from staff {staff.name} ({user.username})")
            flash(f"✅ শিক্ষক '{staff.name}'-এর লগইন অ্যাকাউন্ট তৈরি হয়েছে! Username: {user.username} | Password: {raw_pw}", "success")
            return redirect(url_for('hr.staff_list'))

        if action == 'delete':
            staff_id = _safe_int(request.form.get('staff_id'))
            staff = get_scoped_or_404(StaffProfile, staff_id)
            sname = staff.name
            db.session.delete(staff)
            db.session.commit()
            log_activity("STAFF_DELETED", "StaffProfile", staff_id, f"Deleted staff {sname}")
            flash(f"Staff '{sname}' deleted.", "warning")
            return redirect(url_for('hr.staff_list'))

        name = (request.form.get('name') or '').strip()
        if not name:
            flash("Staff name is required.", "danger")
            return redirect(url_for('hr.staff_list'))

        user_id_raw = _safe_int(request.form.get('user_id'))
        linked_user_id = None
        if user_id_raw:
            u_obj = scope_model_query(
                User.query.filter(User.id == user_id_raw),
                User,
                include_branch=False,
            ).first()
            if u_obj:
                linked_user_id = u_obj.id

        req_code = (request.form.get('staff_code') or '').strip()
        bio_id = (request.form.get('biometric_user_id') or '').strip() or None
        raw_email = request.form.get('email') if 'email' in request.form else None

        if action == 'update':
            staff_id = _safe_int(request.form.get('staff_id'))
            staff = get_scoped_or_404(StaffProfile, staff_id)
            if req_code and req_code != staff.staff_code:
                dup = StaffProfile.query.filter(
                    StaffProfile.staff_code == req_code,
                    StaffProfile.id != staff.id,
                ).first()
                if dup:
                    flash("Staff code already exists.", "danger")
                    return redirect(url_for('hr.staff_list'))
                staff.staff_code = req_code
            staff.user_id = linked_user_id
            staff.name = name
            staff.name_bn = (request.form.get('name_bn') or '').strip() or None
            staff.designation = (request.form.get('designation') or '').strip() or None
            staff.department = (request.form.get('department') or 'Teaching').strip()
            staff.phone = (request.form.get('phone') or '').strip() or None
            staff.biometric_user_id = bio_id
            staff.basic_salary = max(0.0, _safe_float(request.form.get('basic_salary'), 0.0))
            staff.house_allowance = max(0.0, _safe_float(request.form.get('house_allowance'), 0.0))
            staff.medical_allowance = max(0.0, _safe_float(request.form.get('medical_allowance'), 0.0))
            staff.shift_start = (request.form.get('shift_start') or '08:00').strip()
            staff.shift_end = (request.form.get('shift_end') or '14:00').strip()
            staff.late_grace_minutes = max(0, _safe_int(request.form.get('late_grace_minutes'), 15))
            staff.joining_date = (request.form.get('joining_date') or '').strip() or None
            if 'email' in request.form:
                from app.services.password_service import sync_user_and_staff_email
                linked_user_obj = User.query.get(staff.user_id) if staff.user_id else None
                ok_mail, mail_err = sync_user_and_staff_email(linked_user_obj, raw_email, staff=staff)
                if not ok_mail:
                    db.session.rollback()
                    flash(f"❌ {mail_err}", "danger")
                    return redirect(url_for('hr.staff_list'))
            if request.form.get('remove_photo') == '1':
                staff.photo_path = None
            uploaded_photo = _save_staff_photo(request.files.get('photo'))
            if uploaded_photo:
                staff.photo_path = uploaded_photo
            db.session.commit()
            log_activity("STAFF_UPDATED", "StaffProfile", staff.id, f"Updated {staff.name}")
            flash(f"Staff '{staff.name}' updated successfully.", "success")
            return redirect(url_for('hr.staff_list'))

        # Create
        if req_code:
            if StaffProfile.query.filter_by(staff_code=req_code).first():
                flash("Staff code already exists.", "danger")
                return redirect(url_for('hr.staff_list'))
            staff_code = req_code
        else:
            staff_code = _generate_staff_code(tid)

        dept_val = (request.form.get('department') or 'Teaching').strip()
        create_login = request.form.get('create_login_account') in ('1', 'true', 'on', 'yes')
        created_login_info = None
        created_user_obj = None
        if linked_user_id is None and create_login:
            new_u, raw_pw = _create_teacher_user_for_staff(
                name,
                staff_code,
                tid,
                bid,
                custom_username=request.form.get('login_username'),
                custom_password=request.form.get('login_password'),
            )
            linked_user_id = new_u.id
            created_user_obj = new_u
            created_login_info = (new_u.username, raw_pw)

        staff = StaffProfile(
            tenant_id=tid,
            branch_id=bid,
            user_id=linked_user_id,
            staff_code=staff_code,
            name=name,
            name_bn=(request.form.get('name_bn') or '').strip() or None,
            designation=(request.form.get('designation') or '').strip() or None,
            department=dept_val,
            phone=(request.form.get('phone') or '').strip() or None,
            biometric_user_id=bio_id,
            basic_salary=max(0.0, _safe_float(request.form.get('basic_salary'), 0.0)),
            house_allowance=max(0.0, _safe_float(request.form.get('house_allowance'), 0.0)),
            medical_allowance=max(0.0, _safe_float(request.form.get('medical_allowance'), 0.0)),
            shift_start=(request.form.get('shift_start') or '08:00').strip(),
            shift_end=(request.form.get('shift_end') or '14:00').strip(),
            late_grace_minutes=max(0, _safe_int(request.form.get('late_grace_minutes'), 15)),
            joining_date=(request.form.get('joining_date') or '').strip() or None,
            photo_path=_save_staff_photo(request.files.get('photo')),
            is_active=True,
        )
        db.session.add(staff)
        if 'email' in request.form and (raw_email or '').strip():
            from app.services.password_service import sync_user_and_staff_email
            target_u = created_user_obj or (User.query.get(linked_user_id) if linked_user_id else None)
            ok_mail, mail_err = sync_user_and_staff_email(target_u, raw_email, staff=staff)
            if not ok_mail:
                db.session.rollback()
                flash(f"❌ {mail_err}", "danger")
                return redirect(url_for('hr.staff_list'))
        db.session.commit()
        log_activity("STAFF_CREATED", "StaffProfile", staff.id, f"Created {staff.staff_code} - {staff.name}")
        if created_login_info:
            flash(f"✅ স্টাফ '{staff.name}' ({staff.staff_code}) ও শিক্ষক লগইন তৈরি হয়েছে! Username: {created_login_info[0]} | Password: {created_login_info[1]}", "success")
        else:
            flash(f"Staff '{staff.name}' ({staff.staff_code}) added successfully.", "success")
        return redirect(url_for('hr.staff_list'))

    search_q = (request.args.get('q') or '').strip()
    dept_filter = (request.args.get('department') or '').strip()

    q = scope_model_query(StaffProfile.query, StaffProfile)
    if dept_filter:
        q = q.filter(StaffProfile.department == dept_filter)
    if search_q:
        like_pat = f"%{search_q}%"
        q = q.filter(
            (StaffProfile.name.ilike(like_pat))
            | (StaffProfile.staff_code.ilike(like_pat))
            | (StaffProfile.biometric_user_id.ilike(like_pat))
            | (StaffProfile.phone.ilike(like_pat))
            | (StaffProfile.email.ilike(like_pat))
        )
    staff_members = q.order_by(StaffProfile.id.asc()).all()
    users = scope_model_query(User.query, User, include_branch=False).order_by(User.name.asc()).all()
    users_map = {u.id: u for u in users}
    one_time_reset_pw = session.pop('_one_time_reset_pw', None)

    return render_template(
        'hr/staff_list.html',
        staff_members=staff_members,
        users=users,
        users_map=users_map,
        search_q=search_q,
        dept_filter=dept_filter,
        one_time_reset_pw=one_time_reset_pw,
    )


@hr_bp.route('/hr/staff/<int:staff_id>/reset-password', methods=['POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def reset_staff_password(staff_id):
    """Direct admin password reset for a staff member with a linked login account."""
    from flask import abort
    from app.services.password_service import (
        apply_user_password,
        can_admin_reset_user,
        generate_strong_temp_password,
        validate_password_strength,
    )

    staff = get_scoped_or_404(StaffProfile, staff_id, include_branch=False)
    if not staff.user_id:
        flash('❌ এই স্টাফের কোনো লগইন অ্যাকাউন্ট যুক্ত নেই। আগে লগইন অ্যাকাউন্ট তৈরি করুন।', 'danger')
        return redirect(url_for('hr.staff_list'))

    target_user = scope_model_query(
        User.query.filter_by(id=staff.user_id), User, include_branch=False
    ).first()
    if not target_user:
        flash('❌ যুক্ত ইউজার অ্যাকাউন্টটি পাওয়া যায়নি।', 'danger')
        return redirect(url_for('hr.staff_list'))

    if not can_admin_reset_user(current_user, target_user):
        abort(403)

    mode = (request.form.get('mode') or 'auto').strip().lower()
    if mode == 'custom':
        new_pw = request.form.get('new_password') or ''
        ok_pw, err = validate_password_strength(new_pw, username=target_user.username)
        if not ok_pw:
            flash(f'❌ {err}', 'danger')
            return redirect(url_for('hr.staff_list'))
    else:
        new_pw = generate_strong_temp_password()

    apply_user_password(
        target_user,
        new_pw,
        mark_pending_requests_status='approved',
        reviewer=current_user,
        admin_note='Direct reset from HR Staff Directory',
    )
    db.session.commit()
    session['_one_time_reset_pw'] = {
        'username': target_user.username,
        'name': target_user.name,
        'password': new_pw,
    }
    log_activity(
        "ADMIN_RESET_TEACHER_PASSWORD",
        "User",
        target_user.id,
        f"Admin {current_user.username} reset password for staff {staff.staff_code} ({target_user.username}) via HR",
    )
    flash(f"✅ '{target_user.name}' ({target_user.username})-এর পাসওয়ার্ড রিসেট করা হয়েছে। নিচের ব্যানার থেকে এককালীন পাসওয়ার্ড কপি করুন।", 'success')
    return redirect(url_for('hr.staff_list'))


# =========================================================
# 3. BIOMETRIC DEVICES CRUD (/hr/devices)
# =========================================================
@hr_bp.route('/hr/devices', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def biometric_devices():
    tid, bid = _resolve_write_tenant_branch()

    if request.method == 'POST':
        action = (request.form.get('action') or 'create').strip().lower()

        if action == 'toggle_active':
            dev_id = _safe_int(request.form.get('device_id'))
            dev = get_scoped_or_404(BiometricDevice, dev_id)
            dev.is_active = not bool(dev.is_active)
            db.session.commit()
            log_activity("BIOMETRIC_DEVICE_TOGGLED", "BiometricDevice", dev.id, f"Active={dev.is_active}")
            flash(f"Device '{dev.name}' is now {'Active' if dev.is_active else 'Inactive'}.", "success")
            return redirect(url_for('hr.biometric_devices'))

        if action == 'delete':
            dev_id = _safe_int(request.form.get('device_id'))
            dev = get_scoped_or_404(BiometricDevice, dev_id)
            dname = dev.name
            db.session.delete(dev)
            db.session.commit()
            log_activity("BIOMETRIC_DEVICE_DELETED", "BiometricDevice", dev_id, f"Deleted {dname}")
            flash(f"Device '{dname}' deleted.", "warning")
            return redirect(url_for('hr.biometric_devices'))

        name = (request.form.get('name') or '').strip()
        sn = (request.form.get('serial_number') or '').strip()
        if not name or not sn:
            flash("Device name and serial number are required.", "danger")
            return redirect(url_for('hr.biometric_devices'))

        if action == 'update':
            dev_id = _safe_int(request.form.get('device_id'))
            dev = get_scoped_or_404(BiometricDevice, dev_id)
            dup = BiometricDevice.query.filter(
                BiometricDevice.serial_number == sn,
                BiometricDevice.id != dev.id,
            ).first()
            if dup:
                flash("Serial number already registered to another device.", "danger")
                return redirect(url_for('hr.biometric_devices'))
            dev.name = name
            dev.serial_number = sn
            dev.device_type = (request.form.get('device_type') or 'ZKTeco').strip()
            dev.api_key = (request.form.get('api_key') or '').strip() or None
            dev.ip_address = (request.form.get('ip_address') or '').strip() or None
            db.session.commit()
            log_activity("BIOMETRIC_DEVICE_UPDATED", "BiometricDevice", dev.id, f"Updated {dev.serial_number}")
            flash(f"Device '{dev.name}' updated.", "success")
            return redirect(url_for('hr.biometric_devices'))

        if BiometricDevice.query.filter_by(serial_number=sn).first():
            flash("A biometric device with this serial number already exists.", "danger")
            return redirect(url_for('hr.biometric_devices'))

        dev = BiometricDevice(
            tenant_id=tid,
            branch_id=bid,
            name=name,
            serial_number=sn,
            device_type=(request.form.get('device_type') or 'ZKTeco').strip(),
            api_key=(request.form.get('api_key') or '').strip() or None,
            ip_address=(request.form.get('ip_address') or '').strip() or None,
            is_active=True,
        )
        db.session.add(dev)
        db.session.commit()
        log_activity("BIOMETRIC_DEVICE_CREATED", "BiometricDevice", dev.id, f"Registered {dev.serial_number}")
        flash(f"Biometric device '{dev.name}' registered.", "success")
        return redirect(url_for('hr.biometric_devices'))

    devices = scope_model_query(BiometricDevice.query, BiometricDevice).order_by(BiometricDevice.id.desc()).all()
    adms_url = url_for('hr.iclock_cdata_handshake', _external=True)
    return render_template('hr/devices.html', devices=devices, adms_url=adms_url)


# =========================================================
# 4. OFFLINE BIOMETRIC LOG IMPORT (/hr/biometric/import)
# =========================================================
@hr_bp.route('/hr/biometric/import', methods=['POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def import_biometric_logs():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    file = request.files.get('log_file') or request.files.get('file')
    if not file or not file.filename:
        flash("Please choose a .dat, .csv, or .xlsx biometric log file.", "warning")
        return redirect(url_for('hr.staff_attendance'))

    ext = os.path.splitext(file.filename.strip().lower())[1]
    if ext not in ('.dat', '.txt', '.csv', '.xlsx'):
        flash("Unsupported file type. Upload .dat, .csv, or .xlsx.", "danger")
        return redirect(url_for('hr.staff_attendance'))

    try:
        punches = parse_biometric_log_file(file, file.filename)
    except Exception as exc:
        flash(f"Failed to parse biometric file: {exc}", "danger")
        return redirect(url_for('hr.staff_attendance'))

    if not punches:
        flash("No valid punch records found in uploaded file.", "warning")
        return redirect(url_for('hr.staff_attendance'))

    device_sn = (request.form.get('device_sn') or '').strip() or 'OFFLINE-IMPORT'
    res = apply_biometric_punches(
        punches,
        tenant_id=tid,
        branch_id=bid,
        device_sn=device_sn,
        source='biometric',
    )
    log_activity(
        "BIOMETRIC_LOG_IMPORTED",
        "StaffAttendance",
        file.filename,
        f"Processed={res['processed']}, Touched={res['records_touched']}, Unmatched={res['unmatched']}",
    )
    msg = (
        f"Imported {res['processed']} biometric punches "
        f"({res['records_touched']} attendance records updated)."
    )
    if res['unmatched']:
        msg += f" Unmatched PINs ({res['unmatched']}): {', '.join(res['unmatched_pins'][:10])}"
    flash(msg, "success" if res['processed'] > 0 else "warning")
    return redirect(url_for('hr.staff_attendance'))


# =========================================================
# 5. STAFF DAILY ATTENDANCE & MONTHLY REGISTER (/hr/attendance)
# =========================================================
@hr_bp.route('/hr/attendance', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def staff_attendance():
    tid, bid = _resolve_write_tenant_branch()
    today_str = datetime.now().strftime('%Y-%m-%d')

    if request.method == 'POST':
        att_date = _normalize_date_str(request.form.get('att_date')) or today_str
        staff_ids = request.form.getlist('staff_ids')

        allowed_staff = {
            s.id: s
            for s in scope_model_query(StaffProfile.query, StaffProfile).all()
        }

        saved = 0
        for st_id_raw in staff_ids:
            st_id = _safe_int(st_id_raw)
            if not st_id or st_id not in allowed_staff:
                continue
            staff = allowed_staff[st_id]
            status = (request.form.get(f'status_{st_id}') or 'Present').strip()
            if status not in ('Present', 'Late', 'Absent', 'Leave'):
                status = 'Present'

            in_time = _normalize_time_str(request.form.get(f'in_time_{st_id}'))
            out_time = _normalize_time_str(request.form.get(f'out_time_{st_id}'))
            remarks = (request.form.get(f'remarks_{st_id}') or '').strip()[:150] or None

            rec = StaffAttendance.query.filter_by(staff_id=staff.id, date=att_date).first()
            if not rec:
                rec = StaffAttendance(
                    tenant_id=staff.tenant_id if staff.tenant_id is not None else tid,
                    branch_id=staff.branch_id if staff.branch_id is not None else bid,
                    staff_id=staff.id,
                    date=att_date,
                    source='manual',
                )
                db.session.add(rec)

            rec.status = status
            rec.in_time = in_time
            rec.out_time = out_time
            rec.remarks = remarks
            rec.source = 'manual'

            if status in ('Absent', 'Leave'):
                rec.late_minutes = 0
            elif in_time:
                rec.late_minutes = _compute_late_minutes(staff, in_time)
            elif status == 'Late' and not rec.late_minutes:
                rec.late_minutes = 15
            elif status == 'Present':
                rec.late_minutes = 0

            saved += 1

        db.session.commit()
        log_activity("STAFF_ATTENDANCE_SAVED", "StaffAttendance", att_date, f"Saved {saved} staff records")
        flash(f"Staff attendance saved for {att_date} ({saved} records).", "success")
        return redirect(url_for('hr.staff_attendance', att_date=att_date))

    active_tab = (request.args.get('tab') or 'entry').strip()
    att_date = _normalize_date_str(request.args.get('att_date')) or today_str
    month_str = (request.args.get('month') or datetime.now().strftime('%Y-%m')).strip()
    if not _is_valid_month(month_str):
        month_str = datetime.now().strftime('%Y-%m')

    staff_members = (
        scope_model_query(StaffProfile.query, StaffProfile)
        .filter((StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)))  # noqa: E712
        .order_by(StaffProfile.id.asc())
        .all()
    )
    staff_ids = [s.id for s in staff_members]

    existing_map = {}
    if staff_ids and active_tab == 'entry':
        recs = StaffAttendance.query.filter(
            StaffAttendance.staff_id.in_(staff_ids),
            StaffAttendance.date == att_date,
        ).all()
        existing_map = {r.staff_id: r for r in recs}

    register_rows = []
    days_in_month = 30
    if active_tab in ('register', 'summary'):
        yr_num, mo_num = map(int, month_str.split('-'))
        days_in_month = calendar.monthrange(yr_num, mo_num)[1]
        month_recs = []
        if staff_ids:
            month_recs = StaffAttendance.query.filter(
                StaffAttendance.staff_id.in_(staff_ids),
                StaffAttendance.date.like(f"{month_str}-%"),
            ).all()

        by_staff = {sid: [] for sid in staff_ids}
        for r in month_recs:
            by_staff.setdefault(r.staff_id, []).append(r)

        for s in staff_members:
            recs = by_staff.get(s.id, [])
            day_map = {}
            for r in recs:
                try:
                    d_int = int(r.date.split('-')[2])
                    day_map[d_int] = r.status
                except (ValueError, IndexError):
                    pass
            p_cnt = sum(1 for r in recs if r.status == 'Present')
            l_cnt = sum(1 for r in recs if r.status == 'Late')
            a_cnt = sum(1 for r in recs if r.status == 'Absent')
            lv_cnt = sum(1 for r in recs if r.status == 'Leave')
            late_min = sum(int(r.late_minutes or 0) for r in recs)
            register_rows.append({
                'staff': s,
                'day_map': day_map,
                'present': p_cnt,
                'late': l_cnt,
                'absent': a_cnt,
                'leave': lv_cnt,
                'late_minutes': late_min,
                'total_marked': len(recs),
            })

        if request.args.get('export') == 'xlsx':
            rows_xlsx = [
                [f"Staff Attendance Register - {month_str}"],
                ["Code", "Name", "Department", "Present", "Late", "Absent", "Leave", "Late Mins"],
            ]
            for row in register_rows:
                rows_xlsx.append([
                    row['staff'].staff_code or '',
                    row['staff'].name,
                    row['staff'].department or '',
                    row['present'],
                    row['late'],
                    row['absent'],
                    row['leave'],
                    row['late_minutes'],
                ])
            xlsx_io = generate_xlsx_bytes(f"Staff_Att_{month_str}", rows_xlsx)
            return send_file(
                xlsx_io,
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                as_attachment=True,
                download_name=f"Staff_Attendance_{month_str}.xlsx",
            )

    devices = scope_model_query(BiometricDevice.query, BiometricDevice).order_by(BiometricDevice.name.asc()).all()

    return render_template(
        'hr/attendance.html',
        active_tab=active_tab,
        att_date=att_date,
        month_str=month_str,
        days_in_month=days_in_month,
        staff_members=staff_members,
        existing_map=existing_map,
        register_rows=register_rows,
        devices=devices,
    )


# =========================================================
# 6. STAFF SELF QR CHECK-IN / CHECK-OUT (/hr/qr-checkin)
# =========================================================
@hr_bp.route('/hr/qr-checkin', methods=['POST'])
@login_required
@module_required('hr_biometric')
def qr_checkin():
    wants_json = request.is_json or request.args.get('format') == 'json'
    staff = scope_model_query(
        StaffProfile.query.filter(StaffProfile.user_id == current_user.id),
        StaffProfile,
        include_branch=False,
    ).first()

    if not staff:
        if wants_json:
            return jsonify({'ok': False, 'error': 'No staff profile linked to your user account.'}), 404
        flash("No staff profile is linked to your user account.", "warning")
        return redirect(request.referrer or url_for('hr.leaves'))

    payload = request.get_json(silent=True) or {}
    lat = (request.form.get('latitude') or payload.get('latitude') or '').strip()[:30] or None
    lng = (request.form.get('longitude') or payload.get('longitude') or '').strip()[:30] or None

    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    now_time = now.strftime('%H:%M:%S')

    rec = StaffAttendance.query.filter_by(staff_id=staff.id, date=today).first()
    if not rec:
        late_min = _compute_late_minutes(staff, now_time)
        rec = StaffAttendance(
            tenant_id=staff.tenant_id if staff.tenant_id is not None else getattr(g, 'current_tenant_id', None),
            branch_id=staff.branch_id if staff.branch_id is not None else getattr(g, 'current_branch_id', None),
            staff_id=staff.id,
            date=today,
            in_time=now_time,
            out_time=None,
            late_minutes=late_min,
            status='Late' if late_min > 0 else 'Present',
            source='qr',
            latitude=lat,
            longitude=lng,
        )
        db.session.add(rec)
        action = 'checkin'
    elif not rec.in_time:
        late_min = _compute_late_minutes(staff, now_time)
        rec.in_time = now_time
        rec.late_minutes = late_min
        rec.status = 'Late' if late_min > 0 else 'Present'
        rec.source = rec.source or 'qr'
        if lat:
            rec.latitude = lat
        if lng:
            rec.longitude = lng
        action = 'checkin'
    else:
        rec.out_time = now_time
        if lat:
            rec.latitude = lat
        if lng:
            rec.longitude = lng
        action = 'checkout'

    db.session.commit()
    log_activity("STAFF_QR_CHECKIN", "StaffAttendance", rec.id, f"{staff.name} {action} at {now_time}")

    if wants_json:
        return jsonify({
            'ok': True,
            'action': action,
            'staff_id': staff.id,
            'date': today,
            'in_time': rec.in_time,
            'out_time': rec.out_time,
            'status': rec.status,
            'late_minutes': rec.late_minutes,
        })

    flash(f"QR {action.title()} recorded at {now_time} ({rec.status}).", "success")
    return redirect(request.referrer or url_for('hr.leaves'))


# =========================================================
# 7. LEAVE MANAGEMENT (/hr/leaves)
# =========================================================
@hr_bp.route('/hr/leaves', methods=['GET', 'POST'])
@login_required
@module_required('hr_biometric')
def leaves():
    is_admin = getattr(current_user, 'role', None) in ('admin', 'superadmin')
    my_staff = scope_model_query(
        StaffProfile.query.filter(StaffProfile.user_id == current_user.id),
        StaffProfile,
        include_branch=False,
    ).first()

    if request.method == 'POST':
        req_staff_id = _safe_int(request.form.get('staff_id'))
        if is_admin and req_staff_id:
            target_staff = get_scoped_or_404(StaffProfile, req_staff_id)
        else:
            target_staff = my_staff

        if not target_staff:
            flash("No staff profile found to apply for leave.", "danger")
            return redirect(url_for('hr.leaves'))

        start_str = _normalize_date_str(request.form.get('start_date'))
        end_str = _normalize_date_str(request.form.get('end_date')) or start_str
        if not start_str or not end_str:
            flash("Valid start date and end date are required.", "danger")
            return redirect(url_for('hr.leaves'))

        d1 = datetime.strptime(start_str, '%Y-%m-%d').date()
        d2 = datetime.strptime(end_str, '%Y-%m-%d').date()
        if d2 < d1:
            flash("End date cannot be earlier than start date.", "danger")
            return redirect(url_for('hr.leaves'))

        total_days = (d2 - d1).days + 1
        if total_days > 366:
            flash("Leave duration cannot exceed 366 days in a single request.", "danger")
            return redirect(url_for('hr.leaves'))
        leave_type = (request.form.get('leave_type') or 'Casual').strip()
        reason = (request.form.get('reason') or '').strip()

        leave_obj = StaffLeave(
            tenant_id=target_staff.tenant_id if target_staff.tenant_id is not None else getattr(g, 'current_tenant_id', None),
            branch_id=target_staff.branch_id if target_staff.branch_id is not None else getattr(g, 'current_branch_id', None),
            staff_id=target_staff.id,
            leave_type=leave_type,
            start_date=start_str,
            end_date=end_str,
            total_days=total_days,
            reason=reason,
            status='Pending',
        )
        db.session.add(leave_obj)
        db.session.commit()
        log_activity("LEAVE_APPLIED", "StaffLeave", leave_obj.id, f"{target_staff.name} ({start_str} to {end_str})")
        flash(f"Leave request submitted for {total_days} day(s).", "success")
        return redirect(url_for('hr.leaves'))

    if is_admin:
        leave_records = scope_model_query(StaffLeave.query, StaffLeave).order_by(StaffLeave.id.desc()).all()
        staff_options = scope_model_query(StaffProfile.query, StaffProfile).order_by(StaffProfile.name.asc()).all()
    elif my_staff:
        leave_records = (
            scope_model_query(StaffLeave.query, StaffLeave, include_branch=False)
            .filter(StaffLeave.staff_id == my_staff.id)
            .order_by(StaffLeave.id.desc())
            .all()
        )
        staff_options = [my_staff]
    else:
        leave_records = []
        staff_options = []

    return render_template(
        'hr/leaves.html',
        leave_records=leave_records,
        staff_options=staff_options,
        my_staff=my_staff,
        is_admin=is_admin,
    )


@hr_bp.route('/hr/leaves/<int:id>/approve', methods=['POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def approve_leave(id):
    leave_obj = get_scoped_or_404(StaffLeave, id)
    if leave_obj.status == 'Approved':
        flash("Leave request is already approved.", "info")
        return redirect(url_for('hr.leaves'))

    leave_obj.status = 'Approved'
    leave_obj.approved_by = current_user.username

    d1 = datetime.strptime(leave_obj.start_date, '%Y-%m-%d').date()
    d2 = min(datetime.strptime(leave_obj.end_date, '%Y-%m-%d').date(), d1 + timedelta(days=365))
    cur = d1
    created_att = 0
    while cur <= d2:
        d_str = cur.strftime('%Y-%m-%d')
        existing = StaffAttendance.query.filter_by(staff_id=leave_obj.staff_id, date=d_str).first()
        if not existing:
            att = StaffAttendance(
                tenant_id=leave_obj.tenant_id,
                branch_id=leave_obj.branch_id,
                staff_id=leave_obj.staff_id,
                date=d_str,
                late_minutes=0,
                status='Leave',
                source='leave',
                remarks=f"{leave_obj.leave_type} Leave",
            )
            db.session.add(att)
            created_att += 1
        elif existing.status == 'Absent':
            existing.status = 'Leave'
            existing.late_minutes = 0
            existing.source = 'leave'
            existing.remarks = f"{leave_obj.leave_type} Leave"
            created_att += 1
        cur += timedelta(days=1)

    db.session.commit()
    log_activity("LEAVE_APPROVED", "StaffLeave", leave_obj.id, f"Approved ({created_att} leave attendance days)")
    flash(f"Leave approved and {created_att} attendance day(s) marked as Leave.", "success")
    return redirect(url_for('hr.leaves'))


@hr_bp.route('/hr/leaves/<int:id>/reject', methods=['POST'])
@login_required
@admin_required
@module_required('hr_biometric')
def reject_leave(id):
    leave_obj = get_scoped_or_404(StaffLeave, id)
    if leave_obj.status == 'Pending':
        leave_obj.status = 'Rejected'
        leave_obj.approved_by = current_user.username
        db.session.commit()
        log_activity("LEAVE_REJECTED", "StaffLeave", leave_obj.id, "Leave rejected")
        flash("Leave request rejected.", "warning")
    else:
        flash(f"Leave request is already {leave_obj.status}.", "info")
    return redirect(url_for('hr.leaves'))


# =========================================================
# 8. PAYROLL & BILINGUAL PAYSLIP (/hr/payroll, /hr/payslip/<id>)
# =========================================================
def _compute_staff_month_metrics(staff: StaffProfile, atts: list[StaffAttendance], days_in_month: int) -> dict:
    present_days = sum(1 for a in atts if a.status == 'Present')
    late_days = sum(1 for a in atts if a.status == 'Late')
    absent_days = sum(1 for a in atts if a.status == 'Absent')
    leave_days = sum(1 for a in atts if a.status == 'Leave')

    basic = round(float(staff.basic_salary or 0.0), 2)
    house = round(float(staff.house_allowance or 0.0), 2)
    medical = round(float(staff.medical_allowance or 0.0), 2)
    allowances = round(house + medical, 2)
    gross = round(basic + allowances, 2)

    per_day = (gross / days_in_month) if days_in_month > 0 else 0.0
    unpaid_deduction = round(absent_days * per_day, 2)
    net_paid = round(max(0.0, gross - unpaid_deduction), 2)

    return {
        'present_days': present_days,
        'late_days': late_days,
        'absent_days': absent_days,
        'leave_days': leave_days,
        'basic_salary': basic,
        'allowances': allowances,
        'gross_salary': gross,
        'unpaid_deduction': unpaid_deduction,
        'net_paid': net_paid,
    }


def _create_salary_payment_idempotent(
    staff: StaffProfile,
    salary_month: str,
    metrics: dict,
    payment_method: str,
    payment_date: str,
    extra_deduction: float = 0.0,
):
    existing = SalaryPayment.query.filter_by(staff_id=staff.id, salary_month=salary_month).first()
    if existing:
        return existing, False

    total_deduction = round(max(0.0, metrics['unpaid_deduction'] + max(0.0, extra_deduction)), 2)
    gross = metrics['gross_salary']
    net_paid = round(max(0.0, gross - total_deduction), 2)

    tid, bid = _resolve_write_tenant_branch()
    sp = SalaryPayment(
        tenant_id=staff.tenant_id if staff.tenant_id is not None else tid,
        branch_id=staff.branch_id if staff.branch_id is not None else bid,
        staff_id=staff.id,
        salary_month=salary_month,
        basic_salary=metrics['basic_salary'],
        allowances=metrics['allowances'],
        deductions=total_deduction,
        net_paid=net_paid,
        present_days=metrics['present_days'],
        late_days=metrics['late_days'],
        absent_days=metrics['absent_days'],
        leave_days=metrics['leave_days'],
        payment_method=payment_method or 'Cash',
        payment_date=payment_date,
        paid_by=current_user.username,
    )
    db.session.add(sp)
    db.session.flush()

    try:
        from app.services.accounting_service import create_debit_voucher_for_salary
        voucher = create_debit_voucher_for_salary(
            sp,
            staff.name,
            created_by=current_user.username,
        )
        if voucher and not sp.voucher_id:
            sp.voucher_id = voucher.id
    except ImportError:
        pass

    return sp, True


@hr_bp.route('/hr/payroll', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
@module_required('hr_biometric')
def payroll():
    default_month = datetime.now().strftime('%Y-%m')
    salary_month = (request.values.get('salary_month') or request.values.get('month') or default_month).strip()
    if not _is_valid_month(salary_month):
        salary_month = default_month

    yr_num, mo_num = map(int, salary_month.split('-'))
    days_in_month = calendar.monthrange(yr_num, mo_num)[1]

    if request.method == 'POST':
        action = (request.form.get('action') or 'pay_one').strip()
        payment_method = (request.form.get('payment_method') or 'Cash').strip()
        payment_date = _normalize_date_str(request.form.get('payment_date')) or datetime.now().strftime('%Y-%m-%d')

        if action == 'pay_all':
            staff_members = (
                scope_model_query(StaffProfile.query, StaffProfile)
                .filter((StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)))  # noqa: E712
                .order_by(StaffProfile.id.asc())
                .all()
            )
            s_ids = [s.id for s in staff_members]
            atts = (
                StaffAttendance.query.filter(
                    StaffAttendance.staff_id.in_(s_ids),
                    StaffAttendance.date.like(f"{salary_month}-%"),
                ).all()
                if s_ids else []
            )
            att_map = {sid: [] for sid in s_ids}
            for a in atts:
                att_map.setdefault(a.staff_id, []).append(a)

            paid_now = 0
            for s in staff_members:
                metrics = _compute_staff_month_metrics(s, att_map.get(s.id, []), days_in_month)
                _, created = _create_salary_payment_idempotent(
                    s, salary_month, metrics, payment_method, payment_date
                )
                if created:
                    paid_now += 1
            db.session.commit()
            log_activity("PAYROLL_BULK_PAID", "SalaryPayment", salary_month, f"Paid {paid_now} staff for {salary_month}")
            flash(f"Payroll processed for {salary_month}: {paid_now} salary payment(s) created.", "success")
            return redirect(url_for('hr.payroll', month=salary_month))

        staff_id = _safe_int(request.form.get('staff_id'))
        staff = get_scoped_or_404(StaffProfile, staff_id)
        atts = StaffAttendance.query.filter(
            StaffAttendance.staff_id == staff.id,
            StaffAttendance.date.like(f"{salary_month}-%"),
        ).all()
        metrics = _compute_staff_month_metrics(staff, atts, days_in_month)
        extra_deduction = max(0.0, _safe_float(request.form.get('extra_deduction'), 0.0))

        sp, created = _create_salary_payment_idempotent(
            staff,
            salary_month,
            metrics,
            payment_method,
            payment_date,
            extra_deduction=extra_deduction,
        )
        db.session.commit()
        if created:
            log_activity("SALARY_PAID", "SalaryPayment", sp.id, f"{staff.name} ({salary_month}): {sp.net_paid}")
            flash(f"Salary paid to {staff.name} for {salary_month}.", "success")
        else:
            flash(f"Salary for {staff.name} ({salary_month}) was already paid.", "info")
        return redirect(url_for('hr.payroll', month=salary_month))

    staff_members = (
        scope_model_query(StaffProfile.query, StaffProfile)
        .filter((StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)))  # noqa: E712
        .order_by(StaffProfile.id.asc())
        .all()
    )
    staff_ids = [s.id for s in staff_members]

    att_map = {sid: [] for sid in staff_ids}
    paid_map = {}
    if staff_ids:
        atts = StaffAttendance.query.filter(
            StaffAttendance.staff_id.in_(staff_ids),
            StaffAttendance.date.like(f"{salary_month}-%"),
        ).all()
        for a in atts:
            att_map.setdefault(a.staff_id, []).append(a)

        existing_payments = SalaryPayment.query.filter(
            SalaryPayment.staff_id.in_(staff_ids),
            SalaryPayment.salary_month == salary_month,
        ).all()
        paid_map = {p.staff_id: p for p in existing_payments}

    payroll_rows = []
    total_gross = 0.0
    total_deductions = 0.0
    total_net = 0.0
    paid_count = 0

    for s in staff_members:
        metrics = _compute_staff_month_metrics(s, att_map.get(s.id, []), days_in_month)
        payment = paid_map.get(s.id)
        if payment:
            paid_count += 1
        total_gross += metrics['gross_salary']
        total_deductions += payment.deductions if payment else metrics['unpaid_deduction']
        total_net += payment.net_paid if payment else metrics['net_paid']
        payroll_rows.append({
            'staff': s,
            'metrics': metrics,
            'payment': payment,
        })

    return render_template(
        'hr/payroll.html',
        salary_month=salary_month,
        days_in_month=days_in_month,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        payroll_rows=payroll_rows,
        total_gross=round(total_gross, 2),
        total_deductions=round(total_deductions, 2),
        total_net=round(total_net, 2),
        paid_count=paid_count,
    )


@hr_bp.route('/hr/payslip/<int:payment_id>', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('hr_biometric')
def payslip(payment_id):
    payment = get_scoped_or_404(SalaryPayment, payment_id)
    setting = get_tenant_setting(payment.tenant_id)
    amount_words = amount_to_words(payment.net_paid)
    return render_template(
        'hr/payslip.html',
        payment=payment,
        staff=payment.staff,
        setting=setting,
        amount_words=amount_words,
    )
