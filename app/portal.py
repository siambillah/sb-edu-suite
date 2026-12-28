import os
from datetime import datetime
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, session, current_app, abort
)
from flask_login import login_required, current_user
from sqlalchemy import func
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    ClassLevel, Section, Subject, Exam, Student, TeacherSubject,
    StaffProfile, StaffAttendance, StaffLeave, FeePayment,
    WebsiteNotice, ClassRoutine, ExamRoutine, Homework,
    HifzProgress, StudentLeaveRequest,
    TransportAllocation, AcademicEvent, GuardianFeedback,
    get_student_attendance_summary, calculate_student_due_summary, log_activity
)
from app.paths import get_uploads_dir
from app.services.module_service import module_required
from app.services.tenant_service import (
    scope_model_query, get_scoped_or_404, get_tenant_setting
)

portal_bp = Blueprint('portal', __name__)

DAYS_OF_WEEK = [
    'Saturday', 'Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
]


def _safe_int(value):
    try:
        if value is None or str(value).strip() == '':
            return None
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _safe_url(endpoint, fallback='#', **values):
    """Safely builds URL if endpoint is registered, otherwise returns fallback path."""
    if endpoint in current_app.view_functions:
        try:
            return url_for(endpoint, **values)
        except Exception:
            return fallback
    return fallback


def _get_tenant_academic_lists(include_branch=True):
    classes = scope_model_query(
        ClassLevel.query, ClassLevel, include_branch=include_branch
    ).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    sections = (
        Section.query.filter(Section.class_id.in_(class_ids)).order_by(Section.id.asc()).all()
        if class_ids else []
    )
    subjects = (
        Subject.query.filter(Subject.class_id.in_(class_ids)).order_by(Subject.id.asc()).all()
        if class_ids else []
    )
    exams = scope_model_query(
        Exam.query, Exam, include_branch=include_branch
    ).order_by(Exam.id.desc()).all()
    return classes, sections, subjects, exams


def _is_staff_editor():
    return getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher')


# =========================================================
# TEACHER PORTAL
# =========================================================
@portal_bp.route('/portal/teacher', methods=['GET'])
@login_required
@module_required('portals_pwa')
def teacher_dashboard():
    if getattr(current_user, 'role', None) in ('student', 'parent'):
        return redirect(url_for('portal.parent_dashboard'))

    assignments = scope_model_query(
        TeacherSubject.query.filter(TeacherSubject.user_id == current_user.id),
        TeacherSubject,
        include_branch=False,
    ).all()

    staff_profile = scope_model_query(
        StaffProfile.query.filter(StaffProfile.user_id == current_user.id),
        StaffProfile,
        include_branch=False,
    ).first()

    today_str = datetime.now().strftime('%Y-%m-%d')
    today_checkin = None
    leave_summary = {'total': 0, 'pending': 0, 'approved': 0, 'rejected': 0}
    recent_leaves = []

    if staff_profile:
        today_checkin = StaffAttendance.query.filter_by(
            staff_id=staff_profile.id,
            date=today_str,
        ).first()
        all_leaves = StaffLeave.query.filter_by(
            staff_id=staff_profile.id
        ).order_by(StaffLeave.id.desc()).all()
        leave_summary['total'] = len(all_leaves)
        leave_summary['pending'] = sum(1 for lv in all_leaves if lv.status == 'Pending')
        leave_summary['approved'] = sum(1 for lv in all_leaves if lv.status == 'Approved')
        leave_summary['rejected'] = sum(1 for lv in all_leaves if lv.status == 'Rejected')
        recent_leaves = all_leaves[:5]

    hw_query = scope_model_query(Homework.query, Homework, include_branch=True)
    assigned_class_ids = sorted({a.class_id for a in assignments if a.class_id})
    if getattr(current_user, 'role', None) == 'teacher':
        if assigned_class_ids:
            hw_query = hw_query.filter(
                (Homework.teacher_id == current_user.id) | (Homework.class_id.in_(assigned_class_ids))
            )
        else:
            hw_query = hw_query.filter(Homework.teacher_id == current_user.id)
    recent_homework = hw_query.order_by(Homework.id.desc()).limit(8).all()

    from app.models import PasswordResetRequest
    my_reset_requests = (
        PasswordResetRequest.query.filter_by(user_id=current_user.id)
        .order_by(PasswordResetRequest.id.desc())
        .limit(5)
        .all()
    )

    return render_template(
        'portal/teacher_dashboard.html',
        assignments=assignments,
        staff_profile=staff_profile,
        today_str=today_str,
        today_checkin=today_checkin,
        leave_summary=leave_summary,
        recent_leaves=recent_leaves,
        recent_homework=recent_homework,
        my_reset_requests=my_reset_requests,
        safe_url=_safe_url,
    )


