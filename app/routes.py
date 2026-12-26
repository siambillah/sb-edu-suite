import io
import os
import json
from datetime import datetime
from urllib.parse import urlparse
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, jsonify, session, Response, g, send_from_directory, current_app
)
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import func
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from app import db
from app.models import (
    Branch, ClassLevel, Section, Subject, Exam, Student, Mark,
    SystemSetting, User, TeacherSubject, Attendance, FeePayment,
    StaffProfile, Homework, AuditLog,
    DEFAULT_ADMIT_RULES, format_roll_2digit, get_student_attendance_summary, log_activity
)
from app.paths import get_uploads_dir, get_client_secret_path, get_token_path, get_bundle_root
from app.services.auth_service import admin_required
from app.services.tenant_service import get_tenant_setting, scope_model_query, get_scoped_or_404
from app.services.result_engine import calculate_single_term_result, calculate_final_yearly_result
from app.services.gsheets import run_google_sync
from app.services.qr_generator import generate_qr_svg, generate_qr_png
from app.services.license_service import get_license_status


if os.environ.get('FLASK_ENV') == 'development' or os.environ.get('ALLOW_INSECURE_OAUTH') == '1':
    os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
SCOPES = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/spreadsheets']

main = Blueprint('main', __name__)


def student_avatar_url(student_or_photo, gender=None):
    """শিক্ষার্থীর ছবি থাকলে সেটি, নাহলে জেন্ডার অনুযায়ী পরিচ্ছন্ন স্কেচ অ্যাভাটার রিটার্ন করে।"""
    photo = None
    g_val = gender
    if student_or_photo is not None and not isinstance(student_or_photo, str):
        photo = getattr(student_or_photo, 'photo', None)
        if g_val is None:
            g_val = getattr(student_or_photo, 'gender', None)
    else:
        photo = student_or_photo

    if photo and str(photo).strip() and str(photo).strip() != 'default.png':
        fname = str(photo).strip()
        full_p = os.path.join(get_uploads_dir(), fname)
        if os.path.isfile(full_p):
            return url_for('static', filename='uploads/' + fname)

    g = str(g_val or '').strip().lower()
    if g in ('male', 'boy', 'm', 'ছেলে', 'পুরুষ'):
        return url_for('static', filename='img/avatar_male.svg')
    if g in ('female', 'girl', 'f', 'মেয়ে', 'মহিলা'):
        return url_for('static', filename='img/avatar_female.svg')
    return url_for('static', filename='img/avatar_neutral.svg')


@main.app_context_processor
def inject_settings():
    setting = get_tenant_setting()
    lic = get_license_status(setting=setting, db_ext=db)
    return dict(
        system_settings=setting,
        license_info=lic,
        student_avatar_url=student_avatar_url,
    )


@main.before_app_request
def enforce_license_and_setup_guard():
    ep = request.endpoint or ''
    if not ep or ep == 'static' or ep.startswith('static'):
        return None
    allowed_eps = {
        'main.login', 'main.logout', 'main.setup_admin', 'main.public_home',
        'main.verify_marksheet', 'main.qr_code_svg',
        'main.set_lang', 'main.pwa_manifest', 'main.pwa_icon', 'main.pwa_sw',
        'operations.license_page', 'operations.setup_wizard',
        'serve_writable_uploads',
        'website.notices', 'website.notice_detail', 'website.teachers',
        'website.gallery', 'website.admission', 'website.admission_status',
        'website.results', 'website.page_view',
        'hr.iclock_cdata_handshake', 'hr.iclock_cdata_push', 'hr.iclock_getrequest',
        'payments.pay_portal', 'payments.sslc_initiate', 'payments.sslc_success',
        'payments.sslc_fail', 'payments.sslc_cancel', 'payments.sslc_ipn',
        'payments.manual_submit', 'payments.payment_receipt',
        'portal.parent_dashboard',
        'superadmin.tenants', 'superadmin.toggle_tenant_status',
        'superadmin.update_tenant', 'superadmin.backup_tenant',
    }
    if ep in allowed_eps or ep.startswith('saas.') or ep.startswith('superadmin.'):
        return None
    if not current_user.is_authenticated:
        return None

    setting = get_tenant_setting()
    lic = get_license_status(setting=setting, db_ext=db)
    is_demo_sandbox = bool(
        (setting and getattr(setting, 'is_demo_mode', False))
        or (getattr(g, 'current_tenant', None) and getattr(g.current_tenant, 'slug', None) == 'demo')
    )
    if lic.get('trial_expired') and not is_demo_sandbox:
        flash('🔒 ৭ দিনের ট্রায়াল মেয়াদ শেষ! সফটওয়্যার ব্যবহার অব্যাহত রাখতে লাইসেন্স কী অ্যাক্টিভেট করুন।', 'danger')
        return redirect(url_for('operations.license_page'))

    if setting and setting.setup_completed is False and current_user.role == 'admin':
        return redirect(url_for('operations.setup_wizard'))
    return None


def _safe_referrer_url(fallback_url: str) -> str:
    raw = (request.referrer or '').strip()
    if raw:
        parsed = urlparse(raw)
        if not parsed.scheme and not parsed.netloc and raw.startswith('/') and not raw.startswith('//'):
            return raw
        if parsed.netloc and parsed.netloc == request.host:
            return parsed.path + (f'?{parsed.query}' if parsed.query else '')
    return fallback_url


@main.route('/set-lang/<lang>', methods=['GET', 'POST'])
def set_lang(lang):
    clean_lang = (lang or '').strip().lower()
    if clean_lang not in ('en', 'bn'):
        clean_lang = 'en'
    session['lang'] = clean_lang
    if getattr(current_user, 'is_authenticated', False):
        try:
            current_user.preferred_lang = clean_lang
            db.session.commit()
        except Exception:
            db.session.rollback()
    if request.is_json or request.args.get('format') == 'json':
        return jsonify({'ok': True, 'lang': clean_lang})
    fallback = url_for('main.index') if getattr(current_user, 'is_authenticated', False) else url_for('main.public_home')
    return redirect(_safe_referrer_url(fallback))


