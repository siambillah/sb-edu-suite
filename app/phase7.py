"""
Phase 7 Blueprint — All 6 Production & Academic Expansion Pillars:
  7.1 Automated Guardian Alerts (Absent SMS/WhatsApp, Fee Due Reminders, Result Blast, Delivery History & Retry)
  7.2 Madrasa & Residential Modules (Hifz/Nazera Daily Progress Tracker + Hostel/Boarding & Meal Ledger)
  7.3 Reusable Question Bank (Set A / Set B Shuffled Generator) + Exam Hall Invigilator Duty Roster & Signature Sheet
  7.4 Tenant Self-Service Billing Portal + SuperAdmin 1-Click Automated Maintenance Runner
  7.5 Offline TOTP 2FA (RFC 6238), Active Session Manager, Comparative Academic Analytics & Audit Log Excel/CSV Export
  7.6 Student Leave Applications (Parent -> Teacher/Admin) + Bulk Excel Smart Dry-Run Validator
"""

import csv
from datetime import datetime
import io
import json
import math
import random
import secrets
from urllib.parse import quote

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required, login_user

from app import db
from app.models import (
    Attendance,
    AuditLog,
    ClassLevel,
    Exam,
    ExamHallDuty,
    FeePayment,
    HifzProgress,
    HostelAllocation,
    HostelMealExpense,
    HostelRoom,
    Mark,
    NotificationLog,
    QuestionBankItem,
    QuestionPaper,
    SchoolTenant,
    Section,
    Student,
    StudentLeaveRequest,
    Subject,
    TenantInvoice,
    User,
    UserSession,
    calculate_student_due_summary,
    log_activity,
)
from app.services.accounting_service import create_credit_voucher_for_fee
from app.services.auth_service import (
    accountant_or_admin_required,
    admin_required,
    staff_required,
    superadmin_required,
)
from app.services.excel_handler import col_dict_to_list, generate_xlsx_bytes, read_xlsx_sheets
from app.services.i18n import translate as _
from app.services.notification_service import send_sms
from app.services.password_service import compute_password_fingerprint
from app.services.qr_generator import generate_qr_svg
from app.services.result_engine import calculate_single_term_result, grade_from_gpa
from app.services.scheduler_service import run_daily_maintenance_jobs
from app.services.share_service import normalize_bd_phone
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)
from app.services.totp_service import (
    build_otpauth_uri,
    generate_totp_secret,
    verify_totp_code,
)

phase7_bp = Blueprint('phase7', __name__)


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


def _safe_float(value, default=0.0):
    try:
        if value is None or str(value).strip() == '':
            return default
        parsed = float(value)
        if not math.isfinite(parsed):
            return default
        return parsed
    except (ValueError, TypeError, OverflowError):
        return default


def _wa_url(phone: str | None, text: str) -> str:
    norm = normalize_bd_phone(phone or '')
    if not norm:
        return ''
    return f"https://wa.me/{norm}?text={quote(text)}"


def _resolve_write_branch_id():
    bid = getattr(g, 'current_branch_id', None)
    if bid is not None:
        return bid
    avail = getattr(g, 'available_branches', None) or []
    return avail[0].id if avail else None


