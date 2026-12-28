"""
Zero-Cost Voice Call & Push Notification Blueprint (SB EduSuite).

Routes:
  Guardian / Device APIs:
    - GET  /api/push/vapid-public-key
    - POST /api/push/subscribe
    - POST /api/push/unsubscribe
    - POST /api/push/register-android   (CSRF-exempt + rate-limited + phone verified)
    - POST /api/push/ack                (CSRF-exempt + rate-limited + token/session verified)
    - GET  /api/push/alert/<id>

  Admin / Staff Command Center (@module_required('voice_push_alerts')):
    - GET  /admin/voice-alerts
    - POST /admin/voice-alerts/send
    - POST /admin/voice-alerts/<id>/retry
    - POST /admin/voice-alerts/device/<id>/delete
"""

from datetime import datetime
import os
import uuid
from urllib.parse import urlparse

from flask import (
    Blueprint,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.orm import joinedload

from app import db
from app.models import (
    Attendance,
    ClassLevel,
    ParentDeviceToken,
    PlatformSetting,
    Student,
    VoiceAlertLog,
    calculate_student_due_summary,
    log_activity,
)
from app.paths import get_uploads_dir
from app.services.auth_service import staff_required
from app.services.module_service import is_module_enabled, module_required
from app.services.session_service import get_active_session_year
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)
from app.services.voice_push_service import (
    EVENT_TITLES_BN,
    build_bangla_voice_script,
    dispatch_voice_alerts,
    ensure_vapid_keys,
    generate_device_api_token,
    hash_device_api_token,
    is_fcm_configured,
    is_voice_push_active_for_tenant,
    normalize_bd_phone,
    resolve_sender_name_bn,
)

voice_alerts_bp = Blueprint('voice_alerts', __name__)

_ALLOWED_AUDIO_EXTS = frozenset({'.mp3', '.ogg', '.wav', '.m4a', '.webm'})
_MAX_AUDIO_BYTES = 2 * 1024 * 1024  # 2 MB


def _safe_int(val):
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def _resolve_session_guardian_student():
    """Returns Student for current authenticated guardian session or logged-in parent/student user."""
    current_tid = getattr(g, 'current_tenant_id', None)
    sess_sid = session.get('guardian_student_id')
    sess_tid = session.get('guardian_tenant_id')
    if sess_sid and sess_tid == current_tid:
        st = scope_model_query(
            Student.query.filter(Student.id == sess_sid),
            Student,
            include_branch=False,
        ).first()
        if st:
            return st

    if current_user.is_authenticated and getattr(current_user, 'role', None) in ('student', 'parent'):
        uname = (current_user.username or '').strip()
        uphone = normalize_bd_phone(current_user.phone)
        q = scope_model_query(Student.query, Student, include_branch=False)
        if uname:
            st = q.filter(db.func.lower(Student.student_uid) == uname.lower()).first()
            if st:
                return st
        if uphone:
            for cand in q.order_by(Student.session_year.desc(), Student.id.desc()).all():
                if normalize_bd_phone(cand.guardian_phone) == uphone or normalize_bd_phone(cand.phone) == uphone:
                    return cand
    return None


def _resolve_device_from_header():
    """Authenticates an Android companion device via `X-Device-Token` header."""
    raw_tok = (request.headers.get('X-Device-Token') or '').strip()
    if not raw_tok:
        auth_h = (request.headers.get('Authorization') or '').strip()
        if auth_h.lower().startswith('bearer '):
            raw_tok = auth_h[7:].strip()
    if not raw_tok:
        return None
    tok_hash = hash_device_api_token(raw_tok)
    return scope_model_query(
        ParentDeviceToken.query.filter(
            ParentDeviceToken.api_token_hash == tok_hash,
            ParentDeviceToken.is_active == True,  # noqa: E712
        ),
        ParentDeviceToken,
        include_branch=False,
    ).first()


