import io
import os
import re
import zipfile
from PIL import Image
from werkzeug.utils import secure_filename
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, g, session
from flask_login import login_required
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from app import db
from app.models import (
    ClassLevel, Section, Subject, Exam, Student, Mark, SystemSetting,
    Attendance, FeePayment, OnlineAdmission, PaymentTransaction,
    HifzProgress, HostelAllocation, StudentLeaveRequest, LibraryIssue,
    StudentFeeWaiver, TransportAllocation, InventoryTransaction, GuardianFeedback,
    ParentDeviceToken, VoiceAlertLog,
    format_roll_2digit, get_class_code_for_id, generate_student_uid, log_activity
)
from app.paths import get_uploads_dir
from app.services.excel_handler import read_xlsx_sheets, col_dict_to_list
from app.services.license_service import get_license_status
from app.services.media_service import save_compressed_image
from app.services.auth_service import admin_required, staff_required
from app.services.tenant_service import scope_model_query, get_scoped_or_404, get_tenant_setting
from app.services.session_service import get_active_session_year, get_available_sessions

students_bp = Blueprint('students', __name__)


def _resolve_write_branch_id(class_id=None):
    if class_id:
        cls_obj = ClassLevel.query.get(int(class_id))
        if cls_obj and cls_obj.branch_id is not None:
            return cls_obj.branch_id
    bid = getattr(g, 'current_branch_id', None)
    if bid is None:
        avail = getattr(g, 'available_branches', []) or []
        if avail:
            main_b = next((b for b in avail if b.is_main), avail[0])
            bid = main_b.id
    return bid