def _compute_term_class_results(class_id: int, exam_id: int):
    """Bounded-query helper computing class term results (grand_total, gpa, grade, status) for alerts & analytics."""
    students = (
        scope_model_query(Student.query, Student)
        .filter(Student.class_id == class_id, (Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.roll_number.asc())
        .all()
    )
    subjects = Subject.query.filter_by(class_id=class_id).order_by(Subject.id.asc()).all()
    if not students or not subjects:
        return [], subjects, {}

    sids = [s.id for s in students]
    sub_ids = [sub.id for sub in subjects]
    marks = Mark.query.filter(
        Mark.exam_id == exam_id,
        Mark.student_id.in_(sids),
        Mark.subject_id.in_(sub_ids),
    ).all()
    mark_map = {(m.student_id, m.subject_id): m for m in marks}

    rows = []
    for st in students:
        grand_total = 0.0
        gpa_sum = 0.0
        counted = 0
        any_fail = False
        has_any_mark = False
        for sub in subjects:
            mk = mark_map.get((st.id, sub.id))
            if not mk or (mk.semester_mark is None and mk.monthly_mark is None):
                continue
            has_any_mark = True
            has_mon = bool(getattr(sub, 'has_monthly_exam', True))
            res = calculate_single_term_result(
                mk.semester_mark or 0,
                mk.monthly_mark or 0,
                full_marks=sub.full_marks or 100,
                has_monthly=has_mon,
            )
            grand_total += float(res['total_obtained'])
            gpa_sum += float(res['gpa_point'])
            counted += 1
            if res['is_fail']:
                any_fail = True
        if not has_any_mark:
            continue
        avg_gpa = 0.0 if any_fail else (round(gpa_sum / counted, 2) if counted else 0.0)
        rows.append({
            'student': st,
            'grand_total': round(grand_total, 2),
            'gpa': avg_gpa,
            'grade': 'F' if any_fail else grade_from_gpa(avg_gpa),
            'status': 'Failed' if any_fail else 'Passed',
        })
    return rows, subjects, mark_map


# =========================================================
# 7.1 AUTOMATED GUARDIAN ALERTS HUB (ABSENT, FEE DUE, RESULTS, RETRY)
# =========================================================
@phase7_bp.route('/alerts', methods=['GET'])
@login_required
@staff_required
def guardian_alerts():
    today_str = (request.args.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    class_id = _safe_int(request.args.get('class_id'))
    status_filter = (request.args.get('status') or '').strip().lower()

    setting = get_tenant_setting()
    school_name = (setting.school_name if setting and setting.school_name else 'SB EduSuite').strip()

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.desc()).all()

    # 1. Absent students on selected date
    att_q = scope_model_query(Attendance.query, Attendance).filter(
        Attendance.date == today_str,
        Attendance.status == 'Absent',
    )
    if class_id:
        att_q = att_q.filter(Attendance.class_id == class_id)
    absent_recs = att_q.all()
    absent_student_ids = [r.student_id for r in absent_recs]
    absent_students = (
        Student.query.filter(Student.id.in_(absent_student_ids)).order_by(Student.roll_number.asc()).all()
        if absent_student_ids else []
    )
    absent_cards = []
    for st in absent_students:
        phone = (st.guardian_phone or st.phone or '').strip()
        msg = (
            f"Assalamu Alaikum, {st.name_en} (Roll {st.roll_number}) was ABSENT today ({today_str}) "
            f"at {school_name}. Please contact school office if needed."
        )
        absent_cards.append({
            'student': st,
            'phone': phone,
            'message': msg,
            'wa_link': _wa_url(phone, msg),
        })

    # 2. Students with Fee Dues (capped to 100 for fast UI)
    st_q = scope_model_query(Student.query, Student).filter((Student.status == 'Active') | (Student.status.is_(None)))
    if class_id:
        st_q = st_q.filter(Student.class_id == class_id)
    candidate_students = st_q.order_by(Student.id.asc()).limit(100).all()
    due_cards = []
    for st in candidate_students:
        due_info = calculate_student_due_summary(st)
        if due_info['total_due'] > 0:
            phone = (st.guardian_phone or st.phone or '').strip()
            msg = (
                f"Assalamu Alaikum, {st.name_en} (ID: {st.student_uid or st.roll_number}) has a pending fee due of "
                f"BDT {due_info['total_due']:.0f} at {school_name}. Pay online via {request.host_url.rstrip('/')}/pay"
            )
            due_cards.append({
                'student': st,
                'due': due_info['total_due'],
                'unpaid_months': due_info['unpaid_months'],
                'phone': phone,
                'message': msg,
                'wa_link': _wa_url(phone, msg),
            })

    # 3. Delivery History (NotificationLog)
    log_q = scope_model_query(NotificationLog.query, NotificationLog, include_branch=False)
    if status_filter in ('sent', 'logged', 'failed', 'disabled'):
        log_q = log_q.filter(NotificationLog.status == status_filter)
    logs = log_q.order_by(NotificationLog.id.desc()).limit(100).all()

    return render_template(
        'phase7/guardian_alerts.html',
        today_str=today_str,
        classes=classes,
        exams=exams,
        selected_class_id=class_id,
        status_filter=status_filter,
        absent_cards=absent_cards,
        due_cards=due_cards,
        logs=logs,
    )


@phase7_bp.route('/alerts/send-absent', methods=['POST'])
@login_required
@staff_required
def send_absent_alerts():
    target_date = (request.form.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    class_id = _safe_int(request.form.get('class_id'))
    setting = get_tenant_setting()
    school_name = (setting.school_name if setting and setting.school_name else 'SB EduSuite').strip()

    att_q = scope_model_query(Attendance.query, Attendance).filter(
        Attendance.date == target_date,
        Attendance.status == 'Absent',
    )
    if class_id:
        att_q = att_q.filter(Attendance.class_id == class_id)
    student_ids = [r.student_id for r in att_q.all()]
    students = Student.query.filter(Student.id.in_(student_ids)).all() if student_ids else []

    queued = 0
    for st in students:
        phone = (st.guardian_phone or st.phone or '').strip()
        if not phone:
            continue
        msg = (
            f"Assalamu Alaikum, {st.name_en} (Roll {st.roll_number}) was ABSENT on {target_date} "
            f"at {school_name}."
        )
        send_sms(phone, msg, setting=setting)
        queued += 1

    log_activity('BULK_ABSENT_ALERTS', 'Attendance', target_date, f'Dispatched {queued} absent alerts')
    flash(f'✅ {queued} জন অনুপস্থিত শিক্ষার্থীর অভিভাবককে অ্যালার্ট পাঠানো/লগ করা হয়েছে।', 'success')
    return redirect(url_for('phase7.guardian_alerts', date=target_date, class_id=class_id or ''))


@phase7_bp.route('/alerts/send-fee-due', methods=['POST'])
@login_required
@accountant_or_admin_required
def send_fee_due_alerts():
    class_id = _safe_int(request.form.get('class_id'))
    setting = get_tenant_setting()
    school_name = (setting.school_name if setting and setting.school_name else 'SB EduSuite').strip()

    st_q = scope_model_query(Student.query, Student).filter((Student.status == 'Active') | (Student.status.is_(None)))
    if class_id:
        st_q = st_q.filter(Student.class_id == class_id)
    queued = 0
    for st in st_q.all():
        due_info = calculate_student_due_summary(st)
        if due_info['total_due'] <= 0:
            continue
        phone = (st.guardian_phone or st.phone or '').strip()
        if not phone:
            continue
        msg = (
            f"Assalamu Alaikum, Fee Due Reminder for {st.name_en} (ID: {st.student_uid or st.roll_number}): "
            f"BDT {due_info['total_due']:.0f} at {school_name}. Pay online: {request.host_url.rstrip('/')}/pay"
        )
        send_sms(phone, msg, setting=setting)
        queued += 1

    log_activity('BULK_FEE_DUE_ALERTS', 'FeePayment', str(class_id or 'all'), f'Dispatched {queued} fee due reminders')
    flash(f'✅ {queued} জন শিক্ষার্থীর বকেয়া ফি রিমাইন্ডার পাঠানো/লগ করা হয়েছে।', 'success')
    return redirect(url_for('phase7.guardian_alerts', class_id=class_id or ''))


@phase7_bp.route('/alerts/send-results', methods=['POST'])
@login_required
@admin_required
def send_result_blast():
    class_id = _safe_int(request.form.get('class_id'))
    exam_id = _safe_int(request.form.get('exam_id'))
    if not class_id or not exam_id:
        flash('⚠️ অনুগ্রহ করে শ্রেণি এবং পরীক্ষা নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase7.guardian_alerts'))

    cls = get_scoped_or_404(ClassLevel, class_id)
    ex = get_scoped_or_404(Exam, exam_id)
    setting = get_tenant_setting()
    school_name = (setting.school_name if setting and setting.school_name else 'SB EduSuite').strip()

    results, _, _ = _compute_term_class_results(cls.id, ex.id)
    queued = 0
    for row in results:
        st = row.get('student')
        if not st:
            continue
        phone = (st.guardian_phone or st.phone or '').strip()
        if not phone:
            continue
        msg = (
            f"{school_name} — {ex.name} Result: {st.name_en} (Roll {st.roll_number}) "
            f"Total: {row.get('grand_total', 0)}, GPA: {row.get('gpa', 0):.2f}, Grade: {row.get('grade', '-')}, "
            f"Status: {row.get('status', '-')}"
        )
        send_sms(phone, msg, setting=setting)
        queued += 1

    log_activity('BULK_RESULT_ALERTS', 'Exam', ex.id, f'Sent {queued} result SMS for class {cls.name}')
    flash(f'✅ {cls.name} ({ex.name})-এর {queued} জন শিক্ষার্থীর রেজাল্ট অ্যালার্ট পাঠানো হয়েছে!', 'success')
    return redirect(url_for('phase7.guardian_alerts', class_id=cls.id))


@phase7_bp.route('/alerts/<int:log_id>/retry', methods=['POST'])
@login_required
@staff_required
def retry_alert(log_id):
    old_log = get_scoped_or_404(NotificationLog, log_id, include_branch=False)
    new_log = send_sms(old_log.recipient, old_log.message)
    log_activity('ALERT_RETRIED', 'NotificationLog', old_log.id, f'Retried -> new log #{new_log.id} ({new_log.status})')
    flash(f'🔄 মেসেজটি পুনরায় পাঠানো হয়েছে (Status: {new_log.status})।', 'info')
    return redirect(url_for('phase7.guardian_alerts'))


# =========================================================
# 7.2A MADRASA HIFZ / NAZERA DAILY PROGRESS TRACKER
# =========================================================
@phase7_bp.route('/hifz', methods=['GET', 'POST'])
@login_required
@staff_required
def hifz_tracker():
    if request.method == 'POST':
        student_id = _safe_int(request.form.get('student_id'))
        date_str = (request.form.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
        if not student_id:
            flash('⚠️ অনুগ্রহ করে শিক্ষার্থী নির্বাচন করুন।', 'warning')
            return redirect(url_for('phase7.hifz_tracker'))
        st = get_scoped_or_404(Student, student_id)
        entry = HifzProgress(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            student_id=st.id,
            date=date_str,
            sabaq_para=(request.form.get('sabaq_para') or '').strip()[:40] or None,
            sabaq_surah=(request.form.get('sabaq_surah') or '').strip()[:100] or None,
            sabaq_pages=max(0.0, _safe_float(request.form.get('sabaq_pages'), 0.0)),
            sabqi_para=(request.form.get('sabqi_para') or '').strip()[:60] or None,
            manzil_para=(request.form.get('manzil_para') or '').strip()[:60] or None,
            quality_rating=(request.form.get('quality_rating') or 'Good').strip()[:30],
            teacher_id=current_user.id,
            remarks=(request.form.get('remarks') or '').strip()[:250] or None,
        )
        db.session.add(entry)
        db.session.commit()
        log_activity('HIFZ_LOGGED', 'HifzProgress', entry.id, f'Hifz progress for {st.name_en} ({date_str})')
        flash('✅ হিফজ / সবক-সাতসবক-আমুখতা এন্ট্রি সংরক্ষিত হয়েছে!', 'success')
        return redirect(url_for('phase7.hifz_tracker', student_id=st.id))

    student_filter = _safe_int(request.args.get('student_id'))
    month_filter = (request.args.get('month') or datetime.now().strftime('%Y-%m')).strip()[:7]

    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.class_id.asc(), Student.roll_number.asc())
        .all()
    )
    q = scope_model_query(HifzProgress.query, HifzProgress)
    if student_filter:
        q = q.filter(HifzProgress.student_id == student_filter)
    if month_filter and len(month_filter) == 7:
        q = q.filter(HifzProgress.date.like(f'{month_filter}-%'))
    entries = q.order_by(HifzProgress.date.desc(), HifzProgress.id.desc()).limit(200).all()

    total_pages = round(sum(float(e.sabaq_pages or 0) for e in entries), 1)
    excellent_cnt = sum(1 for e in entries if (e.quality_rating or '').lower() == 'excellent')

    return render_template(
        'phase7/hifz_tracker.html',
        students=students,
        entries=entries,
        student_filter=student_filter,
        month_filter=month_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        total_pages=total_pages,
        excellent_cnt=excellent_cnt,
    )