def _save_voice_clip(file_storage, tenant_id) -> tuple[str | None, str | None]:
    """Validates and saves an uploaded/recorded audio clip under tenant uploads/voice_clips/."""
    if not file_storage or not file_storage.filename:
        return None, None
    orig_name = os.path.basename(file_storage.filename.strip())
    _, ext = os.path.splitext(orig_name.lower())
    if ext not in _ALLOWED_AUDIO_EXTS:
        return None, 'অডিও ফাইল অবশ্যই MP3, OGG, WAV, M4A অথবা WebM হতে হবে।'

    data = file_storage.read(_MAX_AUDIO_BYTES + 1)
    if not data:
        return None, 'খালি অডিও ফাইল আপলোড করা যাবে না।'
    if len(data) > _MAX_AUDIO_BYTES:
        return None, 'অডিও ক্লিপের সাইজ সর্বোচ্চ ২ এমবি (2 MB) হতে পারবে।'

    uploads_dir = get_uploads_dir()
    clips_dir = os.path.join(uploads_dir, 'voice_clips')
    os.makedirs(clips_dir, exist_ok=True)
    tp = f"t{tenant_id}_" if tenant_id else ''
    fname = f"{tp}{uuid.uuid4().hex[:14]}{ext}"
    full_path = os.path.join(clips_dir, fname)
    with open(full_path, 'wb') as f:
        f.write(data)
    return f"uploads/voice_clips/{fname}", None


# =====================================================================
# 1. GUARDIAN / DEVICE PUSH APIs
# =====================================================================
@voice_alerts_bp.route('/api/push/vapid-public-key', methods=['GET'])
def vapid_public_key():
    active, reason = is_voice_push_active_for_tenant()
    if not active:
        return jsonify({'enabled': False, 'public_key': None, 'reason': reason}), 200
    keys = ensure_vapid_keys()
    return jsonify({'enabled': True, 'public_key': keys['public_key']}), 200


@voice_alerts_bp.route('/api/push/subscribe', methods=['POST'])
def subscribe_web_push():
    active, reason = is_voice_push_active_for_tenant()
    if not active:
        return jsonify({'ok': False, 'error': reason}), 403

    data = request.get_json(silent=True) or {}
    sub = data.get('subscription') if isinstance(data.get('subscription'), dict) else data
    endpoint = (sub.get('endpoint') or '').strip()
    keys_obj = sub.get('keys') if isinstance(sub.get('keys'), dict) else {}
    p256dh = (keys_obj.get('p256dh') or sub.get('p256dh') or '').strip()
    auth_key = (keys_obj.get('auth') or sub.get('auth') or '').strip()
    mode = (data.get('mode') or '').strip().lower()
    device_label = (data.get('device_label') or (request.user_agent.string[:90] if request.user_agent else 'Browser')).strip()[:120]

    parsed = urlparse(endpoint)
    is_local = parsed.hostname in ('localhost', '127.0.0.1')
    if not endpoint or (parsed.scheme != 'https' and not (parsed.scheme == 'http' and is_local)) or not parsed.netloc:
        return jsonify({'ok': False, 'error': 'Invalid push subscription endpoint'}), 400
    if not p256dh or not auth_key or len(p256dh) < 30 or len(auth_key) < 12:
        return jsonify({'ok': False, 'error': 'Missing push encryption keys (p256dh/auth)'}), 400

    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    student = _resolve_session_guardian_student()

    is_staff_test = (
        mode == 'admin_test'
        and current_user.is_authenticated
        and getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher')
    )
    if not student and not is_staff_test:
        return jsonify({'ok': False, 'error': 'Authentication required (open Parent Portal first)'}), 401

    g_phone = None
    st_id = None
    if student and not is_staff_test:
        st_id = student.id
        g_phone = normalize_bd_phone(student.guardian_phone or student.phone) or None
        if student.branch_id is not None:
            bid = student.branch_id
    else:
        device_label = f"AdminTest:{current_user.username}"[:120]

    existing = scope_model_query(
        ParentDeviceToken.query.filter(
            ParentDeviceToken.platform == 'web_push',
            ParentDeviceToken.token_or_endpoint == endpoint,
        ),
        ParentDeviceToken,
        include_branch=False,
    ).first()

    now_utc = datetime.utcnow()
    if existing:
        existing.student_id = st_id
        existing.guardian_phone = g_phone
        existing.p256dh = p256dh[:200]
        existing.auth_key = auth_key[:100]
        existing.device_label = device_label
        existing.is_active = True
        existing.fail_count = 0
        existing.last_seen_at = now_utc
        dev = existing
    else:
        dev = ParentDeviceToken(
            tenant_id=tid,
            branch_id=bid,
            student_id=st_id,
            guardian_phone=g_phone,
            platform='web_push',
            token_or_endpoint=endpoint,
            p256dh=p256dh[:200],
            auth_key=auth_key[:100],
            device_label=device_label,
            is_active=True,
            fail_count=0,
            last_seen_at=now_utc,
        )
        db.session.add(dev)

    db.session.commit()
    return jsonify({'ok': True, 'device_id': dev.id, 'platform': 'web_push'}), 200