@main.route('/manifest.json', methods=['GET'])
def pwa_manifest():
    """Dynamic per-tenant PWA manifest using the active institution's own name, logo, and theme color."""
    import hashlib
    from app.services.i18n import get_current_lang

    setting = get_tenant_setting()
    tenant = getattr(g, 'current_tenant', None)
    lang = get_current_lang()

    name_en = (getattr(setting, 'school_name', None) or '').strip() if setting else ''
    name_bn = (getattr(setting, 'school_name_bn', None) or '').strip() if setting else ''
    tenant_name = (getattr(tenant, 'name', None) or '').strip() if tenant else ''

    app_name = (name_bn if (lang == 'bn' and name_bn) else (name_en or name_bn or tenant_name or 'SB EduSuite'))
    short_name = app_name[:24].strip() if len(app_name) > 24 else app_name
    tagline = (getattr(setting, 'website_tagline', None) or '').strip() if setting else ''
    description = tagline or f"{app_name} — Official School Portal & Management App"

    preset_colors = {
        'slate_blue': '#1d4ed8',
        'madrasa_emerald': '#047857',
        'warm_indigo': '#4338ca',
        'minimal_charcoal': '#0f172a',
    }
    preset = (getattr(setting, 'ui_theme_preset', None) or 'slate_blue').strip() if setting else 'slate_blue'
    theme_color = preset_colors.get(preset, '#1d4ed8')

    logo_rel = (getattr(setting, 'school_logo', None) or '').strip() if setting else ''
    slug_part = (getattr(tenant, 'slug', None) or 'default').strip() if tenant else 'default'
    ver_hash = hashlib.md5(f"{slug_part}:{logo_rel}:{app_name}:{lang}".encode('utf-8')).hexdigest()[:10]

    manifest_data = {
        'id': '/',
        'name': app_name,
        'short_name': short_name,
        'description': description,
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'portrait-primary',
        'background_color': '#ffffff',
        'theme_color': theme_color,
        'icons': [
            {
                'src': f"/pwa-icon/192.png?v={ver_hash}",
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': f"/pwa-icon/192.png?v={ver_hash}",
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'maskable',
            },
            {
                'src': f"/pwa-icon/512.png?v={ver_hash}",
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': f"/pwa-icon/512.png?v={ver_hash}",
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'maskable',
            },
        ],
    }
    resp = jsonify(manifest_data)
    resp.mimetype = 'application/manifest+json'
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@main.route('/pwa-icon/<int:size>.png', methods=['GET'])
def pwa_icon(size):
    """Serves a square PNG app icon generated from the active institution's uploaded school_logo."""
    allowed_sizes = (72, 96, 128, 144, 152, 180, 192, 384, 512)
    target_size = min(allowed_sizes, key=lambda s: abs(s - size))

    setting = get_tenant_setting()
    logo_rel = (getattr(setting, 'school_logo', None) or '').strip() if setting else ''
    logo_path = None

    if logo_rel:
        clean_rel = logo_rel.lstrip('/')
        if clean_rel.startswith('uploads/'):
            fname = clean_rel[len('uploads/'):]
            cand = os.path.join(get_uploads_dir(), fname)
            if os.path.isfile(cand):
                logo_path = cand
        if not logo_path:
            cand2 = os.path.join(get_bundle_root(), 'app', 'static', clean_rel)
            if os.path.isfile(cand2):
                logo_path = cand2

    if logo_path:
        try:
            from PIL import Image
            with Image.open(logo_path) as raw_img:
                img = raw_img.convert('RGBA')
                canvas = Image.new('RGBA', (target_size, target_size), (255, 255, 255, 255))
                pad = max(8, int(target_size * 0.12))
                max_dim = target_size - (pad * 2)
                img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                x_off = (target_size - img.width) // 2
                y_off = (target_size - img.height) // 2
                canvas.paste(img, (x_off, y_off), img)
                out = io.BytesIO()
                canvas.convert('RGB').save(out, format='PNG', optimize=True)
                resp = Response(out.getvalue(), mimetype='image/png')
                resp.headers['Cache-Control'] = 'no-cache, must-revalidate'
                return resp
        except Exception:
            pass

    static_img_dir = os.path.join(get_bundle_root(), 'app', 'static', 'img')
    fallback_name = 'pwa-512.png' if target_size >= 256 else 'pwa-192.png'
    resp = send_from_directory(static_img_dir, fallback_name, mimetype='image/png')
    resp.headers['Cache-Control'] = 'no-cache, must-revalidate'
    return resp


@main.route('/sw.js', methods=['GET'])
def pwa_sw():
    static_dir = os.path.join(get_bundle_root(), 'app', 'static')
    resp = send_from_directory(static_dir, 'sw.js', mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@main.route('/qr-code')
def qr_code_svg():
    """অফলাইন QR কোড জেনারেটর (ডিফল্ট PNG যাতে PDF ও প্রিন্টে ১০০% সঠিকভাবে দেখায়)।"""
    data = request.args.get('data', '').strip() or request.host_url
    fmt = request.args.get('fmt', 'png').lower()
    if fmt == 'svg':
        svg = generate_qr_svg(data, border=2)
        resp = Response(svg, mimetype='image/svg+xml')
    else:
        png_bytes = generate_qr_png(data, pixel_size=220, border=2)
        resp = Response(png_bytes, mimetype='image/png')
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


@main.route('/admin/toggle-publish', methods=['POST'])
@login_required
@admin_required
def toggle_results_publish():
    """পাবলিক পোর্টালে রেজাল্ট পাবলিশ / লক টগল করে।"""
    setting = get_tenant_setting()
    if not setting:
        setting = SystemSetting(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
        )
        db.session.add(setting)
    setting.results_published = not bool(setting.results_published)
    db.session.commit()
    state_label = "Published (Public Visible)" if setting.results_published else "Locked (Hidden from Public)"
    log_activity("RESULTS_PUBLISH_TOGGLED", "SystemSetting", setting.id, f"Public results set to: {state_label}")
    if setting.results_published:
        flash("🔓 রেজাল্ট এখন পাবলিক পোর্টালে প্রকাশিত (Published) হয়েছে!", "success")
    else:
        flash("🔒 পাবলিক পোর্টালে রেজাল্ট লক (Hidden) করা হয়েছে। শুধু লগইন করা অ্যাডমিন/শিক্ষকরা দেখতে পারবেন।", "warning")
    return redirect(_safe_referrer_url(url_for('main.index')))


def safe_int(value):
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _resolve_write_branch_id():
    bid = getattr(g, 'current_branch_id', None)
    if bid is None:
        avail = getattr(g, 'available_branches', []) or []
        if avail:
            main_b = next((b for b in avail if b.is_main), avail[0])
            bid = main_b.id
    return bid


# ==========================================
# FEATURE 4: TEACHER MANAGEMENT & SUBJECT ASSIGNMENT
# ==========================================
@main.route('/add-teacher', methods=['GET', 'POST'])
@login_required
@admin_required
def add_teacher():
    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        username = (request.form.get('username') or '').strip()
        password = (request.form.get('password') or '').strip()

        if not name or not username or not password:
            flash('❌ শিক্ষকের নাম, ইউজারনেম এবং পাসওয়ার্ড দেওয়া বাধ্যতামূলক।', 'danger')
            return redirect(url_for('main.add_teacher'))

        if ' ' in username:
            flash('❌ ইউজারনেমে কোনো স্পেস রাখা যাবে না।', 'danger')
            return redirect(url_for('main.add_teacher'))

        existing_user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
        if existing_user:
            flash('❌ এই ইউজারনেমটি আগে থেকেই ব্যবহার করা হচ্ছে! অন্য নাম দিন।', 'danger')
            return redirect(url_for('main.add_teacher'))

        hashed_pw = generate_password_hash(password)
        new_teacher = User(
            tenant_id=tid,
            branch_id=bid,
            name=name,
            username=username,
            password_hash=hashed_pw,
            role='teacher',
        )
        db.session.add(new_teacher)
        db.session.flush()

        # Sync with HR StaffProfile: link existing unlinked staff or create a matching Teaching profile
        try:
            from app.models import StaffProfile
            from app.hr_attendance import _generate_staff_code
            staff_id_raw = safe_int(request.form.get('staff_id'))
            matched_staff = None
            if staff_id_raw:
                matched_staff = scope_model_query(
                    StaffProfile.query.filter(StaffProfile.id == staff_id_raw, StaffProfile.user_id.is_(None)),
                    StaffProfile,
                    include_branch=False,
                ).first()
            if not matched_staff:
                matched_staff = scope_model_query(
                    StaffProfile.query.filter(
                        db.func.lower(StaffProfile.name) == name.lower(),
                        StaffProfile.user_id.is_(None),
                    ),
                    StaffProfile,
                    include_branch=False,
                ).first()
            if matched_staff:
                matched_staff.user_id = new_teacher.id
            else:
                db.session.add(StaffProfile(
                    tenant_id=tid,
                    branch_id=bid,
                    user_id=new_teacher.id,
                    staff_code=_generate_staff_code(tid),
                    name=name[:100],
                    designation='Teacher',
                    department='Teaching',
                    is_active=True,
                ))
        except Exception:
            pass

        db.session.commit()
        log_activity("TEACHER_CREATED", "User", new_teacher.id, f"Created teacher account: {name} ({username})")
        flash(f'✅ শিক্ষক {name}-এর একাউন্ট সফলভাবে তৈরি হয়েছে!', 'success')
        return redirect(url_for('main.add_teacher'))

    teachers = scope_model_query(User.query.filter_by(role='teacher'), User, include_branch=False).order_by(User.id.desc()).all()
    unlinked_staff = []
    try:
        from app.models import StaffProfile
        unlinked_staff = (
            scope_model_query(StaffProfile.query, StaffProfile, include_branch=False)
            .filter(
                StaffProfile.user_id.is_(None),
                (StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)),  # noqa: E712
            )
            .order_by(StaffProfile.id.desc())
            .all()
        )
    except Exception:
        unlinked_staff = []

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    c_ids = [c.id for c in classes]
    raw_subjects = Subject.query.filter(Subject.class_id.in_(c_ids)).order_by(Subject.class_id.asc(), Subject.id.asc()).all() if c_ids else []
    # Deduplicate subjects per class by normalized name
    seen_sub_keys = set()
    subjects = []
    for s in raw_subjects:
        key = (s.class_id, (s.name or '').strip().lower())
        if key not in seen_sub_keys:
            seen_sub_keys.add(key)
            subjects.append(s)
    assignments = scope_model_query(TeacherSubject.query, TeacherSubject, include_branch=False).all()
    return render_template(
        'add_teacher.html',
        teachers=teachers,
        unlinked_staff=unlinked_staff,
        classes=classes,
        subjects=subjects,
        assignments=assignments
    )


