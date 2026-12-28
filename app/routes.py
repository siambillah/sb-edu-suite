import io
import os
import json
from datetime import datetime
from urllib.parse import urlparse, urlencode, parse_qsl, urlunparse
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
from app.services.session_service import (
    get_active_session_year,
    get_available_sessions,
    get_school_default_session,
    normalize_session_year,
)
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
    seo_ctx = None
    try:
        from app.services.seo_service import build_seo_context
        seo_ctx = build_seo_context(setting=setting, tenant=getattr(g, 'current_tenant', None))
    except Exception:
        seo_ctx = None
    pending_password_reset_count = 0
    try:
        if getattr(current_user, 'is_authenticated', False) and getattr(current_user, 'role', None) in ('admin', 'superadmin'):
            from app.models import PasswordResetRequest
            pending_password_reset_count = scope_model_query(
                PasswordResetRequest.query.filter_by(status='pending'),
                PasswordResetRequest,
                include_branch=False,
            ).count()
    except Exception:
        pending_password_reset_count = 0
    active_session_year = get_active_session_year(setting=setting)
    school_default_session = get_school_default_session(setting=setting)
    available_sessions_global = get_available_sessions(setting=setting, reverse=True)
    return dict(
        system_settings=setting,
        license_info=lic,
        student_avatar_url=student_avatar_url,
        seo=seo_ctx,
        pending_password_reset_count=pending_password_reset_count,
        active_session_year=active_session_year,
        school_default_session=school_default_session,
        available_sessions_global=available_sessions_global,
        is_viewing_other_session=(active_session_year != school_default_session),
    )


