import io
from urllib.parse import urlparse
from flask import Blueprint, render_template, request, redirect, url_for, flash, send_file
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload
from app import db
from app.models import (
    ClassLevel, Section, Subject, Exam, Student, Mark, SystemSetting,
    DEFAULT_ADMIT_RULES, format_roll_2digit, generate_student_uid,
    get_student_attendance_summary, get_bulk_attendance_summaries
)
from app.services.auth_service import admin_required, staff_required
from app.services.module_service import module_required
from app.services.tenant_service import scope_model_query, get_scoped_or_404, get_tenant_setting
from app.services.session_service import (
    get_active_session_year,
    get_available_sessions,
    get_exams_for_session,
)
from app.services.result_engine import (
    calculate_single_term_result, calculate_gpa, grade_from_gpa, format_ordinal
)
from app.services.excel_handler import generate_xlsx_bytes
from app.services.share_service import build_result_share_message, build_whatsapp_url

reports_bp = Blueprint('reports', __name__)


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


def find_student_by_roll_or_uid(class_id, roll_or_uid, section_id=None, session_year=None):
    """রোল নম্বর (01 বা 1) অথবা অটো-জেনারেটেড ইউনিক আইডি (যেমন: 20251001) দিয়ে শিক্ষার্থী খুঁজে বের করে।"""
    q_str = str(roll_or_uid or '').strip()
    if not q_str:
        return None
    roll_2d = format_roll_2digit(q_str)

    base_q = scope_model_query(Student.query, Student)
    query = base_q
    if class_id:
        query = query.filter_by(class_id=class_id)
    if section_id:
        query = query.filter_by(section_id=section_id)
    if session_year:
        query = query.filter_by(session_year=str(session_year).strip())

    student = query.filter(
        (Student.student_uid == q_str) |
        (Student.roll_number == roll_2d) |
        (Student.roll_number == q_str)
    ).first()

    # যদি 2025501 (৭ ডিজিট) দিয়ে সার্চ করে তবে 20255001 (৮ ডিজিট) ম্যাচ করার সুবিধা
    if not student and len(q_str) == 7 and q_str.isdigit():
        alt_uid = q_str[:6] + '0' + q_str[6:]
        student = base_q.filter_by(student_uid=alt_uid).first()

    return student


def _get_students_for_class(c_id, s_id=None, session_year=None, exam_id=None):
    """নির্দিষ্ট ক্লাস, সেকশন ও সেশনের ছাত্রদের রোল অনুযায়ী সাজিয়ে রিটার্ন করে।"""
    query = (
        scope_model_query(Student.query, Student)
        .options(joinedload(Student.section))
        .filter_by(class_id=c_id)
    )
    if s_id:
        query = query.filter_by(section_id=s_id)

    target_year = str(session_year).strip() if session_year is not None and str(session_year).strip() else None
    if not target_year and exam_id:
        ex = scope_model_query(Exam.query.filter_by(id=exam_id), Exam).first()
        if ex and ex.year:
            ex_yr = str(ex.year).strip()
            if query.filter_by(session_year=ex_yr).count() > 0:
                target_year = ex_yr

    if target_year:
        query = query.filter_by(session_year=str(target_year))

    return query.order_by(db.cast(Student.roll_number, db.Integer).asc()).all()


def compute_term_class_results(c_id, e_id, s_id=None, session_year=None):
    """একটি ক্লাসের নির্দিষ্ট সেমিস্টারের সম্পূর্ণ ট্যাবুলেশন ও মেরিট পজিশন তৈরি করে।"""
    students = _get_students_for_class(c_id, s_id=s_id, session_year=session_year, exam_id=e_id)
    subjects = Subject.query.filter_by(class_id=c_id).all()
    full_marks_total = sum((sub.full_marks or 100) for sub in subjects)

    st_ids = [s.id for s in students]
    marks_map = {}
    if st_ids and e_id:
        for mk in Mark.query.filter(Mark.student_id.in_(st_ids), Mark.exam_id == e_id).all():
            marks_map[(mk.student_id, mk.subject_id)] = mk

    processed_results = []
    for student in students:
        student_data = {
            'id': student.id,
            'student_obj': student,
            'roll': student.roll_number,
            'student_uid': student.student_uid or '-',
            'name': student.name_en,
            'father_name': student.father_name or '-',
            'mother_name': student.mother_name or '-',
            'section_name': student.section.name if student.section else 'N/A',
            'session_year': student.session_year or 2025,
            'full_marks': full_marks_total,
            'subject_marks': {},
            'total_gpa_point': 0.0,
            'total_obtained': 0.0,
            'failed_subjects': 0
        }

        total_subjects_count = len(subjects)
        for subject in subjects:
            mark_record = marks_map.get((student.id, subject.id))

            if mark_record:
                if mark_record.is_absent:
                    result = {
                        'monthly_mark': 'Abs' if subject.has_monthly_exam else '-',
                        'semester_mark': 'Abs',
                        'total_obtained': 'Abs',
                        'grade': 'F',
                        'gpa_point': 0.0,
                        'is_fail': True
                    }
                else:
                    result = calculate_single_term_result(
                        semester_mark=mark_record.semester_mark,
                        monthly_mark=mark_record.monthly_mark,
                        full_marks=subject.full_marks,
                        has_monthly=subject.has_monthly_exam
                    )
            else:
                result = {
                    'monthly_mark': '-',
                    'semester_mark': '-',
                    'total_obtained': '-',
                    'grade': '-',
                    'gpa_point': 0.0,
                    'is_fail': True
                }

            student_data['subject_marks'][subject.name] = result

            if str(result['total_obtained']) not in ['Abs', '-']:
                student_data['total_obtained'] = round(student_data['total_obtained'] + float(result['total_obtained']), 2)
                student_data['total_gpa_point'] += result['gpa_point']

            if result.get('is_fail'):
                student_data['failed_subjects'] += 1

        if total_subjects_count > 0 and student_data['failed_subjects'] == 0:
            student_data['final_gpa'] = round(student_data['total_gpa_point'] / total_subjects_count, 2)
            student_data['final_grade'] = grade_from_gpa(student_data['final_gpa'])
        else:
            student_data['final_gpa'] = 0.0
            student_data['final_grade'] = f"Fail ({student_data['failed_subjects']})" if student_data['total_obtained'] > 0 else 'Absent'

        student_data['average_pct'] = round((student_data['total_obtained'] / full_marks_total) * 100, 2) if full_marks_total > 0 else 0.0
        processed_results.append(student_data)

    # মেরিট পজিশন নির্ণয় (প্রথমে পাস ও সর্বোচ্চ GPA ও সর্বোচ্চ নম্বর অনুযায়ী)
    ranked_pool = [r for r in processed_results if r['total_obtained'] > 0]
    ranked_pool.sort(key=lambda x: (x['failed_subjects'] == 0, x['final_gpa'], x['total_obtained']), reverse=True)

    rank_map = {}
    current_rank = 0
    prev_key = None
    for idx, item in enumerate(ranked_pool, start=1):
        key = (item['failed_subjects'] == 0, item['final_gpa'], item['total_obtained'])
        if key != prev_key:
            current_rank = idx
            prev_key = key
        rank_map[item['id']] = current_rank

    for r in processed_results:
        rk = rank_map.get(r['id'])
        r['rank'] = rk if rk else None
        r['position'] = format_ordinal(rk) if rk else '-'

    return processed_results, subjects, full_marks_total