def _teacher_password_redirect_target():
    if (request.form.get('redirect_to') or '').strip().lower() == 'account':
        return url_for('main.account_password')
    from app.services.module_service import is_module_enabled
    if is_module_enabled('portals_pwa') and getattr(current_user, 'role', None) not in ('student', 'parent'):
        return url_for('portal.teacher_dashboard')
    return url_for('main.account_password')


@portal_bp.route('/portal/teacher/change-password', methods=['POST'])
@login_required
def teacher_change_password():
    """Core self-service password change (intentionally NOT gated by portals_pwa)."""
    from werkzeug.security import check_password_hash
    from app.services.password_service import apply_user_password, validate_password_strength

    target_url = _teacher_password_redirect_target()
    current_password = request.form.get('current_password') or ''
    new_password = request.form.get('new_password') or ''
    confirm_password = request.form.get('confirm_password') or ''

    if not current_password or not check_password_hash(current_user.password_hash, current_password):
        flash('❌ বর্তমান পাসওয়ার্ডটি সঠিক নয় (Current password is incorrect).', 'danger')
        return redirect(target_url)

    if new_password != confirm_password:
        flash('❌ নতুন পাসওয়ার্ড এবং কনফার্ম পাসওয়ার্ড মেলেনি (New passwords do not match).', 'danger')
        return redirect(target_url)

    ok_strength, msg = validate_password_strength(new_password, username=current_user.username)
    if not ok_strength:
        flash(f'❌ {msg}', 'danger')
        return redirect(target_url)

    if check_password_hash(current_user.password_hash, new_password):
        flash('⚠️ নতুন পাসওয়ার্ডটি আগের পাসওয়ার্ড থেকে ভিন্ন হতে হবে।', 'warning')
        return redirect(target_url)

    apply_user_password(
        current_user,
        new_password,
        update_current_session=True,
        mark_pending_requests_status='completed',
    )
    db.session.commit()
    log_activity("PASSWORD_CHANGED", "User", current_user.id, f"User {current_user.username} changed own password")
    flash('✅ আপনার পাসওয়ার্ড সফলভাবে পরিবর্তন হয়েছে! অন্যান্য ডিভাইস থেকে স্বয়ংক্রিয়ভাবে লগআউট করা হয়েছে।', 'success')
    return redirect(target_url)


@portal_bp.route('/portal/teacher/update-email', methods=['POST'])
@login_required
def teacher_update_email():
    """Core self-service email update synced bidirectionally with StaffProfile."""
    from app.services.password_service import sync_user_and_staff_email

    target_url = _teacher_password_redirect_target()
    raw_email = request.form.get('email')
    ok, msg = sync_user_and_staff_email(current_user, raw_email, commit=True)
    if not ok:
        flash(f'❌ {msg}', 'danger')
        return redirect(target_url)

    log_activity("TEACHER_EMAIL_UPDATED", "User", current_user.id, f"Updated email for {current_user.username}")
    flash('✅ আপনার প্রোফাইল ইমেইল সফলভাবে আপডেট হয়েছে।', 'success')
    return redirect(target_url)


@portal_bp.route('/portal/teacher/password-reset-request', methods=['POST'])
@login_required
def teacher_password_reset_request():
    """Submits a deduplicated admin-approval password reset request from the portal."""
    from app.services.password_service import create_or_reuse_reset_request

    target_url = _teacher_password_redirect_target()
    reason = (request.form.get('reason') or '').strip()
    req_obj, created = create_or_reuse_reset_request(
        current_user,
        source='portal',
        reason=reason,
        ip_addr=request.remote_addr,
    )
    log_activity(
        "PASSWORD_RESET_REQUESTED",
        "PasswordResetRequest",
        req_obj.id,
        f"Reset request by {current_user.username} (source=portal, new={created})",
    )
    if created:
        flash('✅ পাসওয়ার্ড পরিবর্তনের রিকোয়েস্ট অ্যাডমিনের কাছে পাঠানো হয়েছে। অনুমোদনের পর নতুন পাসওয়ার্ড পাবেন।', 'success')
    else:
        flash('ℹ️ আপনার একটি পেন্ডিং পাসওয়ার্ড রিসেট রিকোয়েস্ট ইতিমধ্যেই অ্যাডমিনের কাছে আছে (তথ্য আপডেট করা হয়েছে)।', 'info')
    return redirect(target_url)