def safe_int(value):
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def safe_float(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return 0.0


def get_next_roll_for_class(class_id, session_year='2026', section_id=None):
    """নির্ধারিত ক্লাসের পরবর্তী ২-ডিজিট রোল নম্বর বের করে।"""
    if not class_id:
        return "01"
    query = scope_model_query(Student.query, Student).filter_by(class_id=int(class_id))
    if session_year:
        query = query.filter_by(session_year=str(session_year))
    if section_id:
        query = query.filter_by(section_id=int(section_id))
    existing = query.all()
    max_roll = 0
    for st in existing:
        r = safe_int(st.roll_number)
        if r and r > max_roll:
            max_roll = r
    return f"{max_roll + 1:02d}"


@students_bp.route('/api/next-student-id')
@login_required
@admin_required
def api_next_student_id():
    class_id = safe_int(request.args.get('class_id'))
    session_year = (request.args.get('session_year') or get_active_session_year()).strip() or get_active_session_year()
    roll_input = request.args.get('roll_number', '').strip()
    student_id = safe_int(request.args.get('student_id'))

    if not class_id:
        return jsonify({'roll_number': '', 'student_uid': ''})

    get_scoped_or_404(ClassLevel, class_id)

    if not roll_input:
        roll_2d = get_next_roll_for_class(class_id, session_year)
    else:
        roll_2d = format_roll_2digit(roll_input)

    uid = generate_student_uid(session_year, class_id, roll_2d, exclude_student_id=student_id)
    return jsonify({
        'roll_number': roll_2d,
        'student_uid': uid,
        'class_code': get_class_code_for_id(class_id)
    })


@students_bp.route('/students')
@login_required
@staff_required
def students_list():
    students = (
        scope_model_query(Student.query, Student)
        .options(joinedload(Student.class_info), joinedload(Student.section))
        .order_by(
            Student.session_year.desc(),
            Student.class_id.asc(),
            db.cast(Student.roll_number, db.Integer).asc()
        )
        .all()
    )
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    return render_template('students_list.html', students=students, classes=classes)


@students_bp.route('/students/promote', methods=['GET', 'POST'])
@login_required
@admin_required
def promote_students():
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_map = {c.id: c for c in classes}
    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()

    if request.method == 'POST':
        from_session = (request.form.get('from_session') or '2025').strip()
        to_session = (request.form.get('to_session') or '2026').strip()
        target_class_filter = safe_int(request.form.get('from_class_id'))
        explicit_to_class = safe_int(request.form.get('to_class_id'))
        roll_rule = (request.form.get('roll_mode') or request.form.get('roll_rule') or 'merit').strip().lower()
        if roll_rule not in ('merit', 'keep'):
            roll_rule = 'merit'
        raw_create_exams = request.form.get('create_2026_exams')
        create_exams = True if raw_create_exams is None else (raw_create_exams in ('on', '1', 'true', 'yes'))

        if from_session == to_session:
            flash('❌ Source Session এবং Target Session একই হতে পারবে না!', 'danger')
            return redirect(url_for('students.promote_students'))

        if target_class_filter and target_class_filter not in class_map:
            flash('❌ নির্বাচিত Source ক্লাসটি পাওয়া যায়নি।', 'danger')
            return redirect(url_for('students.promote_students'))
        if explicit_to_class and explicit_to_class not in class_map:
            flash('❌ নির্বাচিত Target ক্লাসটি পাওয়া যায়নি।', 'danger')
            return redirect(url_for('students.promote_students'))

        # নতুন সেশনের জন্য ৩টি পরীক্ষা অটো তৈরি করা (যদি ঐ সেশনে কোনো পরীক্ষা না থাকে)
        exams_base_q = scope_model_query(Exam.query, Exam)
        if create_exams and exams_base_q.filter_by(year=to_session).count() == 0:
            setting = get_tenant_setting()
            is_bn_madrasa = bool(
                setting
                and (getattr(setting, 'institution_type', None) or '').strip().lower() == 'madrasa'
                and (getattr(setting, 'language', None) or '').strip().lower() == 'bn'
            )
            default_exams = (
                [('১ম সাময়িক পরীক্ষা', 25), ('২য় সাময়িক পরীক্ষা', 25), ('বার্ষিক পরীক্ষা', 50)]
                if is_bn_madrasa
                else [('1st Semester', 25), ('2nd Semester', 25), ('3rd Semester', 50)]
            )
            for ex_name, wt in default_exams:
                exists_ex = exams_base_q.filter_by(name=ex_name, year=to_session).first()
                if not exists_ex:
                    db.session.add(Exam(
                        tenant_id=tid,
                        branch_id=bid,
                        name=ex_name,
                        year=to_session,
                        term_weight=wt,
                    ))
            db.session.flush()

        from app.reports import compute_annual_class_results
        exams_from = exams_base_q.filter_by(year=from_session).order_by(Exam.id.asc()).all()
        if len(exams_from) < 3:
            exams_from = exams_base_q.order_by(Exam.id.asc()).all()

        # Pre-load existing target-session markers to avoid duplicate re-promotion while allowing same-name peers
        existing_rows = (
            scope_model_query(Student.query, Student, include_branch=False)
            .filter_by(session_year=str(to_session))
            .with_entities(Student.name_en, Student.class_id, Student.previous_class, Student.father_name)
            .all()
        )
        existing_prev_keys = {(r[2], r[1]) for r in existing_rows if r[2]}
        existing_identity_keys = {(r[0], r[3] or '', r[1]) for r in existing_rows}

        def _cls_sort_key(c):
            code_num = safe_int(c.class_code)
            return (0 if code_num is not None else 1, code_num if code_num is not None else 9999, c.id)

        # Build next_class_map per branch so "All Branches" never promotes across different branches
        by_branch = {}
        for c in classes:
            by_branch.setdefault(c.branch_id, []).append(c)
        next_class_map = {}
        ordered_classes = []
        for _b_key, b_classes in by_branch.items():
            b_sorted = sorted(b_classes, key=_cls_sort_key)
            ordered_classes.extend(b_sorted)
            for i in range(len(b_sorted) - 1):
                next_class_map[b_sorted[i].id] = b_sorted[i + 1].id

        if target_class_filter and explicit_to_class:
            next_class_map[target_class_filter] = explicit_to_class

        source_classes = [target_class_filter] if target_class_filter else [c.id for c in ordered_classes if c.id in next_class_map]
        promoted_count = 0
        skipped_count = 0

        for src_cid in source_classes:
            next_cid = next_class_map.get(src_cid)
            if not next_cid or next_cid not in class_map:
                continue
            src_cls_name = class_map[src_cid].name
            next_cls_obj = class_map[next_cid]

            src_students = (
                scope_model_query(Student.query, Student)
                .filter_by(class_id=src_cid, session_year=str(from_session))
                .order_by(db.cast(Student.roll_number, db.Integer).asc())
                .all()
            )
            if not src_students:
                continue

            # মেরিট পজিশন অনুযায়ী সাজানো (যদি ফাইনাল রেজাল্ট থাকে)
            merit_order = []
            if roll_rule == 'merit' and len(exams_from) >= 3:
                ann_res, _, _ = compute_annual_class_results(
                    src_cid, exams_from[0].id, exams_from[1].id, exams_from[2].id,
                    session_year=from_session
                )
                # যাদের রেজাল্ট আছে তারা র‍্যাঙ্ক অনুযায়ী আগে, বাকিরা আগের রোল অনুযায়ী পরে
                ann_res.sort(key=lambda x: (
                    0 if x.get('rank') else 1,
                    x.get('rank') or 9999,
                    safe_int(x.get('roll')) or 9999
                ))
                st_by_id = {s.id: s for s in src_students}
                for r in ann_res:
                    if r['id'] in st_by_id:
                        merit_order.append((st_by_id[r['id']], r.get('position', '-')))
            else:
                for s in src_students:
                    merit_order.append((s, '-'))

            for idx, (old_st, pos_str) in enumerate(merit_order, start=1):
                prev_info = f"{src_cls_name} ({from_session} | Old ID: {old_st.student_uid or old_st.roll_number} | Merit: {pos_str})"
                ident_key = (old_st.name_en, old_st.father_name or '', next_cid)
                if (prev_info, next_cid) in existing_prev_keys or ident_key in existing_identity_keys:
                    skipped_count += 1
                    continue

                new_roll = f"{idx:02d}" if roll_rule == 'merit' else format_roll_2digit(old_st.roll_number)
                st_tid = old_st.tenant_id if old_st.tenant_id is not None else tid
                st_bid = (
                    next_cls_obj.branch_id
                    if next_cls_obj.branch_id is not None
                    else (old_st.branch_id if old_st.branch_id is not None else _resolve_write_branch_id(next_cid))
                )
                new_uid = generate_student_uid(to_session, next_cid, new_roll, tenant_id=st_tid)

                promoted_st = Student(
                    tenant_id=st_tid,
                    branch_id=st_bid,
                    student_uid=new_uid,
                    session_year=str(to_session),
                    name_en=old_st.name_en,
                    name_bn=old_st.name_bn,
                    roll_number=new_roll,
                    class_id=next_cid,
                    section_id=None,
                    previous_class=prev_info,
                    photo=old_st.photo,
                    dob=old_st.dob,
                    gender=old_st.gender,
                    religion=old_st.religion,
                    blood_group=old_st.blood_group,
                    father_name=old_st.father_name,
                    mother_name=old_st.mother_name,
                    guardian_name=old_st.guardian_name,
                    phone=old_st.phone,
                    guardian_phone=old_st.guardian_phone,
                    address=old_st.address,
                    status='Active'
                )
                db.session.add(promoted_st)
                db.session.flush()
                existing_prev_keys.add((prev_info, next_cid))
                existing_identity_keys.add(ident_key)
                promoted_count += 1

        db.session.commit()
        if promoted_count > 0:
            session['active_session_year'] = str(to_session)
        flash(
            f'✅ সফলভাবে {promoted_count} জন শিক্ষার্থীকে {from_session} থেকে {to_session} সেশনে পরবর্তী ক্লাসে প্রমোট করা হয়েছে! '
            f'({skipped_count} জন আগে থেকেই প্রমোট করা ছিল)',
            'success'
        )
        return redirect(url_for('students.students_list', session_year=to_session))

    # ডাইনামিক ক্লাস ও সেশনভিত্তিক স্টুডেন্ট সংখ্যা দেখানো (1-query GROUP BY)
    st_scoped = scope_model_query(Student.query, Student)
    rows_all = (
        st_scoped.with_entities(Student.session_year, Student.class_id, func.count(Student.id))
        .group_by(Student.session_year, Student.class_id)
        .all()
    )
    session_counts_by_year = {}
    for sy, cid, cnt in rows_all:
        sy_str = str(sy or '').strip()
        if not sy_str:
            continue
        session_counts_by_year.setdefault(sy_str, {})[cid] = int(cnt or 0)

    active_sess_str = get_active_session_year()
    try:
        active_sess_int = int(active_sess_str)
    except (ValueError, TypeError):
        active_sess_int = 2026

    # স্মার্ট ডিফল্ট from_session -> to_session নির্ণয়
    populated_years = sorted(
        [y for y in session_counts_by_year.keys() if y.isdigit()],
        key=lambda y: int(y)
    )
    if str(active_sess_int - 1) in session_counts_by_year and str(active_sess_int) in session_counts_by_year:
        default_from_session = str(active_sess_int - 1)
        default_to_session = str(active_sess_int)
    elif populated_years:
        default_from_session = populated_years[-1]
        default_to_session = str(int(default_from_session) + 1)
    else:
        default_from_session = str(active_sess_int)
        default_to_session = str(active_sess_int + 1)

    display_sessions = sorted(
        set(populated_years) | {default_from_session, default_to_session},
        key=lambda y: int(y)
    )
    # টেবিল ক্লিন রাখতে সর্বোচ্চ সাম্প্রতিক ৩টি সেশন দেখানো
    if len(display_sessions) > 3:
        display_sessions = display_sessions[-3:]

    map_2025 = session_counts_by_year.get('2025', {})
    map_2026 = session_counts_by_year.get('2026', {})
    session_2025_counts = {c.id: map_2025.get(c.id, 0) for c in classes}
    session_2026_counts = {c.id: map_2026.get(c.id, 0) for c in classes}
    summary = [
        {
            'class_obj': c,
            'count_2025': session_2025_counts.get(c.id, 0),
            'count_2026': session_2026_counts.get(c.id, 0),
            'counts': {yr: session_counts_by_year.get(yr, {}).get(c.id, 0) for yr in display_sessions},
        }
        for c in classes
    ]

    return render_template(
        'promote_students.html',
        classes=classes,
        class_map=class_map,
        session_2025_counts=session_2025_counts,
        session_2026_counts=session_2026_counts,
        display_sessions=display_sessions,
        default_from_session=default_from_session,
        default_to_session=default_to_session,
        summary=summary,
    )


@students_bp.route('/student/view/<int:id>')
@login_required
@staff_required
def view_student(id):
    student = get_scoped_or_404(Student, id)
    return render_template('student_view.html', student=student)


@students_bp.route('/student/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_student():
    classes = scope_model_query(ClassLevel.query, ClassLevel).all()
    class_ids = [c.id for c in classes]

    if request.method == 'POST':
        setting = get_tenant_setting()
        lic = get_license_status(setting=setting, db_ext=db)
        scoped_st_count = scope_model_query(Student.query, Student, include_branch=False).count()
        if lic.get('is_trial') and not (setting and setting.is_demo_mode):
            max_st = lic.get('max_students') or 15
            if scoped_st_count >= max_st:
                flash(f'🔒 Trial Mode সীমা ({max_st} জন শিক্ষার্থী) পূর্ণ হয়েছে! আনলিমিটেড শিক্ষার্থীর জন্য লাইসেন্স অ্যাক্টিভেট করুন।', 'warning')
                return redirect(url_for('operations.license_page'))

        tenant = getattr(g, 'current_tenant', None)
        if tenant and tenant.max_students and scoped_st_count >= int(tenant.max_students):
            flash(f'🔒 আপনার প্ল্যানের সর্বোচ্চ শিক্ষার্থী সীমা ({tenant.max_students}) পূর্ণ হয়েছে।', 'warning')
            return redirect(url_for('students.students_list'))

        name_en = (request.form.get('name_en') or '').strip()
        if not name_en:
            flash('❌ শিক্ষার্থীর ইংরেজি নাম (Name EN) অবশ্যই দিতে হবে।', 'danger')
            return redirect(url_for('students.add_student'))

        photo_file = request.files.get('photo')
        photo_name = 'default.png'

        class_id = safe_int(request.form.get('class_id'))
        if class_id:
            get_scoped_or_404(ClassLevel, class_id)
        section_id = safe_int(request.form.get('section_id'))
        if section_id:
            valid_sec = Section.query.filter_by(id=section_id, class_id=class_id).first() if class_id else None
            if not valid_sec:
                section_id = None
        session_year = (request.form.get('session_year') or get_active_session_year()).strip()

        raw_roll = (request.form.get('roll_number') or '').strip()
        if not raw_roll and class_id:
            roll_2d = get_next_roll_for_class(class_id, session_year, section_id)
        else:
            roll_2d = format_roll_2digit(raw_roll)

        tid = getattr(g, 'current_tenant_id', None)
        bid = _resolve_write_branch_id(class_id)
        student_uid = generate_student_uid(session_year, class_id, roll_2d, tenant_id=tid)

        if photo_file and photo_file.filename != '':
            filename = secure_filename(photo_file.filename)
            ext = os.path.splitext(filename)[1].lower()
            if ext not in {'.png', '.jpg', '.jpeg', '.webp', '.gif'}:
                flash('❌ অনুমোদিত ছবির ফরম্যাট নয় (PNG, JPG, WEBP, GIF আপলোড করুন)।', 'danger')
                return redirect(url_for('students.add_student'))
            photo_name = f"{student_uid}_{filename}"
            upload_dir = get_uploads_dir()
            os.makedirs(upload_dir, exist_ok=True)
            save_compressed_image(photo_file, os.path.join(upload_dir, photo_name), max_size=(800, 800), quality=84)

        new_student = Student(
            tenant_id=tid,
            branch_id=bid,
            student_uid=student_uid,
            session_year=session_year,
            name_en=name_en,
            name_bn=request.form.get('name_bn'),
            roll_number=roll_2d,
            class_id=class_id,
            section_id=section_id,
            previous_class=request.form.get('previous_class'),
            photo=photo_name,
            dob=request.form.get('dob'),
            gender=request.form.get('gender'),
            religion=request.form.get('religion'),
            father_name=request.form.get('father_name'),
            mother_name=request.form.get('mother_name'),
            guardian_name=request.form.get('guardian_name'),
            phone=request.form.get('phone'),
            guardian_phone=request.form.get('guardian_phone'),
            address=request.form.get('address'),
            blood_group=request.form.get('blood_group')
        )
        db.session.add(new_student)
        db.session.commit()
        log_activity("STUDENT_CREATED", "Student", student_uid, f"Added student {new_student.name_en} (ID={student_uid}, Roll={roll_2d})")
        flash(f'✅ Student added successfully! Auto-Generated ID: {student_uid} | Roll: {roll_2d}', 'success')
        return redirect(url_for('students.students_list'))

    sections = Section.query.filter(Section.class_id.in_(class_ids)).all() if class_ids else []
    return render_template('student_form.html', classes=classes, sections=sections)


@students_bp.route('/student/edit/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_student(id):
    student = get_scoped_or_404(Student, id)
    classes = scope_model_query(ClassLevel.query, ClassLevel).all()
    class_ids = [c.id for c in classes]

    if request.method == 'POST':
        name_en = (request.form.get('name_en') or '').strip()
        if not name_en:
            flash('❌ শিক্ষার্থীর ইংরেজি নাম (Name EN) অবশ্যই দিতে হবে।', 'danger')
            return redirect(url_for('students.edit_student', id=id))

        class_id = safe_int(request.form.get('class_id'))
        cls_obj = get_scoped_or_404(ClassLevel, class_id) if class_id else None
        section_id = safe_int(request.form.get('section_id'))
        if section_id:
            valid_sec = Section.query.filter_by(id=section_id, class_id=class_id).first() if class_id else None
            if not valid_sec:
                section_id = None
        session_year = (request.form.get('session_year') or student.session_year or '2026').strip()
        roll_2d = format_roll_2digit(request.form.get('roll_number') or student.roll_number)

        student.session_year = session_year
        student.roll_number = roll_2d
        student.class_id = class_id
        student.section_id = section_id
        if cls_obj and cls_obj.branch_id is not None:
            student.branch_id = cls_obj.branch_id
        student.student_uid = generate_student_uid(
            session_year, class_id, roll_2d, exclude_student_id=student.id, tenant_id=student.tenant_id
        )

        photo_file = request.files.get('photo')
        if photo_file and photo_file.filename != '':
            filename = secure_filename(photo_file.filename)
            ext = os.path.splitext(filename)[1].lower()
            if ext not in {'.png', '.jpg', '.jpeg', '.webp', '.gif'}:
                flash('❌ অনুমোদিত ছবির ফরম্যাট নয় (PNG, JPG, WEBP, GIF আপলোড করুন)।', 'danger')
                return redirect(url_for('students.edit_student', id=id))
            photo_name = f"{student.student_uid}_{filename}"
            upload_dir = get_uploads_dir()
            os.makedirs(upload_dir, exist_ok=True)
            save_compressed_image(photo_file, os.path.join(upload_dir, photo_name), max_size=(800, 800), quality=84)
            student.photo = photo_name

        student.name_en = name_en
        student.name_bn = request.form.get('name_bn')
        student.dob = request.form.get('dob')
        student.gender = request.form.get('gender')
        student.religion = request.form.get('religion')
        student.blood_group = request.form.get('blood_group')
        student.previous_class = request.form.get('previous_class')
        student.father_name = request.form.get('father_name')
        student.mother_name = request.form.get('mother_name')
        student.guardian_name = request.form.get('guardian_name')
        student.phone = request.form.get('phone')
        student.guardian_phone = request.form.get('guardian_phone')
        student.address = request.form.get('address')

        db.session.commit()
        flash(f'✅ Student updated! ID: {student.student_uid} | Roll: {student.roll_number}', 'success')
        return redirect(url_for('students.students_list'))

    sections = Section.query.filter(Section.class_id.in_(class_ids)).all() if class_ids else []
    return render_template('student_form.html', student=student, classes=classes, sections=sections)


_CLASS_SYNONYM_GROUPS = [
    ('Pre-Play', '05', {'pre play', 'preplay', 'প্রি প্লে', 'প্রিপ্লে', 'প্রি প্লে শ্রেণি'}),
    ('Play', '10', {'play', 'play group', 'playgroup', 'class play', 'প্লে', 'প্লে গ্রুপ', 'প্লে শ্রেণি'}),
    ('Nursery', '20', {'nursery', 'class nursery', 'নার্সারী', 'নার্সারী শ্রেণি'}),
    ('KG', '25', {'kg', 'k.g', 'k.g.', 'kg 1', 'কেজি', 'কেজি শ্রেণি'}),
    ('Class 1', '30', {'class 1', 'class 01', 'class one', 'one', '1st', 'class 1st', 'প্রথম', 'প্রথম শ্রেণি', '১ম', '১ম শ্রেণি'}),
    ('Class 2', '40', {'class 2', 'class 02', 'class two', 'two', '2nd', 'class 2nd', 'দ্বিতীয়', 'দ্বিতীয় শ্রেণি', '২য়', '২য় শ্রেণি'}),
    ('Class 3', '50', {'class 3', 'class 03', 'class three', 'three', '3rd', 'class 3rd', 'তৃতীয়', 'তৃতীয় শ্রেণি', '৩য়', '৩য় শ্রেণি'}),
    ('Class 4', '60', {'class 4', 'class 04', 'class four', 'four', '4th', 'class 4th', 'চতুর্থ', 'চতুর্থ শ্রেণি', '৪র্থ', '৪র্থ শ্রেণি'}),
    ('Class 5', '70', {'class 5', 'class 05', 'class five', 'five', '5th', 'class 5th', 'পঞ্চম', 'পঞ্চম শ্রেণি', '৫ম', '৫ম শ্রেণি'}),
    ('Class 6', '80', {'class 6', 'class 06', 'class six', 'six', '6th', 'ষষ্ঠ', 'ষষ্ঠ শ্রেণি', '৬ষ্ঠ', '৬ষ্ঠ শ্রেণি'}),
    ('Class 7', '90', {'class 7', 'class 07', 'class seven', 'seven', '7th', 'সপ্তম', 'সপ্তম শ্রেণি', '৭ম', '৭ম শ্রেণি'}),
    ('Class 8', '95', {'class 8', 'class 08', 'class eight', 'eight', '8th', 'অষ্টম', 'অষ্টম শ্রেণি', '৮ম', '৮ম শ্রেণি'}),
]

_DEFAULT_CODE_TO_CLASS_NAME = {
    '05': 'Pre-Play', '10': 'Play', '20': 'Nursery',
    '30': 'Class 1', '40': 'Class 2', '50': 'Class 3',
    '60': 'Class 4', '70': 'Class 5', '80': 'Class 6', '90': 'Class 7',
}


def _normalize_class_label(raw_val):
    s = str(raw_val or '').strip()
    # Strip folder ordering prefix like "01_Play" or "03_Class_1"
    s = re.sub(r'^\d{1,2}[_\-\s]+(?=[A-Za-z\u0980-\u09FF])', '', s)
    # Normalize common Bengali orthographic variants
    s = (
        s.replace('য়', 'য়')
        .replace('ড়', 'ড়')
        .replace('ঢ়', 'ঢ়')
        .replace('শ্রেণী', 'শ্রেণি')
        .replace('নার্সারি', 'নার্সারী')
        .replace('দ্বিতীয়', 'দ্বিতীয়')
        .replace('তৃতীয়', 'তৃতীয়')
    )
    s = s.replace('_', ' ').replace('-', ' ')
    return re.sub(r'\s+', ' ', s).strip().lower()


def _class_group_info(norm_name):
    for canon_name, canon_code, aliases in _CLASS_SYNONYM_GROUPS:
        if norm_name in aliases:
            return canon_name, canon_code, aliases
    return None, None, None


def _match_existing_class(raw_val, scoped_classes, allow_id=True):
    """Match an existing ClassLevel by explicit numeric ID (legacy) or exact/synonym class name.
    NEVER matches an unrelated class solely by class_code (prevents Pre-Play/Play code-shift collisions)."""
    if raw_val is None:
        return None
    raw_s = str(raw_val).strip()
    if not raw_s:
        return None
    scoped_ids = {c.id for c in scoped_classes}
    if allow_id and raw_s.isdigit():
        as_int = safe_int(raw_s)
        if as_int in scoped_ids:
            return as_int
    norm = _normalize_class_label(raw_s)
    if not norm:
        return None
    # Pass 1: exact normalized name match
    for c in scoped_classes:
        if _normalize_class_label(c.name) == norm:
            return c.id
    # Pass 2: synonym group match (e.g. "Class 1" <-> "One" <-> "প্রথম", never "Play" <-> "Pre-Play")
    _canon, _code, aliases = _class_group_info(norm)
    if aliases:
        for c in scoped_classes:
            cn = _normalize_class_label(c.name)
            if cn in aliases:
                return c.id
    return None


def _next_unique_class_code(scoped_classes, preferred_code=None):
    used = {str(c.class_code or '').strip() for c in scoped_classes if c.class_code}
    if preferred_code and str(preferred_code) not in used:
        return str(preferred_code)
    max_c = 0
    for code in used:
        v = safe_int(code)
        if v and v > max_c:
            max_c = v
    cand = max_c + 10 if max_c >= 10 else 10
    while f"{cand:02d}" in used:
        cand += 5
    return f"{cand:02d}"


def _delete_students_fk_safe(students_list_objs):
    """Deletes one or more Student rows safely under PRAGMA foreign_keys=ON."""
    ids = [s.id for s in students_list_objs if s is not None]
    if not ids:
        return 0
    OnlineAdmission.query.filter(OnlineAdmission.student_id.in_(ids)).update(
        {OnlineAdmission.student_id: None}, synchronize_session=False
    )
    LibraryIssue.query.filter(LibraryIssue.student_id.in_(ids)).update(
        {LibraryIssue.student_id: None}, synchronize_session=False
    )
    InventoryTransaction.query.filter(InventoryTransaction.student_id.in_(ids)).update(
        {InventoryTransaction.student_id: None}, synchronize_session=False
    )
    GuardianFeedback.query.filter(GuardianFeedback.student_id.in_(ids)).update(
        {GuardianFeedback.student_id: None}, synchronize_session=False
    )
    ParentDeviceToken.query.filter(ParentDeviceToken.student_id.in_(ids)).update(
        {ParentDeviceToken.student_id: None}, synchronize_session=False
    )
    VoiceAlertLog.query.filter(VoiceAlertLog.student_id.in_(ids)).update(
        {VoiceAlertLog.student_id: None}, synchronize_session=False
    )
    fp_ids = [r[0] for r in db.session.query(FeePayment.id).filter(FeePayment.student_id.in_(ids)).all()]
    if fp_ids:
        PaymentTransaction.query.filter(PaymentTransaction.fee_payment_id.in_(fp_ids)).update(
            {PaymentTransaction.fee_payment_id: None}, synchronize_session=False
        )
    PaymentTransaction.query.filter(PaymentTransaction.student_id.in_(ids)).update(
        {PaymentTransaction.student_id: None}, synchronize_session=False
    )
    # Delete mandatory child records cleanly before removing Student rows
    for child_model in (
        Mark, Attendance, FeePayment, HifzProgress, HostelAllocation,
        StudentLeaveRequest, StudentFeeWaiver, TransportAllocation,
    ):
        child_model.query.filter(child_model.student_id.in_(ids)).delete(synchronize_session=False)

    for st in students_list_objs:
        db.session.delete(st)
    return len(ids)


@students_bp.route('/student/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_student(id):
    student = get_scoped_or_404(Student, id)
    name = student.name_en
    _delete_students_fk_safe([student])
    db.session.commit()
    log_activity("STUDENT_DELETED", "Student", id, f"Deleted student {name}")
    flash(f'🗑️ Student "{name}" deleted successfully.', 'info')
    return redirect(url_for('students.students_list'))


@students_bp.route('/students/bulk-delete', methods=['POST'])
@login_required
@admin_required
def bulk_delete_students():
    """নির্বাচিত একাধিক শিক্ষার্থী অথবা নির্দিষ্ট ক্লাস ও সেশনের সকল শিক্ষার্থী এক ক্লিকে নিরাপদে ডিলিট করে।"""
    mode = (request.form.get('delete_mode') or 'selected').strip().lower()
    st_q = scope_model_query(Student.query, Student)

    if mode == 'by_class':
        del_cid = safe_int(request.form.get('delete_class_id'))
        del_sess = (request.form.get('delete_session_year') or '').strip()
        if not del_cid:
            flash('⚠️ ডিলিট করার জন্য অনুগ্রহ করে একটি ক্লাস নির্বাচন করুন।', 'warning')
            return redirect(url_for('students.students_list'))
        cls_obj = get_scoped_or_404(ClassLevel, del_cid)
        q = st_q.filter_by(class_id=del_cid)
        if del_sess:
            q = q.filter_by(session_year=del_sess)
        targets = q.all()
        if not targets:
            flash('ℹ️ নির্বাচিত ক্লাস/সেশনে কোনো শিক্ষার্থী পাওয়া যায়নি।', 'info')
            return redirect(url_for('students.students_list'))
        count = _delete_students_fk_safe(targets)
        db.session.commit()
        sess_lbl = f" ({del_sess})" if del_sess else " (All Sessions)"
        log_activity("STUDENTS_BULK_DELETED", "ClassLevel", del_cid, f"Bulk deleted {count} students from {cls_obj.name}{sess_lbl}")
        flash(f'🗑️ {cls_obj.name}{sess_lbl} থেকে মোট {count} জন শিক্ষার্থী সফলভাবে ডিলিট করা হয়েছে!', 'success')
        return redirect(url_for('students.students_list'))

    raw_ids = request.form.getlist('student_ids')
    clean_ids = [safe_int(x) for x in raw_ids if safe_int(x)]
    if not clean_ids:
        flash('⚠️ ডিলিট করার জন্য অন্তত একজন শিক্ষার্থী টিক (✓) দিয়ে নির্বাচন করুন।', 'warning')
        return redirect(url_for('students.students_list'))

    targets = st_q.filter(Student.id.in_(clean_ids)).all()
    count = _delete_students_fk_safe(targets)
    db.session.commit()
    log_activity("STUDENTS_BULK_DELETED", "Student", str(count), f"Bulk deleted {count} selected students")
    flash(f'🗑️ নির্বাচিত {count} জন শিক্ষার্থী সফলভাবে ডিলিট করা হয়েছে!', 'success')
    return redirect(url_for('students.students_list'))


_HEADER_FIELD_ALIASES = {
    'roll': {
        'roll', 'roll no', 'roll no.', 'roll number', 'class roll', 'class roll no',
        'sl', 'roll#', 'রোল', 'রোল নং', 'রোল নম্বর', 'ক্রমিক',
    },
    'name_en': {
        'name', 'name en', 'name (en)', 'name english', 'name (english)',
        'student name', 'student name (en)', 'student name (english)', 'english name',
        'name_en', 'নাম (ইংরেজি)', 'ইংরেজি নাম',
    },
    'name_bn': {
        'name bn', 'name (bn)', 'name bangla', 'name (bangla)', 'name bengali',
        'name (bengali)', 'bangla name', 'bengali name', 'student name (bn)',
        'student name (bangla)', 'name_bn', 'বাংলা নাম', 'নাম (বাংলা)', 'নাম বাংলা',
        'শিক্ষার্থীর নাম', 'শিক্ষার্থীর নাম (বাংলা)',
    },
    'class': {
        'class', 'class id', 'class name', 'class_id', 'class_name', 'grade',
        'class id (1=play, 2=nursery, 3=one)', 'শ্রেণি', 'শ্রেণী', 'ক্লাস',
    },
    'section': {'section', 'sec', 'section name', 'শাখা', 'সেকশন'},
    'student_uid': {'student id', 'student uid', 'uid', 'student_uid', 'id no', 'আইডি', 'স্টুডেন্ট আইডি'},
    'father_name': {
        'father', 'father name', "father's name", 'fathers name', 'father_name',
        'পিতা', 'পিতার নাম',
    },
    'mother_name': {
        'mother', 'mother name', "mother's name", 'mothers name', 'mother_name',
        'মাতা', 'মাতার নাম',
    },
    'guardian_name': {'guardian', 'guardian name', "guardian's name", 'guardian_name', 'অভিভাবক', 'অভিভাবকের নাম'},
    'gender': {'gender', 'sex', 'লিঙ্গ', 'জেন্ডার'},
    'phone': {
        'phone', 'phone no', 'phone number', 'mobile', 'mobile no', 'mobile number',
        'contact', 'contact no', 'guardian phone', 'guardian mobile', 'phone_number',
        'মোবাইল', 'ফোন', 'মোবাইল নম্বর', 'ফোন নম্বর',
    },
    'blood_group': {'blood', 'blood group', 'blood_group', 'রক্ত', 'রক্তের গ্রুপ'},
    'dob': {'dob', 'date of birth', 'birth date', 'birthday', 'জন্ম তারিখ'},
    'religion': {'religion', 'ধর্ম'},
    'address': {'address', 'present address', 'ঠিকানা'},
    'session_year': {'session', 'session year', 'session_year', 'academic year', 'year', 'সেশন', 'শিক্ষাবর্ষ'},
}


def _norm_header_cell(val):
    s = str(val or '').strip().lower()
    s = s.replace('য়', 'য়').replace('শ্রেণী', 'শ্রেণি').replace('_', ' ')
    return re.sub(r'\s+', ' ', s).strip()


def _detect_header_and_col_map(rows_dict):
    """Detects header row (Rows 1..4) and returns (header_row_idx, {canonical_field: col_letter})."""
    best_r = None
    best_map = {}
    for r_idx in (1, 2, 3, 4):
        rdict = rows_dict.get(r_idx)
        if not rdict:
            continue
        col_map = {}
        for col_letter, raw_h in rdict.items():
            nh = _norm_header_cell(raw_h)
            if not nh:
                continue
            matched_field = None
            for field, aliases in _HEADER_FIELD_ALIASES.items():
                if nh in aliases:
                    matched_field = field
                    break
            if not matched_field:
                # Substring heuristics for slightly varied headers (e.g. "Class ID (1=Play...)")
                if 'name' in nh and ('bn' in nh or 'bangla' in nh or 'bengali' in nh or 'বাংলা' in nh):
                    matched_field = 'name_bn'
                elif 'father' in nh or 'পিতা' in nh:
                    matched_field = 'father_name'
                elif 'mother' in nh or 'মাতা' in nh:
                    matched_field = 'mother_name'
                elif 'guardian' in nh and ('phone' in nh or 'mobile' in nh or 'মোবাইল' in nh):
                    matched_field = 'phone'
                elif 'guardian' in nh or 'অভিভাবক' in nh:
                    matched_field = 'guardian_name'
                elif 'class' in nh and 'roll' not in nh:
                    matched_field = 'class'
                elif 'roll' in nh or 'রোল' in nh:
                    matched_field = 'roll'
                elif 'gender' in nh or 'sex' in nh or 'লিঙ্গ' in nh or 'জেন্ডার' in nh:
                    matched_field = 'gender'
                elif 'phone' in nh or 'mobile' in nh or 'মোবাইল' in nh or 'ফোন' in nh:
                    matched_field = 'phone'
                elif 'blood' in nh or 'রক্ত' in nh:
                    matched_field = 'blood_group'
                elif 'session' in nh or 'সেশন' in nh or 'শিক্ষাবর্ষ' in nh:
                    matched_field = 'session_year'
                elif 'student' in nh and 'name' in nh:
                    matched_field = 'name_en'
                elif 'name' in nh and 'en' in nh:
                    matched_field = 'name_en'
            if matched_field and matched_field not in col_map:
                col_map[matched_field] = col_letter
        # Require at least 2 recognized student columns (with roll or name_en/name_bn)
        has_core = ('roll' in col_map) or ('name_en' in col_map) or ('name_bn' in col_map)
        if has_core and len(col_map) >= 2 and len(col_map) > len(best_map):
            best_r = r_idx
            best_map = col_map
    return best_r, best_map


def _clean_excel_str(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ('none', 'nan', 'null') or set(s) <= {'-', '_', '—', '–'}:
        return None
    return s


def _normalize_gender(val):
    s = _clean_excel_str(val)
    if not s:
        return None
    low = s.lower()
    if low in ('m', 'male', 'boy', 'ছেলে', 'পুরুষ', 'ছাত্র', 'বালক'):
        return 'Male'
    if low in ('f', 'female', 'girl', 'মেয়ে', 'মেয়ে', 'মহিলা', 'ছাত্রী', 'বালিকা'):
        return 'Female'
    return s


@students_bp.route('/student/import', methods=['POST'])
@login_required
@admin_required
def import_students():
    file = request.files.get('excel_file')
    default_class_id = safe_int(request.form.get('class_id'))
    default_session = (request.form.get('session_year') or get_active_session_year()).strip()

    if not file or not file.filename or not file.filename.lower().endswith('.xlsx'):
        flash('Please upload a valid Excel file (.xlsx)', 'danger')
        return redirect(url_for('students.students_list'))

    try:
        sheets = read_xlsx_sheets(file)
        if not sheets:
            flash('Excel file is empty!', 'danger')
            return redirect(url_for('students.students_list'))

        first_sheet_name, first_rows = sheets[0]
        hdr_row_idx, col_map = _detect_header_and_col_map(first_rows)
        r3 = first_rows.get(3, {})

        is_2025_style = (
            len(sheets) > 1 and (
                (str(r3.get('A', '')).lower().startswith('roll') and str(r3.get('B', '')).lower().startswith('name'))
                or (hdr_row_idx == 3 and 'roll' in col_map and ('name_en' in col_map or 'name_bn' in col_map))
            )
        )

        students_added = 0
        students_updated = 0
        marks_imported = 0
        class_counts = {}

        scoped_classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
        scoped_class_ids = {c.id for c in scoped_classes}
        fallback_class_id = scoped_classes[0].id if scoped_classes else None

        def _resolve_or_create_class(raw_val):
            if raw_val is None:
                return None
            raw_s = str(raw_val).strip()
            if not raw_s:
                return None
            matched_id = _match_existing_class(raw_s, scoped_classes, allow_id=True)
            if matched_id:
                return matched_id
            # Create missing class cleanly using canonical name and non-colliding class_code
            norm = _normalize_class_label(raw_s)
            canon_name, pref_code, _aliases = _class_group_info(norm)
            final_name = canon_name or raw_s
            final_code = _next_unique_class_code(scoped_classes, preferred_code=pref_code)
            tid_c = getattr(g, 'current_tenant_id', None)
            bid_c = _resolve_write_branch_id()
            new_cls = ClassLevel(
                tenant_id=tid_c,
                branch_id=bid_c,
                name=final_name,
                class_code=final_code,
            )
            db.session.add(new_cls)
            db.session.flush()
            scoped_classes.append(new_cls)
            scoped_class_ids.add(new_cls.id)
            return new_cls.id

        def _resolve_section(class_id_val, sec_name_raw):
            sec_s = _clean_excel_str(sec_name_raw)
            if not sec_s or not class_id_val:
                return None
            existing_sec = Section.query.filter(
                Section.class_id == class_id_val,
                func.lower(Section.name) == sec_s.lower(),
            ).first()
            return existing_sec.id if existing_sec else None

        def _parse_mark_cell(val):
            if val is None:
                return (False, False, 0.0)  # (has_value, is_absent, float_val)
            s = str(val).strip()
            if not s or s in ('-', '--', '---', 'None'):
                return (False, False, 0.0)
            if s.lower() in ('abs', 'absent', 'a', 'অনুপস্থিত'):
                return (True, True, 0.0)
            try:
                return (True, False, float(s))
            except ValueError:
                return (False, False, 0.0)

        if is_2025_style:
            class_id = default_class_id if default_class_id in scoped_class_ids else None
            if not class_id:
                i2_val = str(first_rows.get(2, {}).get('I', '')).strip()
                if i2_val:
                    class_id = _resolve_or_create_class(i2_val)
                if not class_id:
                    class_id = _match_existing_class(first_sheet_name, scoped_classes, allow_id=False)
                if not class_id:
                    sheet_norm = _normalize_class_label(first_sheet_name)
                    for c in sorted(scoped_classes, key=lambda x: -len(x.name or '')):
                        cn = _normalize_class_label(c.name)
                        if cn and cn in sheet_norm:
                            class_id = c.id
                            break
            if not class_id:
                class_id = fallback_class_id
            if not class_id:
                flash('❌ ইমপোর্ট করার আগে অন্তত একটি ক্লাস তৈরি করুন।', 'danger')
                return redirect(url_for('students.students_list'))

            wb_hdr_r = hdr_row_idx or 3
            c_roll = col_map.get('roll', 'A')
            c_name_en = col_map.get('name_en', 'B')
            c_name_bn = col_map.get('name_bn', 'F')
            c_father = col_map.get('father_name', 'D')
            c_mother = col_map.get('mother_name', 'E')
            c_gender = col_map.get('gender', 'G')
            c_phone = col_map.get('phone', 'J')
            c_blood = col_map.get('blood_group', 'L')
            c_sess = col_map.get('session_year', 'N')
            c_dob = col_map.get('dob')
            c_rel = col_map.get('religion')
            c_addr = col_map.get('address')
            c_guard = col_map.get('guardian_name')
            c_sec = col_map.get('section')

            row_to_student = {}
            for r_idx, row in sorted(first_rows.items()):
                if r_idx <= wb_hdr_r:
                    continue
                name_en = _clean_excel_str(row.get(c_name_en)) or ''
                name_bn_val = _clean_excel_str(row.get(c_name_bn))
                if not name_en and name_bn_val:
                    name_en = name_bn_val
                if not name_en or name_en == '0':
                    continue
                roll_2d = format_roll_2digit(row.get(c_roll, '01'))
                sess = (_clean_excel_str(row.get(c_sess)) or str(default_session)).split('.')[0]
                gender_val = _normalize_gender(row.get(c_gender))
                father_val = _clean_excel_str(row.get(c_father))
                mother_val = _clean_excel_str(row.get(c_mother))
                phone_val = _clean_excel_str(row.get(c_phone))
                blood_val = _clean_excel_str(row.get(c_blood))
                dob_val = _clean_excel_str(row.get(c_dob)) if c_dob else None
                rel_val = _clean_excel_str(row.get(c_rel)) if c_rel else None
                addr_val = _clean_excel_str(row.get(c_addr)) if c_addr else None
                guard_val = _clean_excel_str(row.get(c_guard)) if c_guard else None
                sec_id = _resolve_section(class_id, row.get(c_sec)) if c_sec else None

                st = scope_model_query(Student.query, Student).filter_by(
                    class_id=class_id, roll_number=roll_2d, session_year=str(sess)
                ).first()
                if not st:
                    tid = getattr(g, 'current_tenant_id', None)
                    bid = _resolve_write_branch_id(class_id)
                    uid = generate_student_uid(sess, class_id, roll_2d, tenant_id=tid)
                    st = Student(
                        tenant_id=tid,
                        branch_id=bid,
                        student_uid=uid,
                        session_year=str(sess),
                        roll_number=roll_2d,
                        name_en=name_en,
                        name_bn=name_bn_val,
                        class_id=class_id,
                        section_id=sec_id,
                        gender=gender_val,
                        father_name=father_val,
                        mother_name=mother_val,
                        guardian_name=guard_val,
                        phone=phone_val,
                        blood_group=blood_val,
                        dob=dob_val,
                        religion=rel_val,
                        address=addr_val,
                    )
                    db.session.add(st)
                    db.session.flush()
                    students_added += 1
                else:
                    if name_en:
                        st.name_en = name_en
                    if name_bn_val:
                        st.name_bn = name_bn_val
                    if father_val:
                        st.father_name = father_val
                    if mother_val:
                        st.mother_name = mother_val
                    if guard_val:
                        st.guardian_name = guard_val
                    if gender_val:
                        st.gender = gender_val
                    if phone_val:
                        st.phone = phone_val
                    if blood_val:
                        st.blood_group = blood_val
                    if dob_val:
                        st.dob = dob_val
                    if rel_val:
                        st.religion = rel_val
                    if addr_val:
                        st.address = addr_val
                    if sec_id:
                        st.section_id = sec_id
                    students_updated += 1
                row_to_student[r_idx] = st

            subject_name_map = {
                'quran': 'Quran', 'qurant': 'Quran', 'qurani': 'Quran',
                'bangla': 'Bangla', 'banglat': 'Bangla', 'banglai': 'Bangla',
                'english': 'English', 'englisht': 'English', 'englishi': 'English',
                'math': 'Math', 'matht': 'Math', 'mathi': 'Math',
                'akhlak': 'Akhlak', 'akhlakt': 'Akhlak',
                'drawing': 'Drawing', 'drawingt': 'Drawing', 'drawingi': 'Drawing',
                'poribesht': 'Poribesh', 'poribesh': 'Poribesh',
                'akaid': 'Akaid', 'akaidi': 'Akaid',
                'general know': 'GK', 'gk': 'GK',
                'physical e': 'Physical Edu', 'physical edu': 'Physical Edu',
                'bgs': 'BGS', 'science': 'Science', 'islam': 'Islam'
            }

            exams_q = scope_model_query(Exam.query, Exam)
            exams = exams_q.filter_by(year=str(default_session)).order_by(Exam.id.asc()).all()
            if len(exams) < 2:
                tid_e = getattr(g, 'current_tenant_id', None)
                bid_e = _resolve_write_branch_id(class_id)
                setting_obj = get_tenant_setting()
                inst_type = (getattr(setting_obj, 'institution_type', '') or '').strip().lower()
                default_exam_presets = (
                    [('১ম সাময়িক পরীক্ষা', 25), ('২য় সাময়িক পরীক্ষা', 25), ('বার্ষিক পরীক্ষা', 50)]
                    if 'madrasa' in inst_type or 'মাদ্রাসা' in inst_type
                    else [('1st Semester', 25), ('2nd Semester', 25), ('3rd Semester', 50)]
                )
                for ex_name, wt in default_exam_presets:
                    if not exams_q.filter_by(name=ex_name, year=str(default_session)).first():
                        db.session.add(Exam(
                            tenant_id=tid_e, branch_id=bid_e,
                            name=ex_name, year=str(default_session), term_weight=wt,
                        ))
                db.session.flush()
                exams = exams_q.filter_by(year=str(default_session)).order_by(Exam.id.asc()).all()
            if not exams:
                exams = exams_q.order_by(Exam.id.asc()).all()
            e1_id = exams[0].id if len(exams) > 0 else None
            e2_id = exams[1].id if len(exams) > 1 else None
            e3_id = exams[2].id if len(exams) > 2 else None

            for sname, srows in sheets[1:]:
                clean_sname = sname.strip()
                if not clean_sname or clean_sname.lower() in ('summary', 'result', 'final', 'attendance'):
                    continue
                std_sname = subject_name_map.get(clean_sname.lower(), clean_sname)
                sr3 = srows.get(3, {})
                hdr_c = str(sr3.get('C', '') or '').strip().lower()
                hdr_d = str(sr3.get('D', '') or '').strip().lower()
                sheet_has_monthly = ('monthly' in hdr_c or 'মাসিক' in hdr_c) and ('sem' in hdr_d or 'সাম' in hdr_d)

                sub_obj = Subject.query.filter_by(class_id=class_id, name=std_sname).first()
                if not sub_obj:
                    # Only auto-create when sheet looks like a subject sheet (Row 3 Col A starts with Roll)
                    if str(sr3.get('A', '') or '').strip().lower().startswith('roll'):
                        sub_obj = Subject(
                            name=std_sname,
                            class_id=class_id,
                            has_monthly_exam=sheet_has_monthly,
                            monthly_full_marks=30 if sheet_has_monthly else 0,
                            full_marks=100,
                        )
                        db.session.add(sub_obj)
                        db.session.flush()
                    else:
                        continue
                use_monthly_cols = sheet_has_monthly or (sub_obj.has_monthly_exam and ('monthly' in hdr_c or sr3.get('F') is not None))
                for r_idx, st in row_to_student.items():
                    srow = srows.get(r_idx, {})
                    if not srow:
                        continue
                    if use_monthly_cols:
                        triples = [
                            (e1_id, _parse_mark_cell(srow.get('C')), _parse_mark_cell(srow.get('D'))),
                            (e2_id, _parse_mark_cell(srow.get('E')), _parse_mark_cell(srow.get('F'))),
                            (e3_id, _parse_mark_cell(srow.get('G')), _parse_mark_cell(srow.get('H'))),
                        ]
                        for ex_id, (hm, ma, mv), (hs, sa, sv) in triples:
                            if not ex_id or (not hm and not hs):
                                continue
                            mk = Mark.query.filter_by(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id).first()
                            if not mk:
                                mk = Mark(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id)
                                db.session.add(mk)
                            mk.monthly_mark = 0.0 if (ma or sa) else mv
                            mk.semester_mark = 0.0 if (ma or sa) else sv
                            mk.is_absent = bool(ma or sa)
                            marks_imported += 1
                    else:
                        singles = [
                            (e1_id, _parse_mark_cell(srow.get('C'))),
                            (e2_id, _parse_mark_cell(srow.get('D'))),
                            (e3_id, _parse_mark_cell(srow.get('E'))),
                        ]
                        for ex_id, (has_v, is_abs, val_f) in singles:
                            if not ex_id or not has_v:
                                continue
                            mk = Mark.query.filter_by(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id).first()
                            if not mk:
                                mk = Mark(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id)
                                db.session.add(mk)
                            mk.monthly_mark = 0.0
                            mk.semester_mark = 0.0 if is_abs else val_f
                            mk.is_absent = bool(is_abs)
                            marks_imported += 1

            db.session.commit()
            upd_txt = f", {students_updated} updated" if students_updated else ""
            flash(f'✅ 2025/2026 Full Workbook Imported! {students_added} new students{upd_txt} & {marks_imported} mark entries updated.', 'success')
        else:
            # Smart Header-Aware Single-Sheet Importer (supports custom column order, Bengali headers, Export Excel, single-sheet workbook copy, AND legacy 4-column headerless files!)
            sheet_default_cid = default_class_id if default_class_id in scoped_class_ids else None
            if not sheet_default_cid and hdr_row_idx and hdr_row_idx > 1:
                i2_hint = str(first_rows.get(2, {}).get('I', '') or '').strip()
                if i2_hint:
                    sheet_default_cid = _resolve_or_create_class(i2_hint)

            use_header_map = bool(hdr_row_idx and col_map)
            for r_idx, row_dict in sorted(first_rows.items()):
                if use_header_map:
                    if r_idx <= hdr_row_idx:
                        continue
                    raw_roll = row_dict.get(col_map['roll']) if 'roll' in col_map else None
                    name_en = _clean_excel_str(row_dict.get(col_map['name_en'])) if 'name_en' in col_map else None
                    name_bn_val = _clean_excel_str(row_dict.get(col_map['name_bn'])) if 'name_bn' in col_map else None
                    if not name_en and name_bn_val:
                        name_en = name_bn_val
                    if not name_en:
                        continue
                    raw_cls = row_dict.get(col_map['class']) if 'class' in col_map else None
                    phone = _clean_excel_str(row_dict.get(col_map['phone'])) if 'phone' in col_map else None
                    father_val = _clean_excel_str(row_dict.get(col_map['father_name'])) if 'father_name' in col_map else None
                    mother_val = _clean_excel_str(row_dict.get(col_map['mother_name'])) if 'mother_name' in col_map else None
                    guard_val = _clean_excel_str(row_dict.get(col_map['guardian_name'])) if 'guardian_name' in col_map else None
                    gender_val = _normalize_gender(row_dict.get(col_map['gender'])) if 'gender' in col_map else None
                    blood_val = _clean_excel_str(row_dict.get(col_map['blood_group'])) if 'blood_group' in col_map else None
                    dob_val = _clean_excel_str(row_dict.get(col_map['dob'])) if 'dob' in col_map else None
                    rel_val = _clean_excel_str(row_dict.get(col_map['religion'])) if 'religion' in col_map else None
                    addr_val = _clean_excel_str(row_dict.get(col_map['address'])) if 'address' in col_map else None
                    sec_raw = row_dict.get(col_map['section']) if 'section' in col_map else None
                    raw_sess = _clean_excel_str(row_dict.get(col_map['session_year'])) if 'session_year' in col_map else None
                    sess_val = (raw_sess.split('.')[0] if raw_sess else '') or str(default_session)
                else:
                    row = col_dict_to_list(row_dict, 12)
                    if not row[0] or not row[1]:
                        continue
                    raw_roll = row[0]
                    name_en = _clean_excel_str(row[1])
                    if not name_en:
                        continue
                    raw_cls = row[2]
                    phone = _clean_excel_str(row[3])
                    name_bn_val = _clean_excel_str(row[4])
                    father_val = _clean_excel_str(row[5])
                    mother_val = _clean_excel_str(row[6])
                    gender_val = _normalize_gender(row[7])
                    sess_val = (_clean_excel_str(row[8]) or str(default_session)).split('.')[0]
                    guard_val = blood_val = dob_val = rel_val = addr_val = sec_raw = None

                c_id = _resolve_or_create_class(raw_cls) if raw_cls not in (None, '') else None
                if not c_id:
                    c_id = sheet_default_cid or fallback_class_id
                if not c_id:
                    continue

                roll_2d = format_roll_2digit(raw_roll) if _clean_excel_str(raw_roll) else get_next_roll_for_class(c_id, sess_val)
                sec_id = _resolve_section(c_id, sec_raw) if sec_raw else None

                existing_st = scope_model_query(Student.query, Student).filter_by(
                    class_id=c_id, roll_number=roll_2d, session_year=sess_val
                ).first()
                cls_label = next((c.name for c in scoped_classes if c.id == c_id), str(c_id))
                class_counts[cls_label] = class_counts.get(cls_label, 0) + 1
                if existing_st:
                    existing_st.name_en = name_en
                    if name_bn_val:
                        existing_st.name_bn = name_bn_val
                    if father_val:
                        existing_st.father_name = father_val
                    if mother_val:
                        existing_st.mother_name = mother_val
                    if guard_val:
                        existing_st.guardian_name = guard_val
                    if gender_val:
                        existing_st.gender = gender_val
                    if phone:
                        existing_st.phone = phone
                    if blood_val:
                        existing_st.blood_group = blood_val
                    if dob_val:
                        existing_st.dob = dob_val
                    if rel_val:
                        existing_st.religion = rel_val
                    if addr_val:
                        existing_st.address = addr_val
                    if sec_id:
                        existing_st.section_id = sec_id
                    students_updated += 1
                    continue

                tid = getattr(g, 'current_tenant_id', None)
                bid = _resolve_write_branch_id(c_id)
                uid = generate_student_uid(sess_val, c_id, roll_2d, tenant_id=tid)
                new_student = Student(
                    tenant_id=tid,
                    branch_id=bid,
                    student_uid=uid,
                    session_year=sess_val,
                    roll_number=roll_2d,
                    name_en=name_en,
                    name_bn=name_bn_val,
                    father_name=father_val,
                    mother_name=mother_val,
                    guardian_name=guard_val,
                    gender=gender_val,
                    blood_group=blood_val,
                    dob=dob_val,
                    religion=rel_val,
                    address=addr_val,
                    class_id=c_id,
                    section_id=sec_id,
                    phone=phone,
                )
                db.session.add(new_student)
                db.session.flush()
                students_added += 1
            db.session.commit()
            breakdown = ', '.join(f"{k}: {v}" for k, v in class_counts.items())
            upd_txt = f", {students_updated} updated" if students_updated else ""
            brk_txt = f" ({breakdown})" if breakdown else ""
            flash(f'✅ {students_added} students imported{upd_txt} with Auto-Generated Unique IDs!{brk_txt}', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error importing file: {str(e)}', 'danger')

    return redirect(url_for('students.students_list'))


def _save_optimized_student_photo(raw_bytes, dest_path):
    """Pillow দিয়ে ছবিকে রিসাইজ (max 400x480) ও অপ্টিমাইজ করে সেভ করে।"""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.mode not in ('RGB', 'RGBA'):
                img = img.convert('RGB')
            elif img.mode == 'RGBA':
                bg = Image.new('RGB', img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[3])
                img = bg
            img.thumbnail((400, 480))
            img.save(dest_path, format='JPEG', quality=88, optimize=True)
            return True
    except Exception:
        return False


def _find_student_for_photo_stem(stem, class_id=None, session_year=None, folder_hint=None, scoped_classes=None):
    """ফাইলের নাম বা ফোল্ডার থেকে শিক্ষার্থী খুঁজে বের করে:
    - যেকোনো টেন্যান্ট প্রিফিক্স (যেমন: 20261001.jpg -> T4-20261001)
    - ZIP ফোল্ডার অনুযায়ী (যেমন: Play/01.jpg, Class 1/01.jpg, 01_Play/01.jpg)
    - ক্লাস সিলেক্ট থাকলে রোল অনুযায়ী (01.jpg, 02.jpg)
    - স্ট্যান্ডার্ড ৮-ডিজিট আইডি (YYYYCCRR) থেকে ক্লাস-নাম ও রোল অটো-ডিকোড (ক্লাস কোড ভিন্ন হলেও ম্যাচ হবে!)
    """
    key = str(stem or '').strip()
    if not key:
        return None
    st_q = scope_model_query(Student.query, Student)
    tid = getattr(g, 'current_tenant_id', None)
    underscore_tok = key.split('_')[0].strip()
    first_tok = underscore_tok.split('-')[0].strip() if underscore_tok else ''

    def _find_by_class_and_roll(cid, roll_raw, sess_pref=None):
        if not cid:
            return None
        roll_2d = format_roll_2digit(roll_raw)
        q = st_q.filter_by(class_id=cid).filter(
            db.or_(Student.roll_number == roll_2d, Student.roll_number == str(roll_raw).strip())
        )
        if sess_pref:
            st_exact = q.filter_by(session_year=str(sess_pref)).first()
            if st_exact:
                return st_exact
        return q.order_by(Student.session_year.desc(), Student.id.desc()).first()

    # 1. If ZIP subfolder (e.g. "Play/01.jpg", "Class 1/05.jpg", "02_Nursery/03.jpg") names a class, use it FIRST!
    if folder_hint and scoped_classes and not class_id:
        folder_cid = _match_existing_class(folder_hint, scoped_classes, allow_id=False)
        if folder_cid:
            st = _find_by_class_and_roll(folder_cid, first_tok or key, sess_pref=session_year)
            if st:
                return st

    # 2. If Class dropdown is explicitly selected and filename looks like a roll (e.g. 01.jpg or 01_Name.jpg)
    if class_id and (first_tok or key).isdigit() and len(first_tok or key) <= 3:
        st = _find_by_class_and_roll(class_id, first_tok or key, sess_pref=session_year)
        if st:
            return st

    # 3. Direct & tenant-prefixed UID match (supports 20261001.jpg matching T4-20261001!)
    uid_candidates = [key]
    if underscore_tok and underscore_tok not in uid_candidates:
        uid_candidates.append(underscore_tok)
    if tid and tid > 1:
        for base_k in list(uid_candidates):
            if not base_k.upper().startswith(f"T{tid}-"):
                uid_candidates.append(f"T{tid}-{base_k}")

    for cand in uid_candidates:
        q = st_q.filter_by(student_uid=cand)
        if class_id:
            q = q.filter_by(class_id=class_id)
        if session_year:
            q = q.filter_by(session_year=str(session_year))
        st = q.first()
        if st:
            return st

    # Suffix match for any tenant prefix (e.g. T4-20261001 when file is 20261001.jpg)
    for base_k in (key, underscore_tok):
        if base_k and base_k.isdigit() and len(base_k) >= 6:
            q = st_q.filter(Student.student_uid.like(f"%-{base_k}"))
            if class_id:
                q = q.filter_by(class_id=class_id)
            if session_year:
                q = q.filter_by(session_year=str(session_year))
            st = q.first()
            if st:
                return st

    # 4. Smart fallback for 8-digit standard UID (YYYYCCRR, e.g. 20261001) when tenant shifted class codes
    # (e.g. Pre-Play took code 10 and Play has code 20 -> decode '10' as 'Play' by name!)
    code_tok = underscore_tok if (underscore_tok and underscore_tok.isdigit() and len(underscore_tok) == 8) else (
        key if (key.isdigit() and len(key) == 8) else None
    )
    if code_tok and scoped_classes:
        yr_part, cc_part, rr_part = code_tok[:4], code_tok[4:6], code_tok[6:8]
        std_cls_name = _DEFAULT_CODE_TO_CLASS_NAME.get(cc_part)
        if std_cls_name:
            resolved_cid = _match_existing_class(std_cls_name, scoped_classes, allow_id=False)
            if resolved_cid:
                st = _find_by_class_and_roll(resolved_cid, rr_part, sess_pref=session_year or yr_part)
                if st:
                    return st

    # 5. Filename prefix match (e.g. "Play_01.jpg", "Class 1_05.jpg")
    if '_' in key and scoped_classes:
        parts = key.rsplit('_', 1)
        if len(parts) == 2 and parts[1].strip().isdigit():
            pref_cid = _match_existing_class(parts[0], scoped_classes, allow_id=False)
            if pref_cid:
                st = _find_by_class_and_roll(pref_cid, parts[1].strip(), sess_pref=session_year)
                if st:
                    return st

    # 6. General roll match if class_id selected
    if class_id:
        st = _find_by_class_and_roll(class_id, first_tok or key, sess_pref=session_year)
        if st:
            return st
    return None


@students_bp.route('/students/bulk-photos', methods=['POST'])
@login_required
@admin_required
def bulk_upload_photos():
    """একবারে একাধিক ছবি অথবা ZIP আর্কাইভ আপলোড করে Student ID / ফোল্ডার / Roll অনুযায়ী অটো-ম্যাচ করে।"""
    class_id = safe_int(request.form.get('class_id'))
    session_year = (request.form.get('session_year') or '').strip()
    uploaded_files = request.files.getlist('photo_files')

    if not uploaded_files or not any(f.filename for f in uploaded_files):
        flash('⚠️ অনুগ্রহ করে অন্তত একটি ছবি অথবা .zip ফাইল নির্বাচন করুন।', 'warning')
        return redirect(url_for('students.students_list'))

    upload_dir = get_uploads_dir()
    os.makedirs(upload_dir, exist_ok=True)
    scoped_classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    allowed_exts = {'.jpg', '.jpeg', '.png', '.webp'}
    matched = 0
    unmatched = []

    def process_image_entry(filename, raw_bytes):
        nonlocal matched
        norm_path = str(filename or '').replace('\\', '/').strip('/')
        if not norm_path or '__MACOSX' in norm_path:
            return
        parts = [p for p in norm_path.split('/') if p]
        if not parts:
            return
        base = parts[-1]
        if not base or base.startswith('.') or base.startswith('__'):
            return
        folder_hint = parts[-2] if len(parts) >= 2 else None
        parent_session_hint = None
        if len(parts) >= 3 and re.fullmatch(r'20\d{2}', parts[-3].strip()):
            parent_session_hint = parts[-3].strip()
        stem, ext = os.path.splitext(base)
        if ext.lower() not in allowed_exts:
            return
        st = _find_student_for_photo_stem(
            stem,
            class_id=class_id,
            session_year=session_year or parent_session_hint,
            folder_hint=folder_hint,
            scoped_classes=scoped_classes,
        )
        if not st:
            unmatched.append(norm_path)
            return
        safe_uid = secure_filename(st.student_uid or str(st.id))
        dest_name = f"{safe_uid}_photo.jpg"
        dest_path = os.path.join(upload_dir, dest_name)
        if _save_optimized_student_photo(raw_bytes, dest_path):
            st.photo = dest_name
            matched += 1
        else:
            unmatched.append(norm_path)

    max_zip_files = 500
    max_zip_uncompressed = 150 * 1024 * 1024
    for f in uploaded_files:
        if not f or not f.filename:
            continue
        fname = f.filename
        if fname.lower().endswith('.zip'):
            try:
                raw_zip = f.read()
                with zipfile.ZipFile(io.BytesIO(raw_zip), 'r') as zf:
                    infos = [zi for zi in zf.infolist() if not zi.is_dir()]
                    if len(infos) > max_zip_files:
                        flash(f'⚠️ ZIP ফাইলে সর্বোচ্চ {max_zip_files}টি ছবি অনুমোদিত।', 'warning')
                        continue
                    total_bytes = 0
                    for zi in infos:
                        if zi.file_size > 20 * 1024 * 1024:
                            unmatched.append(os.path.basename(zi.filename))
                            continue
                        total_bytes += zi.file_size
                        if total_bytes > max_zip_uncompressed:
                            flash('⚠️ ZIP আনকম্প্রেসড সাইজ সীমা (150MB) অতিক্রম করেছে।', 'warning')
                            break
                        process_image_entry(zi.filename, zf.read(zi.filename))
            except zipfile.BadZipFile:
                flash(f'❌ {fname} একটি বৈধ ZIP ফাইল নয়।', 'danger')
        else:
            process_image_entry(fname, f.read())

    db.session.commit()
    log_activity(
        "BULK_PHOTOS_UPLOADED",
        "Student",
        str(class_id or 'All'),
        f"Matched {matched} student photos ({len(unmatched)} unmatched)"
    )

    if matched > 0:
        extra = f" ({len(unmatched)}টি ফাইল ম্যাচ হয়নি: {', '.join(unmatched[:5])})" if unmatched else ""
        flash(f'✅ মোট {matched} জন শিক্ষার্থীর ছবি সফলভাবে আপডেট হয়েছে!{extra}', 'success')
    else:
        flash('⚠️ কোনো শিক্ষার্থীর সাথে ছবি ম্যাচ হয়নি! ফাইলের নাম Student ID (যেমন: 20261001.jpg) অথবা ক্লাস সিলেক্ট করে রোল (01.jpg) হিসেবে রাখুন।', 'warning')

    return redirect(url_for('students.students_list'))
