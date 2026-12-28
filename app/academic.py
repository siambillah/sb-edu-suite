from flask import Blueprint, render_template, request, redirect, url_for, flash, g
from flask_login import login_required
from sqlalchemy import func
from app import db
from app.models import ClassLevel, Section, Subject, Exam, Mark, ExamRoutine, ExamHallDuty, log_activity
from app.services.auth_service import admin_required
from app.services.tenant_service import scope_model_query, get_scoped_or_404, get_tenant_setting
from app.services.session_service import get_active_session_year, normalize_session_year

academic_bp = Blueprint('academic', __name__)


def _resolve_write_branch_id():
    bid = getattr(g, 'current_branch_id', None)
    if bid is None:
        avail = getattr(g, 'available_branches', []) or []
        if avail:
            main_b = next((b for b in avail if b.is_main), avail[0])
            bid = main_b.id
    return bid


@academic_bp.route('/academic/setup', methods=['GET', 'POST'])
@login_required
@admin_required
def academic_setup():
    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()

    if request.method == 'POST':
        if 'add_class' in request.form:
            name = (request.form.get('name') or '').strip()
            class_code = (request.form.get('class_code') or '').strip()
            new_cls = ClassLevel(
                tenant_id=tid,
                branch_id=bid,
                name=name,
                class_code=class_code if class_code else None,
            )
            db.session.add(new_cls)
            db.session.flush()
            if not new_cls.class_code:
                new_cls.class_code = f"{new_cls.id * 10:02d}"
            db.session.commit()
            flash('Class added successfully!', 'success')
            return redirect(url_for('academic.academic_setup') + '#class')

        elif 'add_section' in request.form:
            name = (request.form.get('name') or '').strip()
            try:
                class_id = int(request.form.get('class_id') or '')
            except (ValueError, TypeError):
                flash('Please select a valid class.', 'danger')
                return redirect(url_for('academic.academic_setup') + '#section')
            cls_obj = get_scoped_or_404(ClassLevel, class_id)
            db.session.add(Section(name=name, class_id=cls_obj.id))
            db.session.commit()
            flash('Section added successfully!', 'success')
            return redirect(url_for('academic.academic_setup') + '#section')

        elif 'add_subject' in request.form:
            name = (request.form.get('name') or '').strip()
            class_ids = request.form.getlist('class_ids')
            try:
                full_marks = max(1, int(request.form.get('full_marks') or 100))
            except (ValueError, TypeError):
                full_marks = 100
            has_monthly = request.form.get('has_monthly_exam') == 'on'
            max_m = max(1, full_marks - 1) if full_marks > 1 else 1
            try:
                monthly_full_marks = max(1, min(max_m, int(request.form.get('monthly_full_marks') or 30)))
            except (ValueError, TypeError):
                monthly_full_marks = min(30, max_m)

            if not class_ids:
                flash('Please select at least one class.', 'danger')
            else:
                scoped_cids = {
                    c.id for c in scope_model_query(ClassLevel.query, ClassLevel).all()
                }
                for cid in class_ids:
                    try:
                        cid_int = int(cid)
                    except (ValueError, TypeError):
                        continue
                    if cid_int in scoped_cids:
                        db.session.add(Subject(
                            name=name,
                            class_id=cid_int,
                            full_marks=full_marks,
                            has_monthly_exam=has_monthly,
                            monthly_full_marks=monthly_full_marks,
                        ))
                db.session.commit()
                flash('Subject added successfully to selected classes!', 'success')
            return redirect(url_for('academic.academic_setup') + '#subject')

        elif 'add_exam' in request.form:
            name = (request.form.get('name') or '').strip()
            year = str(request.form.get('year') or get_active_session_year()).strip()
            try:
                term_weight = max(0.0, min(100.0, float(request.form.get('term_weight') or 25)))
            except (ValueError, TypeError):
                term_weight = 25.0
            if not name:
                flash('⚠️ পরীক্ষার নাম অবশ্যই দিতে হবে।', 'warning')
                return redirect(url_for('academic.academic_setup') + '#exam')
            db.session.add(Exam(
                tenant_id=tid,
                branch_id=bid,
                name=name,
                year=year,
                term_weight=term_weight,
            ))
            db.session.commit()
            log_activity("EXAM_CREATED", "Exam", name, f"Added exam {name} ({year}, weight={term_weight}%)")
            flash('Exam added successfully!', 'success')
            return redirect(url_for('academic.academic_setup') + '#exam')

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    sections = Section.query.filter(Section.class_id.in_(class_ids)).all() if class_ids else []
    subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).all() if class_ids else []

    active_sess = get_active_session_year()
    exam_session_filter = (request.args.get('exam_session') or active_sess).strip()
    exams_base_q = scope_model_query(Exam.query, Exam).order_by(Exam.year.desc(), Exam.id.asc())
    all_exams_count = exams_base_q.count()
    if exam_session_filter.lower() == 'all':
        exams = exams_base_q.all()
    else:
        exams = exams_base_q.filter(Exam.year == exam_session_filter).all()

    exam_ids = [e.id for e in exams]
    exam_mark_counts = dict(
        db.session.query(Mark.exam_id, func.count(Mark.id))
        .filter(Mark.exam_id.in_(exam_ids))
        .group_by(Mark.exam_id)
        .all()
    ) if exam_ids else {}

    return render_template(
        'academic_setup.html',
        classes=classes,
        sections=sections,
        subjects=subjects,
        exams=exams,
        exam_session_filter=exam_session_filter,
        exam_mark_counts=exam_mark_counts,
        all_exams_count=all_exams_count,
    )