# =========================================================
# PARENT / STUDENT PORTAL (LOGGED-IN OR SESSION GUARDIAN)
# =========================================================
@portal_bp.route('/portal/parent', methods=['GET', 'POST'])
@portal_bp.route('/portal/guardian', methods=['GET', 'POST'])
@module_required('portals_pwa')
def parent_dashboard():
    from flask import g

    if request.args.get('reset') == '1':
        session.pop('guardian_student_id', None)
        session.pop('guardian_tenant_id', None)
        flash('Child selection cleared.', 'info')
        return redirect(url_for('portal.parent_dashboard'))

    current_tid = getattr(g, 'current_tenant_id', None)

    if request.method == 'POST':
        student_uid = (request.form.get('student_uid') or '').strip()
        phone = (request.form.get('phone') or '').strip()

        if not student_uid:
            flash('❌ Please enter a valid Student ID.', 'warning')
            return redirect(url_for('portal.parent_dashboard'))

        from app.reports import _normalize_search_digits, _build_uid_candidates_lower
        norm_uid = _normalize_search_digits(student_uid)
        uid_cands = _build_uid_candidates_lower(norm_uid)
        st_q = scope_model_query(Student.query, Student, include_branch=False)
        student = (
            st_q.filter(func.lower(Student.student_uid).in_(uid_cands))
            .order_by(Student.session_year.desc(), Student.id.desc())
            .first()
            if uid_cands else None
        )
        if not student and norm_uid.isdigit() and len(norm_uid) >= 7:
            student = (
                st_q.filter(func.lower(Student.student_uid).like(f"%-{norm_uid.lower()}"))
                .order_by(Student.session_year.desc(), Student.id.desc())
                .first()
            )

        if not student:
            flash('❌ Student not found in this school! Please verify Student ID.', 'danger')
            return redirect(url_for('portal.parent_dashboard'))

        db_phones = [
            p.strip()
            for p in (student.phone, student.guardian_phone)
            if p and str(p).strip() and str(p).strip().lower() != 'none'
        ]
        if db_phones and phone not in db_phones:
            flash('❌ Phone number did not match registered guardian phone.', 'danger')
            return redirect(url_for('portal.parent_dashboard'))

        session['guardian_student_id'] = student.id
        session['guardian_tenant_id'] = current_tid
        flash(f'✅ Showing portal for {student.name_en}', 'success')
        return redirect(url_for('portal.parent_dashboard'))

    # Resolve active student on GET
    student = None
    sess_sid = session.get('guardian_student_id')
    sess_tid = session.get('guardian_tenant_id')
    if sess_sid and sess_tid == current_tid:
        student = scope_model_query(
            Student.query.filter(Student.id == sess_sid),
            Student,
            include_branch=False,
        ).first()
        if not student:
            session.pop('guardian_student_id', None)
            session.pop('guardian_tenant_id', None)

    if not student and current_user.is_authenticated and getattr(current_user, 'role', None) in ('student', 'parent'):
        uname = (current_user.username or '').strip()
        uphone = (current_user.phone or '').strip()
        q = scope_model_query(Student.query, Student, include_branch=False)
        if uname:
            student = q.filter(func.lower(Student.student_uid) == uname.lower()).first()
        if not student and uphone:
            student = q.filter(
                (Student.phone == uphone) | (Student.guardian_phone == uphone)
            ).order_by(Student.session_year.desc(), Student.id.desc()).first()

    setting = get_tenant_setting(current_tid)
    results_published = True if (not setting or setting.results_published is None) else bool(setting.results_published)

    attendance_summary = None
    fee_payments = []
    due_summary = None
    class_routines = []
    exam_routines = []
    homeworks = []
    latest_result = None
    hifz_entries = []
    student_leaves = []
    transport_alloc = None
    feedback_tickets = []

    if student:
        attendance_summary = get_student_attendance_summary(student.id, session_year=student.session_year)
        all_student_fees = scope_model_query(
            FeePayment.query.filter(FeePayment.student_id == student.id),
            FeePayment,
            include_branch=False,
        ).order_by(FeePayment.payment_date.desc(), FeePayment.id.desc()).all()
        due_summary = calculate_student_due_summary(student, payments=all_student_fees)
        fee_payments = all_student_fees[:25]

        cr_q = scope_model_query(
            ClassRoutine.query.filter(ClassRoutine.class_id == student.class_id),
            ClassRoutine,
            include_branch=False,
        )
        if student.section_id:
            cr_q = cr_q.filter(
                (ClassRoutine.section_id == student.section_id) | (ClassRoutine.section_id.is_(None))
            )
        day_order = {d: idx for idx, d in enumerate(DAYS_OF_WEEK)}
        class_routines = sorted(
            cr_q.all(),
            key=lambda r: (day_order.get(r.day_of_week, 99), r.period_no or 0, r.id),
        )

        exam_routines = scope_model_query(
            ExamRoutine.query.filter(ExamRoutine.class_id == student.class_id),
            ExamRoutine,
            include_branch=False,
        ).order_by(ExamRoutine.exam_date.asc(), ExamRoutine.start_time.asc()).all()

        hw_q = scope_model_query(
            Homework.query.filter(Homework.class_id == student.class_id),
            Homework,
            include_branch=False,
        )
        if student.section_id:
            hw_q = hw_q.filter(
                (Homework.section_id == student.section_id) | (Homework.section_id.is_(None))
            )
        homeworks = hw_q.order_by(Homework.id.desc()).limit(20).all()

        if results_published:
            try:
                from app.routes import _build_public_student_data
                tenant_exams = scope_model_query(
                    Exam.query, Exam, include_branch=False
                ).order_by(Exam.id.asc()).all()
                if tenant_exams:
                    exam_arg = 'annual' if len(tenant_exams) >= 3 else str(tenant_exams[-1].id)
                    latest_result = _build_public_student_data(student, exam_raw=exam_arg)
            except Exception:
                latest_result = None

        hifz_entries = scope_model_query(
            HifzProgress.query.filter(HifzProgress.student_id == student.id),
            HifzProgress,
            include_branch=False,
        ).order_by(HifzProgress.date.desc(), HifzProgress.id.desc()).limit(10).all()

        student_leaves = scope_model_query(
            StudentLeaveRequest.query.filter(StudentLeaveRequest.student_id == student.id),
            StudentLeaveRequest,
            include_branch=False,
        ).order_by(StudentLeaveRequest.id.desc()).limit(10).all()

        transport_alloc = scope_model_query(
            TransportAllocation.query.filter(
                TransportAllocation.student_id == student.id,
                TransportAllocation.status == 'Active',
            ),
            TransportAllocation,
            include_branch=False,
        ).order_by(TransportAllocation.id.desc()).first()

        feedback_tickets = scope_model_query(
            GuardianFeedback.query.filter(GuardianFeedback.student_id == student.id),
            GuardianFeedback,
            include_branch=False,
        ).order_by(GuardianFeedback.id.desc()).limit(8).all()

    calendar_events = scope_model_query(
        AcademicEvent.query.filter(AcademicEvent.is_public == True),  # noqa: E712
        AcademicEvent,
        include_branch=False,
    ).order_by(AcademicEvent.start_date.asc()).limit(10).all()

    notices = scope_model_query(
        WebsiteNotice.query.filter(WebsiteNotice.is_published == True),  # noqa: E712
        WebsiteNotice,
        include_branch=False,
    ).order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc()).limit(8).all()

    pay_url = _safe_url(
        'payments.pay_portal',
        fallback=f"/pay?student_uid={student.student_uid}" if (student and student.student_uid) else "/pay",
        student_uid=(student.student_uid if student and student.student_uid else ''),
    )

    from app.models import PlatformSetting
    from app.services.voice_push_service import is_voice_push_active_for_tenant
    voice_push_active, _ = is_voice_push_active_for_tenant(setting=setting, tenant_id=current_tid)
    ps_row = PlatformSetting.query.order_by(PlatformSetting.id.asc()).first()
    android_apk_url = (ps_row.android_apk_url if ps_row else None) or ''
    open_voice_alert_id = (request.args.get('voice_alert') or '').strip()

    return render_template(
        'portal/parent_dashboard.html',
        student=student,
        setting=setting,
        results_published=results_published,
        attendance_summary=attendance_summary,
        fee_payments=fee_payments,
        due_summary=due_summary,
        class_routines=class_routines,
        exam_routines=exam_routines,
        homeworks=homeworks,
        latest_result=latest_result,
        hifz_entries=hifz_entries,
        student_leaves=student_leaves,
        transport_alloc=transport_alloc,
        feedback_tickets=feedback_tickets,
        calendar_events=calendar_events,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        notices=notices,
        pay_url=pay_url,
        safe_url=_safe_url,
        voice_push_active=voice_push_active,
        android_apk_url=android_apk_url,
        open_voice_alert_id=open_voice_alert_id,
    )