def compute_annual_class_results(c_id, e1_id, e2_id, e3_id, s_id=None, session_year=None):
    """২০২৫ ফরম্যাটে (১ম সেমিস্টার ২৫% + ২য় সেমিস্টার ২৫% + ৩য় সেমিস্টার ৫০%) বার্ষিক ফলাফল ও র‍্যাঙ্ক তৈরি করে।"""
    students = _get_students_for_class(c_id, s_id=s_id, session_year=session_year, exam_id=e3_id)
    subjects_list = Subject.query.filter_by(class_id=c_id).all()
    full_marks_total = sum((sub.full_marks or 100) for sub in subjects_list)

    st_ids = [s.id for s in students]
    ex_ids = [eid for eid in (e1_id, e2_id, e3_id) if eid is not None]
    marks_map = {}
    if st_ids and ex_ids:
        for mk in Mark.query.filter(Mark.student_id.in_(st_ids), Mark.exam_id.in_(ex_ids)).all():
            marks_map[(mk.student_id, mk.subject_id, mk.exam_id)] = mk

    processed_results = []
    for student in students:
        student_data = {
            'id': student.id,
            'student_obj': student,
            'roll': student.roll_number,
            'student_uid': student.student_uid or '-',
            'name': student.name_en,
            'father_name': student.father_name or '-',
            'mother_name': student.mother_name or '-',
            'section_name': student.section.name if student.section else 'N/A',
            'session_year': student.session_year or 2025,
            'full_marks': full_marks_total,
            'subject_marks': {},
            'term1_total': 0.0,
            'term1_25': 0.0,
            'term2_total': 0.0,
            'term2_25': 0.0,
            'term3_total': 0.0,
            'term3_50': 0.0,
            'total_gpa_point': 0.0,
            'total_obtained': 0.0,
            'failed_subjects': 0
        }

        for subject in subjects_list:
            m1 = marks_map.get((student.id, subject.id, e1_id))
            m2 = marks_map.get((student.id, subject.id, e2_id))
            m3 = marks_map.get((student.id, subject.id, e3_id))

            def get_raw_total(mark_record, full_marks, has_monthly):
                if not mark_record or mark_record.is_absent:
                    return 0.0
                calc = calculate_single_term_result(mark_record.semester_mark, mark_record.monthly_mark, full_marks, has_monthly)
                return float(calc['total_obtained'])

            fm_sub = float(subject.full_marks or 100)
            raw1 = get_raw_total(m1, fm_sub, subject.has_monthly_exam)
            raw2 = get_raw_total(m2, fm_sub, subject.has_monthly_exam)
            raw3 = get_raw_total(m3, fm_sub, subject.has_monthly_exam)

            t1 = raw1 * 0.25
            t2 = raw2 * 0.25
            t3 = raw3 * 0.50
            sub_grand_total = round(t1 + t2 + t3, 2)

            sub_pct = (sub_grand_total / fm_sub) * 100.0 if fm_sub > 0 else 0.0
            gpa_info = calculate_gpa(sub_pct, full_marks=fm_sub, raw_obtained=sub_grand_total)
            gpa, grade = gpa_info['point'], gpa_info['grade']
            is_fail = (grade == 'F') or bool(m3 and m3.is_absent)
            if is_fail:
                grade = 'F'
                gpa = 0.0

            student_data['subject_marks'][subject.name] = {
                'raw1': round(raw1, 2),
                'term1_25': round(t1, 2),
                'raw2': round(raw2, 2),
                'term2_25': round(t2, 2),
                'raw3': round(raw3, 2),
                'final_50': round(t3, 2),
                'total': sub_grand_total,
                'grade': grade,
                'gpa': gpa,
                'is_fail': is_fail
            }

            student_data['term1_total'] = round(student_data['term1_total'] + raw1, 2)
            student_data['term2_total'] = round(student_data['term2_total'] + raw2, 2)
            student_data['term3_total'] = round(student_data['term3_total'] + raw3, 2)

            if not is_fail:
                student_data['total_gpa_point'] += gpa
            else:
                student_data['failed_subjects'] += 1

        # ২০২৫ Final Result.xlsx এর হুবহু ফর্মুলা:
        student_data['term1_25'] = round(student_data['term1_total'] * 0.25, 4)
        student_data['term2_25'] = round(student_data['term2_total'] * 0.25, 4)
        student_data['term3_50'] = round(student_data['term3_total'] * 0.50, 4)
        exact_total = student_data['term1_25'] + student_data['term2_25'] + student_data['term3_50']
        student_data['total_obtained'] = round(exact_total, 2)
        student_data['exact_total_obtained'] = exact_total

        avg_pct = (exact_total / full_marks_total) * 100.0 if full_marks_total > 0 else 0.0
        student_data['average_pct'] = round(avg_pct, 2)

        # ১) ২০২৫ এক্সেল স্টাইল ওভারঅল গড় ভিত্তিক GPA ও Grade
        overall_gpa_info = calculate_gpa(avg_pct, full_marks=100)
        student_data['overall_gpa'] = overall_gpa_info['point']
        student_data['overall_grade'] = overall_gpa_info['grade']

        # ২) বিষয়ভিত্তিক গড় CGPA
        total_sub = len(subjects_list)
        if total_sub > 0 and student_data['failed_subjects'] == 0:
            student_data['final_gpa'] = round(student_data['total_gpa_point'] / total_sub, 2)
            student_data['final_grade'] = grade_from_gpa(student_data['final_gpa'])
        else:
            student_data['final_gpa'] = 0.0
            student_data['final_grade'] = 'F'

        processed_results.append(student_data)

    # পজিশন নির্ণয়: উত্তীর্ণ শিক্ষার্থীরা আগে (মোট প্রাপ্ত নম্বর অনুযায়ী), তারপর অকৃতকার্যরা
    active_pool = [r for r in processed_results if r['exact_total_obtained'] > 0]
    active_pool.sort(key=lambda x: (x['failed_subjects'] == 0, x['exact_total_obtained']), reverse=True)

    rank_map = {}
    current_rank = 0
    prev_val = None
    for idx, item in enumerate(active_pool, start=1):
        val = (item['failed_subjects'] == 0, round(item['exact_total_obtained'], 4))
        if val != prev_val:
            current_rank = idx
            prev_val = val
        rank_map[item['id']] = current_rank

    for r in processed_results:
        rk = rank_map.get(r['id'])
        r['rank'] = rk if rk else None
        r['position'] = format_ordinal(rk) if rk else '-'

    return processed_results, subjects_list, full_marks_total