@voice_alerts_bp.route('/api/push/unsubscribe', methods=['POST'])
def unsubscribe_web_push():
    data = request.get_json(silent=True) or {}
    endpoint = (data.get('endpoint') or '').strip()
    if not endpoint:
        return jsonify({'ok': False, 'error': 'Missing endpoint'}), 400

    student = _resolve_session_guardian_student()
    is_staff = current_user.is_authenticated and getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher')
    if not student and not is_staff:
        return jsonify({'ok': False, 'error': 'Unauthorized'}), 401

    q = scope_model_query(
        ParentDeviceToken.query.filter(
            ParentDeviceToken.platform == 'web_push',
            ParentDeviceToken.token_or_endpoint == endpoint,
        ),
        ParentDeviceToken,
        include_branch=False,
    )
    if student and not is_staff:
        q = q.filter(ParentDeviceToken.student_id == student.id)
    updated = q.update({ParentDeviceToken.is_active: False}, synchronize_session=False)
    db.session.commit()
    return jsonify({'ok': True, 'deactivated': int(updated or 0)}), 200


@voice_alerts_bp.route('/api/push/register-android', methods=['POST'])
def register_android():
    """Registers an Android Parent App FCM token after verifying student_uid + guardian phone."""
    active, reason = is_voice_push_active_for_tenant()
    if not active:
        return jsonify({'ok': False, 'error': reason}), 403

    data = request.get_json(silent=True) or request.form or {}
    student_uid = (data.get('student_uid') or '').strip()
    phone = normalize_bd_phone(data.get('phone') or data.get('guardian_phone') or '')
    fcm_token = (data.get('fcm_token') or '').strip()
    device_label = (data.get('device_label') or 'Android Parent App').strip()[:120]

    if not student_uid or not fcm_token or len(fcm_token) < 20:
        return jsonify({'ok': False, 'error': 'Valid student_uid and fcm_token are required'}), 400
    if not phone or len(phone) < 10:
        return jsonify({'ok': False, 'error': 'Registered guardian phone number is required'}), 400

    from app.reports import find_student_by_roll_or_uid
    student = find_student_by_roll_or_uid(None, student_uid)
    if student:
        student = scope_model_query(
            Student.query.filter(Student.id == student.id),
            Student,
            include_branch=False,
        ).first()
    if not student:
        return jsonify({'ok': False, 'error': 'Student not found in this institution'}), 404

    reg_phones = {
        normalize_bd_phone(p)
        for p in (student.guardian_phone, student.phone)
        if normalize_bd_phone(p)
    }
    if not reg_phones or phone not in reg_phones:
        return jsonify({'ok': False, 'error': 'Phone number did not match registered guardian phone'}), 403

    tid = student.tenant_id if student.tenant_id is not None else getattr(g, 'current_tenant_id', None)
    bid = student.branch_id if student.branch_id is not None else getattr(g, 'current_branch_id', None)
    raw_api_token, tok_hash = generate_device_api_token()
    now_utc = datetime.utcnow()

    existing = scope_model_query(
        ParentDeviceToken.query.filter(
            ParentDeviceToken.platform == 'android_fcm',
            ParentDeviceToken.token_or_endpoint == fcm_token,
        ),
        ParentDeviceToken,
        include_branch=False,
    ).first()

    if existing:
        existing.student_id = student.id
        existing.guardian_phone = phone
        existing.device_label = device_label
        existing.api_token_hash = tok_hash
        existing.is_active = True
        existing.fail_count = 0
        existing.last_seen_at = now_utc
        dev = existing
    else:
        dev = ParentDeviceToken(
            tenant_id=tid,
            branch_id=bid,
            student_id=student.id,
            guardian_phone=phone,
            platform='android_fcm',
            token_or_endpoint=fcm_token,
            device_label=device_label,
            api_token_hash=tok_hash,
            is_active=True,
            fail_count=0,
            last_seen_at=now_utc,
        )
        db.session.add(dev)

    db.session.commit()
    setting = get_tenant_setting(tid)
    school_name = resolve_sender_name_bn(setting)
    base_url = request.host_url.rstrip('/')
    logo_url = f"{base_url}/static/{setting.school_logo}" if (setting and setting.school_logo) else f"{base_url}/pwa-icon/192.png"

    return jsonify({
        'ok': True,
        'device_id': dev.id,
        'api_token': raw_api_token,
        'student_id': student.id,
        'student_uid': student.student_uid,
        'student_name': student.name_bn or student.name_en,
        'school_name': school_name,
        'logo_url': logo_url,
        'portal_url': f"{base_url}/portal/parent",
    }), 200