@phase7_bp.route('/hifz/<int:entry_id>/delete', methods=['POST'])
@login_required
@staff_required
def delete_hifz_entry(entry_id):
    entry = get_scoped_or_404(HifzProgress, entry_id)
    db.session.delete(entry)
    db.session.commit()
    flash('🗑️ হিফজ রেকর্ড মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase7.hifz_tracker'))


@phase7_bp.route('/hifz/report/<int:student_id>', methods=['GET'])
@login_required
@staff_required
def hifz_report_card(student_id):
    student = get_scoped_or_404(Student, student_id)
    month_filter = (request.args.get('month') or datetime.now().strftime('%Y-%m')).strip()[:7]
    q = scope_model_query(HifzProgress.query, HifzProgress).filter(HifzProgress.student_id == student.id)
    if month_filter and len(month_filter) == 7:
        q = q.filter(HifzProgress.date.like(f'{month_filter}-%'))
    entries = q.order_by(HifzProgress.date.asc(), HifzProgress.id.asc()).all()
    total_pages = round(sum(float(e.sabaq_pages or 0) for e in entries), 1)
    return render_template(
        'phase7/hifz_report.html',
        student=student,
        entries=entries,
        month_filter=month_filter,
        total_pages=total_pages,
    )


# =========================================================
# 7.2B HOSTEL / BOARDING & MEAL LEDGER
# =========================================================
@phase7_bp.route('/hostel', methods=['GET'])
@login_required
@admin_required
def hostel_dashboard():
    month_filter = (request.args.get('month') or datetime.now().strftime('%Y-%m')).strip()[:7]
    rooms = scope_model_query(HostelRoom.query, HostelRoom).order_by(HostelRoom.room_no.asc()).all()
    allocations = (
        scope_model_query(HostelAllocation.query, HostelAllocation)
        .filter(HostelAllocation.status == 'Active')
        .order_by(HostelAllocation.id.desc())
        .all()
    )
    allocated_sids = {a.student_id for a in allocations}
    occ_by_room = {}
    for a in allocations:
        occ_by_room[a.room_id] = occ_by_room.get(a.room_id, 0) + 1

    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.name_en.asc())
        .all()
    )
    meal_q = scope_model_query(HostelMealExpense.query, HostelMealExpense)
    if month_filter and len(month_filter) == 7:
        meal_q = meal_q.filter(HostelMealExpense.date.like(f'{month_filter}-%'))
    meals = meal_q.order_by(HostelMealExpense.date.desc(), HostelMealExpense.id.desc()).all()

    total_meal_cost = round(sum(float(m.amount or 0) for m in meals), 2)
    total_meals = sum(int(m.meal_count or 0) for m in meals)
    cost_per_meal = round(total_meal_cost / total_meals, 2) if total_meals > 0 else 0.0

    return render_template(
        'phase7/hostel.html',
        rooms=rooms,
        allocations=allocations,
        allocated_sids=allocated_sids,
        occ_by_room=occ_by_room,
        students=students,
        meals=meals,
        month_filter=month_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        total_meal_cost=total_meal_cost,
        total_meals=total_meals,
        cost_per_meal=cost_per_meal,
    )


@phase7_bp.route('/hostel/rooms', methods=['POST'])
@login_required
@admin_required
def hostel_add_room():
    room_no = (request.form.get('room_no') or '').strip()[:40]
    if not room_no:
        flash('⚠️ রুম নম্বর দিতে হবে।', 'warning')
        return redirect(url_for('phase7.hostel_dashboard'))
    room = HostelRoom(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        room_no=room_no,
        building_name=(request.form.get('building_name') or '').strip()[:100] or None,
        capacity=max(1, _safe_int(request.form.get('capacity'), 4) or 4),
        monthly_fee=max(0.0, _safe_float(request.form.get('monthly_fee'), 0.0)),
        warden_name=(request.form.get('warden_name') or '').strip()[:100] or None,
        is_active=True,
    )
    db.session.add(room)
    db.session.commit()
    log_activity('HOSTEL_ROOM_CREATED', 'HostelRoom', room.id, f'Added hostel room {room.room_no}')
    flash(f'✅ বোর্ডিং রুম "{room.room_no}" যুক্ত করা হয়েছে।', 'success')
    return redirect(url_for('phase7.hostel_dashboard'))