@main.route('/teacher/activate-from-staff/<int:staff_id>', methods=['POST'])
@login_required
@admin_required
def activate_teacher_from_staff(staff_id):
    from app.models import StaffProfile
    from app.hr_attendance import _create_teacher_user_for_staff

    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()
    staff = scope_model_query(StaffProfile.query.filter_by(id=staff_id), StaffProfile, include_branch=False).first_or_404()
    if staff.user_id:
        flash(f'ℹ️ {staff.name}-এর লগইন অ্যাকাউন্ট ইতিমধ্যেই যুক্ত আছে।', 'info')
        return redirect(url_for('main.add_teacher'))

    user, raw_pw = _create_teacher_user_for_staff(
        staff.name,
        staff.staff_code or f'stf{staff.id}',
        tid,
        bid,
    )
    staff.user_id = user.id
    db.session.commit()
    log_activity("TEACHER_CREATED", "User", user.id, f"Activated teacher account from staff: {staff.name} ({user.username})")
    flash(f'✅ {staff.name}-কে শিক্ষক ব্যবস্থাপনায় যুক্ত করা হয়েছে! Username: {user.username} | Password: {raw_pw}', 'success')
    return redirect(url_for('main.add_teacher'))


@main.route('/teacher/assign-subject', methods=['POST'])
@login_required
@admin_required
def assign_teacher_subject():
    user_id = safe_int(request.form.get('user_id'))
    class_id = safe_int(request.form.get('class_id'))
    subject_ids = request.form.getlist('subject_ids')

    if not user_id or not class_id or not subject_ids:
        flash("⚠️ অনুগ্রহ করে শিক্ষক, ক্লাস এবং অন্তত একটি বিষয় নির্বাচন করুন।", "warning")
        return redirect(url_for('main.add_teacher'))

    teacher_obj = get_scoped_or_404(User, user_id, include_branch=False)
    if teacher_obj.role != 'teacher':
        flash("❌ শুধুমাত্র শিক্ষক অ্যাকাউন্টে বিষয় অ্যাসাইন করা যাবে।", "danger")
        return redirect(url_for('main.add_teacher'))
    cls_obj = get_scoped_or_404(ClassLevel, class_id)
    tid = getattr(g, 'current_tenant_id', None)
    bid = cls_obj.branch_id if cls_obj.branch_id is not None else _resolve_write_branch_id()

    added = 0
    for sid_str in set(subject_ids):
        sid = safe_int(sid_str)
        if not sid:
            continue
        sub_obj = Subject.query.filter_by(id=sid, class_id=cls_obj.id).first()
        if not sub_obj:
            continue
        exists = TeacherSubject.query.filter_by(user_id=teacher_obj.id, class_id=cls_obj.id, subject_id=sid).first()
        if not exists:
            db.session.add(TeacherSubject(
                tenant_id=tid,
                branch_id=bid,
                user_id=teacher_obj.id,
                class_id=cls_obj.id,
                subject_id=sid,
            ))
            added += 1

    db.session.commit()
    if added > 0:
        log_activity("TEACHER_SUBJECT_ASSIGNED", "User", teacher_obj.id, f"Assigned {added} subject(s) in {cls_obj.name}")
        flash(f"✅ শিক্ষকের জন্য {added}টি বিষয় সফলভাবে অ্যাসাইন করা হয়েছে!", "success")
    else:
        flash("ℹ️ নির্বাচিত বিষয়গুলো ইতিমধ্যেই এই শিক্ষকের জন্য অ্যাসাইন করা আছে।", "info")
    return redirect(url_for('main.add_teacher'))