# =========================================================
# HOMEWORK BOARD
# =========================================================
@portal_bp.route('/portal/homework', methods=['GET', 'POST'])
@login_required
@module_required('portals_pwa')
def homework_list():
    from flask import g

    classes, sections, subjects, _ = _get_tenant_academic_lists(include_branch=True)
    class_ids = {c.id for c in classes}

    if request.method == 'POST':
        if not _is_staff_editor():
            flash('❌ Permission denied.', 'danger')
            return redirect(url_for('portal.homework_list'))

        title = (request.form.get('title') or '').strip()
        class_id = _safe_int(request.form.get('class_id'))
        section_id = _safe_int(request.form.get('section_id'))
        subject_id = _safe_int(request.form.get('subject_id'))
        due_date = (request.form.get('due_date') or '').strip()
        description = (request.form.get('description') or '').strip()

        if not title or not class_id:
            flash('⚠️ Title and Class are required.', 'warning')
            return redirect(url_for('portal.homework_list'))

        cls_obj = get_scoped_or_404(ClassLevel, class_id, include_branch=True)
        if section_id:
            sec_obj = Section.query.filter_by(id=section_id, class_id=cls_obj.id).first()
            if not sec_obj:
                section_id = None
        if subject_id:
            sub_obj = Subject.query.filter_by(id=subject_id, class_id=cls_obj.id).first()
            if not sub_obj:
                subject_id = None

        attachment_name = None
        file_obj = request.files.get('attachment')
        if file_obj and file_obj.filename:
            safe_name = secure_filename(file_obj.filename)
            ext = os.path.splitext(safe_name)[1].lower()
            allowed_hw_exts = {'.pdf', '.doc', '.docx', '.png', '.jpg', '.jpeg', '.webp', '.txt', '.xls', '.xlsx', '.ppt', '.pptx'}
            if not safe_name or ext not in allowed_hw_exts:
                flash('❌ অনুমোদিত ফাইল ফরম্যাট নয় (PDF, DOCX, XLSX, PPTX, TXT বা ছবি আপলোড করুন)।', 'danger')
                return redirect(url_for('portal.homework_list'))
            stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
            attachment_name = f"hw_{stamp}_{safe_name}"
            dest = os.path.join(get_uploads_dir(), attachment_name)
            file_obj.save(dest)

        hw = Homework(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            class_id=cls_obj.id,
            section_id=section_id,
            subject_id=subject_id,
            title=title[:200],
            description=description,
            due_date=due_date[:20] if due_date else None,
            attachment=attachment_name,
            teacher_id=current_user.id,
            teacher_name=current_user.name,
        )
        db.session.add(hw)
        db.session.commit()
        log_activity('HOMEWORK_CREATED', 'Homework', hw.id, f'Posted homework: {hw.title}')
        flash('✅ Homework posted successfully!', 'success')
        return redirect(url_for('portal.homework_list', class_id=cls_obj.id))

    filter_class_id = _safe_int(request.args.get('class_id'))
    filter_section_id = _safe_int(request.args.get('section_id'))
    filter_subject_id = _safe_int(request.args.get('subject_id'))

    hw_q = scope_model_query(Homework.query, Homework, include_branch=True)
    if filter_class_id and filter_class_id in class_ids:
        hw_q = hw_q.filter(Homework.class_id == filter_class_id)
    if filter_section_id:
        hw_q = hw_q.filter(Homework.section_id == filter_section_id)
    if filter_subject_id:
        hw_q = hw_q.filter(Homework.subject_id == filter_subject_id)

    homeworks = hw_q.order_by(Homework.id.desc()).all()

    return render_template(
        'portal/homework.html',
        homeworks=homeworks,
        classes=classes,
        sections=sections,
        subjects=subjects,
        selected_class=filter_class_id or '',
        selected_section=filter_section_id or '',
        selected_subject=filter_subject_id or '',
        can_edit=_is_staff_editor(),
    )


