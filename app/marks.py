from flask import Blueprint, render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user
from app import db
from app.models import ClassLevel, Section, Subject, Exam, Student, Mark, TeacherSubject, format_roll_2digit, log_activity
from app.services.excel_handler import read_xlsx_sheets, col_dict_to_list
from app.services.auth_service import staff_required
from app.services.module_service import module_required
from app.services.tenant_service import scope_model_query, get_scoped_or_404
from app.services.session_service import get_active_session_year, get_exams_for_session

marks_bp = Blueprint('marks', __name__)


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


def get_allowed_classes_and_subjects(user):
    """অ্যাডমিনের জন্য সব ক্লাস ও বিষয় এবং শিক্ষকের জন্য তার নির্ধারিত বিষয়গুলো রিটার্ন করে।"""
    if getattr(user, 'role', None) not in ('admin', 'superadmin', 'teacher'):
        return [], [], True

    scoped_classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    scoped_cids = [c.id for c in scoped_classes]
    scoped_subjects = Subject.query.filter(Subject.class_id.in_(scoped_cids)).all() if scoped_cids else []

    if getattr(user, 'role', None) in ('admin', 'superadmin'):
        return scoped_classes, scoped_subjects, False

    assignments = scope_model_query(
        TeacherSubject.query.filter_by(user_id=user.id),
        TeacherSubject,
        include_branch=False,
    ).all()
    if not assignments:
        # যদি শিক্ষকের এখনো কোনো নির্দিষ্ট বিষয় অ্যাসাইন করা না থাকে, তবে সব ক্লাস/বিষয় দেখার অপশন রাখা হলো
        return scoped_classes, scoped_subjects, False

    allowed_class_ids = sorted({a.class_id for a in assignments if a.class_id in set(scoped_cids)})
    allowed_subject_ids = sorted({a.subject_id for a in assignments})
    classes = [c for c in scoped_classes if c.id in set(allowed_class_ids)]
    subjects = [s for s in scoped_subjects if s.id in set(allowed_subject_ids)]
    return classes, subjects, True