@academic_bp.route('/academic/subject/edit/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_subject(id):
    subject = Subject.query.get_or_404(id)
    get_scoped_or_404(ClassLevel, subject.class_id)
    subject.name = (request.form.get('name') or '').strip()
    try:
        subject.full_marks = max(1, int(request.form.get('full_marks') or 100))
    except (ValueError, TypeError):
        subject.full_marks = subject.full_marks or 100
    subject.has_monthly_exam = request.form.get('has_monthly_exam') == 'on'
    max_m = max(1, subject.full_marks - 1) if subject.full_marks > 1 else 1
    try:
        mfm = int(request.form.get('monthly_full_marks') or (subject.monthly_full_marks or 30))
        subject.monthly_full_marks = max(1, min(max_m, mfm))
    except (ValueError, TypeError):
        subject.monthly_full_marks = min(30, max_m)
    db.session.commit()
    flash('Subject updated successfully!', 'success')
    return redirect(url_for('academic.academic_setup') + '#subject')


@academic_bp.route('/academic/class/edit/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_class(id):
    class_obj = get_scoped_or_404(ClassLevel, id)
    class_obj.name = (request.form.get('name') or '').strip()
    if request.form.get('class_code'):
        class_obj.class_code = request.form.get('class_code').strip()
    db.session.commit()
    flash('Class updated successfully!', 'success')
    return redirect(url_for('academic.academic_setup') + '#class')


@academic_bp.route('/academic/section/edit/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_section(id):
    section = Section.query.get_or_404(id)
    get_scoped_or_404(ClassLevel, section.class_id)
    section.name = (request.form.get('name') or '').strip()
    db.session.commit()
    flash('Section updated successfully!', 'success')
    return redirect(url_for('academic.academic_setup') + '#section')


@academic_bp.route('/academic/exam/edit/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_exam(id):
    exam = get_scoped_or_404(Exam, id)
    exam.name = (request.form.get('name') or '').strip()
    exam.year = str(request.form.get('year') or '').strip()
    if request.form.get('term_weight') not in (None, ''):
        try:
            exam.term_weight = max(0.0, min(100.0, float(request.form.get('term_weight'))))
        except (ValueError, TypeError):
            pass
    db.session.commit()
    log_activity("EXAM_UPDATED", "Exam", exam.id, f"Updated exam {exam.name} ({exam.year}, weight={exam.term_weight}%)")
    flash('Exam updated successfully!', 'success')
    return redirect(url_for('academic.academic_setup') + '#exam')


@academic_bp.route('/academic/exam/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_exam(id):
    exam = get_scoped_or_404(Exam, id)
    mark_cnt = Mark.query.filter_by(exam_id=exam.id).count()
    force = (request.form.get('force') or '').strip() == '1'
    if mark_cnt > 0 and not force:
        flash(f'⚠️ "{exam.name}" ({exam.year}) পরীক্ষায় {mark_cnt}টি নম্বর এন্ট্রি আছে! ডিলিট নিশ্চিত করতে পুনরায় কনফার্ম করুন।', 'warning')
        return redirect(url_for('academic.academic_setup') + '#exam')

    ex_label = f"{exam.name} ({exam.year})"
    Mark.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    ExamRoutine.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    ExamHallDuty.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    db.session.delete(exam)
    db.session.commit()
    log_activity("EXAM_DELETED", "Exam", id, f"Deleted exam {ex_label} (marks removed={mark_cnt})")
    flash(f'🗑️ পরীক্ষা "{ex_label}" সফলভাবে ডিলিট করা হয়েছে।', 'info')
    return redirect(url_for('academic.academic_setup') + '#exam')


@academic_bp.route('/academic/exam/create-presets', methods=['POST'])
@login_required
@admin_required
def create_exam_presets():
    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()
    target_year = normalize_session_year(request.form.get('year')) or get_active_session_year()
    preset_type = (request.form.get('preset_type') or '').strip().lower()
    if preset_type not in ('madrasa', 'school'):
        setting = get_tenant_setting()
        inst = (getattr(setting, 'institution_type', '') or '').strip().lower()
        preset_type = 'madrasa' if ('madrasa' in inst or 'মাদ্রাসা' in inst) else 'school'

    presets = (
        [('১ম সাময়িক পরীক্ষা', 25.0), ('২য় সাময়িক পরীক্ষা', 25.0), ('বার্ষিক পরীক্ষা', 50.0)]
        if preset_type == 'madrasa'
        else [('1st Semester', 25.0), ('2nd Semester', 25.0), ('3rd Semester', 50.0)]
    )

    exams_q = scope_model_query(Exam.query, Exam)
    created = 0
    for ex_name, wt in presets:
        if not exams_q.filter_by(name=ex_name, year=str(target_year)).first():
            db.session.add(Exam(
                tenant_id=tid,
                branch_id=bid,
                name=ex_name,
                year=str(target_year),
                term_weight=wt,
            ))
            created += 1
    db.session.commit()
    if created > 0:
        log_activity("EXAM_PRESETS_CREATED", "Exam", target_year, f"Created {created} {preset_type} preset exams for {target_year}")
        flash(f'✅ সেশন {target_year}-এর জন্য {created}টি স্ট্যান্ডার্ড পরীক্ষা সফলভাবে তৈরি হয়েছে!', 'success')
    else:
        flash(f'ℹ️ সেশন {target_year}-এর স্ট্যান্ডার্ড পরীক্ষাগুলো আগে থেকেই তৈরি আছে।', 'info')
    return redirect(url_for('academic.academic_setup') + '#exam')