@phase7_bp.route('/hostel/allocate', methods=['POST'])
@login_required
@admin_required
def hostel_allocate():
    student_id = _safe_int(request.form.get('student_id'))
    room_id = _safe_int(request.form.get('room_id'))
    if not student_id or not room_id:
        flash('⚠️ শিক্ষার্থী এবং রুম নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase7.hostel_dashboard'))
    st = get_scoped_or_404(Student, student_id)
    room = get_scoped_or_404(HostelRoom, room_id)

    active_in_room = HostelAllocation.query.filter_by(room_id=room.id, status='Active').count()
    if active_in_room >= (room.capacity or 1):
        flash(f'❌ রুম "{room.room_no}"-এ খালি সিট নেই ({active_in_room}/{room.capacity})।', 'danger')
        return redirect(url_for('phase7.hostel_dashboard'))

    fee_val = _safe_float(request.form.get('monthly_fee'), room.monthly_fee or 0.0)
    alloc = HostelAllocation(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        student_id=st.id,
        room_id=room.id,
        seat_no=(request.form.get('seat_no') or '').strip()[:20] or None,
        join_date=(request.form.get('join_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15],
        monthly_fee=max(0.0, fee_val),
        status='Active',
    )
    db.session.add(alloc)
    db.session.commit()
    log_activity('HOSTEL_ALLOCATED', 'HostelAllocation', alloc.id, f'Allocated {st.name_en} to room {room.room_no}')
    flash(f'✅ {st.name_en}-কে রুম "{room.room_no}"-এ বরাদ্দ করা হয়েছে।', 'success')
    return redirect(url_for('phase7.hostel_dashboard'))


@phase7_bp.route('/hostel/allocations/<int:alloc_id>/vacate', methods=['POST'])
@login_required
@admin_required
def hostel_vacate(alloc_id):
    alloc = get_scoped_or_404(HostelAllocation, alloc_id)
    alloc.status = 'Vacated'
    db.session.commit()
    flash('ℹ️ সিট খালি (Vacated) করা হয়েছে।', 'info')
    return redirect(url_for('phase7.hostel_dashboard'))


@phase7_bp.route('/hostel/allocations/<int:alloc_id>/collect-fee', methods=['POST'])
@login_required
@accountant_or_admin_required
def hostel_collect_fee(alloc_id):
    """Collects monthly boarding/hostel fee and auto-creates FeePayment + Accounting Voucher."""
    alloc = get_scoped_or_404(HostelAllocation, alloc_id)
    month_name = (request.form.get('month_name') or datetime.now().strftime('%B')).strip()[:25]
    amount = max(0.0, _safe_float(request.form.get('amount'), alloc.monthly_fee or 0.0))
    if amount <= 0:
        flash('⚠️ বোর্ডিং ফি শূন্যের চেয়ে বেশি হতে হবে।', 'warning')
        return redirect(url_for('phase7.hostel_dashboard'))

    st = alloc.student
    setting = get_tenant_setting()
    sess_yr = (getattr(setting, 'active_session', None) or str(datetime.now().year)).strip()
    tid = getattr(g, 'current_tenant_id', None)
    ts_part = datetime.now().strftime('%Y%m%d%H%M%S')
    r_prefix = f"T{tid}-HST-" if (tid and tid > 1) else "HST-"
    receipt_no = f"{r_prefix}{ts_part}-{alloc.id}"

    fp = FeePayment(
        tenant_id=tid,
        branch_id=_resolve_write_branch_id(),
        receipt_no=receipt_no[:35],
        student_id=st.id,
        session_year=sess_yr,
        fee_type='Hostel / Boarding Fee',
        month_name=month_name,
        amount=amount,
        discount=0.0,
        paid_amount=amount,
        payment_method=(request.form.get('payment_method') or 'Cash').strip()[:30],
        payment_date=datetime.now().strftime('%Y-%m-%d'),
        remarks=f'Room {alloc.room.room_no if alloc.room else ""}',
        collected_by=current_user.username,
    )
    db.session.add(fp)
    db.session.flush()
    try:
        v = create_credit_voucher_for_fee(fp, created_by=current_user.username)
        if v:
            fp.voucher_id = v.id
    except Exception:
        pass
    db.session.commit()
    log_activity('HOSTEL_FEE_COLLECTED', 'FeePayment', fp.id, f'Collected boarding fee {amount} for {st.name_en}')
    flash(f'✅ {st.name_en}-এর বোর্ডিং ফি (৳{amount:.0f}) রসিদ #{fp.receipt_no} ও ভাউচারসহ সংগ্রহ হয়েছে!', 'success')
    return redirect(url_for('phase7.hostel_dashboard'))


@phase7_bp.route('/hostel/meals', methods=['POST'])
@login_required
@admin_required
def hostel_add_meal():
    desc = (request.form.get('item_description') or '').strip()[:200]
    amount = max(0.0, _safe_float(request.form.get('amount'), 0.0))
    meal_count = max(0, _safe_int(request.form.get('meal_count'), 0) or 0)
    if not desc or amount <= 0:
        flash('⚠️ বাজারের বিবরণ ও টাকার পরিমাণ দিন।', 'warning')
        return redirect(url_for('phase7.hostel_dashboard'))
    m = HostelMealExpense(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        date=(request.form.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15],
        item_description=desc,
        meal_count=meal_count,
        amount=amount,
        recorded_by=current_user.username,
    )
    db.session.add(m)
    db.session.commit()
    log_activity('HOSTEL_MEAL_ADDED', 'HostelMealExpense', m.id, f'{desc}: {amount} ({meal_count} meals)')
    flash('✅ দৈনিক বোর্ডিং বাজার/মিল খরচ যুক্ত হয়েছে।', 'success')
    return redirect(url_for('phase7.hostel_dashboard'))


# =========================================================
# 7.3A REUSABLE QUESTION BANK & SET A / SET B GENERATOR
# =========================================================
@phase7_bp.route('/questions/bank', methods=['GET', 'POST'])
@login_required
@staff_required
def question_bank():
    if request.method == 'POST':
        subject_name = (request.form.get('subject_name') or '').strip()[:100]
        q_text = (request.form.get('question_text') or '').strip()
        if not subject_name or not q_text:
            flash('⚠️ বিষয় এবং প্রশ্ন অবশ্যই দিতে হবে।', 'warning')
            return redirect(url_for('phase7.question_bank'))

        q_type = (request.form.get('q_type') or 'mcq').strip().lower()
        if q_type not in ('mcq', 'short', 'cq', 'essay', 'arabic'):
            q_type = 'mcq'
        raw_opts = [line.strip() for line in (request.form.get('options_text') or '').splitlines() if line.strip()]
        raw_subs = [line.strip() for line in (request.form.get('sub_questions_text') or '').splitlines() if line.strip()]

        item = QuestionBankItem(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            class_name=(request.form.get('class_name') or '').strip()[:80] or None,
            subject_name=subject_name,
            chapter=(request.form.get('chapter') or '').strip()[:120] or None,
            q_type=q_type,
            language_mode=(request.form.get('language_mode') or 'bn').strip()[:15],
            question_text=q_text,
            options_json=json.dumps(raw_opts, ensure_ascii=False) if raw_opts else None,
            sub_questions_json=json.dumps(raw_subs, ensure_ascii=False) if raw_subs else None,
            answer_key=(request.form.get('answer_key') or '').strip()[:250] or None,
            marks=max(0.5, _safe_float(request.form.get('marks'), 1.0)),
            created_by=current_user.username,
        )
        db.session.add(item)
        db.session.commit()
        log_activity('QBANK_ITEM_ADDED', 'QuestionBankItem', item.id, f'{subject_name} ({q_type})')
        flash('✅ প্রশ্নটি কোয়েশ্চেন ব্যাংকে সংরক্ষিত হয়েছে!', 'success')
        return redirect(url_for('phase7.question_bank'))

    subject_filter = (request.args.get('subject') or '').strip()
    class_filter = (request.args.get('class_name') or '').strip()
    type_filter = (request.args.get('q_type') or '').strip().lower()

    q = scope_model_query(QuestionBankItem.query, QuestionBankItem)
    if subject_filter:
        q = q.filter(QuestionBankItem.subject_name.ilike(f'%{subject_filter}%'))
    if class_filter:
        q = q.filter(QuestionBankItem.class_name.ilike(f'%{class_filter}%'))
    if type_filter:
        q = q.filter(QuestionBankItem.q_type == type_filter)
    items = q.order_by(QuestionBankItem.id.desc()).limit(250).all()

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    subjects = sorted({r[0] for r in scope_model_query(QuestionBankItem.query, QuestionBankItem).with_entities(QuestionBankItem.subject_name).distinct().all() if r[0]})

    return render_template(
        'phase7/question_bank.html',
        items=items,
        classes=classes,
        subjects=subjects,
        subject_filter=subject_filter,
        class_filter=class_filter,
        type_filter=type_filter,
    )


@phase7_bp.route('/questions/bank/<int:item_id>/delete', methods=['POST'])
@login_required
@staff_required
def delete_qbank_item(item_id):
    item = get_scoped_or_404(QuestionBankItem, item_id)
    db.session.delete(item)
    db.session.commit()
    flash('🗑️ প্রশ্নটি ব্যাংক থেকে মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase7.question_bank'))


@phase7_bp.route('/questions/bank/generate-sets', methods=['POST'])
@login_required
@staff_required
def generate_question_sets():
    """Generates Set A (সেট ক) & Set B (সেট খ) QuestionPapers with shuffled question & MCQ order."""
    title_base = (request.form.get('title') or 'Exam Question Paper').strip()[:160]
    class_name = (request.form.get('class_name') or '').strip()[:80]
    subject_name = (request.form.get('subject_name') or '').strip()[:100]
    exam_name = (request.form.get('exam_name') or '').strip()[:120]
    count_limit = max(1, min(100, _safe_int(request.form.get('count'), 20) or 20))
    create_set_b = bool(request.form.get('create_set_b', '1'))

    q = scope_model_query(QuestionBankItem.query, QuestionBankItem)
    if subject_name:
        q = q.filter(QuestionBankItem.subject_name.ilike(f'%{subject_name}%'))
    if class_name:
        q = q.filter(QuestionBankItem.class_name.ilike(f'%{class_name}%'))
    pool = q.order_by(QuestionBankItem.id.asc()).all()
    if not pool:
        flash('⚠️ নির্বাচিত ফিল্টারে কোয়েশ্চেন ব্যাংকে কোনো প্রশ্ন পাওয়া যায়নি।', 'warning')
        return redirect(url_for('phase7.question_bank'))

    selected = pool[:count_limit]
    total_marks = round(sum(float(i.marks or 1.0) for i in selected), 1)
    first_lang = selected[0].language_mode or 'bn'
    first_type = selected[0].q_type or 'mcq'

    def _build_sections(ordered_items, shuffle_opts=False):
        q_list = []
        for item in ordered_items:
            opts = json.loads(item.options_json) if item.options_json else []
            if shuffle_opts and len(opts) > 1:
                opts = list(opts)
                random.shuffle(opts)
            subs = json.loads(item.sub_questions_json) if item.sub_questions_json else []
            q_list.append({
                'text': item.question_text,
                'marks': float(item.marks or 1.0),
                'options': opts,
                'sub_questions': subs,
                'answer_key': item.answer_key or '',
            })
        return [{
            'title': 'প্রশ্নাবলি' if first_lang == 'bn' else 'Questions',
            'direction': 'rtl' if first_lang == 'ar' else 'ltr',
            'instruction': '',
            'q_type': first_type,
            'questions': q_list,
        }]

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M')
    set_a = QuestionPaper(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        title=f"{title_base} — সেট ক (Set A)"[:200],
        exam_name=exam_name or None,
        class_name=class_name or (selected[0].class_name or None),
        subject_name=subject_name or selected[0].subject_name,
        language_mode=first_lang,
        frame_type='mcq_2col' if first_type == 'mcq' else 'standard_bn',
        columns_count=2 if first_type == 'mcq' else 1,
        full_marks=total_marks,
        pass_marks=round(total_marks * 0.33, 1),
        sections_json=json.dumps(_build_sections(selected, shuffle_opts=False), ensure_ascii=False),
        created_by=current_user.username,
        created_at=now_str,
        updated_at=now_str,
    )
    db.session.add(set_a)

    created_titles = [set_a.title]
    if create_set_b:
        shuffled = list(selected)
        if len(shuffled) > 1:
            random.shuffle(shuffled)
            if [x.id for x in shuffled] == [x.id for x in selected]:
                shuffled.reverse()
        set_b = QuestionPaper(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            title=f"{title_base} — সেট খ (Set B)"[:200],
            exam_name=exam_name or None,
            class_name=class_name or (selected[0].class_name or None),
            subject_name=subject_name or selected[0].subject_name,
            language_mode=first_lang,
            frame_type='mcq_2col' if first_type == 'mcq' else 'standard_bn',
            columns_count=2 if first_type == 'mcq' else 1,
            full_marks=total_marks,
            pass_marks=round(total_marks * 0.33, 1),
            sections_json=json.dumps(_build_sections(shuffled, shuffle_opts=True), ensure_ascii=False),
            created_by=current_user.username,
            created_at=now_str,
            updated_at=now_str,
        )
        db.session.add(set_b)
        created_titles.append(set_b.title)

    db.session.commit()
    log_activity('QUESTION_SETS_GENERATED', 'QuestionPaper', set_a.id, f'Generated sets: {", ".join(created_titles)}')
    flash(f'✅ {len(created_titles)}টি প্রশ্নপত্র সেট তৈরি হয়েছে ({", ".join(created_titles)})!', 'success')
    return redirect(url_for('questions.list_papers'))


# =========================================================
# 7.3B EXAM HALL INVIGILATOR DUTY ROSTER & SIGNATURE SHEET
# =========================================================
@phase7_bp.route('/exams/hall-roster', methods=['GET', 'POST'])
@login_required
@admin_required
def exam_hall_roster():
    if request.method == 'POST':
        exam_id = _safe_int(request.form.get('exam_id'))
        room_no = (request.form.get('room_no') or '').strip()[:40]
        exam_date = (request.form.get('exam_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:20]
        inv_uid = _safe_int(request.form.get('invigilator_user_id'))
        inv_name = (request.form.get('invigilator_name') or '').strip()[:120]
        if inv_uid and not inv_name:
            u = db.session.get(User, inv_uid)
            inv_name = u.name if u else ''

        if not exam_id or not room_no or not inv_name:
            flash('⚠️ পরীক্ষা, রুম নম্বর এবং পরিদর্শকের নাম অবশ্যই দিতে হবে।', 'warning')
            return redirect(url_for('phase7.exam_hall_roster'))
        ex = get_scoped_or_404(Exam, exam_id)
        cls_id = _safe_int(request.form.get('class_id'))
        if cls_id:
            get_scoped_or_404(ClassLevel, cls_id)

        duty = ExamHallDuty(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            exam_id=ex.id,
            class_id=cls_id,
            exam_date=exam_date,
            time_slot=(request.form.get('time_slot') or '10:00 AM - 01:00 PM').strip()[:60],
            room_no=room_no,
            roll_range=(request.form.get('roll_range') or '').strip()[:60] or None,
            invigilator_name=inv_name,
            invigilator_user_id=inv_uid,
            remarks=(request.form.get('remarks') or '').strip()[:200] or None,
        )
        db.session.add(duty)
        db.session.commit()
        log_activity('HALL_DUTY_CREATED', 'ExamHallDuty', duty.id, f'Room {room_no} -> {inv_name} ({exam_date})')
        flash('✅ এক্সাম হল ডিউটি রোস্টার যুক্ত হয়েছে!', 'success')
        return redirect(url_for('phase7.exam_hall_roster', exam_id=ex.id))

    exam_filter = _safe_int(request.args.get('exam_id'))
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.desc()).all()
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    teachers = (
        scope_model_query(User.query, User, include_branch=False)
        .filter(User.role.in_(['teacher', 'admin']))
        .order_by(User.name.asc())
        .all()
    )
    q = scope_model_query(ExamHallDuty.query, ExamHallDuty)
    if exam_filter:
        q = q.filter(ExamHallDuty.exam_id == exam_filter)
    duties = q.order_by(ExamHallDuty.exam_date.asc(), ExamHallDuty.room_no.asc()).all()

    return render_template(
        'phase7/exam_hall_roster.html',
        duties=duties,
        exams=exams,
        classes=classes,
        teachers=teachers,
        exam_filter=exam_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
    )


@phase7_bp.route('/exams/hall-roster/<int:duty_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_hall_duty(duty_id):
    duty = get_scoped_or_404(ExamHallDuty, duty_id)
    db.session.delete(duty)
    db.session.commit()
    flash('🗑️ হল ডিউটি মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase7.exam_hall_roster'))


@phase7_bp.route('/exams/hall-roster/print', methods=['GET'])
@login_required
@staff_required
def print_hall_roster():
    exam_id = _safe_int(request.args.get('exam_id'))
    class_id = _safe_int(request.args.get('class_id'))
    q = scope_model_query(ExamHallDuty.query, ExamHallDuty)
    exam_obj = None
    if exam_id:
        exam_obj = get_scoped_or_404(Exam, exam_id)
        q = q.filter(ExamHallDuty.exam_id == exam_obj.id)
    duties = q.order_by(ExamHallDuty.exam_date.asc(), ExamHallDuty.room_no.asc()).all()

    students = []
    if class_id:
        students = (
            scope_model_query(Student.query, Student)
            .filter(Student.class_id == class_id, (Student.status == 'Active') | (Student.status.is_(None)))
            .order_by(Student.roll_number.asc())
            .all()
        )
    return render_template(
        'phase7/exam_hall_roster_print.html',
        duties=duties,
        exam=exam_obj,
        students=students,
    )


# =========================================================
# 7.4 TENANT SELF-SERVICE BILLING PORTAL & SUPERADMIN CRON RUNNER
# =========================================================
@phase7_bp.route('/admin/billing', methods=['GET'])
@login_required
@admin_required
def tenant_billing_portal():
    from app.services.module_service import MODULES, parse_enabled_modules
    from app.superadmin import _dir_size_bytes, _file_mb
    from app.paths import get_db_path, get_tenant_db_path, get_tenant_uploads_dir, get_uploads_dir

    tenant = getattr(g, 'current_tenant', None)
    if not tenant:
        abort(404)
    invoices = (
        TenantInvoice.query.filter_by(tenant_id=tenant.id)
        .order_by(TenantInvoice.billing_month.desc(), TenantInvoice.id.desc())
        .all()
    )
    enabled_mods = parse_enabled_modules(tenant.enabled_modules) or list(MODULES.keys())
    is_def = (tenant.slug == 'default') or (tenant.id == 1)
    db_p = get_db_path() if is_def else get_tenant_db_path(tenant.slug)
    up_p = get_uploads_dir() if is_def else get_tenant_uploads_dir(tenant.slug)
    used_mb = round(_file_mb(db_p) + _file_mb(db_p + '-wal') + (_dir_size_bytes(up_p) / (1024 * 1024)), 2)
    quota_mb = float(getattr(tenant, 'storage_quota_mb', None) or 500.0)
    used_pct = round((used_mb / quota_mb) * 100.0, 1) if quota_mb > 0 else 0.0

    return render_template(
        'phase7/tenant_billing.html',
        tenant=tenant,
        invoices=invoices,
        enabled_mods=enabled_mods,
        all_modules_meta=MODULES,
        used_mb=used_mb,
        quota_mb=quota_mb,
        used_pct=used_pct,
    )


@phase7_bp.route('/admin/billing/invoice/<int:inv_id>/submit-payment', methods=['POST'])
@login_required
@admin_required
def tenant_submit_invoice_payment(inv_id):
    tenant = getattr(g, 'current_tenant', None)
    if not tenant:
        abort(404)
    inv = TenantInvoice.query.filter_by(id=inv_id, tenant_id=tenant.id).first_or_404()
    if inv.status == 'paid':
        flash('ℹ️ এই ইনভয়েসটি ইতিমধ্যেই পরিশোধিত (Paid)।', 'info')
        return redirect(url_for('phase7.tenant_billing_portal'))

    method = (request.form.get('payment_method') or 'bKash').strip()[:40]
    sender_phone = (request.form.get('sender_phone') or '').strip()[:30]
    trx_id = (request.form.get('trx_id') or '').strip()[:100]
    if not trx_id:
        flash('⚠️ অনুগ্রহ করে পেমেন্ট Transaction ID (TrxID) দিন।', 'warning')
        return redirect(url_for('phase7.tenant_billing_portal'))

    inv.submitted_method = method
    inv.submitted_sender_phone = sender_phone or None
    inv.submitted_trx_id = trx_id
    inv.payment_submitted_at = datetime.utcnow()
    db.session.commit()
    log_activity(
        'TENANT_RENEWAL_SUBMITTED',
        'TenantInvoice',
        inv.id,
        f'{tenant.slug} submitted {method} TrxID={trx_id} for {inv.invoice_no}',
    )
    flash(f'✅ ইনভয়েস {inv.invoice_no}-এর রিনিউয়াল পেমেন্ট ({method}: {trx_id}) জমা হয়েছে! SuperAdmin যাচাই করে অনুমোদন করবেন।', 'success')
    return redirect(url_for('phase7.tenant_billing_portal'))


@phase7_bp.route('/admin/billing/invoice/<int:inv_id>/print', methods=['GET'])
@login_required
@admin_required
def tenant_print_invoice(inv_id):
    tenant = getattr(g, 'current_tenant', None)
    if not tenant:
        abort(404)
    inv = TenantInvoice.query.filter_by(id=inv_id, tenant_id=tenant.id).first_or_404()
    return render_template('superadmin/invoice_print.html', invoice=inv, tenant=tenant)


@phase7_bp.route('/superadmin/run-jobs', methods=['POST'])
@login_required
@superadmin_required
def superadmin_run_scheduled_jobs():
    summary = run_daily_maintenance_jobs(current_app)
    flash(
        f"✅ শিডিউল্ড মেইনটেন্যান্স সম্পন্ন: ব্যাকআপ={summary['backups_created']}, "
        f"ট্র্যাশ ক্লিন={summary['trash_purged']}, নতুন ইনভয়েস={summary['invoices_created']}, "
        f"মেয়াদ সতর্কতা={len(summary['expiry_warnings'])}",
        'success',
    )
    return redirect(url_for('superadmin.health_monitor'))


# =========================================================
# 7.5A OFFLINE 2FA (TOTP) & ACTIVE SESSION MANAGER
# =========================================================
@phase7_bp.route('/account/security', methods=['GET'])
@login_required
def account_security():
    setting = get_tenant_setting()
    issuer = (setting.school_name if setting and setting.school_name else 'SB EduSuite').strip()

    pending_secret = None
    qr_svg = None
    if not getattr(current_user, 'totp_enabled', False):
        pending_secret = session.get('_pending_totp_secret')
        if not pending_secret:
            pending_secret = generate_totp_secret()
            session['_pending_totp_secret'] = pending_secret
        otpauth_uri = build_otpauth_uri(pending_secret, current_user.username, issuer=issuer)
        qr_svg = generate_qr_svg(otpauth_uri, border=2)

    sessions_list = (
        UserSession.query.filter_by(user_id=current_user.id)
        .order_by(UserSession.id.desc())
        .limit(20)
        .all()
    )
    return render_template(
        'phase7/account_security.html',
        pending_secret=pending_secret,
        qr_svg=qr_svg,
        sessions_list=sessions_list,
        current_sess_tok=session.get('_sess_tok'),
    )


@phase7_bp.route('/account/security/2fa/enable', methods=['POST'])
@login_required
def enable_2fa():
    code = (request.form.get('totp_code') or '').strip()
    secret = session.get('_pending_totp_secret') or (request.form.get('totp_secret') or '').strip()
    if not secret or not verify_totp_code(secret, code):
        flash('❌ ভেরিফিকেশন কোডটি সঠিক নয়! Authenticator অ্যাপ থেকে ৬ ডিজিটের কোডটি পুনরায় দিন।', 'danger')
        return redirect(url_for('phase7.account_security'))

    user = db.session.get(User, current_user.id)
    user.totp_secret = secret
    user.totp_enabled = True
    db.session.commit()
    session.pop('_pending_totp_secret', None)
    log_activity('USER_2FA_ENABLED', 'User', user.id, f'{user.username} enabled offline TOTP 2FA')
    flash('✅ অফলাইন 2FA (Authenticator App) সফলভাবে চালু হয়েছে!', 'success')
    return redirect(url_for('phase7.account_security'))


@phase7_bp.route('/account/security/2fa/disable', methods=['POST'])
@login_required
def disable_2fa():
    from werkzeug.security import check_password_hash
    pw = request.form.get('current_password') or ''
    user = db.session.get(User, current_user.id)
    if not check_password_hash(user.password_hash, pw):
        flash('❌ বর্তমান পাসওয়ার্ড সঠিক নয়।', 'danger')
        return redirect(url_for('phase7.account_security'))
    user.totp_enabled = False
    user.totp_secret = None
    db.session.commit()
    log_activity('USER_2FA_DISABLED', 'User', user.id, f'{user.username} disabled TOTP 2FA')
    flash('ℹ️ 2FA বন্ধ করা হয়েছে।', 'info')
    return redirect(url_for('phase7.account_security'))


@phase7_bp.route('/login/2fa', methods=['GET', 'POST'])
def verify_2fa():
    pending_uid = session.get('_pending_2fa_uid')
    if not pending_uid:
        return redirect(url_for('main.login'))
    user = db.session.get(User, int(pending_uid))
    if not user or not user.totp_enabled or not user.totp_secret:
        session.pop('_pending_2fa_uid', None)
        return redirect(url_for('main.login'))

    if request.method == 'POST':
        code = (request.form.get('totp_code') or '').strip()
        if verify_totp_code(user.totp_secret, code):
            from app.routes import _redirect_for_role
            session.pop('_pending_2fa_uid', None)
            session.permanent = True
            login_user(user)
            session['_pw_fp'] = compute_password_fingerprint(user.password_hash)
            session['_auth_tenant_slug'] = (
                g.current_tenant.slug if getattr(g, 'current_tenant', None) else 'default'
            )
            tok = secrets.token_hex(24)
            session['_sess_tok'] = tok
            db.session.add(UserSession(
                tenant_id=getattr(g, 'current_tenant_id', None),
                user_id=user.id,
                session_token=tok,
                ip_address=(request.remote_addr or '')[:60],
                user_agent=(request.headers.get('User-Agent') or '')[:220],
            ))
            db.session.commit()
            log_activity('USER_LOGIN_2FA_OK', 'User', user.id, f'{user.username} verified 2FA login')
            if getattr(user, 'must_change_password', False):
                return redirect(url_for('main.account_password'))
            flash('✅ 2FA যাচাই সফল! স্বাগতম।', 'success')
            return redirect(_redirect_for_role(user))
        flash('❌ ৬ ডিজিটের 2FA কোড সঠিক নয়। অনুগ্রহ করে আবার চেষ্টা করুন।', 'danger')

    return render_template('phase7/verify_2fa.html', username=user.username)


@phase7_bp.route('/account/security/sessions/<int:sess_id>/revoke', methods=['POST'])
@login_required
def revoke_user_session(sess_id):
    u_sess = UserSession.query.filter_by(id=sess_id, user_id=current_user.id).first_or_404()
    u_sess.revoked_at = datetime.utcnow()
    db.session.commit()
    log_activity('SESSION_REVOKED', 'UserSession', u_sess.id, f'Revoked session #{u_sess.id}')
    flash('✅ নির্বাচিত সেশনটি লগআউট (Revoked) করা হয়েছে।', 'info')
    return redirect(url_for('phase7.account_security'))


@phase7_bp.route('/account/security/sessions/revoke-others', methods=['POST'])
@login_required
def revoke_other_sessions():
    cur_tok = session.get('_sess_tok')
    q = UserSession.query.filter(
        UserSession.user_id == current_user.id,
        UserSession.revoked_at.is_(None),
    )
    if cur_tok:
        q = q.filter(UserSession.session_token != cur_tok)
    cnt = q.update({UserSession.revoked_at: datetime.utcnow()}, synchronize_session=False)
    db.session.commit()
    log_activity('OTHER_SESSIONS_REVOKED', 'User', current_user.id, f'Revoked {cnt} other active sessions')
    flash(f'✅ অন্যান্য {cnt}টি ডিভাইসের সেশন লগআউট করা হয়েছে।', 'success')
    return redirect(url_for('phase7.account_security'))


# =========================================================
# 7.5B COMPARATIVE ACADEMIC ANALYTICS & AUDIT LOG EXPORT
# =========================================================
@phase7_bp.route('/analytics', methods=['GET'])
@login_required
@staff_required
def academic_analytics():
    from app.services.session_service import get_active_session_year, get_exams_for_session
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    exams = get_exams_for_session(get_active_session_year(), fallback_all=True)
    selected_class_id = _safe_int(request.args.get('class_id')) or (classes[0].id if classes else None)

    term_trends = []
    weak_students = []
    top_improvers = []

    if selected_class_id and exams:
        per_student_exam = {}  # student_id -> [(exam_name, pct, student_obj)]
        for ex in exams:
            results, subjects, _ = _compute_term_class_results(selected_class_id, ex.id)
            if not results:
                continue
            total_st = len(results)
            passed_st = sum(1 for r in results if r.get('status') == 'Passed')
            avg_gpa = round(sum(float(r.get('gpa') or 0) for r in results) / total_st, 2)
            pass_rate = round((passed_st / total_st) * 100.0, 1)
            term_trends.append({
                'exam_name': ex.name,
                'total': total_st,
                'passed': passed_st,
                'pass_rate': pass_rate,
                'avg_gpa': avg_gpa,
            })
            full_total = sum(int(s.full_marks or 100) for s in subjects) or 100
            for r in results:
                st = r.get('student')
                if not st:
                    continue
                pct = round((float(r.get('grand_total') or 0) / full_total) * 100.0, 1)
                per_student_exam.setdefault(st.id, []).append((ex.name, pct, r.get('status'), st))

        # Weak student detector (latest exam < 40% or Failed)
        for sid, hist in per_student_exam.items():
            latest_exam, latest_pct, latest_status, st = hist[-1]
            if latest_pct < 40.0 or latest_status == 'Failed':
                weak_students.append({
                    'student': st,
                    'exam_name': latest_exam,
                    'pct': latest_pct,
                    'status': latest_status,
                })
            if len(hist) >= 2:
                delta = round(hist[-1][1] - hist[0][1], 1)
                if delta > 0:
                    top_improvers.append({
                        'student': st,
                        'from_exam': hist[0][0],
                        'to_exam': hist[-1][0],
                        'from_pct': hist[0][1],
                        'to_pct': hist[-1][1],
                        'delta': delta,
                    })

        weak_students.sort(key=lambda x: x['pct'])
        top_improvers.sort(key=lambda x: x['delta'], reverse=True)

    return render_template(
        'phase7/analytics.html',
        classes=classes,
        selected_class_id=selected_class_id,
        term_trends=term_trends,
        weak_students=weak_students[:25],
        top_improvers=top_improvers[:15],
    )


@phase7_bp.route('/admin/audit-logs/export', methods=['GET'])
@login_required
@admin_required
def export_audit_logs():
    fmt = (request.args.get('format') or 'xlsx').strip().lower()
    action_filter = (request.args.get('action') or '').strip()
    user_filter = (request.args.get('username') or '').strip()

    q = scope_model_query(AuditLog.query, AuditLog)
    if action_filter:
        q = q.filter(AuditLog.action == action_filter)
    if user_filter:
        q = q.filter(AuditLog.username == user_filter)
    logs = q.order_by(AuditLog.id.desc()).limit(1000).all()

    headers = ['ID', 'Timestamp', 'Username', 'Action', 'Entity Type', 'Entity ID', 'Details', 'IP Address']
    rows = [headers]
    for lg in logs:
        rows.append([
            lg.id,
            lg.created_at.strftime('%Y-%m-%d %H:%M:%S') if lg.created_at else '',
            lg.username or '',
            lg.action or '',
            lg.entity_type or '',
            lg.entity_id or '',
            lg.details or '',
            lg.ip_address or '',
        ])

    ts = datetime.now().strftime('%Y%m%d_%H%M')
    if fmt == 'csv':
        sio = io.StringIO()
        writer = csv.writer(sio)
        writer.writerows(rows)
        return Response(
            sio.getvalue(),
            mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="audit_logs_{ts}.csv"'},
        )

    xlsx_buf = generate_xlsx_bytes('AuditLogs', rows)
    return send_file(
        xlsx_buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'audit_logs_{ts}.xlsx',
    )


# =========================================================
# 7.6A STUDENT LEAVE APPLICATIONS (PARENT -> TEACHER/ADMIN)
# =========================================================
@phase7_bp.route('/leaves/students', methods=['GET'])
@login_required
@staff_required
def student_leaves():
    status_filter = (request.args.get('status') or 'all').strip()
    q = scope_model_query(StudentLeaveRequest.query, StudentLeaveRequest)
    if status_filter in ('Pending', 'Approved', 'Rejected'):
        q = q.filter(StudentLeaveRequest.status == status_filter)
    leaves = q.order_by(StudentLeaveRequest.id.desc()).limit(150).all()
    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.name_en.asc())
        .all()
    )
    return render_template(
        'phase7/student_leaves.html',
        leaves=leaves,
        students=students,
        status_filter=status_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
    )