def _can_access_alert(alert: VoiceAlertLog) -> bool:
    if current_user.is_authenticated and getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher'):
        return True
    dev = _resolve_device_from_header()
    if dev:
        if alert.student_id is None:
            return True
        if dev.student_id and dev.student_id == alert.student_id:
            return True
        if dev.guardian_phone and alert.guardian_phone and normalize_bd_phone(dev.guardian_phone) == normalize_bd_phone(alert.guardian_phone):
            return True
        return False

    st = _resolve_session_guardian_student()
    if st:
        if alert.student_id is None:
            return True
        if st.id == alert.student_id:
            return True
        st_phones = {normalize_bd_phone(p) for p in (st.guardian_phone, st.phone) if normalize_bd_phone(p)}
        if alert.guardian_phone and normalize_bd_phone(alert.guardian_phone) in st_phones:
            return True
    return False


@voice_alerts_bp.route('/api/push/ack', methods=['POST'])
def ack_alert():
    data = request.get_json(silent=True) or request.form or {}
    alert_id = _safe_int(data.get('alert_id'))
    new_status = (data.get('status') or 'answered').strip().lower()
    if new_status not in ('answered', 'missed'):
        new_status = 'answered'
    if not alert_id:
        return jsonify({'ok': False, 'error': 'alert_id required'}), 400

    alert = scope_model_query(
        VoiceAlertLog.query.filter(VoiceAlertLog.id == alert_id),
        VoiceAlertLog,
        include_branch=False,
    ).first()
    if not alert:
        return jsonify({'ok': False, 'error': 'Alert not found'}), 404
    if not _can_access_alert(alert):
        return jsonify({'ok': False, 'error': 'Unauthorized'}), 403

    if new_status == 'answered':
        alert.status = 'answered'
        alert.answered_at = datetime.utcnow()
    elif alert.status != 'answered':
        alert.status = 'missed'

    db.session.commit()
    return jsonify({'ok': True, 'alert_id': alert.id, 'status': alert.status}), 200


@voice_alerts_bp.route('/api/push/alert/<int:alert_id>', methods=['GET'])
def get_alert_detail(alert_id):
    alert = scope_model_query(
        VoiceAlertLog.query.filter(VoiceAlertLog.id == alert_id),
        VoiceAlertLog,
        include_branch=False,
    ).first()
    if not alert:
        return jsonify({'ok': False, 'error': 'Alert not found'}), 404
    if not _can_access_alert(alert):
        return jsonify({'ok': False, 'error': 'Unauthorized'}), 403

    setting = get_tenant_setting()
    school_name = resolve_sender_name_bn(setting)
    st = alert.student
    audio_url = f"/static/{alert.audio_clip_path}" if alert.audio_clip_path else ''
    return jsonify({
        'ok': True,
        'alert_id': alert.id,
        'event_type': alert.event_type,
        'title_bn': alert.title_bn,
        'voice_text_bn': alert.voice_text_bn,
        'audio_url': audio_url,
        'school_name': school_name,
        'student_name': (st.name_bn or st.name_en) if st else '',
        'status': alert.status,
        'sent_at': alert.sent_at.strftime('%Y-%m-%d %H:%M') if alert.sent_at else '',
    }), 200


