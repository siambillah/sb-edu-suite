"""
Operations Blueprint — Phase 2 & Phase 3 Modules:
1. Daily Attendance & Monthly Summary (with Teacher Class Restrictions & Excel Export)
2. Testimonial / Transfer Certificate (TC) / Character Certificate Generator
3. Fee Collection & Printable Money Receipts (Office + Student Copy)
4. One-Click Full Backup & Safe Restore (.zip)
5. Activity / Audit Log Viewer
"""

import io
import json
import math
import os
from datetime import datetime
from urllib.parse import urlparse
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, send_file, current_app, g, jsonify, abort
)
from flask_login import login_required, current_user, login_user, logout_user
from sqlalchemy.orm import joinedload
from app import db
from app.models import (
    ClassLevel, Section, Exam, Student, Mark, SystemSetting,
    TeacherSubject, Attendance, AuditLog, FeePayment, User,
    PaymentTransaction, Voucher, ClassFeeStructure,
    format_roll_2digit, get_student_attendance_summary, log_activity
)
from app.paths import get_uploads_dir, tenant_db_exists
from app.services.auth_service import admin_required, accountant_or_admin_required, staff_required, superadmin_required
from app.services.governance_service import can_restore_backup
from app.services.tenant_service import scope_model_query, get_scoped_or_404, get_tenant_setting
from app.services.session_service import get_active_session_year, get_available_sessions
from app.services.accounting_service import create_credit_voucher_for_fee
from app.services.excel_handler import generate_xlsx_bytes
from app.services.backup_service import create_backup_zip_bytes, restore_backup_zip, create_local_auto_backup
from app.services.share_service import amount_to_words
from app.services.license_service import get_license_status, verify_license_key
from app.services.module_service import invalidate_module_cache, module_required
from app.services.demo_service import factory_reset_database, load_one_year_demo_data

operations_bp = Blueprint('operations', __name__)


def _ensure_db_admin_access():
    """Block non-superadmin DB-wide operations on non-default shared-DB tenants."""
    if getattr(current_user, 'role', None) == 'superadmin':
        return
    tenant = getattr(g, 'current_tenant', None)
    if tenant and tenant.slug != 'default' and tenant.id != 1 and not tenant_db_exists(tenant.slug):
        abort(403)


def _safe_referrer_url(fallback_url):
    ref = (request.referrer or '').strip()
    if not ref:
        return fallback_url
    parsed = urlparse(ref)
    if parsed.scheme in ('', 'http', 'https'):
        if not parsed.netloc or parsed.netloc == request.host:
            return ref
    return fallback_url


def safe_int(value):
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def safe_float(value, default=0.0):
    try:
        val = float(value)
        return val if math.isfinite(val) else default
    except (ValueError, TypeError):
        return default


def _get_allowed_classes_for_user(user):
    """অ্যাডমিনের জন্য সব ক্লাস, শিক্ষকের জন্য অ্যাসাইন করা ক্লাস (যদি থাকে)।"""
    if getattr(user, 'role', None) not in ('admin', 'superadmin', 'teacher'):
        return [], True
    scoped_classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    if getattr(user, 'role', None) in ('admin', 'superadmin'):
        return scoped_classes, False
    assignments = scope_model_query(
        TeacherSubject.query.filter_by(user_id=user.id),
        TeacherSubject,
        include_branch=False,
    ).all()
    if not assignments:
        return scoped_classes, False
    cids = {a.class_id for a in assignments}
    classes = [c for c in scoped_classes if c.id in cids]
    return classes, True


def _distinct_sessions():
    return get_available_sessions(reverse=True)