@phase7_bp.route('/leaves/students/apply', methods=['POST'])
def apply_student_leave():
    """Allows Parent Portal (via student_uid/phone or logged-in user) OR staff to submit a student leave application."""
    student = None
    sid = _safe_int(request.form.get('student_id'))
    suid = (request.form.get('student_uid') or '').strip()
    if sid:
        student = scope_model_query(Student.query.filter_by(id=sid), Student, include_branch=False).first()
    elif suid:
        student = scope_model_query(Student.query.filter_by(student_uid=suid), Student, include_branch=False).first()

    if not student:
        flash('❌ সঠিক শিক্ষার্থী পাওয়া যায়নি।', 'danger')
        return redirect(request.referrer or url_for('portal.parent_dashboard'))

    start_date = (request.form.get('start_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    end_date = (request.form.get('end_date') or start_date).strip()[:15]
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        flash('⚠️ ছুটির কারণ উল্লেখ করুন।', 'warning')
        return redirect(request.referrer or url_for('portal.parent_dashboard'))

    try:
        d1 = datetime.strptime(start_date[:10], '%Y-%m-%d').date()
        d2 = datetime.strptime(end_date[:10], '%Y-%m-%d').date()
        total_days = max(1, (d2 - d1).days + 1)
    except ValueError:
        total_days = 1

    req_obj = StudentLeaveRequest(
        tenant_id=student.tenant_id if student.tenant_id is not None else getattr(g, 'current_tenant_id', None),
        branch_id=student.branch_id if student.branch_id is not None else _resolve_write_branch_id(),
        student_id=student.id,
        start_date=start_date,
        end_date=end_date,
        total_days=total_days,
        reason=reason,
        guardian_phone=(request.form.get('guardian_phone') or student.guardian_phone or student.phone or '')[:30] or None,
        status='Pending',
    )
    db.session.add(req_obj)
    db.session.commit()
    log_activity('STUDENT_LEAVE_APPLIED', 'StudentLeaveRequest', req_obj.id, f'{student.name_en}: {start_date} to {end_date}')
    flash('✅ শিক্ষার্থীর ছুটির আবেদন সফলভাবে জমা হয়েছে!', 'success')
    if current_user.is_authenticated and getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher'):
        return redirect(url_for('phase7.student_leaves'))
    return redirect(url_for('portal.parent_dashboard', student_uid=student.student_uid or ''))


@phase7_bp.route('/leaves/students/<int:leave_id>/review', methods=['POST'])
@login_required
@staff_required
def review_student_leave(leave_id):
    lv = get_scoped_or_404(StudentLeaveRequest, leave_id)
    decision = (request.form.get('decision') or 'Approved').strip()
    if decision not in ('Approved', 'Rejected'):
        decision = 'Approved'
    lv.status = decision
    lv.reviewed_by = current_user.username
    lv.admin_note = (request.form.get('admin_note') or '').strip()[:250] or None
    lv.reviewed_at = datetime.utcnow()
    db.session.commit()
    log_activity('STUDENT_LEAVE_REVIEWED', 'StudentLeaveRequest', lv.id, f'{decision} by {current_user.username}')
    flash(f'✅ ছুটির আবেদন {decision} করা হয়েছে।', 'success' if decision == 'Approved' else 'info')
    return redirect(url_for('phase7.student_leaves'))


# =========================================================
# 7.6B BULK EXCEL SMART DRY-RUN VALIDATOR (ZERO DB WRITE)
# =========================================================
@phase7_bp.route('/import/validate', methods=['GET', 'POST'])
@login_required
@staff_required
def import_dry_run_validator():
    report = None
    kind = (request.form.get('kind') or request.args.get('kind') or 'students').strip().lower()
    if request.method == 'POST':
        up_file = request.files.get('excel_file')
        if not up_file or not up_file.filename or not up_file.filename.lower().endswith('.xlsx'):
            flash('⚠️ অনুগ্রহ করে একটি বৈধ `.xlsx` ফাইল আপলোড করুন।', 'warning')
            return redirect(url_for('phase7.import_dry_run_validator'))

        try:
            sheets = read_xlsx_sheets(io.BytesIO(up_file.read()))
        except Exception as exc:
            flash(f'❌ এক্সেল ফাইল পড়া যায়নি: {exc}', 'danger')
            return redirect(url_for('phase7.import_dry_run_validator'))

        rows_checked = 0
        valid_rows = 0
        issues = []
        seen_rolls = set()
        preview_rows = []

        for sh_name, rows_dict in sheets:
            sorted_rnums = sorted(rows_dict.keys())
            if len(sorted_rnums) <= 1:
                continue
            for r_num in sorted_rnums[1:]:
                vals = col_dict_to_list(rows_dict[r_num], max_cols=10)
                if not any(v not in (None, '') for v in vals):
                    continue
                rows_checked += 1
                row_errors = []

                if kind == 'marks':
                    roll = str(vals[0] or '').strip()
                    monthly = _safe_float(vals[2], None) if vals[2] not in (None, '') else None
                    semester = _safe_float(vals[3], None) if vals[3] not in (None, '') else None
                    if not roll:
                        row_errors.append('Missing Roll Number')
                    elif (sh_name, roll) in seen_rolls:
                        row_errors.append(f'Duplicate Roll ({roll}) in sheet {sh_name}')
                    else:
                        seen_rolls.add((sh_name, roll))
                    if monthly is not None and (monthly < 0 or monthly > 100):
                        row_errors.append(f'Monthly mark out of range ({monthly})')
                    if semester is not None and (semester < 0 or semester > 100):
                        row_errors.append(f'Semester mark out of range ({semester})')
                    if monthly is not None and semester is not None and (monthly + semester) > 100:
                        row_errors.append(f'Total marks exceed 100 ({monthly + semester})')
                else:
                    roll = str(vals[0] or '').strip()
                    name_en = str(vals[1] or '').strip()
                    if not roll:
                        row_errors.append('Missing Roll Number')
                    elif (sh_name, roll) in seen_rolls:
                        row_errors.append(f'Duplicate Roll ({roll}) in sheet {sh_name}')
                    else:
                        seen_rolls.add((sh_name, roll))
                    if not name_en:
                        row_errors.append('Missing Student Name (English)')

                if row_errors:
                    issues.append({'sheet': sh_name, 'row': r_num, 'errors': row_errors})
                else:
                    valid_rows += 1
                if len(preview_rows) < 30:
                    preview_rows.append({
                        'sheet': sh_name,
                        'row': r_num,
                        'cols': [str(v or '') for v in vals[:6]],
                        'ok': len(row_errors) == 0,
                        'errors': row_errors,
                    })

        report = {
            'filename': up_file.filename,
            'kind': kind,
            'sheets_count': len(sheets),
            'rows_checked': rows_checked,
            'valid_rows': valid_rows,
            'error_rows': len(issues),
            'issues': issues,
            'preview_rows': preview_rows,
        }

    return render_template('phase7/import_validator.html', report=report, kind=kind)