@main.route('/teacher/delete-assignment/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_teacher_assignment(id):
    item = get_scoped_or_404(TeacherSubject, id, include_branch=False)
    db.session.delete(item)
    db.session.commit()
    flash("🗑️ বিষয়ের পারমিশন মুছে ফেলা হয়েছে।", "info")
    return redirect(url_for('main.add_teacher'))


@main.route('/teacher/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_teacher(id):
    teacher = get_scoped_or_404(User, id, include_branch=False)
    if teacher.role in ('admin', 'superadmin'):
        flash("❌ অ্যাডমিন একাউন্ট ডিলিট করা যাবে না!", "danger")
        return redirect(url_for('main.add_teacher'))

    # Detach FK references before deleting User (PRAGMA foreign_keys=ON safe)
    TeacherSubject.query.filter_by(user_id=teacher.id).delete(synchronize_session=False)
    StaffProfile.query.filter_by(user_id=teacher.id).update({StaffProfile.user_id: None}, synchronize_session=False)
    Homework.query.filter_by(teacher_id=teacher.id).update({Homework.teacher_id: None}, synchronize_session=False)
    Attendance.query.filter_by(recorded_by=teacher.id).update({Attendance.recorded_by: None}, synchronize_session=False)
    AuditLog.query.filter_by(user_id=teacher.id).update({AuditLog.user_id: None}, synchronize_session=False)

    t_display_name = teacher.name
    t_name = f"{t_display_name} ({teacher.username})"
    db.session.delete(teacher)
    db.session.commit()
    log_activity("TEACHER_DELETED", "User", id, f"Deleted teacher account: {t_name}")
    flash(f"🗑️ শিক্ষক {t_display_name}-এর একাউন্ট মুছে ফেলা হয়েছে।", "info")
    return redirect(url_for('main.add_teacher'))


# ==========================================
# PUBLIC RESULT PORTAL & QR CODE VERIFICATION
# ==========================================
def _build_public_student_data(student, exam_raw='annual'):
    """পাবলিক পোর্টাল ও QR কোড ভেরিফিকেশনের জন্য শিক্ষার্থীর রেজাল্ট ডাটা প্রস্তুত করে।"""
    from app.reports import compute_term_class_results, compute_annual_class_results
    class_level = ClassLevel.query.get(student.class_id)
    subjects = Subject.query.filter_by(class_id=student.class_id).all()
    sess_yr = str(student.session_year or '2025')
    exams_q = scope_model_query(Exam.query, Exam, include_branch=False)
    exams = exams_q.filter_by(year=sess_yr).order_by(Exam.id.asc()).all()
    if not exams:
        exams = exams_q.order_by(Exam.id.asc()).all()

    if exam_raw == 'annual' and len(exams) >= 3:
        annual_list, _, full_marks_total = compute_annual_class_results(
            student.class_id, exams[0].id, exams[1].id, exams[2].id, session_year=sess_yr
        )
        st_sum = next((r for r in annual_list if r['id'] == student.id), None)
        results = []
        for subject in subjects:
            sm = st_sum['subject_marks'].get(subject.name, {}) if st_sum else {}
            results.append({
                'subject_name': subject.name,
                'full_marks': subject.full_marks,
                'monthly_mark': f"25%: {sm.get('term1_25', 0)} + {sm.get('term2_25', 0)}",
                'semester_mark': f"50%: {sm.get('final_50', 0)}",
                'total': sm.get('total', 0),
                'grade': sm.get('grade', 'F'),
                'gpa': sm.get('gpa', 0.0),
                'is_fail': sm.get('is_fail', False)
            })
        return {
            'info': student,
            'class_name': class_level.name if class_level else '',
            'exam_name': f'Final / Annual Examination {sess_yr} (25% + 25% + 50%)',
            'results': results,
            'full_marks_total': full_marks_total,
            'total_obtained': st_sum['total_obtained'] if st_sum else 0.0,
            'average_pct': st_sum['average_pct'] if st_sum else 0.0,
            'final_gpa': st_sum['overall_gpa'] if st_sum else 0.0,
            'final_grade': st_sum['overall_grade'] if st_sum else 'F',
            'failed_subjects': st_sum['failed_subjects'] if st_sum else 0,
            'position': st_sum['position'] if st_sum else '-',
            'attendance': get_student_attendance_summary(student.id, session_year=sess_yr),
            'is_verified': True
        }

    exam_id = safe_int(exam_raw) or (exams[-1].id if exams else None)
    exam = Exam.query.get(exam_id) if exam_id else None
    term_list, _, full_marks_total = compute_term_class_results(
        student.class_id, exam_id, session_year=sess_yr
    ) if exam_id else ([], [], 0)
    st_sum = next((r for r in term_list if r['id'] == student.id), None)

    results = []
    for subject in subjects:
        sm = st_sum['subject_marks'].get(subject.name, {}) if st_sum else {}
        results.append({
            'subject_name': subject.name,
            'full_marks': subject.full_marks,
            'monthly_mark': sm.get('monthly_mark', '-'),
            'semester_mark': sm.get('semester_mark', '-'),
            'total': sm.get('total_obtained', 0),
            'grade': sm.get('grade', 'F'),
            'gpa': sm.get('gpa_point', 0.0),
            'is_fail': sm.get('is_fail', False)
        })

    return {
        'info': student,
        'class_name': class_level.name if class_level else '',
        'exam_name': f"{exam.name} ({exam.year})" if exam else '',
        'results': results,
        'full_marks_total': full_marks_total,
        'total_obtained': st_sum['total_obtained'] if st_sum else 0.0,
        'average_pct': st_sum['average_pct'] if st_sum else 0.0,
        'final_gpa': st_sum['final_gpa'] if st_sum else 0.0,
        'final_grade': st_sum['final_grade'] if st_sum else 'F',
        'failed_subjects': st_sum['failed_subjects'] if st_sum else 0,
        'position': st_sum['position'] if st_sum else '-',
        'attendance': get_student_attendance_summary(student.id, session_year=sess_yr),
        'is_verified': True
    }


@main.route('/', methods=['GET', 'POST'])
def public_home():
    if (
        request.method == 'GET'
        and os.environ.get('SB_ROOT_MODE', '').strip().lower() == 'saas'
        and (getattr(g, 'current_tenant', None) is None or g.current_tenant.slug == 'default')
    ):
        from app.saas import render_saas_landing
        return render_saas_landing()

    setting = get_tenant_setting()
    results_published = True if (not setting or setting.results_published is None) else bool(setting.results_published)

    if request.method == 'POST':
        if not results_published and not current_user.is_authenticated:
            flash('🔒 ফলাফল এখনো প্রকাশিত হয়নি। রেজাল্ট পাবলিশ হওয়ার পর পুনরায় চেষ্টা করুন।', 'warning')
            return redirect(url_for('main.public_home'))

        class_id = safe_int(request.form.get('class_id'))
        exam_raw = (request.form.get('exam_id') or '').strip()
        roll_or_uid = (request.form.get('roll_number') or '').strip()
        phone = (request.form.get('phone') or '').strip()

        from app.reports import find_student_by_roll_or_uid
        student = find_student_by_roll_or_uid(class_id, roll_or_uid)

        if not student:
            flash('❌ স্টুডেন্ট পাওয়া যায়নি! সঠিক স্টুডেন্ট আইডি (যেমন: 20251001) অথবা ক্লাস ও রোল নম্বর চেক করুন।', 'danger')
            return redirect(url_for('main.public_home'))

        db_phones = [p.strip() for p in [student.phone, student.guardian_phone] if p and p.strip() and p.strip() != 'None']
        if db_phones and phone not in db_phones:
            flash('❌ ফোন নম্বরটি মিলছে না! স্কুলে দেওয়া সঠিক নম্বরটি দিন।', 'danger')
            return redirect(url_for('main.public_home'))

        student_data = _build_public_student_data(student, exam_raw=exam_raw)
        return render_template('public_marksheet.html', student_data=student_data)

    from app.website import build_public_site_home_context
    ctx = build_public_site_home_context()
    return render_template('public_site/home.html', **ctx)


@main.route('/verify/<student_uid>')
def verify_marksheet(student_uid):
    """QR কোড স্ক্যানের মাধ্যমে মার্কশিট ভেরিফিকেশন পেজ।"""
    setting = get_tenant_setting()
    results_published = True if (not setting or setting.results_published is None) else bool(setting.results_published)
    if not results_published and not current_user.is_authenticated:
        flash("🔒 ফলাফল এখনো প্রকাশিত হয়নি! রেজাল্ট পাবলিশ হওয়ার পর QR ভেরিফিকেশন চালু হবে।", "warning")
        return redirect(url_for('main.public_home'))

    exam_raw = request.args.get('exam', 'annual')
    student = scope_model_query(
        Student.query.filter_by(student_uid=str(student_uid).strip()),
        Student,
        include_branch=False,
    ).first()
    if not student:
        flash("❌ এই আইডির কোনো ভেরিফাইড শিক্ষার্থী ডাটাবেজে পাওয়া যায়নি!", "danger")
        return redirect(url_for('main.public_home'))

    student_data = _build_public_student_data(student, exam_raw=exam_raw)
    return render_template('public_marksheet.html', student_data=student_data)


@main.route('/setup-admin')
def setup_admin():
    if User.query.filter(User.role.in_(['admin', 'superadmin'])).first():
        flash('ℹ️ Admin already exists! Please login.', 'info')
        return redirect(url_for('main.login'))

    hashed_pw = generate_password_hash('123456')
    admin = User(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        name='System Admin',
        username='admin',
        password_hash=hashed_pw,
        role='admin',
    )
    db.session.add(admin)
    db.session.commit()
    return "Admin created successfully! Username: admin | Password: 123456 . Now go to /login"


def _redirect_for_role(user):
    role = (getattr(user, 'role', None) or 'admin').strip().lower()
    if role == 'accountant':
        return url_for('accounting.vouchers')
    if role == 'teacher':
        return url_for('portal.teacher_dashboard')
    if role in ('student', 'parent'):
        return url_for('portal.parent_dashboard')
    return url_for('main.index')


@main.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(_redirect_for_role(current_user))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        user = scope_model_query(
            User.query.filter(User.username == username),
            User,
            include_branch=False,
        ).first()
        if not user:
            user = User.query.filter(
                User.username == username,
                User.role == 'superadmin',
                User.tenant_id.is_(None),
            ).first()

        if user and check_password_hash(user.password_hash, password):
            session.permanent = True
            login_user(user)
            session['_auth_tenant_slug'] = (
                g.current_tenant.slug if getattr(g, 'current_tenant', None) else 'default'
            )
            if getattr(user, 'preferred_lang', None) in ('en', 'bn'):
                session['lang'] = user.preferred_lang
            log_activity("USER_LOGIN", "User", user.id, f"{user.username} ({user.role}) logged in")
            flash('Logged in successfully!', 'success')
            return redirect(_redirect_for_role(user))
        else:
            flash('Invalid username or password.', 'danger')

    return render_template('login.html')


@main.route('/logout')
@login_required
def logout():
    log_activity("USER_LOGOUT", "User", current_user.id, f"{current_user.username} logged out")
    logout_user()
    session.pop('_auth_tenant_slug', None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('main.login'))


# ==========================================
# FEATURE 6: DASHBOARD RESULT ANALYTICS, CHARTS & TOP 3 MERIT LIST
# ==========================================
@main.route('/dashboard')
@login_required
def index():
    st_base_q = scope_model_query(Student.query, Student)
    session_rows = st_base_q.with_entities(Student.session_year).distinct().all()
    available_sessions = sorted({int(str(r[0]).strip()) for r in session_rows if r[0] and str(r[0]).strip().isdigit()})
    for req_yr in (2025, 2026, 2027):
        if req_yr not in available_sessions:
            available_sessions.append(req_yr)
    available_sessions = sorted(available_sessions)

    setting = get_tenant_setting()
    default_sess = safe_int(setting.active_session) if (setting and setting.active_session) else 2025
    selected_session = safe_int(request.args.get('session_year')) or default_sess or 2025
    selected_session_str = str(selected_session)

    total_students = st_base_q.filter_by(session_year=selected_session_str).count()
    if total_students == 0:
        total_students = st_base_q.count()

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    total_classes = len(classes)
    total_subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).count() if class_ids else 0
    exams_base_q = scope_model_query(Exam.query, Exam)
    total_exams = exams_base_q.count()

    token_path = get_token_path()
    is_google_connected = os.path.exists(token_path)

    # আজকের হাজিরা ও চলতি মাসের ফি কালেকশন সামারি (SQL Aggregation)
    today_str = datetime.now().strftime('%Y-%m-%d')
    month_prefix = datetime.now().strftime('%Y-%m-')
    att_agg = (
        scope_model_query(Attendance.query, Attendance)
        .filter(Attendance.date == today_str)
        .with_entities(
            func.count(Attendance.id),
            func.coalesce(func.sum(db.case((Attendance.status.in_(['Present', 'Late']), 1), else_=0)), 0),
            func.coalesce(func.sum(db.case((Attendance.status == 'Absent', 1), else_=0)), 0),
        )
        .first()
    )
    today_attendance = {
        'total': int(att_agg[0] or 0) if att_agg else 0,
        'present': int(att_agg[1] or 0) if att_agg else 0,
        'absent': int(att_agg[2] or 0) if att_agg else 0,
    }
    monthly_fees_raw = (
        scope_model_query(FeePayment.query, FeePayment)
        .filter(FeePayment.payment_date.like(f"{month_prefix}%"))
        .with_entities(func.coalesce(func.sum(FeePayment.paid_amount), 0.0))
        .scalar()
    )
    monthly_fees_total = round(float(monthly_fees_raw or 0.0), 2)

    # ক্লাসভিত্তিক পাসের হার, গ্রেড ডিস্ট্রিবিউশন এবং টপ ৩ মেরিট লিস্ট হিসাব
    from app.reports import compute_annual_class_results, compute_term_class_results
    exams = exams_base_q.filter_by(year=selected_session_str).order_by(Exam.id.asc()).all()
    if not exams:
        exams = exams_base_q.order_by(Exam.id.asc()).all()

    class_student_counts = dict(
        st_base_q.filter(Student.session_year == selected_session_str)
        .with_entities(Student.class_id, func.count(Student.id))
        .group_by(Student.class_id)
        .all()
    )

    class_analytics = []
    overall_evaluated = 0
    overall_passed = 0
    overall_a_plus = 0
    grade_distribution = {'A+': 0, 'A': 0, 'A-': 0, 'B': 0, 'C': 0, 'D': 0, 'F': 0}

    for cls in classes:
        cls_cnt = int(class_student_counts.get(cls.id, 0) or 0)
        if cls_cnt == 0:
            res_list = []
            grade_key = 'overall_grade' if len(exams) >= 3 else 'final_grade'
            gpa_key = 'overall_gpa' if len(exams) >= 3 else 'final_gpa'
        elif len(exams) >= 3:
            res_list, _, _ = compute_annual_class_results(
                cls.id, exams[0].id, exams[1].id, exams[2].id, session_year=selected_session_str
            )
            grade_key = 'overall_grade'
            gpa_key = 'overall_gpa'
        elif exams:
            res_list, _, _ = compute_term_class_results(
                cls.id, exams[-1].id, session_year=selected_session_str
            )
            grade_key = 'final_grade'
            gpa_key = 'final_gpa'
        else:
            res_list = []
            grade_key = 'final_grade'
            gpa_key = 'final_gpa'

        active_students = [r for r in res_list if r['total_obtained'] > 0]
        total_st = len(res_list)
        passed_st = sum(1 for r in active_students if r.get(grade_key) != 'F' and not str(r.get(grade_key, '')).startswith('Fail'))
        a_plus_st = sum(1 for r in active_students if r.get(grade_key) == 'A+')
        fail_st = len(active_students) - passed_st
        pass_rate = round((passed_st / len(active_students)) * 100, 1) if active_students else 0.0

        for r in active_students:
            grp = str(r.get(grade_key, 'F')).strip()
            if grp.startswith('Fail') or grp == 'F':
                grade_distribution['F'] += 1
            elif grp in grade_distribution:
                grade_distribution[grp] += 1

        overall_evaluated += len(active_students)
        overall_passed += passed_st
        overall_a_plus += a_plus_st

        # Top 3 Merit List (Rank 1, 2, 3)
        top_three = sorted(
            [r for r in active_students if r.get('rank') in [1, 2, 3]],
            key=lambda x: (x['rank'], int(x['roll']) if str(x['roll']).isdigit() else 999)
        )[:3]

        class_analytics.append({
            'class_id': cls.id,
            'class_name': cls.name,
            'total_students': total_st,
            'evaluated': len(active_students),
            'passed': passed_st,
            'failed': fail_st,
            'a_plus': a_plus_st,
            'pass_rate': pass_rate,
            'top_three': top_three,
            'gpa_key': gpa_key,
            'grade_key': grade_key
        })

    overall_pass_rate = round((overall_passed / overall_evaluated) * 100, 1) if overall_evaluated > 0 else 0.0

    # সেশন তুলনা (2025 vs 2026) — 1-query GROUP BY
    sess_count_rows = (
        st_base_q.filter(Student.session_year.in_([str(yr) for yr in available_sessions]))
        .with_entities(Student.session_year, func.count(Student.id))
        .group_by(Student.session_year)
        .all()
    )
    sess_count_map = {str(sy): int(cnt or 0) for sy, cnt in sess_count_rows}
    session_comparison = [
        {'year': str(yr), 'students': sess_count_map.get(str(yr), 0)}
        for yr in available_sessions
    ]

    chart_data = {
        'class_labels': [c['class_name'] for c in class_analytics],
        'class_pass_rates': [c['pass_rate'] for c in class_analytics],
        'class_students': [c['total_students'] for c in class_analytics],
        'grade_labels': list(grade_distribution.keys()),
        'grade_counts': list(grade_distribution.values()),
        'session_labels': [s['year'] for s in session_comparison],
        'session_counts': [s['students'] for s in session_comparison],
    }

    return render_template(
        'dashboard.html',
        total_students=total_students,
        total_classes=total_classes,
        total_subjects=total_subjects,
        total_exams=total_exams,
        is_google_connected=is_google_connected,
        class_analytics=class_analytics,
        overall_pass_rate=overall_pass_rate,
        overall_a_plus=overall_a_plus,
        selected_session=selected_session,
        available_sessions=available_sessions,
        chart_data=chart_data,
        today_attendance=today_attendance,
        monthly_fees_total=monthly_fees_total,
    )


# ==========================================
# FEATURE 7: SETTINGS WITH BRANDING, ID CARD CUSTOMIZATION & PUBLISH LOCK
# ==========================================
@main.route('/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def settings():
    setting = get_tenant_setting()
    if not setting:
        tenant = getattr(g, 'current_tenant', None)
        setting = SystemSetting(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            school_name=tenant.name if tenant else "Your School Name Here",
            admit_rules=DEFAULT_ADMIT_RULES,
        )
        db.session.add(setting)
        db.session.commit()

    lic = get_license_status(setting=setting, db_ext=db)
    upload_dir = get_uploads_dir()
    client_secret_path = get_client_secret_path()
    token_path = get_token_path()

    if request.method == 'POST':
        new_school_name = (request.form.get('school_name') or setting.school_name).strip()
        if lic.get('school_locked') and lic.get('locked_school_name'):
            setting.school_name = lic['locked_school_name']
        else:
            setting.school_name = new_school_name
        setting.school_name_bn = (request.form.get('school_name_bn') or '').strip()[:180] or None
        setting.school_address = (request.form.get('school_address') or setting.school_address).strip()
        setting.school_address_bn = (request.form.get('school_address_bn') or '').strip()[:300] or None
        try:
            pass_pct = float((request.form.get('pass_marks_percentage') or '33').strip())
        except (ValueError, TypeError):
            pass_pct = 33.0
        setting.pass_marks_percentage = max(0.0, min(100.0, pass_pct))
        setting.active_session = (request.form.get('active_session') or '2026').strip()
        setting.id_card_color = (request.form.get('id_card_color') or '#0d3b66').strip()
        ori = request.form.get('id_card_orientation', 'portrait')
        setting.id_card_orientation = ori if ori in ('portrait', 'landscape') else 'portrait'
        lang = request.form.get('id_card_language', 'en')
        setting.id_card_language = lang if lang in ('en', 'bn') else 'en'
        tpl = request.form.get('id_card_template', 'classic')
        setting.id_card_template = tpl if tpl in ('classic', 'wave', 'royal', 'minimal') else 'classic'
        setting.id_card_custom_label_1 = (request.form.get('id_card_custom_label_1') or '').strip()[:40] or None
        setting.id_card_custom_value_1 = (request.form.get('id_card_custom_value_1') or '').strip()[:80] or None
        setting.id_card_custom_label_2 = (request.form.get('id_card_custom_label_2') or '').strip()[:40] or None
        setting.id_card_custom_value_2 = (request.form.get('id_card_custom_value_2') or '').strip()[:80] or None
        admit_rules_raw = (request.form.get('admit_rules') or '').strip()
        setting.admit_rules = admit_rules_raw or DEFAULT_ADMIT_RULES
        setting.show_watermark = bool(request.form.get('show_watermark'))
        setting.results_published = bool(request.form.get('results_published'))

        # Website, Language, Payment & SMS Gateway Fields
        if 'language' in request.form:
            app_lang = (request.form.get('language') or 'en').strip().lower()
            if app_lang in ('en', 'bn'):
                setting.language = app_lang
        if 'phone' in request.form:
            setting.phone = (request.form.get('phone') or '').strip()[:30] or None
        if 'email' in request.form:
            setting.email = (request.form.get('email') or '').strip()[:120] or None
        if 'website_tagline' in request.form:
            setting.website_tagline = (request.form.get('website_tagline') or '').strip()[:200] or None
        if 'principal_name' in request.form:
            setting.principal_name = (request.form.get('principal_name') or '').strip()[:100] or None
        if 'principal_message' in request.form:
            setting.principal_message = (request.form.get('principal_message') or '').strip() or None
        if 'bkash_number' in request.form:
            setting.bkash_number = (request.form.get('bkash_number') or '').strip()[:30] or None
        if 'nagad_number' in request.form:
            setting.nagad_number = (request.form.get('nagad_number') or '').strip()[:30] or None
        if 'rocket_number' in request.form:
            setting.rocket_number = (request.form.get('rocket_number') or '').strip()[:30] or None
        if 'payment_instructions' in request.form:
            setting.payment_instructions = (request.form.get('payment_instructions') or '').strip() or None
        if 'sslc_store_id' in request.form:
            setting.sslc_store_id = (request.form.get('sslc_store_id') or '').strip()[:100] or None
        if 'sslc_store_pass' in request.form:
            setting.sslc_store_pass = (request.form.get('sslc_store_pass') or '').strip()[:150] or None
        if 'sslc_is_sandbox_present' in request.form or 'sslc_store_id' in request.form:
            setting.sslc_is_sandbox = bool(request.form.get('sslc_is_sandbox'))
        if 'sms_gateway_url' in request.form:
            setting.sms_gateway_url = (request.form.get('sms_gateway_url') or '').strip()[:300] or None
        if 'sms_api_key' in request.form:
            setting.sms_api_key = (request.form.get('sms_api_key') or '').strip()[:150] or None

        from app.services.media_service import save_compressed_image

        # স্কুল লোগো আপলোড
        logo_file = request.files.get('school_logo')
        if logo_file and logo_file.filename:
            ext = os.path.splitext(secure_filename(logo_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                tid_tag = f"t{setting.tenant_id}_" if setting.tenant_id and setting.tenant_id > 1 else ""
                logo_filename = f"{tid_tag}school_logo{ext}"
                save_compressed_image(logo_file, os.path.join(upload_dir, logo_filename), max_size=(800, 800))
                setting.school_logo = f"uploads/{logo_filename}"

        # প্রধান শিক্ষকের স্বাক্ষর আপলোড
        sig_file = request.files.get('principal_signature')
        if sig_file and sig_file.filename:
            ext = os.path.splitext(secure_filename(sig_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                tid_tag = f"t{setting.tenant_id}_" if setting.tenant_id and setting.tenant_id > 1 else ""
                sig_filename = f"{tid_tag}principal_signature{ext}"
                save_compressed_image(sig_file, os.path.join(upload_dir, sig_filename), max_size=(800, 800))
                setting.principal_signature = f"uploads/{sig_filename}"

        # Minimalist UI Theme, Institution Type, Bangla Font & Custom Letterhead / Pad Settings
        if 'institution_type' in request.form:
            itype = (request.form.get('institution_type') or 'school').strip().lower()
            if itype in ('school', 'qawmi', 'alia'):
                setting.institution_type = itype
        if 'ui_theme_preset' in request.form:
            preset = (request.form.get('ui_theme_preset') or 'slate_blue').strip()
            if preset in ('slate_blue', 'madrasa_emerald', 'warm_indigo', 'minimal_charcoal'):
                setting.ui_theme_preset = preset
        if 'bangla_font_choice' in request.form:
            f_choice = (request.form.get('bangla_font_choice') or 'hind_siliguri').strip()[:120]
            if f_choice in ('hind_siliguri', 'tiro_bangla', 'noto_sans_bengali') or f_choice.startswith('custom:'):
                setting.bangla_font_choice = f_choice
        if 'letterhead_mode' in request.form:
            lh_mode = (request.form.get('letterhead_mode') or 'header_only').strip()
            if lh_mode in ('header_only', 'full_page_bg'):
                setting.letterhead_mode = lh_mode
        if 'letterhead_top_margin_mm' in request.form:
            try:
                mm_val = int(float((request.form.get('letterhead_top_margin_mm') or '38').strip()))
            except (ValueError, TypeError):
                mm_val = 38
            setting.letterhead_top_margin_mm = max(10, min(120, mm_val))

        if request.form.get('remove_letterhead'):
            setting.letterhead_image = None

        lh_file = request.files.get('letterhead_image')
        if lh_file and lh_file.filename:
            ext = os.path.splitext(secure_filename(lh_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                tid_tag = f"t{setting.tenant_id}_" if setting.tenant_id and setting.tenant_id > 1 else ""
                lh_filename = f"{tid_tag}letterhead_pad{ext}"
                # Keep crisp A4 print resolution (up to 2480x3508)
                save_compressed_image(lh_file, os.path.join(upload_dir, lh_filename), max_size=(2480, 3508))
                setting.letterhead_image = f"uploads/{lh_filename}"

        want_to_enable = True if request.form.get('enable_google_sync') else False

        if want_to_enable and not setting.enable_google_sync:
            setting.enable_google_sync = True
            db.session.commit()
            if not os.path.exists(token_path):
                if os.path.exists(client_secret_path):
                    return redirect(url_for('main.connect_google'))
                flash('⚠️ Google Sync চালু করতে নিচের Google Cloud Setup সেকশনে `client_secret.json` আপলোড করুন।', 'warning')
                return redirect(url_for('main.settings'))
        else:
            setting.enable_google_sync = want_to_enable

        db.session.commit()
        log_activity(
            "SETTINGS_UPDATED",
            "SystemSetting",
            setting.id,
            f"Updated school settings (Session={setting.active_session}, Published={setting.results_published}, IDTemplate={setting.id_card_template})"
        )
        flash('✅ Settings, Branding, Admit Rules & ID Card defaults updated successfully!', 'success')
        return redirect(url_for('main.settings'))

    recent_backups = []
    try:
        from app.services.backup_service import get_project_paths
        data_dir, _, _ = get_project_paths(current_app)
        backups_dir = os.path.join(data_dir, "backups")
        if os.path.isdir(backups_dir):
            zips = sorted(
                [
                    f for f in os.listdir(backups_dir)
                    if f.endswith(".zip") and os.path.isfile(os.path.join(backups_dir, f))
                ],
                key=lambda name: os.path.getmtime(os.path.join(backups_dir, name)),
                reverse=True,
            )[:7]
            for name in zips:
                fpath = os.path.join(backups_dir, name)
                st = os.stat(fpath)
                recent_backups.append({
                    'name': name,
                    'size_kb': round(st.st_size / 1024.0, 1),
                    'mtime': datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M'),
                })
    except Exception:
        recent_backups = []

    try:
        from app.models import WebsiteNotice, OnlineAdmission
        active_notices_count = scope_model_query(WebsiteNotice.query.filter_by(is_published=True), WebsiteNotice).count()
        pending_admissions_count = scope_model_query(OnlineAdmission.query.filter_by(status='Pending'), OnlineAdmission).count()
    except Exception:
        active_notices_count = 0
        pending_admissions_count = 0

    return render_template(
        'settings.html',
        setting=setting,
        has_client_secret=os.path.exists(client_secret_path),
        is_google_connected=os.path.exists(token_path),
        default_admit_rules=DEFAULT_ADMIT_RULES,
        recent_backups=recent_backups,
        active_notices_count=active_notices_count,
        pending_admissions_count=pending_admissions_count,
    )


@main.route('/settings/google-upload', methods=['POST'])
@login_required
@admin_required
def upload_google_credentials():
    """নতুন স্কুলের জন্য Settings থেকে সরাসরি Google OAuth `client_secret.json` আপলোড করে।"""
    f = request.files.get('client_secret_file')
    if not f or not f.filename:
        flash('⚠️ অনুগ্রহ করে Google Cloud থেকে ডাউনলোড করা `client_secret.json` ফাইল নির্বাচন করুন।', 'warning')
        return redirect(url_for('main.settings'))
    try:
        raw = f.read()
        parsed = json.loads(raw.decode('utf-8'))
        if 'web' not in parsed and 'installed' not in parsed:
            flash('❌ এটি সঠিক Google OAuth `client_secret.json` ফাইল নয়!', 'danger')
            return redirect(url_for('main.settings'))
        with open(get_client_secret_path(), 'wb') as out_f:
            out_f.write(raw)
        # নতুন স্কুলের ক্রেডেনশিয়াল দিলে পুরোনো token মুছে ফেলা
        tok = get_token_path()
        if os.path.exists(tok):
            os.remove(tok)
        log_activity("GOOGLE_CREDENTIALS_UPLOADED", "SystemSetting", "GoogleOAuth", "Uploaded new Google client_secret.json")
        flash('✅ Google `client_secret.json` সেভ হয়েছে! এখন "Connect Google Account" বাটনে ক্লিক করুন।', 'success')
    except Exception as e:
        flash(f'❌ JSON ফাইলটি পড়া যায়নি: {str(e)}', 'danger')
    return redirect(url_for('main.settings'))


@main.route('/settings/google-disconnect', methods=['POST'])
@login_required
@admin_required
def disconnect_google():
    """বর্তমান গুগল একাউন্ট ডিসকানেক্ট করে যাতে নতুন স্কুলের গুগল একাউন্ট যুক্ত করা যায়।"""
    tok = get_token_path()
    if os.path.exists(tok):
        os.remove(tok)
    if request.form.get('remove_secret') == '1':
        sec = get_client_secret_path()
        if os.path.exists(sec):
            os.remove(sec)
    setting = get_tenant_setting()
    if setting:
        setting.enable_google_sync = False
        db.session.commit()
    log_activity("GOOGLE_DISCONNECTED", "SystemSetting", "GoogleOAuth", "Disconnected Google Cloud account")
    flash('🔌 Google Account ডিসকানেক্ট করা হয়েছে। এখন নতুন স্কুলের একাউন্ট যুক্ত করতে পারবেন।', 'info')
    return redirect(url_for('main.settings'))


@main.route('/sync-to-cloud')
@login_required
@admin_required
def sync_to_cloud():
    success, message, sheet_url = run_google_sync()

    if success:
        flash(f"{message} শিটের লিংক: {sheet_url}", "success")
    else:
        if "পারমিশন" in message:
            flash(message, "info")
            return redirect(url_for('main.connect_google'))
        flash(f"❌ Sync Error: {message}", "danger")

    return redirect(url_for('main.index'))


@main.route('/connect-google')
@login_required
@admin_required
def connect_google():
    secret_path = get_client_secret_path()
    if not os.path.exists(secret_path):
        flash('⚠️ আগে Settings → Google Cloud Setup থেকে `client_secret.json` আপলোড করুন।', 'warning')
        return redirect(url_for('main.settings'))
    from google_auth_oauthlib.flow import Flow
    flow = Flow.from_client_secrets_file(
        secret_path,
        scopes=SCOPES,
        redirect_uri=url_for('main.google_callback', _external=True)
    )

    authorization_url, state = flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        prompt='consent'
    )

    session['state'] = state
    session['code_verifier'] = flow.code_verifier

    return redirect(authorization_url)


@main.route('/google-callback')
@login_required
@admin_required
def google_callback():
    secret_path = get_client_secret_path()
    if not os.path.exists(secret_path):
        flash('⚠️ আগে Settings → Google Cloud Setup থেকে `client_secret.json` আপলোড করুন।', 'warning')
        return redirect(url_for('main.settings'))

    from google_auth_oauthlib.flow import Flow
    state = session.get('state')

    flow = Flow.from_client_secrets_file(
        secret_path,
        scopes=SCOPES,
        state=state,
        redirect_uri=url_for('main.google_callback', _external=True)
    )

    flow.code_verifier = session.get('code_verifier')
    flow.fetch_token(authorization_response=request.url)
    credentials = flow.credentials

    creds_data = {
        'token': credentials.token,
        'refresh_token': credentials.refresh_token,
        'token_uri': credentials.token_uri,
        'client_id': credentials.client_id,
        'client_secret': credentials.client_secret,
        'scopes': credentials.scopes
    }

    with open(get_token_path(), 'w') as f:
        json.dump(creds_data, f)

    setting = get_tenant_setting()
    if setting:
        setting.enable_google_sync = True
        db.session.commit()
    log_activity("GOOGLE_CONNECTED", "SystemSetting", "GoogleOAuth", "Connected Google Drive/Sheets account")
    flash('✅ Google Account Successfully Connected!', 'success')
    return redirect(url_for('main.settings'))


@main.route('/test-result')
@login_required
@admin_required
def test_result():
    term_1_result = calculate_single_term_result(semester_mark=60, monthly_mark=25, full_marks=100, has_monthly=True)
    term_2_result = calculate_single_term_result(semester_mark=65, monthly_mark=28, full_marks=100, has_monthly=True)
    term_3_result = calculate_single_term_result(semester_mark=62, monthly_mark=26, full_marks=100, has_monthly=True)

    yearly_final = calculate_final_yearly_result(
        term_1_total=term_1_result['total_obtained'],
        term_2_total=term_2_result['total_obtained'],
        term_3_total=term_3_result['total_obtained'],
        full_marks=100
    )

    return jsonify({
        "1st_Semester_Result": term_1_result,
        "2nd_Semester_Result": term_2_result,
        "3rd_Semester_Result": term_3_result,
        "Final_Yearly_Result_25_25_50": yearly_final
    })