# =========================================================
# PHASE 2: DAILY STUDENT ATTENDANCE & MONTHLY SUMMARY
# =========================================================
@operations_bp.route('/attendance', methods=['GET', 'POST'])
@login_required
@staff_required
def attendance_entry():
    classes, is_restricted = _get_allowed_classes_for_user(current_user)
    allowed_cids = {c.id for c in classes}
    c_ids = [c.id for c in classes]
    sections = Section.query.filter(Section.class_id.in_(c_ids)).all() if c_ids else []
    sessions = _distinct_sessions()

    today_str = datetime.now().strftime('%Y-%m-%d')

    if request.method == 'POST':
        c_id = safe_int(request.form.get('class_id'))
        s_id = safe_int(request.form.get('section_id'))
        session_year = (request.form.get('session_year') or '').strip()
        att_date = (request.form.get('att_date') or today_str).strip()
        student_ids = request.form.getlist('student_ids')

        if not c_id:
            flash("⚠️ হাজিরা সেভ করতে ক্লাস নির্বাচন করুন।", "warning")
            return redirect(url_for('operations.attendance_entry'))

        if is_restricted and c_id not in allowed_cids:
            flash("❌ আপনার এই ক্লাসের হাজিরা নেওয়ার পারমিশন নেই!", "danger")
            return redirect(url_for('operations.attendance_entry'))

        cls_obj = get_scoped_or_404(ClassLevel, c_id)
        if s_id:
            valid_sec = Section.query.filter_by(id=s_id, class_id=c_id).first()
            if not valid_sec:
                s_id = None
        tid = getattr(g, 'current_tenant_id', None)
        bid = cls_obj.branch_id if cls_obj.branch_id is not None else getattr(g, 'current_branch_id', None)

        saved = 0
        present_cnt = 0
        absent_cnt = 0
        late_cnt = 0
        present_student_ids = []
        absent_student_ids = []

        parsed_st_ids = [sid for sid in (safe_int(x) for x in student_ids) if sid]
        allowed_st_ids = {
            r[0]
            for r in scope_model_query(Student.query, Student)
            .filter(Student.id.in_(parsed_st_ids), Student.class_id == c_id)
            .with_entities(Student.id)
            .all()
        } if parsed_st_ids else set()

        existing_att_map = {
            r.student_id: r
            for r in Attendance.query.filter(
                Attendance.student_id.in_(list(allowed_st_ids)),
                Attendance.date == att_date,
            ).all()
        } if allowed_st_ids else {}

        for st_id in parsed_st_ids:
            if st_id not in allowed_st_ids:
                continue
            status = request.form.get(f'status_{st_id}', 'Present')
            if status not in ('Present', 'Absent', 'Late'):
                status = 'Present'
            remarks = (request.form.get(f'remarks_{st_id}') or '').strip()[:150]

            rec = existing_att_map.get(st_id)
            if not rec:
                rec = Attendance(
                    tenant_id=tid,
                    branch_id=bid,
                    student_id=st_id,
                    class_id=c_id,
                    section_id=s_id,
                    date=att_date,
                    recorded_by=current_user.id,
                )
                db.session.add(rec)
                existing_att_map[st_id] = rec
            rec.status = status
            rec.remarks = remarks or None
            rec.class_id = c_id
            rec.section_id = s_id
            rec.recorded_by = current_user.id

            saved += 1
            if status == 'Present':
                present_cnt += 1
                present_student_ids.append(st_id)
            elif status == 'Absent':
                absent_cnt += 1
                absent_student_ids.append(st_id)
            else:
                late_cnt += 1
                present_student_ids.append(st_id)

        db.session.commit()
        cls_name = cls_obj.name if cls_obj else str(c_id)
        log_activity(
            "ATTENDANCE_SAVED",
            "Attendance",
            f"{cls_name}:{att_date}",
            f"Saved attendance for {saved} students (Present={present_cnt}, Late={late_cnt}, Absent={absent_cnt})"
        )
        vp_note = ''
        try:
            from app.services.voice_push_service import dispatch_attendance_voice_alerts
            vp_res = dispatch_attendance_voice_alerts(
                att_date=att_date,
                present_student_ids=present_student_ids,
                absent_student_ids=absent_student_ids,
                base_url=request.host_url.rstrip('/'),
            )
            if vp_res and vp_res.get('sent', 0) > 0:
                vp_note = f" | 📞 ফ্রি ভয়েস/পুশ অ্যালার্ট: {vp_res['sent']}"
        except Exception:
            pass
        flash(f"✅ {att_date} তারিখের হাজিরা সেভ হয়েছে! (মোট: {saved} | উপস্থিত: {present_cnt} | লেট: {late_cnt} | অনুপস্থিত: {absent_cnt}){vp_note}", "success")
        return redirect(url_for(
            'operations.attendance_entry',
            class_id=c_id, section_id=s_id or '', session_year=session_year, att_date=att_date
        ))

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    if 'session_year' in request.args:
        session_year = (request.args.get('session_year') or '').strip()
    else:
        session_year = get_active_session_year()
    att_date = (request.args.get('att_date') or today_str).strip()
    active_tab = request.args.get('tab', 'entry')
    report_month = (request.args.get('report_month') or datetime.now().strftime('%Y-%m')).strip()

    students = []
    existing_map = {}
    summary_rows = []

    if c_id and (not is_restricted or c_id in allowed_cids):
        q = scope_model_query(Student.query, Student).filter_by(class_id=c_id)
        if s_id:
            q = q.filter_by(section_id=s_id)
        if session_year:
            q = q.filter_by(session_year=str(session_year))
        students = q.order_by(db.cast(Student.roll_number, db.Integer).asc()).all()
        st_ids = [s.id for s in students]

        if active_tab == 'report':
            att_by_student = {sid: [] for sid in st_ids}
            if st_ids:
                aq = scope_model_query(Attendance.query, Attendance).filter(Attendance.student_id.in_(st_ids))
                if report_month and report_month != 'all':
                    aq = aq.filter(Attendance.date.like(f"{report_month}-%"))
                elif session_year:
                    aq = aq.filter(Attendance.date.like(f"{session_year}-%"))
                for rec in aq.all():
                    att_by_student.setdefault(rec.student_id, []).append(rec)

            for st in students:
                recs = att_by_student.get(st.id, [])
                tot = len(recs)
                p = sum(1 for r in recs if r.status == 'Present')
                l = sum(1 for r in recs if r.status == 'Late')
                a = sum(1 for r in recs if r.status == 'Absent')
                pct = round(((p + l) / tot) * 100.0, 1) if tot > 0 else 0.0
                summary_rows.append({
                    'student': st,
                    'total': tot,
                    'present': p,
                    'late': l,
                    'absent': a,
                    'percentage': pct,
                })

            if request.args.get('export') == 'excel':
                cls_obj = scope_model_query(ClassLevel.query.filter_by(id=c_id), ClassLevel).first()
                cname = cls_obj.name if cls_obj else f"Class_{c_id}"
                rows_xlsx = [
                    [f"Attendance Summary - {cname} ({report_month})"],
                    ["Student ID", "Roll", "Student Name", "Total Days", "Present", "Late", "Absent", "Attendance %"]
                ]
                for item in summary_rows:
                    rows_xlsx.append([
                        item['student'].student_uid or '',
                        item['student'].roll_number,
                        item['student'].name_en,
                        item['total'],
                        item['present'],
                        item['late'],
                        item['absent'],
                        f"{item['percentage']}%",
                    ])
                xlsx_io = generate_xlsx_bytes(f"Attendance_{cname}", rows_xlsx)
                return send_file(
                    xlsx_io,
                    mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    as_attachment=True,
                    download_name=f"Attendance_{cname}_{report_month}.xlsx"
                )
        else:
            if st_ids:
                recs = Attendance.query.filter(
                    Attendance.student_id.in_(st_ids),
                    Attendance.date == att_date
                ).all()
                existing_map = {r.student_id: r for r in recs}

    return render_template(
        'attendance.html',
        classes=classes,
        sections=sections,
        sessions=sessions,
        students=students,
        existing_map=existing_map,
        summary_rows=summary_rows,
        selected_class=c_id or '',
        selected_section=s_id or '',
        selected_session=session_year,
        att_date=att_date,
        active_tab=active_tab,
        report_month=report_month,
    )