@portal_bp.route('/portal/homework/<int:id>/delete', methods=['POST'])
@login_required
@module_required('portals_pwa')
def delete_homework(id):
    hw = get_scoped_or_404(Homework, id, include_branch=True)
    if not (getattr(current_user, 'role', None) in ('admin', 'superadmin') or hw.teacher_id == current_user.id):
        abort(403)
    title = hw.title
    db.session.delete(hw)
    db.session.commit()
    log_activity('HOMEWORK_DELETED', 'Homework', id, f'Deleted homework: {title}')
    flash('🗑️ Homework deleted.', 'info')
    return redirect(request.referrer or url_for('portal.homework_list'))


# =========================================================
# CLASS & EXAM ROUTINES
# =========================================================
@portal_bp.route('/academic/routines', methods=['GET', 'POST'])
@login_required
@module_required('portals_pwa')
def routines():
    from flask import g

    classes, sections, subjects, exams = _get_tenant_academic_lists(include_branch=True)
    class_ids = {c.id for c in classes}
    exam_ids = {e.id for e in exams}

    if request.method == 'POST':
        if not _is_staff_editor():
            flash('❌ Permission denied.', 'danger')
            return redirect(url_for('portal.routines'))

        action = (request.form.get('action') or 'add_class_routine').strip()

        if action == 'add_exam_routine':
            exam_id = _safe_int(request.form.get('exam_id'))
            class_id = _safe_int(request.form.get('class_id'))
            subject_id = _safe_int(request.form.get('subject_id'))
            subject_name = (request.form.get('subject_name') or '').strip()
            exam_date = (request.form.get('exam_date') or '').strip()
            start_time = (request.form.get('start_time') or '').strip()
            end_time = (request.form.get('end_time') or '').strip()
            room_no = (request.form.get('room_no') or '').strip()

            if not exam_id or not class_id or not exam_date:
                flash('⚠️ Exam, Class, and Exam Date are required.', 'warning')
                return redirect(url_for('portal.routines', tab='exam'))

            exam_obj = get_scoped_or_404(Exam, exam_id, include_branch=True)
            cls_obj = get_scoped_or_404(ClassLevel, class_id, include_branch=True)
            if subject_id:
                sub_obj = Subject.query.filter_by(id=subject_id, class_id=cls_obj.id).first()
                if sub_obj and not subject_name:
                    subject_name = sub_obj.name
                elif not sub_obj:
                    subject_id = None

            er = ExamRoutine(
                tenant_id=getattr(g, 'current_tenant_id', None),
                branch_id=getattr(g, 'current_branch_id', None),
                exam_id=exam_obj.id,
                class_id=cls_obj.id,
                subject_id=subject_id,
                subject_name=subject_name[:100] if subject_name else None,
                exam_date=exam_date[:20],
                start_time=start_time[:15] if start_time else None,
                end_time=end_time[:15] if end_time else None,
                room_no=room_no[:30] if room_no else None,
            )
            db.session.add(er)
            db.session.commit()
            log_activity('EXAM_ROUTINE_ADDED', 'ExamRoutine', er.id, f'{cls_obj.name} - {exam_date}')
            flash('✅ Exam routine entry added!', 'success')
            return redirect(url_for('portal.routines', tab='exam', exam_id=exam_obj.id, class_id=cls_obj.id))

        # Default: add_class_routine
        class_id = _safe_int(request.form.get('class_id'))
        section_id = _safe_int(request.form.get('section_id'))
        day_of_week = (request.form.get('day_of_week') or 'Sunday').strip()
        period_no = _safe_int(request.form.get('period_no')) or 1
        start_time = (request.form.get('start_time') or '').strip()
        end_time = (request.form.get('end_time') or '').strip()
        subject_id = _safe_int(request.form.get('subject_id'))
        subject_name = (request.form.get('subject_name') or '').strip()
        teacher_name = (request.form.get('teacher_name') or '').strip()
        room_no = (request.form.get('room_no') or '').strip()

        if not class_id or not day_of_week:
            flash('⚠️ Class and Day are required.', 'warning')
            return redirect(url_for('portal.routines', tab='class'))

        cls_obj = get_scoped_or_404(ClassLevel, class_id, include_branch=True)
        if section_id:
            sec_obj = Section.query.filter_by(id=section_id, class_id=cls_obj.id).first()
            if not sec_obj:
                section_id = None
        if subject_id:
            sub_obj = Subject.query.filter_by(id=subject_id, class_id=cls_obj.id).first()
            if sub_obj and not subject_name:
                subject_name = sub_obj.name
            elif not sub_obj:
                subject_id = None

        cr = ClassRoutine(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            class_id=cls_obj.id,
            section_id=section_id,
            day_of_week=day_of_week[:15],
            period_no=period_no,
            start_time=start_time[:15] if start_time else None,
            end_time=end_time[:15] if end_time else None,
            subject_id=subject_id,
            subject_name=subject_name[:100] if subject_name else None,
            teacher_name=teacher_name[:100] if teacher_name else None,
            room_no=room_no[:30] if room_no else None,
        )
        db.session.add(cr)
        db.session.commit()
        log_activity('CLASS_ROUTINE_ADDED', 'ClassRoutine', cr.id, f'{cls_obj.name} - {day_of_week}')
        flash('✅ Class routine entry added!', 'success')
        return redirect(url_for('portal.routines', tab='class', class_id=cls_obj.id))

    active_tab = request.args.get('tab', 'class')
    if active_tab not in ('class', 'exam'):
        active_tab = 'class'

    filter_class_id = _safe_int(request.args.get('class_id'))
    filter_section_id = _safe_int(request.args.get('section_id'))
    filter_exam_id = _safe_int(request.args.get('exam_id'))
    filter_day = (request.args.get('day_of_week') or '').strip()

    cr_q = scope_model_query(ClassRoutine.query, ClassRoutine, include_branch=True)
    if filter_class_id and filter_class_id in class_ids:
        cr_q = cr_q.filter(ClassRoutine.class_id == filter_class_id)
    if filter_section_id:
        cr_q = cr_q.filter(ClassRoutine.section_id == filter_section_id)
    if filter_day:
        cr_q = cr_q.filter(ClassRoutine.day_of_week == filter_day)

    day_order = {d: idx for idx, d in enumerate(DAYS_OF_WEEK)}
    class_routines = sorted(
        cr_q.all(),
        key=lambda r: (r.class_id or 0, day_order.get(r.day_of_week, 99), r.period_no or 0, r.id),
    )

    er_q = scope_model_query(ExamRoutine.query, ExamRoutine, include_branch=True)
    if filter_exam_id and filter_exam_id in exam_ids:
        er_q = er_q.filter(ExamRoutine.exam_id == filter_exam_id)
    if filter_class_id and filter_class_id in class_ids:
        er_q = er_q.filter(ExamRoutine.class_id == filter_class_id)
    exam_routines = er_q.order_by(ExamRoutine.exam_date.asc(), ExamRoutine.start_time.asc(), ExamRoutine.id.asc()).all()

    return render_template(
        'portal/routines.html',
        active_tab=active_tab,
        days_of_week=DAYS_OF_WEEK,
        classes=classes,
        sections=sections,
        subjects=subjects,
        exams=exams,
        class_routines=class_routines,
        exam_routines=exam_routines,
        selected_class=filter_class_id or '',
        selected_section=filter_section_id or '',
        selected_exam=filter_exam_id or '',
        selected_day=filter_day,
        can_edit=_is_staff_editor(),
    )


@portal_bp.route('/academic/routines/class/<int:id>/delete', methods=['POST'])
@login_required
@module_required('portals_pwa')
def delete_class_routine(id):
    if not _is_staff_editor():
        abort(403)
    item = get_scoped_or_404(ClassRoutine, id, include_branch=True)
    db.session.delete(item)
    db.session.commit()
    log_activity('CLASS_ROUTINE_DELETED', 'ClassRoutine', id, 'Deleted class routine entry')
    flash('🗑️ Class routine entry deleted.', 'info')
    return redirect(request.referrer or url_for('portal.routines', tab='class'))


@portal_bp.route('/academic/routines/exam/<int:id>/delete', methods=['POST'])
@login_required
@module_required('portals_pwa')
def delete_exam_routine(id):
    if not _is_staff_editor():
        abort(403)
    item = get_scoped_or_404(ExamRoutine, id, include_branch=True)
    db.session.delete(item)
    db.session.commit()
    log_activity('EXAM_ROUTINE_DELETED', 'ExamRoutine', id, 'Deleted exam routine entry')
    flash('🗑️ Exam routine entry deleted.', 'info')
    return redirect(request.referrer or url_for('portal.routines', tab='exam'))