@marks_bp.route('/marks/entry', methods=['GET', 'POST'])
@login_required
@staff_required
@module_required('results_cards')
def marks_entry():
    classes, subjects, is_restricted_teacher = get_allowed_classes_and_subjects(current_user)
    allowed_sub_ids = {s.id for s in subjects}
    scoped_class_ids = [c.id for c in classes]

    if request.method == 'POST':
        subject_id = safe_int(request.form.get('subject_id'))
        exam_id = safe_int(request.form.get('exam_id'))
        entry_type = request.form.get('entry_type', 'both')
        student_ids = request.form.getlist('student_ids')

        if not subject_id or not exam_id:
            flash("Please select Subject and Exam properly before saving marks.", "danger")
            return redirect(url_for('marks.marks_entry'))

        if is_restricted_teacher and subject_id not in allowed_sub_ids:
            flash("❌ আপনার এই বিষয়ে নম্বর ইনপুট দেওয়ার পারমিশন নেই!", "danger")
            return redirect(url_for('marks.marks_entry'))

        subject_obj = Subject.query.get_or_404(subject_id)
        get_scoped_or_404(ClassLevel, subject_obj.class_id)
        get_scoped_or_404(Exam, exam_id)

        try:
            parsed_st_ids = [sid for sid in (safe_int(x) for x in student_ids) if sid]
            allowed_st_ids = {
                r[0]
                for r in scope_model_query(Student.query, Student)
                .filter(
                    Student.id.in_(parsed_st_ids),
                    Student.class_id == subject_obj.class_id,
                )
                .with_entities(Student.id)
                .all()
            } if parsed_st_ids else set()

            existing_marks = {
                m.student_id: m
                for m in Mark.query.filter(
                    Mark.student_id.in_(list(allowed_st_ids)),
                    Mark.subject_id == subject_id,
                    Mark.exam_id == exam_id,
                ).all()
            } if allowed_st_ids else {}

            for student_id in parsed_st_ids:
                if student_id not in allowed_st_ids:
                    continue

                mark = existing_marks.get(student_id)
                if not mark:
                    mark = Mark(student_id=student_id, subject_id=subject_id, exam_id=exam_id)
                    db.session.add(mark)
                    existing_marks[student_id] = mark

                import math
                max_full = float(subject_obj.full_marks or 100) if subject_obj else 100.0
                max_monthly = float(subject_obj.effective_monthly_marks) if subject_obj else 30.0
                max_semester = float(subject_obj.effective_semester_marks) if subject_obj else max_full
                if subject_obj and subject_obj.has_monthly_exam and entry_type in ['monthly', 'both']:
                    m_val = request.form.get(f'monthly_{student_id}')
                    if m_val is not None:
                        parsed_m = float(m_val) if m_val.strip() else 0.0
                        if not math.isfinite(parsed_m) or parsed_m < 0:
                            parsed_m = 0.0
                        mark.monthly_mark = min(parsed_m, max_monthly)
                elif subject_obj and not subject_obj.has_monthly_exam:
                    mark.monthly_mark = 0.0

                if entry_type in ['semester', 'both']:
                    s_val = request.form.get(f'semester_{student_id}')
                    if s_val is not None:
                        parsed_s = float(s_val) if s_val.strip() else 0.0
                        if not math.isfinite(parsed_s) or parsed_s < 0:
                            parsed_s = 0.0
                        mark.semester_mark = min(parsed_s, max_semester)

                is_absent = request.form.get(f'absent_{student_id}') == '1'
                mark.is_absent = is_absent

            db.session.commit()
            log_activity(
                "MARKS_SAVED",
                "Mark",
                f"Sub:{subject_id}/Exam:{exam_id}",
                f"Saved marks for {len(allowed_st_ids)} students (Subject={subject_obj.name if subject_obj else subject_id}, Type={entry_type})"
            )
            flash("✅ Marks saved and updated successfully!", "success")

            c_id = request.form.get('class_id_hidden', '')
            s_id = request.form.get('section_id_hidden', '')
            sess_yr = request.form.get('session_year_hidden', '')
            return redirect(url_for(
                'marks.marks_entry',
                class_id=c_id, section_id=s_id, session_year=sess_yr,
                subject_id=subject_id, exam_id=exam_id, entry_type=entry_type
            ))

        except Exception as e:
            db.session.rollback()
            flash(f"Error saving marks: {str(e)}", "danger")
            return redirect(url_for('marks.marks_entry'))

    sections = Section.query.filter(Section.class_id.in_(scoped_class_ids)).all() if scoped_class_ids else []
    active_sess = get_active_session_year()
    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    sub_id = safe_int(request.args.get('subject_id'))
    e_id = safe_int(request.args.get('exam_id'))
    req_session_year = safe_int(request.args.get('session_year'))
    effective_session = str(req_session_year) if req_session_year else active_sess
    exams = get_exams_for_session(effective_session, fallback_all=True)
    entry_type = request.args.get('entry_type', 'both')

    allowed_class_id_set = set(scoped_class_ids)
    if c_id and c_id not in allowed_class_id_set:
        c_id = None
    if sub_id and sub_id not in allowed_sub_ids:
        sub_id = None
    selected_subject_obj = next((s for s in subjects if s.id == sub_id), None) if sub_id else None

    students = []
    if c_id:
        query = scope_model_query(Student.query, Student).filter_by(class_id=c_id)
        if s_id:
            query = query.filter_by(section_id=s_id)

        target_year = str(req_session_year) if req_session_year else None
        if not target_year and e_id:
            exam_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first()
            if exam_obj and exam_obj.year and query.filter_by(session_year=str(exam_obj.year)).count() > 0:
                target_year = str(exam_obj.year)
        if not target_year:
            target_year = active_sess

        if target_year:
            query = query.filter_by(session_year=str(target_year))

        students = query.order_by(db.cast(Student.roll_number, db.Integer).asc()).all()

    student_marks = {}
    if students and sub_id and e_id:
        st_ids = [s.id for s in students]
        student_marks = {
            m.student_id: m
            for m in Mark.query.filter(
                Mark.student_id.in_(st_ids),
                Mark.subject_id == sub_id,
                Mark.exam_id == e_id,
            ).all()
        }

    return render_template(
        'marks_entry.html',
        classes=classes, sections=sections, subjects=subjects, exams=exams,
        students=students, student_marks=student_marks,
        selected_subject_obj=selected_subject_obj,
        selected_class=c_id if c_id else '',
        selected_section=s_id if s_id else '',
        selected_subject=sub_id if sub_id else '',
        selected_exam=e_id if e_id else '',
        selected_session=effective_session,
        entry_type=entry_type,
        is_restricted_teacher=is_restricted_teacher
    )


