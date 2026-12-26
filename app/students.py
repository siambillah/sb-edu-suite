import io
import os
import zipfile
from PIL import Image
from werkzeug.utils import secure_filename
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, g
from flask_login import login_required
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from app import db
from app.models import (
    ClassLevel, Section, Subject, Exam, Student, Mark, SystemSetting,
    FeePayment, OnlineAdmission, PaymentTransaction,
    format_roll_2digit, get_class_code_for_id, generate_student_uid, log_activity
)
from app.paths import get_uploads_dir
from app.services.excel_handler import read_xlsx_sheets, col_dict_to_list
from app.services.license_service import get_license_status
from app.services.media_service import save_compressed_image
from app.services.auth_service import admin_required, staff_required
from app.services.tenant_service import scope_model_query, get_scoped_or_404, get_tenant_setting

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
    session_year = request.args.get('session_year', '2026').strip() or '2026'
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

        # ২০২৬ সালের জন্য ৩টি সেমিস্টার পরীক্ষা অটো তৈরি করা (যদি না থাকে)
        exams_base_q = scope_model_query(Exam.query, Exam)
        if create_exams:
            for ex_name, wt in [('1st Semester', 25), ('2nd Semester', 25), ('3rd Semester', 50)]:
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
        flash(
            f'✅ সফলভাবে {promoted_count} জন শিক্ষার্থীকে {from_session} থেকে {to_session} সেশনে পরবর্তী ক্লাসে প্রমোট করা হয়েছে! '
            f'({skipped_count} জন আগে থেকেই প্রমোট করা ছিল)',
            'success'
        )
        return redirect(url_for('students.students_list'))

    # ক্লাসভিত্তিক স্টুডেন্ট সংখ্যা দেখানোর জন্য (1-query GROUP BY per session)
    st_scoped = scope_model_query(Student.query, Student)
    rows_2025 = (
        st_scoped.filter(Student.session_year == '2025')
        .with_entities(Student.class_id, func.count(Student.id))
        .group_by(Student.class_id)
        .all()
    )
    rows_2026 = (
        st_scoped.filter(Student.session_year == '2026')
        .with_entities(Student.class_id, func.count(Student.id))
        .group_by(Student.class_id)
        .all()
    )
    map_2025 = {cid: int(cnt or 0) for cid, cnt in rows_2025}
    map_2026 = {cid: int(cnt or 0) for cid, cnt in rows_2026}
    session_2025_counts = {c.id: map_2025.get(c.id, 0) for c in classes}
    session_2026_counts = {c.id: map_2026.get(c.id, 0) for c in classes}
    summary = [
        {
            'class_obj': c,
            'count_2025': session_2025_counts.get(c.id, 0),
            'count_2026': session_2026_counts.get(c.id, 0),
        }
        for c in classes
    ]

    return render_template(
        'promote_students.html',
        classes=classes,
        class_map=class_map,
        session_2025_counts=session_2025_counts,
        session_2026_counts=session_2026_counts,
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
        session_year = (request.form.get('session_year') or '2026').strip()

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


@students_bp.route('/student/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_student(id):
    student = get_scoped_or_404(Student, id)
    name = student.name_en

    # FK-safe cleanup (PRAGMA foreign_keys=ON compliance)
    OnlineAdmission.query.filter_by(student_id=student.id).update(
        {OnlineAdmission.student_id: None}, synchronize_session=False
    )
    fp_ids = [r[0] for r in db.session.query(FeePayment.id).filter_by(student_id=student.id).all()]
    if fp_ids:
        PaymentTransaction.query.filter(PaymentTransaction.fee_payment_id.in_(fp_ids)).update(
            {PaymentTransaction.fee_payment_id: None}, synchronize_session=False
        )
    PaymentTransaction.query.filter_by(student_id=student.id).update(
        {PaymentTransaction.student_id: None}, synchronize_session=False
    )

    db.session.delete(student)
    db.session.commit()
    log_activity("STUDENT_DELETED", "Student", id, f"Deleted student {name}")
    flash(f'🗑️ Student "{name}" deleted successfully.', 'info')
    return redirect(url_for('students.students_list'))


@students_bp.route('/student/import', methods=['POST'])
@login_required
@admin_required
def import_students():
    file = request.files.get('excel_file')
    default_class_id = safe_int(request.form.get('class_id'))
    default_session = (request.form.get('session_year') or '2026').strip()

    if not file or not file.filename or not file.filename.lower().endswith('.xlsx'):
        flash('Please upload a valid Excel file (.xlsx)', 'danger')
        return redirect(url_for('students.students_list'))

    try:
        sheets = read_xlsx_sheets(file)
        if not sheets:
            flash('Excel file is empty!', 'danger')
            return redirect(url_for('students.students_list'))

        first_sheet_name, first_rows = sheets[0]
        r3 = first_rows.get(3, {})

        is_2025_style = (
            str(r3.get('A', '')).lower().startswith('roll') and
            str(r3.get('B', '')).lower().startswith('name') and
            len(sheets) > 1
        )

        students_added = 0
        marks_imported = 0

        scoped_classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
        scoped_class_ids = {c.id for c in scoped_classes}
        fallback_class_id = scoped_classes[0].id if scoped_classes else None

        if is_2025_style:
            class_id = default_class_id if default_class_id in scoped_class_ids else None
            if not class_id:
                i2_val = str(first_rows.get(2, {}).get('I', '')).strip().lower()
                sheet_l = first_sheet_name.lower()
                for c in scoped_classes:
                    cn = (c.name or '').strip().lower()
                    if cn and (cn in i2_val or cn in sheet_l):
                        class_id = c.id
                        break
            if not class_id:
                class_id = fallback_class_id
            if not class_id:
                flash('❌ ইমপোর্ট করার আগে অন্তত একটি ক্লাস তৈরি করুন।', 'danger')
                return redirect(url_for('students.students_list'))

            row_to_student = {}
            for r_idx, row in sorted(first_rows.items()):
                if r_idx < 4:
                    continue
                name_en = str(row.get('B', '')).strip()
                if not name_en or name_en == '0':
                    continue
                roll_2d = format_roll_2digit(row.get('A', '01'))
                sess = str(row.get('N', default_session) or default_session).strip().split('.')[0]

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
                        class_id=class_id,
                        father_name=row.get('D') or None,
                        mother_name=row.get('E') or None,
                        phone=row.get('J') if row.get('J') not in [None, '', 'None'] else None,
                        blood_group=row.get('L') or None
                    )
                    db.session.add(st)
                    db.session.flush()
                    students_added += 1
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
            if not exams:
                exams = exams_q.order_by(Exam.id.asc()).all()
            e1_id = exams[0].id if len(exams) > 0 else None
            e2_id = exams[1].id if len(exams) > 1 else None
            e3_id = exams[2].id if len(exams) > 2 else None

            for sname, srows in sheets[1:]:
                std_sname = subject_name_map.get(sname.strip().lower())
                if not std_sname:
                    continue
                sub_obj = Subject.query.filter_by(class_id=class_id, name=std_sname).first()
                if not sub_obj:
                    continue
                for r_idx, st in row_to_student.items():
                    srow = srows.get(r_idx, {})
                    if sub_obj.has_monthly_exam:
                        pairs = [
                            (e1_id, safe_float(srow.get('C')), safe_float(srow.get('D'))),
                            (e2_id, safe_float(srow.get('E')), safe_float(srow.get('F'))),
                            (e3_id, safe_float(srow.get('G')), safe_float(srow.get('H'))),
                        ]
                    else:
                        pairs = [
                            (e1_id, 0.0, safe_float(srow.get('C'))),
                            (e2_id, 0.0, safe_float(srow.get('D'))),
                            (e3_id, 0.0, safe_float(srow.get('E'))),
                        ]
                    for ex_id, m_val, sem_val in pairs:
                        if not ex_id:
                            continue
                        mk = Mark.query.filter_by(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id).first()
                        if not mk:
                            mk = Mark(student_id=st.id, subject_id=sub_obj.id, exam_id=ex_id)
                            db.session.add(mk)
                        mk.monthly_mark = m_val
                        mk.semester_mark = sem_val
                        mk.is_absent = False
                        marks_imported += 1

            db.session.commit()
            flash(f'✅ 2025/2026 Full Workbook Imported! {students_added} new students & {marks_imported} mark entries updated.', 'success')
        else:
            for r_idx, row_dict in sorted(first_rows.items()):
                if r_idx == 1 and str(row_dict.get('A', '')).lower() in ['roll', 'roll_number', 'name_en']:
                    continue
                row = col_dict_to_list(row_dict, 6)
                if row[0] and row[1]:
                    roll_2d = format_roll_2digit(row[0])
                    name_en = str(row[1]).strip()
                    raw_cid = safe_int(row[2])
                    c_id = raw_cid if raw_cid in scoped_class_ids else (default_class_id if default_class_id in scoped_class_ids else fallback_class_id)
                    if not c_id:
                        continue
                    phone = str(row[3]).strip() if row[3] else None
                    tid = getattr(g, 'current_tenant_id', None)
                    bid = _resolve_write_branch_id(c_id)
                    uid = generate_student_uid(default_session, c_id, roll_2d, tenant_id=tid)
                    new_student = Student(
                        tenant_id=tid,
                        branch_id=bid,
                        student_uid=uid,
                        session_year=str(default_session),
                        roll_number=roll_2d,
                        name_en=name_en,
                        class_id=c_id,
                        phone=phone
                    )
                    db.session.add(new_student)
                    db.session.flush()
                    students_added += 1
            db.session.commit()
            flash(f'✅ {students_added} students imported with Auto-Generated Unique IDs!', 'success')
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


def _find_student_for_photo_stem(stem, class_id=None, session_year=None):
    """ফাইলের নাম থেকে শিক্ষার্থী খুঁজে বের করে (যেমন: 20261001.jpg, T2-20261001_Rahim.jpg বা ক্লাস সিলেক্ট থাকলে 01.jpg)।"""
    key = str(stem or '').strip()
    if not key:
        return None
    st_q = scope_model_query(Student.query, Student)
    st = st_q.filter_by(student_uid=key).first()
    if st:
        return st
    underscore_tok = key.split('_')[0].strip()
    if underscore_tok and underscore_tok != key:
        st = st_q.filter_by(student_uid=underscore_tok).first()
        if st:
            return st
    first_tok = underscore_tok.split('-')[0].strip() if underscore_tok else ''
    if first_tok and first_tok not in (key, underscore_tok):
        st = st_q.filter_by(student_uid=first_tok).first()
        if st:
            return st
    if class_id:
        roll_2d = format_roll_2digit(first_tok or key)
        q = st_q.filter_by(class_id=class_id).filter(
            db.or_(Student.roll_number == roll_2d, Student.roll_number == first_tok)
        )
        if session_year:
            q = q.filter_by(session_year=str(session_year))
        st = q.first()
        if st:
            return st
    return None


@students_bp.route('/students/bulk-photos', methods=['POST'])
@login_required
@admin_required
def bulk_upload_photos():
    """একবারে একাধিক ছবি অথবা ZIP আর্কাইভ আপলোড করে Student ID / Roll অনুযায়ী অটো-ম্যাচ করে।"""
    class_id = safe_int(request.form.get('class_id'))
    session_year = (request.form.get('session_year') or '').strip()
    uploaded_files = request.files.getlist('photo_files')

    if not uploaded_files or not any(f.filename for f in uploaded_files):
        flash('⚠️ অনুগ্রহ করে অন্তত একটি ছবি অথবা .zip ফাইল নির্বাচন করুন।', 'warning')
        return redirect(url_for('students.students_list'))

    upload_dir = get_uploads_dir()
    os.makedirs(upload_dir, exist_ok=True)
    allowed_exts = {'.jpg', '.jpeg', '.png', '.webp'}
    matched = 0
    unmatched = []

    def process_image_entry(filename, raw_bytes):
        nonlocal matched
        base = os.path.basename(filename)
        if not base or base.startswith('.') or base.startswith('__'):
            return
        stem, ext = os.path.splitext(base)
        if ext.lower() not in allowed_exts:
            return
        st = _find_student_for_photo_stem(stem, class_id=class_id, session_year=session_year)
        if not st:
            unmatched.append(base)
            return
        safe_uid = secure_filename(st.student_uid or str(st.id))
        dest_name = f"{safe_uid}_photo.jpg"
        dest_path = os.path.join(upload_dir, dest_name)
        if _save_optimized_student_photo(raw_bytes, dest_path):
            st.photo = dest_name
            matched += 1
        else:
            unmatched.append(base)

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