# =====================================================================
# 2. ADMIN / STAFF VOICE & PUSH COMMAND CENTER
# =====================================================================
@voice_alerts_bp.route('/admin/voice-alerts', methods=['GET'])
@login_required
@staff_required
@module_required('voice_push_alerts')
def admin_voice_alerts():
    setting = get_tenant_setting()
    active_sess = get_active_session_year(setting=setting)
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()

    status_filter = (request.args.get('status') or '').strip().lower()
    event_filter = (request.args.get('event_type') or '').strip().lower()

    dev_q = scope_model_query(ParentDeviceToken.query, ParentDeviceToken, include_branch=False).filter(
        ParentDeviceToken.is_active == True  # noqa: E712
    )
    active_devices = dev_q.options(joinedload(ParentDeviceToken.student)).order_by(ParentDeviceToken.id.desc()).limit(100).all()
    android_count = dev_q.filter(ParentDeviceToken.platform == 'android_fcm').count()
    web_count = dev_q.filter(ParentDeviceToken.platform == 'web_push').count()

    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    log_base = scope_model_query(VoiceAlertLog.query, VoiceAlertLog, include_branch=False)
    sent_today = log_base.filter(
        VoiceAlertLog.created_at >= today_start,
        VoiceAlertLog.status.in_(['sent', 'answered', 'missed']),
    ).count()
    answered_total = log_base.filter(VoiceAlertLog.status == 'answered').count()
    failed_total = log_base.filter(VoiceAlertLog.status == 'failed').count()

    log_q = log_base.options(joinedload(VoiceAlertLog.student))
    if status_filter in ('sent', 'answered', 'missed', 'failed', 'no_device', 'queued'):
        log_q = log_q.filter(VoiceAlertLog.status == status_filter)
    if event_filter in EVENT_TITLES_BN:
        log_q = log_q.filter(VoiceAlertLog.event_type == event_filter)
    logs = log_q.order_by(VoiceAlertLog.id.desc()).limit(100).all()

    fcm_ready, fcm_project_id = is_fcm_configured()
    vapid_keys = ensure_vapid_keys()
    ps = PlatformSetting.query.order_by(PlatformSetting.id.asc()).first()

    return render_template(
        'voice_alerts/dashboard.html',
        setting=setting,
        active_sess=active_sess,
        classes=classes,
        active_devices=active_devices,
        android_count=android_count,
        web_count=web_count,
        sent_today=sent_today,
        answered_total=answered_total,
        failed_total=failed_total,
        logs=logs,
        status_filter=status_filter,
        event_filter=event_filter,
        event_titles=EVENT_TITLES_BN,
        fcm_ready=fcm_ready,
        fcm_project_id=fcm_project_id,
        vapid_public_key=vapid_keys['public_key'],
        school_sender_bn=resolve_sender_name_bn(setting),
        android_apk_url=(ps.android_apk_url if ps else None),
        today_str=datetime.now().strftime('%Y-%m-%d'),
    )