@marks_bp.route('/marks/import', methods=['POST'])
@login_required
@staff_required
@module_required('results_cards')
def import_marks():
    import math
    file = request.files.get('excel_file')
    class_id = safe_int(request.form.get('class_id'))
    section_id = safe_int(request.form.get('section_id'))
    subject_id = safe_int(request.form.get('subject_id'))
    exam_id = safe_int(request.form.get('exam_id'))
    if not class_id or not subject_id or not exam_id:
        flash('❌ ক্লাস, বিষয় এবং পরীক্ষা নির্বাচন করুন।', 'danger')
        return redirect(url_for('marks.marks_entry'))
    get_scoped_or_404(ClassLevel, class_id)
    exam_obj = get_scoped_or_404(Exam, exam_id)
    sub_check = Subject.query.filter_by(id=subject_id, class_id=class_id).first()
    if not sub_check:
        flash('❌ নির্বাচিত বিষয়টি এই ক্লাসের জন্য সঠিক নয়।', 'danger')
        return redirect(url_for('marks.marks_entry', class_id=class_id))

    _, allowed_subjects, is_restricted_teacher = get_allowed_classes_and_subjects(current_user)
    if is_restricted_teacher and subject_id not in {s.id for s in allowed_subjects}:
        flash('❌ আপনার এই বিষয়ে নম্বর ইমপোর্ট করার পারমিশন নেই!', 'danger')
        return redirect(url_for('marks.marks_entry'))

    if not file or not file.filename or not file.filename.lower().endswith('.xlsx'):
        flash('Please upload a valid Excel file (.xlsx)', 'danger')
        return redirect(url_for('marks.marks_entry', class_id=class_id, section_id=section_id, subject_id=subject_id, exam_id=exam_id))

    try:
        sheets = read_xlsx_sheets(file)
        if not sheets:
            flash('Uploaded Excel file is empty!', 'danger')
            return redirect(url_for('marks.marks_entry', class_id=class_id, section_id=section_id, subject_id=subject_id, exam_id=exam_id))

        _, rows_dict = sheets[0]
        marks_added_or_updated = 0
        max_monthly = float(sub_check.effective_monthly_marks)
        max_semester = float(sub_check.effective_semester_marks)
        exam_year = str(exam_obj.year).strip() if (exam_obj and exam_obj.year) else None

        for r_idx, rdict in sorted(rows_dict.items()):
            if r_idx == 1 and str(rdict.get('A', '')).lower().startswith('roll'):
                continue
            row = col_dict_to_list(rdict, 6)
            if row[0] is not None and str(row[0]).strip() != '':
                raw_id_or_roll = str(row[0]).strip()
                roll_2d = format_roll_2digit(raw_id_or_roll)

                base_q = scope_model_query(Student.query, Student).filter(
                    Student.class_id == class_id,
                    (Student.roll_number == roll_2d) |
                    (Student.roll_number == raw_id_or_roll) |
                    (Student.student_uid == raw_id_or_roll)
                )
                if section_id:
                    base_q = base_q.filter_by(section_id=section_id)
                student = base_q.filter_by(session_year=exam_year).first() if exam_year else None
                if not student:
                    student = base_q.first()

                if student:
                    monthly = safe_float(row[1]) if len(row) > 1 and row[1] is not None else 0.0
                    semester = safe_float(row[2]) if len(row) > 2 and row[2] is not None else 0.0
                    if not math.isfinite(monthly) or monthly < 0:
                        monthly = 0.0
                    if not math.isfinite(semester) or semester < 0:
                        semester = 0.0
                    monthly = min(monthly, max_monthly) if sub_check.has_monthly_exam else 0.0
                    semester = min(semester, max_semester)
                    is_absent = str(row[3]).strip().lower() in ['1', 'yes', 'true', 'abs'] if len(row) > 3 and row[3] is not None else False

                    if is_absent:
                        monthly = 0.0
                        semester = 0.0

                    mark = Mark.query.filter_by(student_id=student.id, subject_id=subject_id, exam_id=exam_id).first()
                    if mark:
                        mark.monthly_mark = monthly
                        mark.semester_mark = semester
                        mark.is_absent = is_absent
                    else:
                        new_mark = Mark(
                            student_id=student.id, subject_id=subject_id, exam_id=exam_id,
                            monthly_mark=monthly, semester_mark=semester, is_absent=is_absent
                        )
                        db.session.add(new_mark)
                    marks_added_or_updated += 1

        db.session.commit()
        log_activity(
            "MARKS_IMPORTED",
            "Mark",
            f"Class:{class_id}/Sub:{subject_id}/Exam:{exam_id}",
            f"Imported/updated {marks_added_or_updated} mark rows from Excel"
        )
        flash(f'✅ {marks_added_or_updated} students marks imported & updated successfully!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error importing marks: {str(e)}', 'danger')

    return redirect(url_for('marks.marks_entry', class_id=class_id, section_id=section_id, subject_id=subject_id, exam_id=exam_id))