# =========================================================
# PHASE 2: TESTIMONIAL, TC & CHARACTER CERTIFICATE GENERATOR
# =========================================================
@operations_bp.route('/reports/certificates', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def certificates():
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    sessions = _distinct_sessions()

    c_id = safe_int(request.args.get('class_id'))
    student_query = (request.args.get('student_query') or '').strip()
    cert_type = request.args.get('cert_type', 'testimonial')  # testimonial, tc, character
    if cert_type not in ('testimonial', 'tc', 'character'):
        cert_type = 'testimonial'
    lang = request.args.get('lang', 'en')
    if lang not in ('en', 'bn'):
        lang = 'en'
    issue_date = (request.args.get('issue_date') or datetime.now().strftime('%Y-%m-%d')).strip()
    conduct = (request.args.get('conduct') or 'Good').strip()
    leaving_reason = (request.args.get('leaving_reason') or 'Completion of academic session / Guardian request').strip()
    ref_no = (request.args.get('ref_no') or '').strip()

    student = None
    result_summary = None
    attendance_summary = None

    if student_query:
        from app.reports import find_student_by_roll_or_uid, compute_annual_class_results, compute_term_class_results
        active_sess = get_active_session_year()
        student = find_student_by_roll_or_uid(c_id, student_query, session_year=active_sess)
        if not student:
            student = find_student_by_roll_or_uid(c_id, student_query)
        if student:
            sess_yr = str(student.session_year or '2025')
            attendance_summary = get_student_attendance_summary(student.id, session_year=sess_yr)
            exams_q = scope_model_query(Exam.query, Exam, include_branch=False)
            exams = exams_q.filter_by(year=sess_yr).order_by(Exam.id.asc()).all()
            if not exams:
                exams = exams_q.order_by(Exam.id.asc()).all()
            if len(exams) >= 3:
                ann, _, _ = compute_annual_class_results(
                    student.class_id, exams[0].id, exams[1].id, exams[2].id, session_year=sess_yr
                )
                row = next((r for r in ann if r['id'] == student.id), None)
                if row and row['total_obtained'] > 0:
                    result_summary = {
                        'gpa': row['overall_gpa'],
                        'grade': row['overall_grade'],
                        'position': row['position'],
                        'exam_label': f"Annual Examination {sess_yr}",
                    }
            elif exams:
                trm, _, _ = compute_term_class_results(student.class_id, exams[-1].id, session_year=sess_yr)
                row = next((r for r in trm if r['id'] == student.id), None)
                if row and row['total_obtained'] > 0:
                    result_summary = {
                        'gpa': row['final_gpa'],
                        'grade': row['final_grade'],
                        'position': row['position'],
                        'exam_label': f"{exams[-1].name} ({exams[-1].year})",
                    }
            if not ref_no:
                prefix = {'testimonial': 'TEST', 'tc': 'TC', 'character': 'CHAR'}[cert_type]
                ref_no = f"{prefix}-{sess_yr}-{student.student_uid or student.id}"
        else:
            flash("❌ শিক্ষার্থী পাওয়া যায়নি! সঠিক Student ID বা Class + Roll দিন।", "warning")

    return render_template(
        'certificates.html',
        classes=classes,
        sessions=sessions,
        student=student,
        result_summary=result_summary,
        attendance_summary=attendance_summary,
        selected_class=c_id or '',
        student_query=student_query,
        cert_type=cert_type,
        lang=lang,
        issue_date=issue_date,
        conduct=conduct,
        leaving_reason=leaving_reason,
        ref_no=ref_no,
    )


# =========================================================
# PHASE 3: FEE COLLECTION & PRINTABLE MONEY RECEIPT
# =========================================================
def _generate_receipt_no(session_year, tenant_id=None):
    yr = str(session_year or datetime.now().year).strip()
    if tenant_id is not None and int(tenant_id) > 1:
        prefix = f"T{int(tenant_id)}-RCP-{yr}-"
    else:
        prefix = f"RCP-{yr}-"

    existing_rows = (
        db.session.query(FeePayment.receipt_no)
        .filter(FeePayment.receipt_no.like(f"{prefix}%"))
        .all()
    )
    max_seq = 0
    plen = len(prefix)
    for (rno,) in existing_rows:
        if rno and rno.startswith(prefix):
            tail = rno[plen:]
            if tail.isdigit() and int(tail) > max_seq:
                max_seq = int(tail)

    seq = max_seq + 1
    while True:
        cand = f"{prefix}{seq:04d}"
        if not FeePayment.query.filter_by(receipt_no=cand).first():
            return cand
        seq += 1


@operations_bp.route('/fees', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def fees_dashboard():
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    sessions = _distinct_sessions()
    today_str = datetime.now().strftime('%Y-%m-%d')

    if request.method == 'POST':
        student_query = (request.form.get('student_query') or '').strip()
        class_id = safe_int(request.form.get('class_id'))
        fee_type = (request.form.get('fee_type') or 'Monthly Tuition').strip()
        month_name = (request.form.get('month_name') or '').strip()
        raw_amount = (request.form.get('amount') or '').strip()
        amount_parsed = safe_float(raw_amount, default=None) if raw_amount else 0.0
        discount = max(0.0, safe_float(request.form.get('discount')))
        paid_raw = (request.form.get('paid_amount') or '').strip()
        paid_parsed = safe_float(paid_raw, default=None) if paid_raw else max(0.0, (amount_parsed or 0.0) - discount)
        payment_method = (request.form.get('payment_method') or 'Cash').strip()
        payment_date = (request.form.get('payment_date') or today_str).strip()
        remarks = (request.form.get('remarks') or '').strip()[:200]

        from app.reports import find_student_by_roll_or_uid
        active_sess = get_active_session_year()
        student = find_student_by_roll_or_uid(class_id, student_query, session_year=active_sess)
        if not student:
            student = find_student_by_roll_or_uid(class_id, student_query)
        if not student:
            flash("❌ শিক্ষার্থী পাওয়া যায়নি! সঠিক Student ID (যেমন: 20251001) অথবা Class ও Roll দিন।", "danger")
            return redirect(url_for('operations.fees_dashboard'))

        if amount_parsed is None or amount_parsed < 0 or paid_parsed is None or paid_parsed <= 0:
            flash("⚠️ অনুগ্রহ করে সঠিক টাকার পরিমাণ (Paid Amount) দিন।", "warning")
            return redirect(url_for('operations.fees_dashboard'))

        amount = amount_parsed
        paid_amount = paid_parsed

        tid = student.tenant_id if student.tenant_id is not None else getattr(g, 'current_tenant_id', None)
        bid = student.branch_id if student.branch_id is not None else getattr(g, 'current_branch_id', None)
        sess_yr = str(student.session_year or datetime.now().year)
        receipt_no = _generate_receipt_no(sess_yr, tenant_id=tid)
        payment = FeePayment(
            tenant_id=tid,
            branch_id=bid,
            receipt_no=receipt_no,
            student_id=student.id,
            session_year=sess_yr,
            fee_type=fee_type,
            month_name=month_name or None,
            amount=amount if amount > 0 else paid_amount,
            discount=max(0.0, discount),
            paid_amount=paid_amount,
            payment_method=payment_method,
            payment_date=payment_date,
            remarks=remarks or None,
            collected_by=current_user.name,
        )
        db.session.add(payment)
        db.session.commit()

        # Auto-create Credit Voucher (idempotent)
        voucher = create_credit_voucher_for_fee(payment, created_by=current_user.name)
        voucher_note = f" | Auto-Voucher: {voucher.voucher_no}" if voucher else ""

        log_activity(
            "FEE_COLLECTED",
            "FeePayment",
            receipt_no,
            f"Collected ৳{paid_amount:.2f} ({fee_type}) from {student.name_en} ({student.student_uid}){voucher_note}"
        )
        flash(f"✅ ফি রসিদ {receipt_no} সফলভাবে সংরক্ষিত হয়েছে (৳{paid_amount:.2f}){voucher_note}!", "success")
        return redirect(url_for('operations.fee_receipt', payment_id=payment.id))

    # Filters for Fee History
    filter_class = safe_int(request.args.get('filter_class'))
    filter_type = (request.args.get('filter_type') or '').strip()
    filter_month = (request.args.get('filter_month') or '').strip()
    filter_q = (request.args.get('q') or '').strip()
    setting = get_tenant_setting()
    active_sess = get_active_session_year(setting=setting)
    if 'filter_session' in request.args:
        filter_session = (request.args.get('filter_session') or '').strip()
    elif filter_q:
        filter_session = ''
    else:
        filter_session = active_sess

    q = (
        scope_model_query(FeePayment.query, FeePayment)
        .join(Student)
        .options(joinedload(FeePayment.student).joinedload(Student.class_info))
    )
    if filter_session and filter_session.lower() != 'all':
        q = q.filter(
            db.or_(FeePayment.session_year == filter_session, Student.session_year == filter_session)
        )
    if filter_class:
        q = q.filter(Student.class_id == filter_class)
    if filter_type:
        q = q.filter(FeePayment.fee_type == filter_type)
    if filter_month:
        q = q.filter(FeePayment.payment_date.like(f"{filter_month}%"))
    if filter_q:
        like_pat = f"%{filter_q}%"
        q = q.filter(
            db.or_(
                FeePayment.receipt_no.ilike(like_pat),
                Student.student_uid.ilike(like_pat),
                Student.name_en.ilike(like_pat),
                Student.roll_number.ilike(like_pat),
            )
        )

    total_collected = round(float(q.with_entities(db.func.coalesce(db.func.sum(FeePayment.paid_amount), 0.0)).scalar() or 0.0), 2)
    today_collected = round(float(q.filter(FeePayment.payment_date == today_str).with_entities(db.func.coalesce(db.func.sum(FeePayment.paid_amount), 0.0)).scalar() or 0.0), 2)
    if request.args.get('export') == 'excel':
        export_payments = q.order_by(FeePayment.id.desc()).all()
        rows_xlsx = [
            ["Fee Collection Report"],
            ["Receipt No", "Date", "Student ID", "Student Name", "Class", "Roll", "Fee Type", "Month", "Amount", "Discount", "Paid", "Method", "Collected By"]
        ]
        for p in export_payments:
            st = p.student
            rows_xlsx.append([
                p.receipt_no,
                p.payment_date,
                st.student_uid if st else '',
                st.name_en if st else '',
                st.class_info.name if (st and st.class_info) else '',
                st.roll_number if st else '',
                p.fee_type,
                p.month_name or '',
                p.amount,
                p.discount,
                p.paid_amount,
                p.payment_method,
                p.collected_by or '',
            ])
        xlsx_io = generate_xlsx_bytes("Fee_Collection", rows_xlsx)
        return send_file(
            xlsx_io,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f"Fee_Collection_{today_str}.xlsx"
        )

    payments = q.order_by(FeePayment.id.desc()).limit(250).all()

    fee_session = (request.args.get('fee_session') or active_sess).strip()
    fee_structs = scope_model_query(
        ClassFeeStructure.query.filter_by(session_year=fee_session),
        ClassFeeStructure,
    ).all()
    fee_structures_by_class = {fs.class_id: fs for fs in fee_structs}
    # Fallback to tenant-wide structure for same session, then latest session structure if current branch/session has none
    for c in classes:
        if c.id not in fee_structures_by_class:
            fallback_fs = scope_model_query(
                ClassFeeStructure.query.filter_by(class_id=c.id, session_year=fee_session),
                ClassFeeStructure,
                include_branch=False,
            ).order_by(ClassFeeStructure.id.desc()).first()
            if not fallback_fs:
                fallback_fs = scope_model_query(
                    ClassFeeStructure.query.filter_by(class_id=c.id),
                    ClassFeeStructure,
                ).order_by(ClassFeeStructure.id.desc()).first()
            if not fallback_fs:
                fallback_fs = scope_model_query(
                    ClassFeeStructure.query.filter_by(class_id=c.id),
                    ClassFeeStructure,
                    include_branch=False,
                ).order_by(ClassFeeStructure.id.desc()).first()
            if fallback_fs:
                fee_structures_by_class[c.id] = fallback_fs

    fee_structures_payload = {
        str(cid): {
            'monthly_fee': round(float(fs.monthly_fee or 0.0), 2),
            'exam_fee': round(float(fs.exam_fee or 0.0), 2),
            'admission_fee': round(float(fs.admission_fee or 0.0), 2),
            'session_fee': round(float(fs.session_fee or 0.0), 2),
            'other_fee': round(float(fs.other_fee or 0.0), 2),
            'other_fee_label': fs.other_fee_label or '',
        }
        for cid, fs in fee_structures_by_class.items()
    }

    voucher_ids = [p.voucher_id for p in payments if getattr(p, 'voucher_id', None)]
    vouchers_by_id = {}
    if voucher_ids:
        for v in Voucher.query.filter(Voucher.id.in_(voucher_ids)).all():
            vouchers_by_id[v.id] = v

    return render_template(
        'fees.html',
        classes=classes,
        sessions=sessions,
        fee_session=fee_session,
        fee_structures_by_class=fee_structures_by_class,
        fee_structures_payload=fee_structures_payload,
        fee_structures_json=json.dumps(fee_structures_payload, ensure_ascii=False),
        vouchers_by_id=vouchers_by_id,
        payments=payments,
        total_collected=total_collected,
        today_collected=today_collected,
        today_str=today_str,
        filter_class=filter_class or '',
        filter_session=filter_session,
        filter_type=filter_type,
        filter_month=filter_month,
        filter_q=filter_q,
    )


@operations_bp.route('/fees/class-structure', methods=['POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def save_class_fee_structure():
    setting = get_tenant_setting()
    session_year = (request.form.get('session_year') or get_active_session_year(setting=setting)).strip()[:10]
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)

    updated_count = 0
    for c in classes:
        monthly_fee = max(0.0, safe_float(request.form.get(f'monthly_fee_{c.id}'), 0.0))
        exam_fee = max(0.0, safe_float(request.form.get(f'exam_fee_{c.id}'), 0.0))
        admission_fee = max(0.0, safe_float(request.form.get(f'admission_fee_{c.id}'), 0.0))
        session_fee = max(0.0, safe_float(request.form.get(f'session_fee_{c.id}'), 0.0))
        other_fee = max(0.0, safe_float(request.form.get(f'other_fee_{c.id}'), 0.0))
        other_fee_label = (request.form.get(f'other_fee_label_{c.id}') or '').strip()[:120]

        fs = scope_model_query(
            ClassFeeStructure.query.filter_by(class_id=c.id, session_year=session_year),
            ClassFeeStructure,
        ).first()
        if not fs:
            if any(v > 0 for v in (monthly_fee, exam_fee, admission_fee, session_fee, other_fee)) or other_fee_label:
                fs = ClassFeeStructure(
                    tenant_id=tid,
                    branch_id=c.branch_id if c.branch_id is not None else bid,
                    class_id=c.id,
                    session_year=session_year,
                )
                db.session.add(fs)
            else:
                continue

        fs.monthly_fee = round(monthly_fee, 2)
        fs.exam_fee = round(exam_fee, 2)
        fs.admission_fee = round(admission_fee, 2)
        fs.session_fee = round(session_fee, 2)
        fs.other_fee = round(other_fee, 2)
        fs.other_fee_label = other_fee_label or None
        updated_count += 1

    db.session.commit()
    log_activity(
        "CLASS_FEE_STRUCTURE_UPDATED",
        "ClassFeeStructure",
        session_year,
        f"Updated class-wise fee structure for {updated_count} class(es) in session {session_year}"
    )
    flash(f"✅ সেশন {session_year}-এর ক্লাস-ভিত্তিক ফি সেটআপ সফলভাবে সংরক্ষিত হয়েছে ({updated_count}টি ক্লাস)!", "success")
    return redirect(url_for('operations.fees_dashboard', fee_session=session_year))


@operations_bp.route('/fees/receipt/<int:payment_id>')
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def fee_receipt(payment_id):
    payment = get_scoped_or_404(FeePayment, payment_id)
    words = amount_to_words(payment.paid_amount)
    linked_voucher = Voucher.query.get(payment.voucher_id) if getattr(payment, 'voucher_id', None) else None
    due_amount = max(0.0, round(float(payment.amount or 0.0) - float(payment.discount or 0.0) - float(payment.paid_amount or 0.0), 2))
    return render_template(
        'fee_receipt.html',
        payment=payment,
        amount_words=words,
        linked_voucher=linked_voucher,
        due_amount=due_amount,
    )


@operations_bp.route('/fees/delete/<int:payment_id>', methods=['POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def delete_fee_payment(payment_id):
    payment = get_scoped_or_404(FeePayment, payment_id)
    rno = payment.receipt_no
    amt = payment.paid_amount

    # FK-safe cleanup (PRAGMA foreign_keys=ON compliance)
    PaymentTransaction.query.filter_by(fee_payment_id=payment.id).update(
        {PaymentTransaction.fee_payment_id: None}, synchronize_session=False
    )
    linked_vouchers = Voucher.query.filter_by(ref_type='FeePayment', ref_id=payment.id).all()
    if payment.voucher_id and not any(v.id == payment.voucher_id for v in linked_vouchers):
        v_extra = Voucher.query.get(payment.voucher_id)
        if v_extra:
            linked_vouchers.append(v_extra)
    if linked_vouchers:
        v_ids = [v.id for v in linked_vouchers]
        PaymentTransaction.query.filter(PaymentTransaction.voucher_id.in_(v_ids)).update(
            {PaymentTransaction.voucher_id: None}, synchronize_session=False
        )
        payment.voucher_id = None
        for v in linked_vouchers:
            db.session.delete(v)

    db.session.delete(payment)
    db.session.commit()
    log_activity("FEE_DELETED", "FeePayment", rno, f"Deleted fee receipt {rno} (৳{amt:.2f})")
    flash(f"🗑️ রসিদ {rno} মুছে ফেলা হয়েছে।", "info")
    return redirect(url_for('operations.fees_dashboard'))


# =========================================================
# PHASE 3: ONE-CLICK DATABASE BACKUP & RESTORE
# =========================================================
@operations_bp.route('/admin/backup/download', methods=['GET'])
@login_required
@admin_required
def download_backup():
    _ensure_db_admin_access()
    stats = {
        "students": Student.query.count(),
        "marks": Mark.query.count(),
        "attendance": Attendance.query.count(),
        "fees": FeePayment.query.count(),
    }
    buf = create_backup_zip_bytes(current_app, stats=stats)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_activity("BACKUP_DOWNLOADED", "System", ts, f"Downloaded full backup ZIP ({stats})")
    return send_file(
        buf,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f"sb_result_backup_{ts}.zip"
    )


@operations_bp.route('/admin/backup/restore', methods=['POST'])
@login_required
@admin_required
def restore_backup():
    _ensure_db_admin_access()
    if not can_restore_backup(current_user):
        flash("🔒 ব্যাকআপ রিস্টোর শুধুমাত্র SuperAdmin অথবা অনুমোদিত টেন্যান্টে করা যাবে।", "danger")
        return redirect(url_for('main.settings'))
    backup_file = request.files.get('backup_zip')
    if not backup_file or not backup_file.filename:
        flash("⚠️ অনুগ্রহ করে একটি `.zip` ব্যাকআপ ফাইল নির্বাচন করুন।", "warning")
        return redirect(url_for('main.settings'))

    actor_id = None
    actor_name = None
    actor_role = None
    try:
        if current_user and getattr(current_user, 'is_authenticated', False):
            actor_id = current_user.id
            actor_name = current_user.username
            actor_role = getattr(current_user, 'role', None)
    except Exception:
        pass

    ok, msg = restore_backup_zip(current_app, db, backup_file)
    if ok:
        restored_actor = None
        if actor_id is not None:
            restored_actor = db.session.get(User, actor_id)
        if restored_actor is None and actor_name:
            restored_actor = User.query.filter_by(username=actor_name).first()
        if restored_actor is not None:
            if getattr(restored_actor, 'role', None) == 'superadmin' and actor_role != 'superadmin':
                logout_user()
            else:
                login_user(restored_actor)
                actor_id = restored_actor.id
                actor_name = restored_actor.username
        log_activity(
            "BACKUP_RESTORED",
            "System",
            backup_file.filename,
            msg,
            user_id_override=actor_id,
            username_override=actor_name or 'System',
        )
        flash(f"✅ {msg}", "success")
    else:
        flash(f"❌ Restore ব্যর্থ হয়েছে: {msg}", "danger")
    return redirect(url_for('main.settings'))


@operations_bp.route('/admin/backup/auto-snapshot', methods=['POST'])
@login_required
@admin_required
def auto_backup_snapshot():
    _ensure_db_admin_access()
    res = create_local_auto_backup(current_app, keep_last=7)
    log_activity(
        "AUTO_BACKUP_SNAPSHOT",
        "System",
        res.get('filename', ''),
        f"Local snapshot saved (pruned={res.get('pruned', 0)}, google_synced={res.get('google_synced', False)})",
    )
    if request.is_json or request.args.get('format') == 'json':
        return jsonify(res)
    flash(f"✅ Auto snapshot saved: {res.get('filename')}", "success")
    return redirect(_safe_referrer_url(url_for('main.settings')))


# =========================================================
# PHASE 3: ACTIVITY / AUDIT LOG VIEWER
# =========================================================
@operations_bp.route('/admin/audit-logs', methods=['GET'])
@login_required
@admin_required
def audit_logs():
    action_filter = (request.args.get('action') or '').strip()
    user_filter = (request.args.get('username') or '').strip()
    q_text = (request.args.get('q') or '').strip()

    q = scope_model_query(AuditLog.query, AuditLog)
    if action_filter:
        q = q.filter(AuditLog.action == action_filter)
    if user_filter:
        q = q.filter(AuditLog.username == user_filter)
    if q_text:
        pat = f"%{q_text}%"
        q = q.filter(
            db.or_(
                AuditLog.details.ilike(pat),
                AuditLog.entity_id.ilike(pat),
                AuditLog.action.ilike(pat),
            )
        )

    logs = q.order_by(AuditLog.id.desc()).limit(300).all()
    scoped_base = scope_model_query(AuditLog.query, AuditLog)
    actions = sorted({r[0] for r in scoped_base.with_entities(AuditLog.action).distinct().all() if r[0]})
    usernames = sorted({r[0] for r in scoped_base.with_entities(AuditLog.username).distinct().all() if r[0]})

    return render_template(
        'audit_logs.html',
        logs=logs,
        actions=actions,
        usernames=usernames,
        action_filter=action_filter,
        user_filter=user_filter,
        q_text=q_text,
    )


# =========================================================
# COMMERCIAL LICENSE ACTIVATION & TRIAL PAGE
# =========================================================
@operations_bp.route('/license', methods=['GET', 'POST'])
@login_required
def license_page():
    setting = get_tenant_setting()
    is_admin_user = current_user.role in ('admin', 'superadmin')

    if request.method == 'POST':
        if not is_admin_user:
            flash('❌ শুধু অ্যাডমিন লাইসেন্স পরিবর্তন করতে পারবেন।', 'danger')
            return redirect(url_for('operations.license_page'))

        if not setting:
            setting = SystemSetting(
                tenant_id=getattr(g, 'current_tenant_id', None),
                branch_id=getattr(g, 'current_branch_id', None),
            )
            db.session.add(setting)
            db.session.commit()

        if request.form.get('action') == 'deactivate':
            setting.license_key = None
            db.session.commit()
            invalidate_module_cache()
            log_activity("LICENSE_REMOVED", "License", "System", "Removed active license key")
            flash('ℹ️ লাইসেন্স কী মুছে ফেলা হয়েছে। এখন Trial Mode চালু আছে।', 'info')
            return redirect(url_for('operations.license_page'))

        raw_key = (request.form.get('license_key') or '').strip()
        ok, payload, msg = verify_license_key(raw_key)
        if not ok:
            flash(f'❌ License Activation Failed: {msg}', 'danger')
            return redirect(url_for('operations.license_page'))

        setting.license_key = raw_key
        if payload and payload.get('lock_school') and payload.get('school'):
            setting.school_name = payload['school']
        db.session.commit()
        invalidate_module_cache()
        log_activity("LICENSE_ACTIVATED", "License", payload.get('plan', 'PRO'), f"Activated license ({payload.get('exp', 'LIFETIME')})")
        flash(f'✅ License Activated Successfully! Plan: {payload.get("plan", "PRO")} | Valid: {payload.get("exp", "LIFETIME")}', 'success')
        return redirect(url_for('main.index'))

    lic_info = get_license_status(setting=setting, db_ext=db)
    current_key = (setting.license_key or '') if (setting and is_admin_user) else ''
    return render_template('license.html', license_info=lic_info, current_key=current_key)


# =========================================================
# FIRST-TIME SCHOOL SETUP WIZARD, FACTORY RESET & 1-YEAR DEMO DATA
# =========================================================
@operations_bp.route('/setup-wizard', methods=['GET', 'POST'])
@login_required
@admin_required
def setup_wizard():
    setting = get_tenant_setting()
    if not setting:
        setting = SystemSetting(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            setup_completed=False,
        )
        db.session.add(setting)
        db.session.commit()

    if request.method == 'POST':
        start_mode = request.form.get('start_mode', 'fresh')
        active_sess = (request.form.get('active_session') or '2026').strip()
        school_name = (request.form.get('school_name') or setting.school_name or 'Your School Name').strip()
        school_address = (request.form.get('school_address') or setting.school_address or '').strip()

        if start_mode == 'demo':
            load_one_year_demo_data(db, session_year=active_sess)
            setting = get_tenant_setting()
        else:
            if scope_model_query(Student.query, Student, include_branch=False).count() == 0 and scope_model_query(ClassLevel.query, ClassLevel, include_branch=False).count() == 0:
                factory_reset_database(db, clear_google=False, create_skeleton=True, launch_wizard=False, session_year=active_sess)
                setting = get_tenant_setting()

        lic = get_license_status(setting=setting, db_ext=db)
        if not (lic.get('school_locked') and lic.get('locked_school_name')):
            if school_name and start_mode != 'demo':
                setting.school_name = school_name
        if school_address and start_mode != 'demo':
            setting.school_address = school_address
        setting.active_session = active_sess
        setting.setup_completed = True
        if 'language' in request.form:
            lang_val = (request.form.get('language') or 'en').strip().lower()
            if lang_val in ('en', 'bn'):
                setting.language = lang_val
        if 'phone' in request.form:
            setting.phone = (request.form.get('phone') or '').strip()[:30] or None
        if 'email' in request.form:
            setting.email = (request.form.get('email') or '').strip()[:120] or None

        from app.services.media_service import save_compressed_image
        upload_dir = get_uploads_dir()
        tid = getattr(g, 'current_tenant_id', None)
        t_prefix = f"t{tid}_" if tid else ""
        logo_file = request.files.get('school_logo')
        if logo_file and logo_file.filename:
            ext = os.path.splitext(secure_filename(logo_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                fname = f"{t_prefix}school_logo{ext}"
                save_compressed_image(logo_file, os.path.join(upload_dir, fname), max_size=(800, 800))
                setting.school_logo = f"uploads/{fname}"

        sig_file = request.files.get('principal_signature')
        if sig_file and sig_file.filename:
            ext = os.path.splitext(secure_filename(sig_file.filename))[1].lower()
            if ext in ['.png', '.jpg', '.jpeg', '.webp']:
                fname = f"{t_prefix}principal_signature{ext}"
                save_compressed_image(sig_file, os.path.join(upload_dir, fname), max_size=(800, 800))
                setting.principal_signature = f"uploads/{fname}"

        new_pw = (request.form.get('new_password') or '').strip()
        if new_pw:
            if len(new_pw) < 6:
                flash('⚠️ পাসওয়ার্ড কমপক্ষে ৬ অক্ষরের হতে হবে (পুরানো পাসওয়ার্ড অপরিবর্তিত আছে)।', 'warning')
            else:
                current_user.password_hash = generate_password_hash(new_pw)

        db.session.commit()
        log_activity("SETUP_WIZARD_COMPLETED", "System", start_mode, f"Completed School Setup Wizard (mode={start_mode})")
        flash('✅ আপনার স্কুলের সেটাপ সফলভাবে সম্পন্ন হয়েছে!', 'success')
        return redirect(url_for('main.index', session_year=active_sess))

    return render_template('setup_wizard.html', setting=setting)


@operations_bp.route('/admin/factory-reset', methods=['POST'])
@login_required
@superadmin_required
def admin_factory_reset():
    _ensure_db_admin_access()
    confirm_text = (request.form.get('confirm_reset') or '').strip().upper()
    if confirm_text != 'RESET':
        flash('⚠️ নিশ্চিত করতে বক্সে `RESET` লিখে সাবমিট করুন।', 'warning')
        return redirect(url_for('main.settings'))

    clear_google = bool(request.form.get('clear_google'))
    session_year = (request.form.get('reset_session') or '2026').strip()
    factory_reset_database(db, clear_google=clear_google, create_skeleton=True, launch_wizard=True, session_year=session_year)
    log_activity("FACTORY_RESET", "System", session_year, f"Factory reset completed (clear_google={clear_google})")
    flash('✅ সব পুরোনো ডাটা মুছে ফেলা হয়েছে! এখন নতুন স্কুলের তথ্য সেটাপ করুন।', 'success')
    return redirect(url_for('operations.setup_wizard'))


@operations_bp.route('/admin/load-demo', methods=['POST'])
@login_required
@superadmin_required
def admin_load_demo():
    _ensure_db_admin_access()
    session_year = (request.form.get('demo_session') or '2026').strip()
    summary = load_one_year_demo_data(db, session_year=session_year)
    log_activity("DEMO_DATA_LOADED", "System", session_year, f"Loaded 1-year demo dataset: {summary}")
    flash(
        f'🎓 ১ বছরের সম্পূর্ণ ডেমো ডাটা লোড হয়েছে! ({summary["classes"]} ক্লাস, {summary["students"]} শিক্ষার্থী, '
        f'{summary["marks"]} মার্কস, {summary["attendance_days"]} দিনের হাজিরা এবং {summary["receipts"]}টি ফি রসিদ)',
        'success'
    )
    return redirect(url_for('main.index', session_year=session_year))


# =========================================================
# SAMPLE EXCEL (.xlsx) IMPORT TEMPLATES DOWNLOAD
# =========================================================
@operations_bp.route('/templates/sample-excel/<kind>')
@login_required
def download_sample_excel(kind):
    """বাল্ক ইমপোর্টের জন্য রেডিমেড ডেমো এক্সেল (.xlsx) টেমপ্লেট ডাউনলোড।"""
    if kind == 'students':
        rows = [
            ["Roll", "Student Name (English)", "Class ID (1=Play, 2=Nursery, 3=One)", "Guardian Phone"],
            ["01", "Ayman Rahman", "1", "01711000001"],
            ["02", "Tasnim Akter", "1", "01711000002"],
            ["03", "Tawsif Ahmed", "1", "01711000003"],
        ]
        buf = generate_xlsx_bytes("Students_Sample", rows)
        fname = "Sample_Students_Import.xlsx"
    elif kind == 'marks':
        rows = [
            ["Roll or Student ID", "Monthly Mark (30)", "Semester Mark (70)", "Absent (Yes/No)"],
            ["01", 27, 62, "No"],
            ["02", 25, 58, "No"],
            ["03", 0, 0, "Yes"],
        ]
        buf = generate_xlsx_bytes("Marks_Sample", rows)
        fname = "Sample_Marks_Import.xlsx"
    elif kind == 'workbook':
        # 2025/2026 Multi-sheet workbook sample (Student Info + Bangla + English)
        import zipfile
        from xml.sax.saxutils import escape

        sheets = [
            ("Student Info", [
                ["SB EduSuite — Multi-Sheet Import Workbook"],
                ["", "", "", "", "", "", "", "", "Play"],
                ["Roll", "Name", "Student ID", "Father Name", "Mother Name", "", "", "", "", "Phone", "", "Blood Group", "", "Session"],
                ["01", "Ayman Rahman", "20261001", "Md. Karim", "Mst. Nasrin", "", "", "", "", "01711000001", "", "A+", "", "2026"],
                ["02", "Tasnim Akter", "20261002", "Md. Hasan", "Mst. Salma", "", "", "", "", "01711000002", "", "B+", "", "2026"],
            ]),
            ("Bangla", [
                ["Bangla Marks Sheet"],
                [""],
                ["Roll", "Name", "1st Monthly", "1st Sem", "2nd Monthly", "2nd Sem", "3rd Monthly", "3rd Sem"],
                ["01", "Ayman Rahman", 28, 63, 27, 64, 29, 66],
                ["02", "Tasnim Akter", 25, 58, 26, 60, 27, 62],
            ]),
            ("English", [
                ["English Marks Sheet"],
                [""],
                ["Roll", "Name", "1st Monthly", "1st Sem", "2nd Monthly", "2nd Sem", "3rd Monthly", "3rd Sem"],
                ["01", "Ayman Rahman", 26, 60, 28, 62, 27, 65],
                ["02", "Tasnim Akter", 24, 55, 25, 57, 26, 59],
            ]),
        ]

        def _col_let(idx):
            res = ""
            while idx > 0:
                idx, rem = divmod(idx - 1, 26)
                res = chr(65 + rem) + res
            return res

        def _build_sheet_xml(rows_data):
            body = []
            for r_i, row in enumerate(rows_data, start=1):
                cells = []
                for c_i, val in enumerate(row, start=1):
                    ref = f"{_col_let(c_i)}{r_i}"
                    if isinstance(val, (int, float)):
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
                body.append(f'<row r="{r_i}">{"".join(cells)}</row>')
            return (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(body)}</sheetData></worksheet>'
            )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            overrides = [
                '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            ]
            wb_sheets = []
            wb_rels = []
            for idx, (sname, srows) in enumerate(sheets, start=1):
                zf.writestr(f"xl/worksheets/sheet{idx}.xml", _build_sheet_xml(srows))
                overrides.append(
                    f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                )
                wb_sheets.append(f'<sheet name="{escape(sname)}" sheetId="{idx}" r:id="rId{idx}"/>')
                wb_rels.append(
                    f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
                )
            zf.writestr(
                "[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                + "".join(overrides) + '</Types>'
            )
            zf.writestr(
                "_rels/.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                '</Relationships>'
            )
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(wb_rels) + '</Relationships>'
            )
        buf.seek(0)
        fname = "Sample_MultiSheet_Class_Workbook.xlsx"
    else:
        flash('Invalid sample template requested.', 'warning')
        return redirect(url_for('students.students_list'))

    return send_file(
        buf,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=fname
    )