@voice_alerts_bp.route('/admin/voice-alerts/send', methods=['POST'])
@login_required
@staff_required
@module_required('voice_push_alerts')
def send_voice_alerts():
    setting = get_tenant_setting()
    active_sess = get_active_session_year(setting=setting)
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    school_name = resolve_sender_name_bn(setting)

    target_scope = (request.form.get('target_scope') or 'class').strip().lower()
    event_type = (request.form.get('event_type') or 'notice').strip().lower()
    if event_type not in EVENT_TITLES_BN:
        event_type = 'custom'
    class_id = _safe_int(request.form.get('class_id'))
    student_query = (request.form.get('student_query') or '').strip()
    custom_title = (request.form.get('title_bn') or '').strip()[:200]
    custom_text = (request.form.get('voice_text_bn') or '').strip()
    date_str = (request.form.get('event_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:20]
    reason_str = (request.form.get('reason') or '').strip()[:150]
    notice_title = (request.form.get('notice_title') or '').strip()[:180]
    test_device_id = _safe_int(request.form.get('test_device_id'))

    audio_clip_path = None
    voice_file = request.files.get('voice_clip')
    if voice_file and voice_file.filename:
        audio_clip_path, audio_err = _save_voice_clip(voice_file, tid)
        if audio_err:
            flash(f'❌ {audio_err}', 'danger')
            return redirect(url_for('voice_alerts.admin_voice_alerts'))

    items = []
    if target_scope == 'my_browser_test':
        if test_device_id:
            dev_ids = [test_device_id]
        else:
            test_dev = scope_model_query(
                ParentDeviceToken.query.filter(
                    ParentDeviceToken.is_active == True,  # noqa: E712
                    ParentDeviceToken.platform == 'web_push',
                    ParentDeviceToken.device_label == f"AdminTest:{current_user.username}"[:120],
                ),
                ParentDeviceToken,
                include_branch=False,
            ).order_by(ParentDeviceToken.id.desc()).first()
            dev_ids = [test_dev.id] if test_dev else []
        if not dev_ids:
            flash('⚠️ আগে "আমার ব্রাউজারে টেস্ট চালু করুন" বাটনে ক্লিক করে ব্রাউজার পারমিশন দিন।', 'warning')
            return redirect(url_for('voice_alerts.admin_voice_alerts'))
        t_bn, txt_bn = build_bangla_voice_script(
            event_type,
            school_name,
            'নমুনা শিক্ষার্থী',
            date_str=date_str,
            amount=1500,
            reason=reason_str or 'সরকারি ছুটি',
            notice_title=notice_title or 'অভিভাবক সমাবেশ',
            custom_text=custom_text,
        )
        items.append({
            'student': None,
            'event_type': event_type,
            'title_bn': custom_title or t_bn,
            'voice_text_bn': txt_bn,
            'audio_clip_path': audio_clip_path,
            'target_device_ids': dev_ids,
        })
    elif target_scope == 'single_student':
        from app.reports import find_student_by_roll_or_uid
        st = find_student_by_roll_or_uid(class_id, student_query, session_year=active_sess)
        if not st:
            st = find_student_by_roll_or_uid(class_id, student_query)
        if not st:
            flash('❌ শিক্ষার্থী পাওয়া যায়নি! সঠিক Student ID বা Class + Roll দিন।', 'danger')
            return redirect(url_for('voice_alerts.admin_voice_alerts'))
        due_amt = calculate_student_due_summary(st)['total_due'] if event_type == 'due' else ''
        t_bn, txt_bn = build_bangla_voice_script(
            event_type,
            school_name,
            st.name_bn or st.name_en,
            date_str=date_str,
            amount=due_amt,
            reason=reason_str,
            notice_title=notice_title,
            custom_text=custom_text,
        )
        items.append({
            'student': st,
            'event_type': event_type,
            'title_bn': custom_title or t_bn,
            'voice_text_bn': txt_bn,
            'audio_clip_path': audio_clip_path,
        })
    elif target_scope == 'absent_today':
        att_q = scope_model_query(Attendance.query, Attendance).filter(
            Attendance.date == date_str,
            Attendance.status == 'Absent',
        )
        if class_id:
            att_q = att_q.filter(Attendance.class_id == class_id)
        sids = [r.student_id for r in att_q.all()]
        students = Student.query.filter(Student.id.in_(sids)).all() if sids else []
        for st in students:
            t_bn, txt_bn = build_bangla_voice_script(
                'attendance_absent' if event_type == 'attendance_absent' else event_type,
                school_name,
                st.name_bn or st.name_en,
                date_str=date_str,
                custom_text=custom_text,
            )
            items.append({
                'student': st,
                'event_type': event_type,
                'title_bn': custom_title or t_bn,
                'voice_text_bn': txt_bn,
                'audio_clip_path': audio_clip_path,
            })
    elif target_scope == 'fee_due':
        st_q = scope_model_query(Student.query, Student).filter(
            (Student.status == 'Active') | (Student.status.is_(None)),
            Student.session_year == str(active_sess),
        )
        if class_id:
            st_q = st_q.filter(Student.class_id == class_id)
        for st in st_q.order_by(Student.id.asc()).limit(250).all():
            due_info = calculate_student_due_summary(st)
            if due_info['total_due'] <= 0:
                continue
            t_bn, txt_bn = build_bangla_voice_script(
                'due',
                school_name,
                st.name_bn or st.name_en,
                amount=due_info['total_due'],
                date_str=date_str,
                custom_text=custom_text,
            )
            items.append({
                'student': st,
                'event_type': 'due',
                'title_bn': custom_title or t_bn,
                'voice_text_bn': txt_bn,
                'audio_clip_path': audio_clip_path,
            })
    else:
        # 'class' or 'all_active'
        st_q = scope_model_query(Student.query, Student).filter(
            (Student.status == 'Active') | (Student.status.is_(None)),
            Student.session_year == str(active_sess),
        )
        if target_scope == 'class':
            if not class_id:
                flash('⚠️ অনুগ্রহ করে একটি ক্লাস নির্বাচন করুন।', 'warning')
                return redirect(url_for('voice_alerts.admin_voice_alerts'))
            get_scoped_or_404(ClassLevel, class_id)
            st_q = st_q.filter(Student.class_id == class_id)
        students = st_q.order_by(Student.class_id.asc(), Student.id.asc()).limit(300).all()
        for st in students:
            t_bn, txt_bn = build_bangla_voice_script(
                event_type,
                school_name,
                st.name_bn or st.name_en,
                date_str=date_str,
                reason=reason_str,
                notice_title=notice_title,
                custom_text=custom_text,
            )
            items.append({
                'student': st,
                'event_type': event_type,
                'title_bn': custom_title or t_bn,
                'voice_text_bn': txt_bn,
                'audio_clip_path': audio_clip_path,
            })

    if not items:
        flash('ℹ️ নির্বাচিত ফিল্টারে কোনো উপযুক্ত শিক্ষার্থী পাওয়া যায়নি।', 'info')
        return redirect(url_for('voice_alerts.admin_voice_alerts'))

    res = dispatch_voice_alerts(
        items,
        base_url=request.host_url.rstrip('/'),
        setting=setting,
        tenant_id=tid,
        branch_id=bid,
        bypass_dedup=True,
    )
    if res.get('disabled'):
        flash(f"⚠️ ভয়েস ও পুশ অ্যালার্ট বন্ধ আছে: {res.get('reason', '')}", 'warning')
    else:
        log_activity(
            'VOICE_PUSH_BLAST',
            'VoiceAlertLog',
            f"{target_scope}:{event_type}",
            f"Sent={res['sent']}, NoDevice={res['no_device']}, Failed={res['failed']}, Audio={bool(audio_clip_path)}",
        )
        flash(
            f"📞 ভয়েস/পুশ অ্যালার্ট প্রসেস সম্পন্ন! সফলভাবে পাঠানো: {res['sent']} | "
            f"রেজিস্টার্ড ডিভাইস নেই: {res['no_device']} | ব্যর্থ: {res['failed']}",
            'success' if res['sent'] > 0 else 'info',
        )
    return redirect(url_for('voice_alerts.admin_voice_alerts'))


@voice_alerts_bp.route('/admin/voice-alerts/<int:log_id>/retry', methods=['POST'])
@login_required
@staff_required
@module_required('voice_push_alerts')
def retry_voice_alert(log_id):
    old = get_scoped_or_404(VoiceAlertLog, log_id, include_branch=False)
    res = dispatch_voice_alerts(
        [{
            'student': old.student,
            'guardian_phone': old.guardian_phone,
            'event_type': old.event_type,
            'title_bn': old.title_bn,
            'voice_text_bn': old.voice_text_bn,
            'audio_clip_path': old.audio_clip_path,
        }],
        base_url=request.host_url.rstrip('/'),
        bypass_dedup=True,
    )
    flash(
        f"🔄 পুনরায় পাঠানো হয়েছে (সফল: {res['sent']}, ডিভাইস নেই: {res['no_device']}, ব্যর্থ: {res['failed']})।",
        'success' if res['sent'] > 0 else 'warning',
    )
    return redirect(url_for('voice_alerts.admin_voice_alerts'))


@voice_alerts_bp.route('/admin/voice-alerts/device/<int:dev_id>/delete', methods=['POST'])
@login_required
@staff_required
@module_required('voice_push_alerts')
def delete_device(dev_id):
    dev = get_scoped_or_404(ParentDeviceToken, dev_id, include_branch=False)
    db.session.delete(dev)
    db.session.commit()
    flash('🗑️ রেজিস্টার্ড ডিভাইসটি মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('voice_alerts.admin_voice_alerts'))