def _get_scoped_academic_context(session_year=None):
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    c_ids = [c.id for c in classes]
    sections = Section.query.filter(Section.class_id.in_(c_ids)).all() if c_ids else []
    exams = get_exams_for_session(session_year, fallback_all=True)
    return classes, sections, exams


@reports_bp.route('/reports/tabulation', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def tabulation_sheet():
    req_sess = safe_int(request.args.get('session_year'))
    active_sess = get_active_session_year()
    session_year = req_sess or safe_int(active_sess)
    classes, sections, exams = _get_scoped_academic_context(session_year=session_year)

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    e_id = safe_int(request.args.get('exam_id'))
    sort_by = request.args.get('sort_by', 'roll')  # 'roll' (2025 sheet style) or 'merit'

    processed_results = []
    subjects_list = []
    full_marks_total = 0

    if c_id and not e_id and exams:
        e_id = exams[0].id

    if c_id and e_id:
        get_scoped_or_404(ClassLevel, c_id)
        eff_sess = req_sess
        if not eff_sess:
            ex_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first()
            eff_sess = safe_int(ex_obj.year) if (ex_obj and ex_obj.year) else session_year
        processed_results, subjects_list, full_marks_total = compute_term_class_results(
            c_id, e_id, s_id, session_year=eff_sess
        )
        if sort_by == 'merit':
            processed_results.sort(key=lambda x: (x['rank'] is None, x['rank'] or 9999))

    return render_template(
        'tabulation_sheet.html',
        classes=classes, sections=sections, exams=exams,
        subjects=subjects_list, results=processed_results,
        full_marks_total=full_marks_total,
        selected_class=c_id if c_id else '',
        selected_section=s_id if s_id else '',
        selected_exam=e_id if e_id else '',
        selected_session=session_year if session_year else '',
        sort_by=sort_by
    )


@reports_bp.route('/reports/marksheet', methods=['GET', 'POST'])
@login_required
@staff_required
@module_required('results_cards')
def individual_marksheet():
    active_sess = get_active_session_year()
    classes, sections, exams = _get_scoped_academic_context(session_year=active_sess)
    student_data = None

    exam_id = safe_int(request.values.get('exam_id'))
    class_id = safe_int(request.values.get('class_id'))
    section_id = safe_int(request.values.get('section_id'))
    roll_or_uid = (request.values.get('roll_number') or '').strip()

    if request.method == 'POST' or (class_id and exam_id and roll_or_uid):
        student = find_student_by_roll_or_uid(class_id, roll_or_uid, section_id, session_year=active_sess)
        if not student:
            student = find_student_by_roll_or_uid(class_id, roll_or_uid, section_id)
        if student and not class_id:
            class_id = student.class_id

        exam = scope_model_query(Exam.query.filter_by(id=exam_id), Exam).first() if exam_id else (exams[0] if exams else None)
        class_level = scope_model_query(ClassLevel.query.filter_by(id=class_id), ClassLevel).first() if class_id else None

        if not student:
            flash("❌ Student not found! Please check Class, Roll Number (e.g. 01) or Student ID (e.g. 20251001).", "danger")
        elif not exam:
            flash("Invalid Exam selected.", "danger")
        else:
            section_name = student.section.name if student.section else 'N/A'
            class_results, subjects, full_marks_total = compute_term_class_results(
                student.class_id, exam.id, section_id, session_year=student.session_year
            )
            st_summary = next((r for r in class_results if r['id'] == student.id), None)

            results = []
            for subject in subjects:
                sub_res = st_summary['subject_marks'].get(subject.name, {}) if st_summary else {}
                results.append({
                    'subject_name': subject.name,
                    'full_marks': subject.full_marks,
                    'has_monthly': subject.has_monthly_exam,
                    'details': {
                        'monthly': sub_res.get('monthly_mark', '-'),
                        'semester': sub_res.get('semester_mark', '-'),
                        'total': sub_res.get('total_obtained', '-'),
                        'grade': sub_res.get('grade', '-'),
                        'gpa': sub_res.get('gpa_point', 0.0),
                        'is_fail': sub_res.get('is_fail', False)
                    }
                })

            setting = get_tenant_setting()
            school_name = setting.school_name if setting and setting.school_name else 'School Result System'
            verify_url = url_for('main.verify_marksheet', student_uid=student.student_uid, exam=exam.id, _external=True) if student.student_uid else ''
            sms_text = build_result_share_message(
                school_name=school_name,
                student_name=student.name_en,
                student_uid=student.student_uid,
                class_name=class_level.name if class_level else '',
                roll_number=student.roll_number,
                exam_name=f"{exam.name} ({exam.year})",
                total_obtained=st_summary['total_obtained'] if st_summary else 0.0,
                full_marks=full_marks_total,
                gpa=st_summary['final_gpa'] if st_summary else 0.0,
                grade=st_summary['final_grade'] if st_summary else 'F',
                position=st_summary['position'] if st_summary else '-',
                verify_url=verify_url,
            )
            wa_phone = student.guardian_phone or student.phone or ''

            student_data = {
                'info': student,
                'class_name': class_level.name if class_level else '',
                'section_name': section_name,
                'exam_name': exam.name,
                'exam_year': exam.year,
                'full_marks_total': full_marks_total,
                'results': results,
                'total_obtained': st_summary['total_obtained'] if st_summary else 0.0,
                'average_pct': st_summary['average_pct'] if st_summary else 0.0,
                'final_gpa': st_summary['final_gpa'] if st_summary else 0.0,
                'final_grade': st_summary['final_grade'] if st_summary else 'F',
                'failed_subjects': st_summary['failed_subjects'] if st_summary else 0,
                'rank': st_summary.get('rank') if st_summary else None,
                'position': st_summary['position'] if st_summary else '-',
                'total_students': len(class_results),
                'has_monthly_any': any(bool(s.has_monthly_exam) for s in subjects),
                'attendance': get_student_attendance_summary(student.id, session_year=student.session_year),
                'sms_text': sms_text,
                'whatsapp_url': build_whatsapp_url(wa_phone, sms_text),
            }

    return render_template('marksheet.html', classes=classes, exams=exams, sections=sections, student_data=student_data)


@reports_bp.route('/reports/annual-marksheet', methods=['GET', 'POST'])
@login_required
@staff_required
@module_required('results_cards')
def annual_marksheet():
    active_sess = get_active_session_year()
    classes, sections, exams = _get_scoped_academic_context(session_year=active_sess)
    student_data = None

    class_id = safe_int(request.values.get('class_id'))
    section_id = safe_int(request.values.get('section_id'))
    roll_or_uid = (request.values.get('roll_number') or '').strip()

    exam1_id = safe_int(request.values.get('exam1_id')) or (exams[0].id if len(exams) > 0 else None)
    exam2_id = safe_int(request.values.get('exam2_id')) or (exams[1].id if len(exams) > 1 else None)
    final_exam_id = safe_int(request.values.get('final_exam_id')) or (exams[2].id if len(exams) > 2 else None)

    if request.method == 'POST' or (class_id and roll_or_uid):
        student = find_student_by_roll_or_uid(class_id, roll_or_uid, section_id, session_year=active_sess)
        if not student:
            student = find_student_by_roll_or_uid(class_id, roll_or_uid, section_id)
        if student and not class_id:
            class_id = student.class_id

        if not student:
            flash("❌ Student not found! Check Class, Roll Number (01) or Student ID (20251001).", "danger")
        elif not (exam1_id and exam2_id and final_exam_id):
            flash("Please select all 3 exams to calculate the annual result.", "danger")
        else:
            class_level = ClassLevel.query.get(student.class_id)
            section_name = student.section.name if student.section else 'N/A'
            annual_results, subjects, full_marks_total = compute_annual_class_results(
                student.class_id, exam1_id, exam2_id, final_exam_id, section_id, session_year=student.session_year
            )
            st_summary = next((r for r in annual_results if r['id'] == student.id), None)

            results = []
            for subject in subjects:
                sm = st_summary['subject_marks'].get(subject.name, {}) if st_summary else {}
                results.append({
                    'subject_name': subject.name,
                    'full_marks': subject.full_marks,
                    'raw1': sm.get('raw1', 0),
                    'term1_25': sm.get('term1_25', 0),
                    'raw2': sm.get('raw2', 0),
                    'term2_25': sm.get('term2_25', 0),
                    'raw3': sm.get('raw3', 0),
                    'final_50': sm.get('final_50', 0),
                    'grand_total': sm.get('total', 0),
                    'grade': sm.get('grade', 'F'),
                    'gpa': sm.get('gpa', 0.0),
                    'is_fail': sm.get('is_fail', False)
                })

            setting = get_tenant_setting()
            school_name = setting.school_name if setting and setting.school_name else 'School Result System'
            verify_url = url_for('main.verify_marksheet', student_uid=student.student_uid, exam='annual', _external=True) if student.student_uid else ''
            sms_text = build_result_share_message(
                school_name=school_name,
                student_name=student.name_en,
                student_uid=student.student_uid,
                class_name=class_level.name if class_level else '',
                roll_number=student.roll_number,
                exam_name=f"Annual Result {student.session_year or '2026'}",
                total_obtained=st_summary['total_obtained'] if st_summary else 0,
                full_marks=full_marks_total,
                gpa=st_summary['overall_gpa'] if st_summary else 0.0,
                grade=st_summary['overall_grade'] if st_summary else 'F',
                position=st_summary['position'] if st_summary else '-',
                verify_url=verify_url,
            )
            wa_phone = student.guardian_phone or student.phone or ''

            student_data = {
                'info': student,
                'class_name': class_level.name if class_level else '',
                'section_name': section_name,
                'full_marks_total': full_marks_total,
                'results': results,
                'term1_total': st_summary['term1_total'] if st_summary else 0,
                'term1_25': round(st_summary['term1_25'], 2) if st_summary else 0,
                'term2_total': st_summary['term2_total'] if st_summary else 0,
                'term2_25': round(st_summary['term2_25'], 2) if st_summary else 0,
                'term3_total': st_summary['term3_total'] if st_summary else 0,
                'term3_50': round(st_summary['term3_50'], 2) if st_summary else 0,
                'total_obtained': st_summary['total_obtained'] if st_summary else 0,
                'average_pct': st_summary['average_pct'] if st_summary else 0,
                'overall_gpa': st_summary['overall_gpa'] if st_summary else 0.0,
                'overall_grade': st_summary['overall_grade'] if st_summary else 'F',
                'final_gpa': st_summary['final_gpa'] if st_summary else 0.0,
                'final_grade': st_summary['final_grade'] if st_summary else 'F',
                'failed_subjects': st_summary['failed_subjects'] if st_summary else 0,
                'rank': st_summary.get('rank') if st_summary else None,
                'position': st_summary['position'] if st_summary else '-',
                'total_students': len(annual_results),
                'attendance': get_student_attendance_summary(student.id, session_year=student.session_year),
                'sms_text': sms_text,
                'whatsapp_url': build_whatsapp_url(wa_phone, sms_text),
            }

    return render_template(
        'annual_marksheet.html',
        classes=classes, exams=exams, sections=sections,
        student_data=student_data,
        e1=exam1_id, e2=exam2_id, e3=final_exam_id
    )


@reports_bp.route('/reports/annual-tabulation', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def annual_tabulation_sheet():
    req_sess = safe_int(request.args.get('session_year'))
    session_year = req_sess or safe_int(get_active_session_year())
    classes, sections, exams = _get_scoped_academic_context(session_year=session_year)

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    e1_id = safe_int(request.args.get('exam1_id')) or (exams[0].id if len(exams) > 0 else None)
    e2_id = safe_int(request.args.get('exam2_id')) or (exams[1].id if len(exams) > 1 else None)
    e3_id = safe_int(request.args.get('final_exam_id')) or (exams[2].id if len(exams) > 2 else None)
    view_mode = request.args.get('view_mode', 'summary')  # 'summary' (2025 Final Result style) or 'detailed'
    sort_by = request.args.get('sort_by', 'roll')

    processed_results = []
    subjects_list = []
    full_marks_total = 0

    if c_id and e1_id and e2_id and e3_id:
        get_scoped_or_404(ClassLevel, c_id)
        processed_results, subjects_list, full_marks_total = compute_annual_class_results(
            c_id, e1_id, e2_id, e3_id, s_id, session_year=session_year
        )
        if sort_by == 'merit':
            processed_results.sort(key=lambda x: (x['rank'] is None, x['rank'] or 9999))

    return render_template(
        'annual_tabulation.html',
        classes=classes, sections=sections, exams=exams,
        subjects=subjects_list, results=processed_results,
        full_marks_total=full_marks_total,
        selected_class=c_id if c_id else '',
        selected_section=s_id if s_id else '',
        selected_session=session_year if session_year else '',
        e1=e1_id if e1_id else '',
        e2=e2_id if e2_id else '',
        e3=e3_id if e3_id else '',
        view_mode=view_mode,
        sort_by=sort_by
    )


def compute_monthly_class_results(c_id, e_id, s_id=None, session_year=None):
    """মান্থলি পরীক্ষার ডাইনামিক পূর্ণমান অনুযায়ী ফলাফল ও পজিশন তৈরি করে।"""
    students = _get_students_for_class(c_id, s_id=s_id, session_year=session_year, exam_id=e_id)
    subjects_list = Subject.query.filter_by(class_id=c_id, has_monthly_exam=True).all()
    full_marks_total = sum(s.effective_monthly_marks for s in subjects_list)

    st_ids = [s.id for s in students]
    marks_map = {}
    if st_ids and e_id:
        for mk in Mark.query.filter(Mark.student_id.in_(st_ids), Mark.exam_id == e_id).all():
            marks_map[(mk.student_id, mk.subject_id)] = mk

    processed_results = []
    for student in students:
        student_data = {
            'id': student.id,
            'roll': student.roll_number,
            'student_uid': student.student_uid or '-',
            'name': student.name_en,
            'full_marks': full_marks_total,
            'subject_marks': {},
            'total_monthly_obtained': 0.0
        }

        for subject in subjects_list:
            mark_record = marks_map.get((student.id, subject.id))

            if mark_record:
                if mark_record.is_absent:
                    obtained = 'Abs'
                else:
                    obtained = round(float(mark_record.monthly_mark or 0.0), 2)
            else:
                obtained = '-'

            student_data['subject_marks'][subject.name] = obtained

            if str(obtained) not in ['Abs', '-']:
                student_data['total_monthly_obtained'] = round(
                    student_data['total_monthly_obtained'] + float(obtained), 2
                )

        processed_results.append(student_data)

    active_pool = [r for r in processed_results if r['total_monthly_obtained'] > 0]
    active_pool.sort(key=lambda x: x['total_monthly_obtained'], reverse=True)
    rank_map = {}
    current_rank = 0
    prev_val = None
    for idx, item in enumerate(active_pool, start=1):
        val = item['total_monthly_obtained']
        if val != prev_val:
            current_rank = idx
            prev_val = val
        rank_map[item['id']] = current_rank

    for r in processed_results:
        rk = rank_map.get(r['id'])
        r['rank'] = rk if rk else None
        r['position'] = format_ordinal(rk) if rk else '-'

    return processed_results, subjects_list, full_marks_total


@reports_bp.route('/reports/monthly-tabulation', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def monthly_tabulation_sheet():
    req_sess = safe_int(request.args.get('session_year'))
    session_year = req_sess or safe_int(get_active_session_year())
    classes, sections, exams = _get_scoped_academic_context(session_year=session_year)

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    e_id = safe_int(request.args.get('exam_id'))
    sort_by = request.args.get('sort_by', 'roll')

    if c_id and not e_id and exams:
        e_id = exams[0].id

    processed_results = []
    subjects_list = []
    full_marks_total = 0

    if c_id and e_id:
        get_scoped_or_404(ClassLevel, c_id)
        processed_results, subjects_list, full_marks_total = compute_monthly_class_results(
            c_id, e_id, s_id, session_year=session_year
        )
        if sort_by == 'merit':
            processed_results.sort(key=lambda x: (x['rank'] is None, x['rank'] or 9999))

    return render_template(
        'monthly_tabulation.html',
        classes=classes, sections=sections, exams=exams,
        subjects=subjects_list, results=processed_results,
        full_marks_total=full_marks_total,
        selected_class=c_id if c_id else '',
        selected_section=s_id if s_id else '',
        selected_exam=e_id if e_id else '',
        selected_session=session_year if session_year else '',
        sort_by=sort_by
    )


# =========================================================
# FEATURE 1: BULK CLASS MARKSHEET PRINT (এক ক্লিকে পুরো ক্লাসের মার্কশিট)
# =========================================================
@reports_bp.route('/reports/bulk-marksheets', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def bulk_marksheets():
    req_sess = safe_int(request.args.get('session_year'))
    session_year = req_sess or safe_int(get_active_session_year())
    classes, sections, exams = _get_scoped_academic_context(session_year=session_year)

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    mode = request.args.get('mode', 'term')  # 'term' or 'annual'
    e_id = safe_int(request.args.get('exam_id')) or (exams[0].id if exams else None)

    e1_id = safe_int(request.args.get('exam1_id')) or (exams[0].id if len(exams) > 0 else None)
    e2_id = safe_int(request.args.get('exam2_id')) or (exams[1].id if len(exams) > 1 else None)
    e3_id = safe_int(request.args.get('final_exam_id')) or (exams[2].id if len(exams) > 2 else None)

    marksheets = []
    subjects_list = []
    full_marks_total = 0
    class_obj = get_scoped_or_404(ClassLevel, c_id) if c_id else None
    exam_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first() if e_id else None

    if c_id:
        if mode == 'annual' and e1_id and e2_id and e3_id:
            marksheets, subjects_list, full_marks_total = compute_annual_class_results(
                c_id, e1_id, e2_id, e3_id, s_id, session_year=session_year
            )
        elif e_id:
            marksheets, subjects_list, full_marks_total = compute_term_class_results(
                c_id, e_id, s_id, session_year=session_year
            )
        st_ids = [m['id'] for m in marksheets]
        sess_arg = str(session_year) if session_year else None
        if not sess_arg and marksheets:
            distinct_sess = {str(m['session_year']) for m in marksheets if m.get('session_year')}
            if len(distinct_sess) == 1:
                sess_arg = next(iter(distinct_sess))
        att_map = get_bulk_attendance_summaries(st_ids, session_year=sess_arg)
        empty_att = {'total_days': 0, 'present': 0, 'late': 0, 'absent': 0, 'percentage': None}
        for st_item in marksheets:
            st_item['attendance'] = att_map.get(st_item['id'], empty_att)

    return render_template(
        'bulk_marksheets.html',
        classes=classes, sections=sections, exams=exams,
        marksheets=marksheets, subjects=subjects_list,
        full_marks_total=full_marks_total,
        class_obj=class_obj, exam_obj=exam_obj,
        total_students=len(marksheets),
        has_monthly_any=any(bool(s.has_monthly_exam) for s in subjects_list),
        selected_class=c_id or '',
        selected_section=s_id or '',
        selected_session=session_year or '',
        selected_exam=e_id or '',
        e1=e1_id or '', e2=e2_id or '', e3=e3_id or '',
        mode=mode
    )


# =========================================================
# FEATURE 3: EXPORT TO EXCEL (.xlsx)
# =========================================================
@reports_bp.route('/reports/export-excel', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def export_excel():
    report_type = request.args.get('type', 'term')  # 'monthly', 'term', 'annual', 'students'
    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    e_id = safe_int(request.args.get('exam_id'))
    raw_sess_arg = request.args.get('session_year')
    if raw_sess_arg is None:
        session_year = safe_int(get_active_session_year())
    elif str(raw_sess_arg).strip().lower() in ('', 'all'):
        session_year = None
    else:
        session_year = safe_int(raw_sess_arg)

    class_obj = get_scoped_or_404(ClassLevel, c_id) if c_id else None
    class_name = class_obj.name if class_obj else 'All_Classes'

    if report_type == 'students':
        query = scope_model_query(Student.query, Student).options(
            joinedload(Student.class_info),
            joinedload(Student.section),
        )
        if c_id:
            query = query.filter_by(class_id=c_id)
        if s_id:
            query = query.filter_by(section_id=s_id)
        if session_year:
            query = query.filter_by(session_year=str(session_year))
        students = query.order_by(Student.class_id.asc(), db.cast(Student.roll_number, db.Integer).asc()).all()

        rows = [['Roll', 'Name (EN)', 'Class', 'Phone', 'Name (BN)', 'Father Name', 'Mother Name', 'Gender', 'Session', 'Student ID', 'Section']]
        for st in students:
            rows.append([
                st.roll_number,
                st.name_en,
                st.class_info.name if st.class_info else '',
                st.guardian_phone or st.phone or '',
                st.name_bn or '',
                st.father_name or '',
                st.mother_name or '',
                st.gender or '',
                st.session_year or 2026,
                st.student_uid or '',
                st.section.name if st.section else '',
            ])
        xlsx_io = generate_xlsx_bytes(f"Students_{class_name}", rows)
        filename = f"Students_{class_name}_{session_year or 'All'}.xlsx"
        return send_file(
            xlsx_io,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    if not c_id:
        flash("Please select a Class first to export Excel.", "warning")
        return redirect(_safe_referrer_url(url_for('main.index')))

    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.asc()).all()

    if report_type == 'monthly':
        e_id = e_id or (exams[0].id if exams else None)
        exam_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first() if e_id else None
        results, subjects, full_marks_total = compute_monthly_class_results(c_id, e_id, s_id, session_year=session_year)
        header = ['Roll', 'Student ID', 'Student Name', 'Full Marks']
        for sub in subjects:
            header.append(f"{sub.name} ({sub.effective_monthly_marks})")
        header.extend(['Total Obtained', 'Position'])

        rows = [header]
        for r in results:
            row = [r['roll'], r['student_uid'], r['name'], full_marks_total]
            for sub in subjects:
                row.append(r['subject_marks'].get(sub.name, '-'))
            row.extend([r['total_monthly_obtained'], r['position']])
            rows.append(row)

        sheet_title = f"Monthly_{class_name}"
        filename = f"Monthly_Result_{class_name}_{exam_obj.name if exam_obj else ''}.xlsx"

    elif report_type == 'annual':
        e1_id = safe_int(request.args.get('exam1_id')) or (exams[0].id if len(exams) > 0 else None)
        e2_id = safe_int(request.args.get('exam2_id')) or (exams[1].id if len(exams) > 1 else None)
        e3_id = safe_int(request.args.get('final_exam_id')) or (exams[2].id if len(exams) > 2 else None)
        results, subjects, full_marks_total = compute_annual_class_results(
            c_id, e1_id, e2_id, e3_id, s_id, session_year=session_year
        )

        # শিট ১: ২০২৫ স্টাইল সামারি শিট
        summary_header = [
            'Roll', 'Student ID', 'Student Name', 'Full Marks',
            '1st Sem (100%)', '1st Sem (25%)',
            '2nd Sem (100%)', '2nd Sem (25%)',
            '3rd Sem (100%)', '3rd Sem (50%)',
            'Grand Total', 'Average (%)', 'Overall GPA', 'Overall Grade', 'Subj CGPA', 'Position'
        ]
        summary_rows = [summary_header]
        for r in results:
            summary_rows.append([
                r['roll'], r['student_uid'], r['name'], full_marks_total,
                r['term1_total'], round(r['term1_25'], 2),
                r['term2_total'], round(r['term2_25'], 2),
                r['term3_total'], round(r['term3_50'], 2),
                r['total_obtained'], r['average_pct'],
                r['overall_gpa'], r['overall_grade'], r['final_gpa'], r['position']
            ])

        # শিট ২: বিষয়ভিত্তিক বিস্তারিত শিট
        detail_header = ['Roll', 'Student ID', 'Student Name']
        for sub in subjects:
            detail_header.extend([f"{sub.name} (25%+25%+50%)", f"{sub.name} Grade"])
        detail_header.extend(['Grand Total', 'Average %', 'GPA', 'Grade', 'Position'])
        detail_rows = [detail_header]
        for r in results:
            d_row = [r['roll'], r['student_uid'], r['name']]
            for sub in subjects:
                sm = r['subject_marks'].get(sub.name, {})
                d_row.extend([sm.get('total', 0), sm.get('grade', '-')])
            d_row.extend([r['total_obtained'], r['average_pct'], r['overall_gpa'], r['overall_grade'], r['position']])
            detail_rows.append(d_row)

        xlsx_io = generate_xlsx_bytes([
            (f"Final_Summary_{class_name}", summary_rows),
            (f"Subject_Details_{class_name}", detail_rows)
        ])
        filename = f"Final_Result_{class_name}.xlsx"
        return send_file(
            xlsx_io,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    else:  # term tabulation
        e_id = e_id or (exams[0].id if exams else None)
        exam_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first() if e_id else None
        results, subjects, full_marks_total = compute_term_class_results(c_id, e_id, s_id, session_year=session_year)
        header = ['Roll', 'Student ID', 'Student Name', 'Full Marks']
        for sub in subjects:
            if sub.has_monthly_exam:
                header.extend([f"{sub.name} Monthly", f"{sub.name} Sem", f"{sub.name} Total", f"{sub.name} GP"])
            else:
                header.extend([f"{sub.name} Total", f"{sub.name} GP"])
        header.extend(['Grand Total', 'Average (%)', 'GPA', 'Grade', 'Position'])

        rows = [header]
        for r in results:
            row = [r['roll'], r['student_uid'], r['name'], full_marks_total]
            for sub in subjects:
                sm = r['subject_marks'].get(sub.name, {})
                if sub.has_monthly_exam:
                    row.extend([sm.get('monthly_mark', '-'), sm.get('semester_mark', '-'), sm.get('total_obtained', '-'), sm.get('gpa_point', 0)])
                else:
                    row.extend([sm.get('total_obtained', '-'), sm.get('gpa_point', 0)])
            row.extend([r['total_obtained'], r['average_pct'], r['final_gpa'], r['final_grade'], r['position']])
            rows.append(row)

        sheet_title = f"Semester_{class_name}"
        filename = f"Tabulation_{class_name}_{exam_obj.name if exam_obj else ''}.xlsx"

    xlsx_io = generate_xlsx_bytes(sheet_title, rows)
    return send_file(
        xlsx_io,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename
    )


# =========================================================
# FEATURE 5: ADMIT CARD & SEAT PLAN SLIP GENERATOR
# =========================================================
@reports_bp.route('/reports/admit-cards', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def admit_cards():
    req_sess = safe_int(request.args.get('session_year'))
    session_year = req_sess or safe_int(get_active_session_year())
    classes, sections, exams = _get_scoped_academic_context(session_year=session_year)
    setting = get_tenant_setting()

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    e_id = safe_int(request.args.get('exam_id')) or (exams[0].id if exams else None)
    card_type = request.args.get('card_type', 'admit')  # 'admit' or 'seat'
    room_no = request.args.get('room_no', '')
    default_rules = (setting.admit_rules if (setting and setting.admit_rules) else DEFAULT_ADMIT_RULES)
    admit_rules = request.args.get('admit_rules')
    if admit_rules is None:
        admit_rules = default_rules
    admit_rules_lines = [ln.strip() for ln in admit_rules.splitlines() if ln.strip()]

    students = []
    subjects = []
    class_obj = get_scoped_or_404(ClassLevel, c_id) if c_id else None
    exam_obj = scope_model_query(Exam.query.filter_by(id=e_id), Exam).first() if e_id else None

    if c_id:
        students = _get_students_for_class(c_id, s_id=s_id, session_year=session_year, exam_id=e_id)
        subjects = Subject.query.filter_by(class_id=c_id).all()

    return render_template(
        'admit_seat.html',
        classes=classes, sections=sections, exams=exams,
        students=students, subjects=subjects,
        class_obj=class_obj, exam_obj=exam_obj,
        selected_class=c_id or '',
        selected_section=s_id or '',
        selected_exam=e_id or '',
        selected_session=session_year or '',
        card_type=card_type,
        room_no=room_no,
        admit_rules=admit_rules,
        admit_rules_lines=admit_rules_lines,
    )


# =========================================================
# FEATURE 6: STUDENT ID CARD STUDIO (4 FRAMES, CUSTOM FIELDS, 300 DPI PVC EXPORT)
# =========================================================
@reports_bp.route('/reports/id-cards', methods=['GET'])
@login_required
@staff_required
@module_required('results_cards')
def id_cards():
    from app.services.license_service import get_license_status
    from app.services.id_card_exporter import build_id_cards_png_zip, build_id_cards_cr80_pdf

    classes, sections, _ = _get_scoped_academic_context()
    setting = get_tenant_setting()
    sessions = get_available_sessions(setting=setting, reverse=True)
    lic = get_license_status(setting=setting, db_ext=db)

    c_id = safe_int(request.args.get('class_id'))
    s_id = safe_int(request.args.get('section_id'))
    if 'session_year' in request.args:
        session_year = (request.args.get('session_year') or '').strip()
    else:
        session_year = get_active_session_year(setting=setting)
    student_query = (request.args.get('student_query') or '').strip()
    side_mode = request.args.get('side_mode', 'both')
    if side_mode not in ('front', 'both'):
        side_mode = 'both'
    valid_thru = (request.args.get('valid_thru') or '').strip()

    default_color = (setting.id_card_color if setting and setting.id_card_color else '#0d3b66')
    default_ori = (setting.id_card_orientation if setting and setting.id_card_orientation in ('portrait', 'landscape') else 'portrait')
    default_lang = (setting.id_card_language if setting and setting.id_card_language in ('en', 'bn') else 'en')
    default_tpl = (setting.id_card_template if setting and setting.id_card_template in ('classic', 'wave', 'royal', 'minimal') else 'classic')
    default_font = (getattr(setting, 'id_card_font_choice', None) or getattr(setting, 'bangla_font_choice', None) or 'custom:Bornomala-Regular.ttf').strip()

    card_color = (request.args.get('card_color') or default_color).strip()
    if not card_color.startswith('#') or len(card_color) not in (4, 7):
        card_color = '#0d3b66'
    orientation = request.args.get('orientation', default_ori)
    if orientation not in ('portrait', 'landscape'):
        orientation = 'portrait'
    lang = request.args.get('lang', default_lang)
    if lang not in ('en', 'bn'):
        lang = 'en'
    card_template = request.args.get('card_template', default_tpl)
    if card_template not in ('classic', 'wave', 'royal', 'minimal'):
        card_template = 'classic'
    card_font = (request.args.get('card_font') or default_font).strip()

    # Field visibility toggles (default all ON when form first opened)
    submitted = request.args.get('submitted') == '1'
    def _flag(name, default=True):
        if not submitted:
            return default
        return request.args.get(name) == '1'

    show_blood = _flag('show_blood', True)
    show_section = _flag('show_section', True)
    show_dob = _flag('show_dob', True)
    show_parents = _flag('show_parents', True)
    show_phone = _flag('show_phone', True)
    show_address = _flag('show_address', True)
    show_qr = _flag('show_qr', True)

    custom_label_1 = (request.args.get('custom_label_1') if submitted else (setting.id_card_custom_label_1 if setting else '')) or ''
    custom_value_1 = (request.args.get('custom_value_1') if submitted else (setting.id_card_custom_value_1 if setting else '')) or ''
    custom_label_2 = (request.args.get('custom_label_2') if submitted else (setting.id_card_custom_label_2 if setting else '')) or ''
    custom_value_2 = (request.args.get('custom_value_2') if submitted else (setting.id_card_custom_value_2 if setting else '')) or ''

    students = []
    class_obj = get_scoped_or_404(ClassLevel, c_id) if c_id else None

    if submitted or c_id or student_query:
        query = scope_model_query(Student.query, Student).options(
            joinedload(Student.class_info),
            joinedload(Student.section),
        )
        if c_id:
            query = query.filter_by(class_id=c_id)
        if s_id:
            query = query.filter_by(section_id=s_id)
        if session_year:
            query = query.filter_by(session_year=str(session_year))

        if student_query:
            roll_2d = format_roll_2digit(student_query)
            query = query.filter(
                db.or_(
                    Student.student_uid == student_query,
                    Student.roll_number == student_query,
                    Student.roll_number == roll_2d,
                )
            )

        students = query.order_by(
            Student.class_id.asc(),
            db.cast(Student.roll_number, db.Integer).asc()
        ).all()

        uid_updated = False
        for st in students:
            if not st.student_uid:
                st.student_uid = generate_student_uid(
                    st.session_year, st.class_id, st.roll_number, exclude_student_id=st.id
                )
                uid_updated = True
        if uid_updated:
            db.session.commit()

    # 300 DPI PVC Print-Shop Export (PNG ZIP or CR80 PDF)
    export_fmt = request.args.get('export', '').strip().lower()
    if export_fmt in ('png_zip', 'cr80_pdf') and students:
        opts = {
            'orientation': orientation,
            'template': card_template,
            'card_color': card_color,
            'lang': lang,
            'card_font': card_font,
            'side_mode': side_mode,
            'valid_thru': valid_thru,
            'show_blood': show_blood,
            'show_section': show_section,
            'show_dob': show_dob,
            'show_parents': show_parents,
            'show_phone': show_phone,
            'show_address': show_address,
            'show_qr': show_qr,
            'custom_label_1': custom_label_1.strip(),
            'custom_value_1': custom_value_1.strip(),
            'custom_label_2': custom_label_2.strip(),
            'custom_value_2': custom_value_2.strip(),
            'is_trial': bool(lic.get('is_trial')),
        }

        def _vurl(st):
            return url_for('main.verify_marksheet', student_uid=st.student_uid, _external=True) if st.student_uid else ''

        label_tag = (class_obj.name if class_obj else (student_query or 'Students')).replace(' ', '_')
        if export_fmt == 'png_zip':
            buf = build_id_cards_png_zip(students, setting, opts, _vurl)
            return send_file(
                buf,
                mimetype='application/zip',
                as_attachment=True,
                download_name=f"ID_Cards_300DPI_PVC_{label_tag}.zip"
            )
        buf = build_id_cards_cr80_pdf(students, setting, opts, _vurl)
        return send_file(
            buf,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f"ID_Cards_CR80_300DPI_{label_tag}.pdf"
        )

    return render_template(
        'id_cards.html',
        classes=classes,
        sections=sections,
        sessions=sessions,
        students=students,
        class_obj=class_obj,
        selected_class=c_id or '',
        selected_section=s_id or '',
        selected_session=session_year,
        student_query=student_query,
        side_mode=side_mode,
        valid_thru=valid_thru,
        card_color=card_color,
        orientation=orientation,
        lang=lang,
        card_template=card_template,
        card_font=card_font,
        show_blood=show_blood,
        show_section=show_section,
        show_dob=show_dob,
        show_parents=show_parents,
        show_phone=show_phone,
        show_address=show_address,
        show_qr=show_qr,
        custom_label_1=custom_label_1,
        custom_value_1=custom_value_1,
        custom_label_2=custom_label_2,
        custom_value_2=custom_value_2,
    )