@main.before_app_request
def enforce_license_and_setup_guard():
    ep = request.endpoint or ''
    if not ep or ep == 'static' or ep.startswith('static'):
        return None
    allowed_eps = {
        'main.login', 'main.logout', 'main.setup_admin', 'main.public_home',
        'main.forgot_password', 'main.reset_password', 'phase7.verify_2fa', 'phase7.apply_student_leave',
        'phase8.submit_guardian_feedback', 'phase8.print_academic_calendar',
        'main.verify_marksheet', 'main.qr_code_svg',
        'main.set_lang', 'main.pwa_manifest', 'main.pwa_icon', 'main.pwa_sw',
        'operations.license_page', 'operations.setup_wizard',
        'serve_writable_uploads',
        'website.notices', 'website.notice_detail', 'website.teachers',
        'website.gallery', 'website.admission', 'website.admission_status',
        'website.results', 'website.page_view',
        'website.committee', 'website.downloads', 'website.events', 'website.donate',
        'website.robots_txt', 'website.sitemap_xml', 'website.notices_rss', 'website.og_card_image',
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


@main.route('/switch-session', methods=['POST'])
@login_required
def switch_session():
    """টপবার থেকে গ্লোবাল অ্যাক্টিভ সেশন পরিবর্তন করে — পুরো ড্যাশবোর্ড ও সব মডিউলে কাজ করে।"""
    raw_yr = (request.form.get('custom_session_year') or request.form.get('session_year') or '').strip()
    clean_yr = normalize_session_year(raw_yr)
    if not clean_yr:
        flash('⚠️ অনুগ্রহ করে ৪-ডিজিটের সঠিক সেশন বছর দিন (যেমন: 2026, 2027, 2028)।', 'warning')
        return redirect(_safe_referrer_url(url_for('main.index')))

    session['active_session_year'] = clean_yr
    custom_list = list(session.get('custom_session_years') or [])
    if clean_yr not in custom_list:
        custom_list.append(clean_yr)
        session['custom_session_years'] = custom_list[-10:]

    set_as_default = (request.form.get('set_as_default') or '').strip() == '1'
    if set_as_default and getattr(current_user, 'role', None) in ('admin', 'superadmin'):
        setting = get_tenant_setting()
        if setting:
            setting.active_session = clean_yr
            db.session.commit()
            log_activity("DEFAULT_SESSION_UPDATED", "SystemSetting", setting.id, f"Set school default active session to {clean_yr}")
            flash(f'✅ সেশন {clean_yr} প্রতিষ্ঠানের ডিফল্ট সেশন হিসেবে সেট করা হয়েছে!', 'success')
    else:
        flash(f'📅 অ্যাক্টিভ সেশন {clean_yr}-এ পরিবর্তন করা হয়েছে।', 'info')

    raw_next = (request.form.get('next') or request.referrer or '').strip()
    fallback = url_for('main.index')
    target_url = fallback
    if raw_next:
        parsed = urlparse(raw_next)
        if (not parsed.scheme and not parsed.netloc and raw_next.startswith('/') and not raw_next.startswith('//')) or (
            parsed.netloc and parsed.netloc == request.host
        ):
            # Remove stale per-page session query parameters so the newly switched global session takes effect immediately
            filtered_qs = [
                (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k not in ('session_year', 'fee_session', 'exam_id', 'exam1_id', 'exam2_id', 'final_exam_id')
            ]
            target_url = urlunparse(('', '', parsed.path or '/', '', urlencode(filtered_qs), ''))
    return redirect(target_url)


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
        phone = (request.form.get('phone') or '').strip()[:30] or None
        raw_email = (request.form.get('email') or '').strip() or None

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
            phone=phone,
            password_hash=hashed_pw,
            role='teacher',
        )
        db.session.add(new_teacher)
        db.session.flush()

        # Sync with HR StaffProfile: link existing unlinked staff or create a matching Teaching profile
        matched_staff = None
        try:
            from app.models import StaffProfile
            from app.hr_attendance import _generate_staff_code
            staff_id_raw = safe_int(request.form.get('staff_id'))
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
                if phone and not matched_staff.phone:
                    matched_staff.phone = phone
            else:
                matched_staff = StaffProfile(
                    tenant_id=tid,
                    branch_id=bid,
                    user_id=new_teacher.id,
                    staff_code=_generate_staff_code(tid),
                    name=name[:100],
                    phone=phone,
                    designation='Teacher',
                    department='Teaching',
                    is_active=True,
                )
                db.session.add(matched_staff)
        except Exception:
            matched_staff = None

        if raw_email:
            from app.services.password_service import sync_user_and_staff_email
            ok_mail, mail_err = sync_user_and_staff_email(new_teacher, raw_email, staff=matched_staff)
            if not ok_mail:
                db.session.rollback()
                flash(f'❌ {mail_err}', 'danger')
                return redirect(url_for('main.add_teacher'))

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
    one_time_reset_pw = session.pop('_one_time_reset_pw', None)
    return render_template(
        'add_teacher.html',
        teachers=teachers,
        unlinked_staff=unlinked_staff,
        classes=classes,
        subjects=subjects,
        assignments=assignments,
        one_time_reset_pw=one_time_reset_pw,
    )


@main.route('/teacher/<int:id>/update', methods=['POST'])
@login_required
@admin_required
def update_teacher(id):
    from app.services.password_service import can_admin_reset_user, sync_user_and_staff_email
    from flask import abort

    teacher = get_scoped_or_404(User, id, include_branch=False)
    if not can_admin_reset_user(current_user, teacher):
        abort(403)

    new_name = (request.form.get('name') or '').strip()
    if new_name:
        teacher.name = new_name[:100]
    if 'phone' in request.form:
        teacher.phone = (request.form.get('phone') or '').strip()[:30] or None
    if 'email' in request.form:
        ok_mail, mail_err = sync_user_and_staff_email(teacher, request.form.get('email'))
        if not ok_mail:
            db.session.rollback()
            flash(f'❌ {mail_err}', 'danger')
            return redirect(url_for('main.add_teacher'))

    linked_staff = scope_model_query(
        StaffProfile.query.filter_by(user_id=teacher.id), StaffProfile, include_branch=False
    ).first()
    if linked_staff:
        if new_name:
            linked_staff.name = new_name[:100]
        if 'phone' in request.form:
            linked_staff.phone = teacher.phone

    db.session.commit()
    log_activity("TEACHER_UPDATED", "User", teacher.id, f"Updated teacher profile: {teacher.name} ({teacher.username})")
    flash(f'✅ শিক্ষক {teacher.name}-এর প্রোফাইল আপডেট হয়েছে।', 'success')
    return redirect(url_for('main.add_teacher'))


@main.route('/teacher/<int:id>/reset-password', methods=['POST'])
@login_required
@admin_required
def admin_reset_teacher_password(id):
    from flask import abort
    from app.services.password_service import (
        apply_user_password,
        can_admin_reset_user,
        generate_strong_temp_password,
        validate_password_strength,
    )

    teacher = get_scoped_or_404(User, id, include_branch=False)
    if not can_admin_reset_user(current_user, teacher):
        abort(403)

    mode = (request.form.get('mode') or 'auto').strip().lower()
    if mode == 'custom':
        new_pw = request.form.get('new_password') or ''
        ok_pw, err = validate_password_strength(new_pw, username=teacher.username)
        if not ok_pw:
            flash(f'❌ {err}', 'danger')
            return redirect(url_for('main.add_teacher'))
    else:
        new_pw = generate_strong_temp_password()

    force_pw_change = bool(request.form.get('must_change_password'))
    apply_user_password(
        teacher,
        new_pw,
        mark_pending_requests_status='approved',
        reviewer=current_user,
        admin_note='Direct admin password reset',
        must_change_password=force_pw_change if 'must_change_password' in request.form else None,
    )
    db.session.commit()
    session['_one_time_reset_pw'] = {
        'username': teacher.username,
        'name': teacher.name,
        'password': new_pw,
    }
    log_activity(
        "ADMIN_RESET_TEACHER_PASSWORD",
        "User",
        teacher.id,
        f"Admin {current_user.username} reset password for teacher {teacher.username}",
    )
    flash(f'✅ শিক্ষক {teacher.name} ({teacher.username})-এর পাসওয়ার্ড রিসেট করা হয়েছে। নিচের ব্যানার থেকে এককালীন পাসওয়ার্ড কপি করুন।', 'success')
    return redirect(url_for('main.add_teacher'))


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
    from app.models import PasswordResetRequest, PasswordResetToken
    PasswordResetToken.query.filter_by(user_id=teacher.id).delete(synchronize_session=False)
    PasswordResetRequest.query.filter_by(user_id=teacher.id).delete(synchronize_session=False)
    PasswordResetRequest.query.filter_by(reviewed_by_id=teacher.id).update(
        {PasswordResetRequest.reviewed_by_id: None}, synchronize_session=False
    )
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
                'highest_mark': sm.get('highest_mark'),
                'grade': sm.get('grade', 'F'),
                'gpa': sm.get('gpa', 0.0),
                'is_fail': sm.get('is_fail', False),
                'raw1': sm.get('raw1', 0),
                'term1_25': sm.get('term1_25', 0),
                'raw2': sm.get('raw2', 0),
                'term2_25': sm.get('term2_25', 0),
                'raw3': sm.get('raw3', 0),
                'final_50': sm.get('final_50', 0),
            })
        return {
            'info': student,
            'class_name': class_level.name if class_level else '',
            'section_name': student.section.name if student.section else 'N/A',
            'exam_name': f'Annual Examination',
            'exam_year': sess_yr,
            'is_annual': True,
            'term1_total': st_sum['term1_total'] if st_sum else 0.0,
            'term1_25': round(st_sum['term1_25'], 2) if st_sum else 0.0,
            'term2_total': st_sum['term2_total'] if st_sum else 0.0,
            'term2_25': round(st_sum['term2_25'], 2) if st_sum else 0.0,
            'term3_total': st_sum['term3_total'] if st_sum else 0.0,
            'term3_50': round(st_sum['term3_50'], 2) if st_sum else 0.0,
            'results': results,
            'full_marks_total': full_marks_total,
            'total_obtained': st_sum['total_obtained'] if st_sum else 0.0,
            'average_pct': st_sum['average_pct'] if st_sum else 0.0,
            'final_gpa': st_sum['overall_gpa'] if st_sum else 0.0,
            'final_grade': st_sum['overall_grade'] if st_sum else 'F',
            'failed_subjects': st_sum['failed_subjects'] if st_sum else 0,
            'rank': st_sum.get('rank') if st_sum else None,
            'position': st_sum['position'] if st_sum else '-',
            'total_students': len(annual_list),
            'has_monthly_any': True,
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
    has_monthly_any = any(bool(sub.has_monthly_exam) for sub in subjects)
    for subject in subjects:
        sm = st_sum['subject_marks'].get(subject.name, {}) if st_sum else {}
        results.append({
            'subject_name': subject.name,
            'full_marks': subject.full_marks,
            'monthly_mark': sm.get('monthly_mark', '-'),
            'semester_mark': sm.get('semester_mark', '-'),
            'total': sm.get('total_obtained', '-'),
            'highest_mark': sm.get('highest_mark'),
            'grade': sm.get('grade', '-'),
            'gpa': sm.get('gpa_point', 0.0),
            'is_fail': sm.get('is_fail', False)
        })

    return {
        'info': student,
        'class_name': class_level.name if class_level else '',
        'section_name': student.section.name if student.section else 'N/A',
        'exam_name': f"{exam.name}" if exam else '',
        'exam_year': exam.year if exam else sess_yr,
        'results': results,
        'full_marks_total': full_marks_total,
        'total_obtained': st_sum['total_obtained'] if st_sum else 0.0,
        'average_pct': st_sum['average_pct'] if st_sum else 0.0,
        'final_gpa': st_sum['final_gpa'] if st_sum else 0.0,
        'final_grade': st_sum['final_grade'] if st_sum else 'F',
        'failed_subjects': st_sum['failed_subjects'] if st_sum else 0,
        'rank': st_sum.get('rank') if st_sum else None,
        'position': st_sum['position'] if st_sum else '-',
        'total_students': len(term_list),
        'has_monthly_any': has_monthly_any,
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
        from app.services.session_service import get_school_default_session

        target_sess = None
        exam_id_int = safe_int(exam_raw)
        if exam_id_int:
            ex_obj = scope_model_query(Exam.query.filter_by(id=exam_id_int), Exam, include_branch=False).first()
            if ex_obj and ex_obj.year:
                target_sess = str(ex_obj.year).strip()
        if not target_sess:
            target_sess = get_school_default_session(setting=setting)

        student = find_student_by_roll_or_uid(class_id, roll_or_uid, session_year=target_sess)
        if not student:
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
    from app.reports import _normalize_search_digits, _build_uid_candidates_lower
    norm_uid = _normalize_search_digits(student_uid)
    uid_cands = _build_uid_candidates_lower(norm_uid)
    base_st_q = scope_model_query(Student.query, Student, include_branch=False)
    student = base_st_q.filter(db.func.lower(Student.student_uid).in_(uid_cands)).first() if uid_cands else None
    if not student and norm_uid.isdigit() and len(norm_uid) >= 7:
        student = base_st_q.filter(db.func.lower(Student.student_uid).like(f"%-{norm_uid.lower()}")).first()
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
    if role == 'editor':
        try:
            return url_for('website.admin_dashboard')
        except Exception:
            return url_for('main.account_password')
    if role == 'content_creator':
        try:
            return url_for('website.admin_notices')
        except Exception:
            return url_for('main.account_password')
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
            if getattr(user, 'is_active', True) is False:
                log_activity("USER_LOGIN_BLOCKED_SUSPENDED", "User", user.id, f"Suspended user {user.username} attempted login")
                flash('🚫 আপনার অ্যাকাউন্টটি সাময়িকভাবে স্থগিত (Suspended) করা হয়েছে। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করুন।', 'danger')
                return render_template('login.html')
            if getattr(user, 'totp_enabled', False) and getattr(user, 'totp_secret', None):
                session['_pending_2fa_uid'] = user.id
                flash('🔐 অনুগ্রহ করে আপনার Authenticator অ্যাপ থেকে ৬ ডিজিটের 2FA কোড দিন।', 'info')
                return redirect(url_for('phase7.verify_2fa'))
            import secrets as _secrets
            from app.models import UserSession
            from app.services.password_service import compute_password_fingerprint
            session.permanent = True
            login_user(user)
            session['_pw_fp'] = compute_password_fingerprint(user.password_hash)
            session['_auth_tenant_slug'] = (
                g.current_tenant.slug if getattr(g, 'current_tenant', None) else 'default'
            )
            sess_tok = _secrets.token_hex(24)
            session['_sess_tok'] = sess_tok
            try:
                db.session.add(UserSession(
                    tenant_id=getattr(g, 'current_tenant_id', None),
                    user_id=user.id,
                    session_token=sess_tok,
                    ip_address=(request.remote_addr or '')[:60],
                    user_agent=(request.headers.get('User-Agent') or '')[:220],
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()
            if getattr(user, 'preferred_lang', None) in ('en', 'bn'):
                session['lang'] = user.preferred_lang
            log_activity("USER_LOGIN", "User", user.id, f"{user.username} ({user.role}) logged in")
            if getattr(user, 'must_change_password', False):
                flash('🔐 নিরাপত্তার জন্য প্রথমে আপনার নিজের নতুন পাসওয়ার্ড সেট করুন।', 'warning')
                return redirect(url_for('main.account_password'))
            flash('Logged in successfully!', 'success')
            return redirect(_redirect_for_role(user))
        else:
            flash('Invalid username or password.', 'danger')

    return render_template('login.html')


@main.route('/logout')
@login_required
def logout():
    log_activity("USER_LOGOUT", "User", current_user.id, f"{current_user.username} logged out")
    sess_tok = session.pop('_sess_tok', None)
    if sess_tok:
        try:
            from app.models import UserSession
            u_sess = UserSession.query.filter_by(session_token=sess_tok).first()
            if u_sess and u_sess.revoked_at is None:
                u_sess.revoked_at = datetime.utcnow()
                db.session.commit()
        except Exception:
            db.session.rollback()
    logout_user()
    session.pop('_auth_tenant_slug', None)
    session.pop('_pw_fp', None)
    session.pop('_impersonator', None)
    session.pop('preview_tenant_slug', None)
    session.pop('active_session_year', None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('main.login'))


# ==========================================
# TEACHER & ACCOUNT PASSWORD MANAGEMENT (3 WAYS)
# ==========================================
@main.route('/account/password', methods=['GET'])
@login_required
def account_password():
    """Core un-gated fallback page for teachers/staff to manage password, email, and reset requests."""
    from app.models import PasswordResetRequest
    my_reset_requests = (
        PasswordResetRequest.query.filter_by(user_id=current_user.id)
        .order_by(PasswordResetRequest.id.desc())
        .limit(8)
        .all()
    )
    return render_template(
        'account_password.html',
        my_reset_requests=my_reset_requests,
    )


@main.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """
    Public self-service password reset:
    - If SMTP is configured and user has a valid email (and mode != admin_request): sends 30-min reset link.
    - Otherwise (or if SMTP delivery fails): automatically creates a PasswordResetRequest for Admin approval.
    Always returns a non-enumerating response to prevent username/email enumeration.
    """
    from app.services.email_service import is_smtp_configured, is_valid_email, send_password_reset_email
    from app.services.password_service import (
        build_safe_reset_url,
        create_or_reuse_reset_request,
        find_tenant_user_by_identifier,
        issue_password_reset_token,
    )

    setting = get_tenant_setting()
    smtp_ready = is_smtp_configured(setting)

    if request.method == 'POST':
        identifier = (request.form.get('identifier') or '').strip()
        reason = (request.form.get('reason') or '').strip()
        request_mode = (request.form.get('request_mode') or 'auto').strip().lower()

        if not identifier:
            flash('⚠️ অনুগ্রহ করে আপনার ইউজারনেম অথবা ইমেইল লিখুন।', 'warning')
            return redirect(url_for('main.forgot_password'))

        user = find_tenant_user_by_identifier(identifier)
        if user:
            sent_via_email = False
            if request_mode != 'admin_request' and smtp_ready and is_valid_email(user.email):
                raw_token, tok_row = issue_password_reset_token(user, ip_addr=request.remote_addr)
                reset_url = build_safe_reset_url(raw_token, tenant=getattr(g, 'current_tenant', None))
                ok_mail, _mail_msg = send_password_reset_email(setting, user, reset_url)
                if ok_mail:
                    sent_via_email = True
                    log_activity(
                        "PASSWORD_RESET_EMAIL_SENT",
                        "PasswordResetToken",
                        tok_row.id,
                        f"Sent password reset email to {user.username}",
                    )
                else:
                    # Invalidate token that could not be delivered and fall back to admin approval queue
                    tok_row.invalidated_at = datetime.utcnow()
                    db.session.commit()

            if not sent_via_email and user.role != 'superadmin':
                fb_source = 'forgot_manual' if request_mode == 'admin_request' else 'forgot_fallback'
                fb_reason = reason or ('Requested admin approval' if request_mode == 'admin_request' else 'Auto-fallback (SMTP unavailable or no email)')
                req_obj, created = create_or_reuse_reset_request(
                    user,
                    source=fb_source,
                    reason=fb_reason,
                    identifier=identifier,
                    ip_addr=request.remote_addr,
                )
                log_activity(
                    "PASSWORD_RESET_REQUESTED",
                    "PasswordResetRequest",
                    req_obj.id,
                    f"Reset request for {user.username} (source={fb_source}, new={created})",
                )

        # Always non-enumerating success flash
        flash(
            '✅ আপনার অনুরোধটি গৃহীত হয়েছে! অ্যাকাউন্টটি সঠিক হলে ইমেইলে পাসওয়ার্ড রিসেট লিংক পাঠানো হয়েছে অথবা অ্যাডমিনের অনুমোদনের জন্য রিকোয়েস্ট জমা দেওয়া হয়েছে।',
            'success',
        )
        return redirect(url_for('main.forgot_password'))

    return render_template('forgot_password.html', smtp_ready=smtp_ready)


@main.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Completes email-based password reset using a single-use 30-min SHA-256 token."""
    from flask import make_response
    from app.services.password_service import (
        apply_user_password,
        lookup_valid_reset_token,
        validate_password_strength,
    )

    def _render_no_referrer(**ctx):
        resp = make_response(render_template('reset_password.html', **ctx))
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    tok = lookup_valid_reset_token(token)
    if not tok or not tok.user:
        return _render_no_referrer(token_valid=False, token=token)

    if request.method == 'POST':
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''
        if new_password != confirm_password:
            flash('❌ নতুন পাসওয়ার্ড এবং কনফার্ম পাসওয়ার্ড মেলেনি।', 'danger')
            return _render_no_referrer(token_valid=True, token=token, target_user=tok.user)

        ok_pw, err_msg = validate_password_strength(new_password, username=tok.user.username)
        if not ok_pw:
            flash(f'❌ {err_msg}', 'danger')
            return _render_no_referrer(token_valid=True, token=token, target_user=tok.user)

        target_user = tok.user
        tok.used_at = datetime.utcnow()
        apply_user_password(
            target_user,
            new_password,
            mark_pending_requests_status='completed',
        )
        db.session.commit()
        log_activity(
            "PASSWORD_RESET_VIA_EMAIL",
            "User",
            target_user.id,
            f"Password reset completed via email token for {target_user.username}",
        )
        flash('✅ আপনার পাসওয়ার্ড সফলভাবে রিসেট হয়েছে! এখন নতুন পাসওয়ার্ড দিয়ে লগইন করুন।', 'success')
        resp = make_response(redirect(url_for('main.login')))
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    return _render_no_referrer(token_valid=True, token=token, target_user=tok.user)


@main.route('/admin/password-reset-requests', methods=['GET'])
@login_required
@admin_required
def admin_password_reset_requests():
    """Admin review queue for teacher/staff password reset requests."""
    from app.models import PasswordResetRequest

    status_filter = (request.args.get('status') or 'pending').strip().lower()
    if status_filter not in ('pending', 'approved', 'rejected', 'completed', 'all'):
        status_filter = 'pending'

    base_q = scope_model_query(PasswordResetRequest.query, PasswordResetRequest, include_branch=False)
    counts = {
        'pending': base_q.filter_by(status='pending').count(),
        'approved': base_q.filter_by(status='approved').count(),
        'rejected': base_q.filter_by(status='rejected').count(),
        'completed': base_q.filter_by(status='completed').count(),
    }
    counts['all'] = sum(counts.values())

    list_q = base_q
    if status_filter != 'all':
        list_q = list_q.filter_by(status=status_filter)
    requests_list = list_q.order_by(PasswordResetRequest.id.desc()).limit(200).all()

    one_time_reset_pw = session.pop('_one_time_reset_pw', None)
    return render_template(
        'admin_password_resets.html',
        requests_list=requests_list,
        status_filter=status_filter,
        counts=counts,
        one_time_reset_pw=one_time_reset_pw,
    )


@main.route('/admin/password-reset-requests/<int:req_id>/approve', methods=['POST'])
@login_required
@admin_required
def admin_approve_password_reset(req_id):
    from flask import abort
    from app.models import PasswordResetRequest
    from app.services.email_service import is_smtp_configured, is_valid_email, send_smtp_email
    from app.services.password_service import (
        apply_user_password,
        can_admin_reset_user,
        generate_strong_temp_password,
        validate_password_strength,
    )

    req_obj = get_scoped_or_404(PasswordResetRequest, req_id, include_branch=False)
    target_user = req_obj.user
    if not target_user:
        flash('❌ সংশ্লিষ্ট ইউজার পাওয়া যায়নি।', 'danger')
        return redirect(url_for('main.admin_password_reset_requests'))

    if not can_admin_reset_user(current_user, target_user):
        abort(403)

    mode = (request.form.get('mode') or 'auto').strip().lower()
    admin_note = (request.form.get('admin_note') or '').strip()[:300] or None
    if mode == 'custom':
        new_pw = request.form.get('new_password') or ''
        ok_pw, err = validate_password_strength(new_pw, username=target_user.username)
        if not ok_pw:
            flash(f'❌ {err}', 'danger')
            return redirect(url_for('main.admin_password_reset_requests'))
    else:
        new_pw = generate_strong_temp_password()

    force_pw_change = bool(request.form.get('must_change_password'))
    apply_user_password(
        target_user,
        new_pw,
        mark_pending_requests_status='approved',
        reviewer=current_user,
        admin_note=admin_note,
        must_change_password=force_pw_change if 'must_change_password' in request.form else None,
    )
    req_obj.status = 'approved'
    req_obj.reviewed_by_id = current_user.id
    req_obj.reviewed_by = current_user.username
    req_obj.admin_note = admin_note
    req_obj.reviewed_at = datetime.utcnow()
    db.session.commit()

    session['_one_time_reset_pw'] = {
        'username': target_user.username,
        'name': target_user.name,
        'password': new_pw,
    }
    log_activity(
        "PASSWORD_RESET_APPROVED",
        "PasswordResetRequest",
        req_obj.id,
        f"Admin {current_user.username} approved password reset for {target_user.username} (mode={mode})",
    )

    # Best-effort email notification (does not fail approval if SMTP errors)
    emailed = False
    if request.form.get('notify_email') == '1':
        setting = get_tenant_setting()
        if is_smtp_configured(setting) and is_valid_email(target_user.email):
            school_name = (setting.school_name or 'SB EduSuite').strip()
            ok_mail, _ = send_smtp_email(
                setting,
                target_user.email,
                f"[{school_name}] Password Reset Approved",
                (
                    f"Assalamu Alaikum / Hello {target_user.name},\n\n"
                    f"Your password reset request for {school_name} (Username: {target_user.username}) has been approved by the admin.\n"
                    f"Please contact your institution admin to receive your new temporary password or log in and change it immediately.\n"
                ),
            )
            emailed = ok_mail

    msg = f"✅ {target_user.name} ({target_user.username})-এর পাসওয়ার্ড রিসেট অনুমোদন হয়েছে! নিচের ব্যানার থেকে এককালীন পাসওয়ার্ড কপি করুন।"
    if emailed:
        msg += " (ইমেইল নোটিফিকেশন পাঠানো হয়েছে)"
    flash(msg, 'success')
    return redirect(url_for('main.admin_password_reset_requests'))


@main.route('/admin/password-reset-requests/<int:req_id>/reject', methods=['POST'])
@login_required
@admin_required
def admin_reject_password_reset(req_id):
    from flask import abort
    from app.models import PasswordResetRequest
    from app.services.password_service import can_admin_reset_user

    req_obj = get_scoped_or_404(PasswordResetRequest, req_id, include_branch=False)
    if req_obj.user and not can_admin_reset_user(current_user, req_obj.user):
        abort(403)

    admin_note = (request.form.get('admin_note') or '').strip()[:300] or None
    req_obj.status = 'rejected'
    req_obj.reviewed_by_id = current_user.id
    req_obj.reviewed_by = current_user.username
    req_obj.admin_note = admin_note
    req_obj.reviewed_at = datetime.utcnow()
    db.session.commit()

    log_activity(
        "PASSWORD_RESET_REJECTED",
        "PasswordResetRequest",
        req_obj.id,
        f"Admin {current_user.username} rejected password reset request #{req_obj.id}",
    )
    flash('ℹ️ পাসওয়ার্ড রিসেট রিকোয়েস্টটি বাতিল (Rejected) করা হয়েছে।', 'info')
    return redirect(url_for('main.admin_password_reset_requests'))


# ==========================================
# PHASE 5.4: DEDICATED USER & ROLE MANAGEMENT (/admin/users)
# ==========================================
@main.route('/admin/users', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_users():
    from app.services.auth_service import (
        DELEGATABLE_USER_PERMISSIONS,
        MANAGED_INSTITUTION_ROLES,
        ROLE_LABELS,
        can_manage_user,
        is_superadmin_user,
        parse_permission_overrides,
        serialize_permission_overrides,
    )
    from app.services.password_service import (
        generate_strong_temp_password,
        sync_user_and_staff_email,
        validate_password_strength,
    )

    actor_is_super = is_superadmin_user(current_user)
    assignable_roles = list(MANAGED_INSTITUTION_ROLES) + (['admin'] if actor_is_super else [])

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()[:100]
        username = (request.form.get('username') or '').strip()[:50]
        role = (request.form.get('role') or 'teacher').strip().lower()
        email = (request.form.get('email') or '').strip()
        phone = (request.form.get('phone') or '').strip()[:30] or None
        raw_branch_id = safe_int(request.form.get('branch_id'))
        pw_mode = (request.form.get('password_mode') or 'custom').strip().lower()
        force_pw_change = bool(request.form.get('must_change_password'))

        if not name or not username:
            flash('⚠️ নাম এবং ইউজারনেম অবশ্যই দিতে হবে।', 'warning')
            return redirect(url_for('main.admin_users'))

        ok_guard, guard_msg = can_manage_user(current_user, None, new_role=role)
        if not ok_guard:
            flash(f'❌ {guard_msg}', 'danger')
            return redirect(url_for('main.admin_users'))

        existing_u = User.query.filter(db.func.lower(User.username) == username.lower()).first()
        if existing_u:
            flash(f'❌ ইউজারনেম "{username}" ইতিমধ্যেই ব্যবহৃত হচ্ছে!', 'danger')
            return redirect(url_for('main.admin_users'))

        if pw_mode == 'auto':
            final_pw = generate_strong_temp_password(10)
        else:
            final_pw = (request.form.get('password') or '').strip()
            ok_pw, err_pw = validate_password_strength(final_pw, username=username)
            if not ok_pw:
                flash(f'❌ {err_pw}', 'danger')
                return redirect(url_for('main.admin_users'))

        write_branch_id = raw_branch_id or _resolve_write_branch_id()
        overrides_json = serialize_permission_overrides(
            request.form.getlist('grant_perms'),
            request.form.getlist('revoke_perms'),
        )
        new_user = User(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=write_branch_id,
            name=name,
            username=username,
            password_hash=generate_password_hash(final_pw),
            role=role,
            phone=phone,
            is_active=True,
            must_change_password=force_pw_change,
            permission_overrides=overrides_json,
        )
        db.session.add(new_user)
        db.session.flush()

        if email:
            ok_em, err_em = sync_user_and_staff_email(new_user, email, commit=False)
            if not ok_em:
                db.session.rollback()
                flash(f'❌ {err_em}', 'danger')
                return redirect(url_for('main.admin_users'))

        db.session.commit()
        log_activity(
            'USER_CREATED',
            'User',
            new_user.id,
            f'Created user {new_user.username} (role={new_user.role}, must_change_pw={force_pw_change})',
        )
        if pw_mode == 'auto':
            session['_flash_temp_user_pw'] = {
                'username': new_user.username,
                'name': new_user.name,
                'role': new_user.role,
                'password': final_pw,
            }
            flash(f'✅ নতুন ইউজার "{new_user.name}" ({new_user.role}) তৈরি হয়েছে। অস্থায়ী পাসওয়ার্ড নিচে দেখুন।', 'success')
        else:
            flash(f'✅ নতুন ইউজার "{new_user.name}" ({new_user.role}) সফলভাবে তৈরি হয়েছে!', 'success')
        return redirect(url_for('main.admin_users'))

    role_filter = (request.args.get('role') or '').strip().lower()
    status_filter = (request.args.get('status') or '').strip().lower()
    q_text = (request.args.get('q') or '').strip()

    q = scope_model_query(User.query, User, include_branch=False)
    if role_filter:
        q = q.filter(User.role == role_filter)
    if status_filter == 'active':
        q = q.filter((User.is_active == True) | (User.is_active.is_(None)))  # noqa: E712
    elif status_filter == 'suspended':
        q = q.filter(User.is_active == False)  # noqa: E712
    if q_text:
        pat = f"%{q_text}%"
        q = q.filter(
            db.or_(
                User.name.ilike(pat),
                User.username.ilike(pat),
                User.email.ilike(pat),
                User.phone.ilike(pat),
            )
        )

    users_list = q.order_by(User.id.asc()).all()
    manageable_map = {}
    user_overrides_map = {}
    for u in users_list:
        can_ok, _ = can_manage_user(current_user, u)
        manageable_map[u.id] = can_ok
        user_overrides_map[u.id] = parse_permission_overrides(getattr(u, 'permission_overrides', None))

    temp_pw_info = session.pop('_flash_temp_user_pw', None)
    return render_template(
        'admin_users.html',
        users=users_list,
        manageable_map=manageable_map,
        user_overrides_map=user_overrides_map,
        delegatable_perms=DELEGATABLE_USER_PERMISSIONS,
        assignable_roles=assignable_roles,
        role_labels=ROLE_LABELS,
        role_filter=role_filter,
        status_filter=status_filter,
        q_text=q_text,
        temp_pw_info=temp_pw_info,
    )


@main.route('/admin/users/<int:user_id>/update-role', methods=['POST'])
@login_required
@admin_required
def admin_update_user_role(user_id):
    from app.services.auth_service import can_manage_user, serialize_permission_overrides
    from app.services.password_service import sync_user_and_staff_email

    target = get_scoped_or_404(User, user_id, include_branch=False)
    new_role = (request.form.get('role') or target.role or '').strip().lower()

    ok_guard, guard_msg = can_manage_user(current_user, target, new_role=new_role)
    if not ok_guard:
        flash(f'❌ {guard_msg}', 'danger')
        return redirect(url_for('main.admin_users'))

    old_role = target.role
    target.role = new_role
    if 'name' in request.form and (request.form.get('name') or '').strip():
        target.name = request.form.get('name').strip()[:100]
    if 'phone' in request.form:
        target.phone = (request.form.get('phone') or '').strip()[:30] or None
    if 'branch_id' in request.form:
        bid = safe_int(request.form.get('branch_id'))
        target.branch_id = bid if bid else target.branch_id
    if 'overrides_submitted' in request.form or 'grant_perms' in request.form or 'revoke_perms' in request.form:
        target.permission_overrides = serialize_permission_overrides(
            request.form.getlist('grant_perms'),
            request.form.getlist('revoke_perms'),
        )
    if 'email' in request.form:
        ok_em, err_em = sync_user_and_staff_email(target, request.form.get('email'), commit=False)
        if not ok_em:
            db.session.rollback()
            flash(f'❌ {err_em}', 'danger')
            return redirect(url_for('main.admin_users'))

    db.session.commit()
    log_activity(
        'USER_ROLE_UPDATED',
        'User',
        target.id,
        f'Updated {target.username} role: {old_role} -> {target.role}',
    )
    flash(f'✅ ইউজার "{target.name}"-এর রোল এবং তথ্য আপডেট করা হয়েছে ({target.role})।', 'success')
    return redirect(url_for('main.admin_users'))


@main.route('/admin/users/<int:user_id>/toggle-active', methods=['POST'])
@login_required
@admin_required
def admin_toggle_user_active(user_id):
    from app.services.auth_service import can_manage_user

    target = get_scoped_or_404(User, user_id, include_branch=False)
    ok_guard, guard_msg = can_manage_user(current_user, target)
    if not ok_guard:
        flash(f'❌ {guard_msg}', 'danger')
        return redirect(url_for('main.admin_users'))

    cur_active = True if getattr(target, 'is_active', True) is None else bool(target.is_active)
    target.is_active = not cur_active
    db.session.commit()
    status_lbl = 'Active' if target.is_active else 'Suspended'
    log_activity(
        'USER_STATUS_TOGGLED',
        'User',
        target.id,
        f'Set {target.username} ({target.role}) status to {status_lbl}',
    )
    flash(
        f'✅ ইউজার "{target.name}" {"সক্রিয় (Active)" if target.is_active else "স্থগিত (Suspended)"} করা হয়েছে।',
        'success' if target.is_active else 'warning',
    )
    return redirect(url_for('main.admin_users'))


@main.route('/admin/users/<int:user_id>/reset-password', methods=['POST'])
@login_required
@admin_required
def admin_reset_user_password(user_id):
    from app.services.auth_service import can_manage_user
    from app.services.password_service import (
        apply_user_password,
        generate_strong_temp_password,
        validate_password_strength,
    )

    target = get_scoped_or_404(User, user_id, include_branch=False)
    ok_guard, guard_msg = can_manage_user(current_user, target)
    if not ok_guard:
        flash(f'❌ {guard_msg}', 'danger')
        return redirect(url_for('main.admin_users'))

    mode = (request.form.get('mode') or 'auto').strip().lower()
    force_pw_change = bool(request.form.get('must_change_password'))
    if mode == 'custom':
        new_pw = (request.form.get('new_password') or '').strip()
        ok_pw, err_pw = validate_password_strength(new_pw, username=target.username)
        if not ok_pw:
            flash(f'❌ {err_pw}', 'danger')
            return redirect(url_for('main.admin_users'))
    else:
        new_pw = generate_strong_temp_password(10)

    apply_user_password(
        target,
        new_pw,
        update_current_session=False,
        mark_pending_requests_status='approved',
        reviewer=current_user,
        admin_note='Password reset via /admin/users',
        must_change_password=force_pw_change,
    )
    db.session.commit()
    log_activity(
        'ADMIN_USER_PASSWORD_RESET',
        'User',
        target.id,
        f'Reset password for {target.username} ({target.role}), must_change_pw={force_pw_change}',
    )
    session['_flash_temp_user_pw'] = {
        'username': target.username,
        'name': target.name,
        'role': target.role,
        'password': new_pw,
    }
    flash(f'✅ "{target.name}"-এর পাসওয়ার্ড রিসেট করা হয়েছে। অস্থায়ী পাসওয়ার্ড নিচে দেখুন।', 'success')
    return redirect(url_for('main.admin_users'))


# ==========================================
# FEATURE 6: DASHBOARD RESULT ANALYTICS, CHARTS & TOP 3 MERIT LIST
# ==========================================
@main.route('/dashboard')
@login_required
def index():
    role = (getattr(current_user, 'role', None) or '').strip().lower()
    if role in ('editor', 'content_creator', 'student', 'parent'):
        return redirect(_redirect_for_role(current_user))
    st_base_q = scope_model_query(Student.query, Student)
    setting = get_tenant_setting()
    available_sessions = [int(y) for y in get_available_sessions(setting=setting, reverse=False)]

    req_sess = normalize_session_year(request.args.get('session_year'))
    active_sess = req_sess or get_active_session_year(setting=setting)
    selected_session = safe_int(active_sess) or datetime.now().year
    selected_session_str = str(selected_session)

    total_students = st_base_q.filter_by(session_year=selected_session_str).count()

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    total_classes = len(classes)
    total_subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).count() if class_ids else 0
    exams_base_q = scope_model_query(Exam.query, Exam)
    total_exams = exams_base_q.filter_by(year=selected_session_str).count() or exams_base_q.count()

    token_path = get_token_path()
    is_google_connected = os.path.exists(token_path)

    # আজকের হাজিরা ও সংশ্লিষ্ট সেশনের ফি কালেকশন সামারি (SQL Aggregation)
    today_str = datetime.now().strftime('%Y-%m-%d')
    now_year_str = datetime.now().strftime('%Y')
    month_prefix = datetime.now().strftime('%Y-%m-')
    att_agg = (
        scope_model_query(Attendance.query, Attendance)
        .join(Student, Attendance.student_id == Student.id)
        .filter(Attendance.date == today_str, Student.session_year == selected_session_str)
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
    fee_q = scope_model_query(FeePayment.query, FeePayment)
    if selected_session_str == now_year_str:
        fee_q = fee_q.filter(
            FeePayment.payment_date.like(f"{month_prefix}%"),
            (FeePayment.session_year == selected_session_str) | (FeePayment.session_year.is_(None)),
        )
    else:
        fee_q = fee_q.filter(FeePayment.session_year == selected_session_str)
    monthly_fees_raw = fee_q.with_entities(func.coalesce(func.sum(FeePayment.paid_amount), 0.0)).scalar()
    monthly_fees_total = round(float(monthly_fees_raw or 0.0), 2)
    is_current_year_session = (selected_session_str == now_year_str)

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
        is_current_year_session=is_current_year_session,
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
        if 'eiin_number' in request.form:
            setting.eiin_number = (request.form.get('eiin_number') or '').strip()[:40] or None
        if 'established_year' in request.form:
            setting.established_year = (request.form.get('established_year') or '').strip()[:20] or None
        if 'board_affiliation' in request.form:
            setting.board_affiliation = (request.form.get('board_affiliation') or '').strip()[:150] or None
        if 'bkash_number' in request.form:
            setting.bkash_number = (request.form.get('bkash_number') or '').strip()[:30] or None
        if 'nagad_number' in request.form:
            setting.nagad_number = (request.form.get('nagad_number') or '').strip()[:30] or None
        if 'rocket_number' in request.form:
            setting.rocket_number = (request.form.get('rocket_number') or '').strip()[:30] or None
        if 'payment_instructions' in request.form:
            setting.payment_instructions = (request.form.get('payment_instructions') or '').strip() or None

        if 'voice_push_section_present' in request.form:
            setting.enable_voice_push = bool(request.form.get('enable_voice_push'))
            setting.auto_push_on_attendance_absent = bool(request.form.get('auto_push_on_attendance_absent'))
            setting.auto_push_on_attendance_present = bool(request.form.get('auto_push_on_attendance_present'))
            setting.voice_push_sender_name_bn = (request.form.get('voice_push_sender_name_bn') or '').strip()[:150] or None

        from app.services.governance_service import can_manage_integrations
        allow_integrations = can_manage_integrations(current_user, setting)

        if allow_integrations:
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

            # Outbound SMTP Email Configuration (for automatic teacher password reset & alerts)
            if 'smtp_section_present' in request.form or 'smtp_host' in request.form:
                setting.smtp_enabled = bool(request.form.get('smtp_enabled'))
            if 'smtp_host' in request.form:
                setting.smtp_host = (request.form.get('smtp_host') or '').strip()[:200] or None
            if 'smtp_port' in request.form:
                try:
                    sp = int(float((request.form.get('smtp_port') or '587').strip()))
                except (ValueError, TypeError):
                    sp = 587
                setting.smtp_port = max(1, min(65535, sp))
            if 'smtp_security' in request.form:
                sec = (request.form.get('smtp_security') or 'tls').strip().lower()
                if sec in ('tls', 'ssl', 'none'):
                    setting.smtp_security = sec
            if 'smtp_username' in request.form:
                setting.smtp_username = (request.form.get('smtp_username') or '').strip()[:150] or None
            if request.form.get('clear_smtp_password') == '1':
                setting.smtp_password = None
            elif 'smtp_password' in request.form:
                new_smtp_pw = request.form.get('smtp_password') or ''
                if new_smtp_pw.strip():
                    setting.smtp_password = new_smtp_pw[:255]
            if 'smtp_from_email' in request.form:
                setting.smtp_from_email = (request.form.get('smtp_from_email') or '').strip()[:150] or None
            if 'smtp_from_name' in request.form:
                setting.smtp_from_name = (request.form.get('smtp_from_name') or '').strip()[:150] or None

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

        # জিম্মাদার / শ্রেণি শিক্ষকের স্বাক্ষর আপলোড
        ct_sig_file = request.files.get('class_teacher_signature')
        if ct_sig_file and ct_sig_file.filename:
            ext = os.path.splitext(secure_filename(ct_sig_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                tid_tag = f"t{setting.tenant_id}_" if setting.tenant_id and setting.tenant_id > 1 else ""
                ct_sig_filename = f"{tid_tag}class_teacher_signature{ext}"
                save_compressed_image(ct_sig_file, os.path.join(upload_dir, ct_sig_filename), max_size=(800, 800))
                setting.class_teacher_signature = f"uploads/{ct_sig_filename}"

        if 'marksheet_department' in request.form:
            setting.marksheet_department = (request.form.get('marksheet_department') or '').strip()[:120] or None
        if 'marksheet_publish_date' in request.form:
            setting.marksheet_publish_date = (request.form.get('marksheet_publish_date') or '').strip()[:40] or None
        if 'marksheet_template' in request.form:
            ms_tpl = (request.form.get('marksheet_template') or 'classic').strip().lower()
            if ms_tpl in ('classic', 'modern', 'royal', 'madrasa_pad'):
                setting.marksheet_template = ms_tpl
        if 'marksheet_accent_color' in request.form:
            ms_col = (request.form.get('marksheet_accent_color') or '#1e3a8a').strip()
            if ms_col.startswith('#') and len(ms_col) in (4, 7):
                setting.marksheet_accent_color = ms_col
        if 'marksheet_language' in request.form:
            ms_lng = (request.form.get('marksheet_language') or 'auto').strip().lower()
            if ms_lng in ('auto', 'en', 'bn'):
                setting.marksheet_language = ms_lng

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

        if allow_integrations:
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


@main.route('/settings/smtp-test', methods=['POST'])
@login_required
@admin_required
def test_smtp_settings():
    """Sends a test email using saved tenant SMTP settings."""
    from app.services.email_service import is_valid_email, send_smtp_email
    from app.services.governance_service import can_manage_integrations

    setting = get_tenant_setting()
    if not can_manage_integrations(current_user, setting):
        flash('🔒 SMTP ও সিস্টেম ইন্টিগ্রেশন সেটিংস SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('main.settings'))
    recipient = (
        (request.form.get('test_email') or '').strip()
        or (getattr(setting, 'email', None) or '').strip()
        or (getattr(setting, 'smtp_from_email', None) or '').strip()
    )
    if not is_valid_email(recipient):
        flash('❌ অনুগ্রহ করে একটি সঠিক টেস্ট ইমেইল ঠিকানা দিন।', 'danger')
        return redirect(url_for('main.settings'))

    school_name = (getattr(setting, 'school_name', None) or 'SB EduSuite').strip()
    ok, msg = send_smtp_email(
        setting,
        recipient,
        f"[{school_name}] SMTP Test Email",
        f"Assalamu Alaikum,\n\nYour SMTP email configuration for {school_name} is working properly!\nYou can now use automatic teacher password reset emails.",
    )
    if ok:
        log_activity("SMTP_TEST_SUCCESS", "SystemSetting", getattr(setting, 'id', None), f"SMTP test email sent to {recipient}")
        flash(f'✅ টেস্ট ইমেইল সফলভাবে পাঠানো হয়েছে ({recipient})!', 'success')
    else:
        log_activity("SMTP_TEST_FAILED", "SystemSetting", getattr(setting, 'id', None), f"SMTP test failed for {recipient}: {msg}")
        flash(f'❌ টেস্ট ইমেইল পাঠানো যায়নি: {msg}', 'danger')
    return redirect(url_for('main.settings'))


@main.route('/settings/google-upload', methods=['POST'])
@login_required
@admin_required
def upload_google_credentials():
    from app.services.governance_service import can_manage_integrations
    if not can_manage_integrations(current_user):
        flash('🔒 Google OAuth ও সিস্টেম ইন্টিগ্রেশন SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('main.settings'))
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
    from app.services.governance_service import can_manage_integrations
    if not can_manage_integrations(current_user):
        flash('🔒 Google OAuth ও সিস্টেম ইন্টিগ্রেশন SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('main.settings'))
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
    from app.services.governance_service import can_manage_integrations
    if not can_manage_integrations(current_user):
        flash('🔒 Google OAuth ও সিস্টেম ইন্টিগ্রেশন SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('main.settings'))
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
    from app.services.governance_service import can_manage_integrations
    if not can_manage_integrations(current_user):
        flash('🔒 Google OAuth ও সিস্টেম ইন্টিগ্রেশন SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('main.settings'))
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
