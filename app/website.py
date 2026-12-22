import os
import re
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    Branch,
    ClassLevel,
    Exam,
    OnlineAdmission,
    StaffProfile,
    Student,
    SystemSetting,
    User,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
    generate_student_uid,
    log_activity,
)
from app.paths import get_uploads_dir
from app.services.auth_service import admin_required
from app.services.calendar_service import get_header_calendar_dates
from app.services.i18n import translate as _
from app.services.media_service import save_compressed_image
from app.services.module_service import module_required
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)

website_bp = Blueprint('website', __name__)

_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
_DOC_EXTS = {'.pdf', '.png', '.jpg', '.jpeg', '.webp', '.doc', '.docx'}
_STANDARD_PAGE_SLUGS = ('about', 'principal', 'history', 'contact')


def _safe_int(value):
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _is_default_tenant():
    tenant = getattr(g, 'current_tenant', None)
    tid = getattr(g, 'current_tenant_id', None)
    if tenant is not None and tenant.slug == 'default':
        return True
    return tid is None or tid == 1


def _safe_url_for(endpoint, fallback='#', **values):
    try:
        if endpoint in current_app.view_functions:
            return url_for(endpoint, **values)
    except Exception:
        pass
    return fallback


_DEMO_SVG_TO_JPG = {
    'hero_campus.svg': 'img/demo/hero_campus.jpg',
    'hero_classroom.svg': 'img/demo/hero_classroom.jpg',
    'hero_madrasa.svg': 'img/demo/hero_madrasa.jpg',
    'banner_admission.svg': 'img/demo/hero_classroom.jpg',
    'gallery_campus.svg': 'img/demo/hero_campus.jpg',
    'gallery_lab.svg': 'img/demo/gallery_lab.jpg',
    'gallery_library.svg': 'img/demo/gallery_library.jpg',
    'gallery_sports.svg': 'img/demo/hero_classroom.jpg',
    'gallery_prize.svg': 'img/demo/gallery_prize.jpg',
    'gallery_hifz.svg': 'img/demo/hero_madrasa.jpg',
    'principal_portrait.svg': 'img/demo/principal_portrait.jpg',
    'teacher_1.svg': 'img/demo/teacher_1.jpg',
    'teacher_2.svg': 'img/demo/teacher_2.jpg',
}


def _media_url(path_value):
    if not path_value:
        return ''
    val = str(path_value).strip()
    if not val or val == 'default.png':
        return ''
    if val.startswith(('http://', 'https://', '/')):
        return val
    # Seamlessly upgrade legacy demo SVG references (including existing DB rows) to real JPG photos
    base_name = os.path.basename(val)
    clean_demo_name = base_name[5:] if base_name.startswith('demo_') else base_name
    if clean_demo_name in _DEMO_SVG_TO_JPG:
        return url_for('static', filename=_DEMO_SVG_TO_JPG[clean_demo_name])
    if val.startswith(('uploads/', 'img/', 'vendor/', 'css/', 'js/')):
        return url_for('static', filename=val)
    return url_for('static', filename=f"uploads/{val}")


def _save_uploaded_file(file_storage, prefix, allowed_exts):
    if not file_storage or not file_storage.filename:
        return None, None
    raw_name = secure_filename(file_storage.filename)
    if not raw_name:
        return None, "Invalid filename."
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in allowed_exts:
        return None, f"Unsupported file type: {ext}"
    ts = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    final_name = secure_filename(f"{prefix}_{ts}_{raw_name}")
    upload_dir = get_uploads_dir()
    os.makedirs(upload_dir, exist_ok=True)
    dest_path = os.path.join(upload_dir, final_name)
    if ext in _IMAGE_EXTS:
        save_compressed_image(file_storage, dest_path)
    else:
        file_storage.save(dest_path)
    return final_name, None


def _generate_admission_tracking_no(session_year=None):
    yr = str(session_year or datetime.utcnow().year).strip()
    if '.' in yr:
        yr = yr.split('.')[0]
    if not yr.isdigit():
        yr = str(datetime.utcnow().year)

    tid = getattr(g, 'current_tenant_id', None)
    if tid is not None and not _is_default_tenant():
        prefix = f"T{tid}-ADM-{yr}-"
    else:
        prefix = f"ADM-{yr}-"

    existing = OnlineAdmission.query.filter(
        OnlineAdmission.tracking_no.like(f"{prefix}%")
    ).all()

    max_seq = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for row in existing:
        m = pattern.match(row.tracking_no or '')
        if m:
            seq = int(m.group(1))
            if seq > max_seq:
                max_seq = seq

    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:04d}"
        if not OnlineAdmission.query.filter_by(tracking_no=candidate).first():
            return candidate
        seq += 1


def _get_or_create_tenant_setting():
    setting = get_tenant_setting()
    if setting:
        return setting
    tenant = getattr(g, 'current_tenant', None)
    setting = SystemSetting(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=getattr(g, 'current_branch_id', None),
        school_name=tenant.name if tenant else 'Your School Name Here',
    )
    db.session.add(setting)
    db.session.commit()
    return setting


@website_bp.app_context_processor
def inject_website_helpers():
    site_setting = get_tenant_setting()
    return {
        'safe_url_for': _safe_url_for,
        'media_url': _media_url,
        'site_setting': site_setting,
        'calendar_dates': get_header_calendar_dates(),
    }


def build_public_site_home_context():
    """Returns tenant/branch-scoped context for the school public homepage."""
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.asc()).all()

    notices = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc())
        .limit(10)
        .all()
    )

    gallery_items = (
        scope_model_query(WebsiteGallery.query, WebsiteGallery)
        .order_by(WebsiteGallery.sort_order.asc(), WebsiteGallery.id.desc())
        .limit(8)
        .all()
    )

    page_rows = scope_model_query(WebsitePage.query, WebsitePage, include_branch=False).all()
    pages = {p.slug: p for p in page_rows}

    students_count = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .count()
    )

    staff_teachers = (
        scope_model_query(StaffProfile.query, StaffProfile)
        .filter((StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)))  # noqa: E712
        .all()
    )
    linked_user_ids = {s.user_id for s in staff_teachers if s.user_id is not None}
    user_teachers = (
        scope_model_query(User.query, User)
        .filter(User.role == 'teacher')
        .all()
    )
    extra_user_teachers = [u for u in user_teachers if u.id not in linked_user_ids]
    teachers_count = len(staff_teachers) + len(extra_user_teachers)

    branches_count = (
        scope_model_query(Branch.query, Branch, include_branch=False)
        .filter((Branch.is_active == True) | (Branch.is_active.is_(None)))  # noqa: E712
        .count()
    )

    setting = get_tenant_setting()
    results_published = True if (not setting or setting.results_published is None) else bool(setting.results_published)

    # Top Performers Showcase (safe lightweight preview of active students across classes)
    top_performers = []
    try:
        from app.models import Mark
        from sqlalchemy import func
        top_rows = (
            scope_model_query(Mark.query, Mark)
            .with_entities(Mark.student_id, func.sum(Mark.total_marks).label('agg_total'))
            .group_by(Mark.student_id)
            .order_by(func.sum(Mark.total_marks).desc())
            .limit(4)
            .all()
        )
        if top_rows:
            st_ids = [r[0] for r in top_rows if r[0]]
            st_map = {
                s.id: s
                for s in scope_model_query(Student.query, Student).filter(Student.id.in_(st_ids)).all()
            }
            cls_map = {c.id: c.name for c in classes}
            for idx, (sid, agg_total) in enumerate(top_rows, start=1):
                st_obj = st_map.get(sid)
                if st_obj:
                    top_performers.append({
                        'rank': idx,
                        'name': st_obj.name,
                        'class_name': cls_map.get(st_obj.class_id, ''),
                        'roll': st_obj.roll,
                        'total_marks': round(float(agg_total or 0), 1),
                    })
    except Exception:
        top_performers = []

    return {
        'classes': classes,
        'exams': exams,
        'notices': notices,
        'gallery_items': gallery_items,
        'pages': pages,
        'leadership_staff': staff_teachers[:4],
        'top_performers': top_performers,
        'stats': {
            'students': students_count,
            'teachers': teachers_count,
            'branches': branches_count,
            'classes': len(classes),
        },
        'site_setting': setting,
        'results_published': results_published,
    }


# ==========================================
# PUBLIC WEBSITE ROUTES
# ==========================================
@website_bp.route('/notices')
@module_required('website_cms')
def notices():
    category = (request.args.get('category') or '').strip()
    q = scope_model_query(WebsiteNotice.query, WebsiteNotice).filter(
        (WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None))  # noqa: E712
    )
    if category:
        q = q.filter(WebsiteNotice.category == category)
    notice_list = q.order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc()).all()

    all_cats_rows = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .all()
    )
    categories = sorted({n.category for n in all_cats_rows if n.category})

    return render_template(
        'public_site/notices.html',
        notices=notice_list,
        categories=categories,
        selected_category=category,
    )


@website_bp.route('/notices/<int:id>')
@module_required('website_cms')
def notice_detail(id):
    notice = get_scoped_or_404(WebsiteNotice, id)
    if notice.is_published is False and not current_user.is_authenticated:
        abort(404)
    return render_template('public_site/notice_detail.html', notice=notice)


@website_bp.route('/teachers')
@module_required('website_cms')
def teachers():
    staff_rows = (
        scope_model_query(StaffProfile.query, StaffProfile)
        .filter((StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None)))  # noqa: E712
        .order_by(StaffProfile.id.asc())
        .all()
    )
    linked_uids = {s.user_id for s in staff_rows if s.user_id is not None}
    user_rows = (
        scope_model_query(User.query, User)
        .filter(User.role == 'teacher')
        .order_by(User.id.asc())
        .all()
    )

    teacher_cards = []
    for idx, st in enumerate(staff_rows):
        desig_lower = (st.designation or '').lower()
        if 'principal' in desig_lower and 'vice' not in desig_lower:
            avatar = 'img/demo/principal_portrait.jpg'
        elif any(k in (st.name or '').lower() for k in ('mst.', 'fatema', 'nusrat', 'farhana', 'salma', 'ayesha', 'female')):
            avatar = 'img/demo/teacher_2.jpg'
        else:
            avatar = 'img/demo/teacher_1.jpg'
        teacher_cards.append({
            'name': st.name,
            'name_bn': st.name_bn,
            'designation': st.designation or st.department or 'Teacher',
            'department': st.department or 'Teaching',
            'phone': st.phone,
            'joining_date': st.joining_date,
            'avatar_path': avatar,
        })
    for u in user_rows:
        if u.id not in linked_uids:
            teacher_cards.append({
                'name': u.name,
                'name_bn': None,
                'designation': 'Assistant Teacher',
                'department': 'Teaching',
                'phone': u.phone,
                'joining_date': None,
                'avatar_path': 'img/demo/teacher_1.jpg',
            })

    return render_template('public_site/teachers.html', teachers=teacher_cards)


@website_bp.route('/gallery')
@module_required('website_cms')
def gallery():
    category = (request.args.get('category') or '').strip()
    base_q = scope_model_query(WebsiteGallery.query, WebsiteGallery)
    all_items = base_q.order_by(WebsiteGallery.sort_order.asc(), WebsiteGallery.id.desc()).all()
    categories = sorted({g_item.category for g_item in all_items if g_item.category})

    if category:
        items = [i for i in all_items if i.category == category]
    else:
        items = all_items

    return render_template(
        'public_site/gallery.html',
        gallery_items=items,
        categories=categories,
        selected_category=category,
    )


@website_bp.route('/admission', methods=['GET', 'POST'])
@module_required('website_cms')
def admission():
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    setting = get_tenant_setting()
    default_session = (
        setting.active_session.strip()
        if setting and setting.active_session and setting.active_session.strip()
        else str(datetime.utcnow().year)
    )

    if request.method == 'POST':
        applicant_name = (request.form.get('applicant_name') or '').strip()
        phone = (request.form.get('phone') or '').strip()
        class_id = _safe_int(request.form.get('class_id'))
        session_year = (request.form.get('session_year') or default_session).strip() or default_session

        if not applicant_name or not phone:
            flash(_('Applicant Name and Phone Number are required.'), 'danger')
            return render_template(
                'public_site/admission.html',
                classes=classes,
                default_session=default_session,
            )

        if class_id is not None:
            cls_obj = scope_model_query(
                ClassLevel.query.filter_by(id=class_id), ClassLevel
            ).first()
            if not cls_obj:
                flash(_('Selected class was not found.'), 'danger')
                return render_template(
                    'public_site/admission.html',
                    classes=classes,
                    default_session=default_session,
                )

        tracking_no = _generate_admission_tracking_no(session_year=session_year)

        photo_filename = None
        photo_file = request.files.get('photo')
        if photo_file and photo_file.filename:
            photo_filename, err = _save_uploaded_file(
                photo_file, f"adm_{tracking_no}_photo", _IMAGE_EXTS
            )
            if err:
                flash(err, 'danger')
                return render_template(
                    'public_site/admission.html',
                    classes=classes,
                    default_session=default_session,
                )

        doc_filename = None
        doc_file = request.files.get('document_file')
        if doc_file and doc_file.filename:
            saved_doc, err = _save_uploaded_file(
                doc_file, f"adm_{tracking_no}_doc", _DOC_EXTS
            )
            if err:
                flash(err, 'danger')
                return render_template(
                    'public_site/admission.html',
                    classes=classes,
                    default_session=default_session,
                )
            doc_filename = f"uploads/{saved_doc}"

        adm = OnlineAdmission(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            tracking_no=tracking_no,
            session_year=session_year[:10],
            class_id=class_id,
            applicant_name=applicant_name[:100],
            applicant_name_bn=(request.form.get('applicant_name_bn') or '').strip()[:100] or None,
            dob=(request.form.get('dob') or '').strip()[:20] or None,
            gender=(request.form.get('gender') or '').strip()[:15] or None,
            religion=(request.form.get('religion') or '').strip()[:50] or None,
            blood_group=(request.form.get('blood_group') or '').strip()[:10] or None,
            father_name=(request.form.get('father_name') or '').strip()[:100] or None,
            mother_name=(request.form.get('mother_name') or '').strip()[:100] or None,
            guardian_name=(request.form.get('guardian_name') or '').strip()[:100] or None,
            phone=phone[:20],
            guardian_phone=(request.form.get('guardian_phone') or '').strip()[:20] or None,
            address=(request.form.get('address') or '').strip() or None,
            previous_school=(request.form.get('previous_school') or '').strip()[:150] or None,
            photo=photo_filename,
            document_file=doc_filename,
            status='Pending',
        )
        db.session.add(adm)
        db.session.commit()
        log_activity(
            'ONLINE_ADMISSION_SUBMITTED',
            'OnlineAdmission',
            adm.id,
            f"Submitted admission {adm.tracking_no} for {adm.applicant_name}",
        )

        flash(
            f"Application submitted successfully! Your Tracking Number: {adm.tracking_no}",
            'success',
        )
        return redirect(
            url_for(
                'website.admission_status',
                tracking_no=adm.tracking_no,
                phone=adm.phone,
            )
        )

    return render_template(
        'public_site/admission.html',
        classes=classes,
        default_session=default_session,
    )


@website_bp.route('/admission/status')
@module_required('website_cms')
def admission_status():
    tracking_no = (request.args.get('tracking_no') or '').strip()
    phone = (request.args.get('phone') or '').strip()
    searched = bool(tracking_no or phone)
    admission_record = None
    error_msg = None

    if searched:
        if not tracking_no or not phone:
            error_msg = _('Please enter both Tracking Number and Phone Number.')
        else:
            q = scope_model_query(OnlineAdmission.query, OnlineAdmission, include_branch=False)
            cand = q.filter(db.func.upper(OnlineAdmission.tracking_no) == tracking_no.upper()).first()
            if cand and phone in (
                (cand.phone or '').strip(),
                (cand.guardian_phone or '').strip(),
            ):
                admission_record = cand
            else:
                error_msg = _('No application matched the provided Tracking Number and Phone.')

    return render_template(
        'public_site/admission_status.html',
        tracking_no=tracking_no,
        phone=phone,
        searched=searched,
        admission=admission_record,
        error_msg=error_msg,
    )


@website_bp.route('/results', methods=['GET', 'POST'])
@module_required('website_cms')
def results():
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.asc()).all()
    setting = get_tenant_setting()
    results_published = True if (not setting or setting.results_published is None) else bool(setting.results_published)

    if request.method == 'POST':
        if not results_published and not current_user.is_authenticated:
            flash(_('Results are not published yet. Please try again later.'), 'warning')
            return redirect(url_for('website.results'))

        class_id = _safe_int(request.form.get('class_id'))
        exam_raw = (request.form.get('exam_id') or '').strip()
        roll_or_uid = (request.form.get('roll_number') or '').strip()
        phone = (request.form.get('phone') or '').strip()

        if class_id is not None:
            cls_ok = scope_model_query(
                ClassLevel.query.filter_by(id=class_id), ClassLevel, include_branch=False
            ).first()
            if not cls_ok:
                flash(_('Selected class was not found.'), 'danger')
                return redirect(url_for('website.results'))

        from app.reports import find_student_by_roll_or_uid
        from app.routes import _build_public_student_data

        student = find_student_by_roll_or_uid(class_id, roll_or_uid)
        if student:
            student = scope_model_query(
                Student.query.filter_by(id=student.id), Student, include_branch=False
            ).first()

        if not student:
            flash(_('Student not found! Check Student ID or Class and Roll Number.'), 'danger')
            return redirect(url_for('website.results'))

        db_phones = [
            p.strip()
            for p in [student.phone, student.guardian_phone]
            if p and p.strip() and p.strip() != 'None'
        ]
        if db_phones and phone not in db_phones:
            flash(_('Phone number did not match! Enter the registered guardian phone.'), 'danger')
            return redirect(url_for('website.results'))

        student_data = _build_public_student_data(student, exam_raw=exam_raw)
        return render_template('public_marksheet.html', student_data=student_data)

    return render_template(
        'public_site/results.html',
        classes=classes,
        exams=exams,
        results_published=results_published,
    )


@website_bp.route('/page/<slug>')
@module_required('website_cms')
def page_view(slug):
    clean_slug = (slug or '').strip().lower()
    page = scope_model_query(
        WebsitePage.query.filter_by(slug=clean_slug),
        WebsitePage,
        include_branch=False,
    ).first()

    setting = get_tenant_setting()
    if not page:
        if clean_slug not in _STANDARD_PAGE_SLUGS:
            abort(404)
        school_name = setting.school_name if setting and setting.school_name else 'Our School'
        defaults = {
            'about': (
                f"About {school_name}",
                f"{school_name} সম্পর্কে",
                (setting.website_tagline if setting and setting.website_tagline else '')
                or f"{school_name} is committed to academic excellence, discipline, and holistic student development.",
            ),
            'principal': (
                "Principal's Message",
                "প্রধান শিক্ষকের বাণী",
                (setting.principal_message if setting and setting.principal_message else '')
                or f"Welcome to {school_name}. Together with parents and teachers, we nurture confident learners.",
            ),
            'history': (
                "School History & Heritage",
                "প্রতিষ্ঠানের ইতিহাস",
                f"{school_name} serves the community with quality education, modern classrooms, and moral values.",
            ),
            'contact': (
                "Contact & Campus Address",
                "যোগাযোগ ও ঠিকানা",
                (setting.school_address if setting and setting.school_address else 'School Campus'),
            ),
        }
        t_en, t_bn, body = defaults[clean_slug]
        page = WebsitePage(slug=clean_slug, title=t_en, title_bn=t_bn, content=body)

    all_pages = {
        p.slug: p
        for p in scope_model_query(WebsitePage.query, WebsitePage, include_branch=False).all()
    }
    return render_template('public_site/page.html', page=page, slug=clean_slug, all_pages=all_pages)


# ==========================================
# ADMIN WEBSITE CMS ROUTES
# ==========================================
@website_bp.route('/admin/website', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_dashboard():
    setting = _get_or_create_tenant_setting()
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)

    if request.method == 'POST':
        updated_anything = False

        setting_fields = ('website_tagline', 'principal_name', 'principal_message', 'phone', 'email')
        if any(f in request.form for f in setting_fields):
            if 'website_tagline' in request.form:
                setting.website_tagline = (request.form.get('website_tagline') or '').strip()[:200] or None
            if 'principal_name' in request.form:
                setting.principal_name = (request.form.get('principal_name') or '').strip()[:100] or None
            if 'principal_message' in request.form:
                setting.principal_message = (request.form.get('principal_message') or '').strip() or None
            if 'phone' in request.form:
                setting.phone = (request.form.get('phone') or '').strip()[:30] or None
            if 'email' in request.form:
                setting.email = (request.form.get('email') or '').strip()[:120] or None
            updated_anything = True

        # Single-page upsert via explicit slug field
        single_slug = (request.form.get('slug') or '').strip().lower()
        if single_slug:
            page = scope_model_query(
                WebsitePage.query.filter_by(slug=single_slug),
                WebsitePage,
                include_branch=False,
            ).first()
            if not page:
                page = WebsitePage(
                    tenant_id=tid,
                    branch_id=bid,
                    slug=single_slug[:60],
                    title=(request.form.get('title') or single_slug.title()).strip()[:150],
                )
                db.session.add(page)
            if 'title' in request.form and request.form.get('title').strip():
                page.title = request.form.get('title').strip()[:150]
            if 'title_bn' in request.form:
                page.title_bn = (request.form.get('title_bn') or '').strip()[:150] or None
            if 'content' in request.form:
                page.content = (request.form.get('content') or '').strip() or None
            img_file = request.files.get('image') or request.files.get('image_file')
            if img_file and img_file.filename:
                saved_img, err = _save_uploaded_file(img_file, f"page_{single_slug}", _IMAGE_EXTS)
                if err:
                    flash(err, 'danger')
                    return redirect(url_for('website.admin_dashboard'))
                page.image_path = f"uploads/{saved_img}"
            page.updated_at = datetime.utcnow()
            updated_anything = True

        # Batch upsert for standard slugs if prefixed fields are submitted
        for p_slug in _STANDARD_PAGE_SLUGS:
            title_key = f"page_{p_slug}_title"
            title_bn_key = f"page_{p_slug}_title_bn"
            content_key = f"page_{p_slug}_content"
            if any(k in request.form for k in (title_key, title_bn_key, content_key)):
                page = scope_model_query(
                    WebsitePage.query.filter_by(slug=p_slug),
                    WebsitePage,
                    include_branch=False,
                ).first()
                if not page:
                    page = WebsitePage(
                        tenant_id=tid,
                        branch_id=bid,
                        slug=p_slug,
                        title=(request.form.get(title_key) or p_slug.title()).strip()[:150],
                    )
                    db.session.add(page)
                if title_key in request.form and request.form.get(title_key).strip():
                    page.title = request.form.get(title_key).strip()[:150]
                if title_bn_key in request.form:
                    page.title_bn = (request.form.get(title_bn_key) or '').strip()[:150] or None
                if content_key in request.form:
                    page.content = (request.form.get(content_key) or '').strip() or None
                page.updated_at = datetime.utcnow()
                updated_anything = True

        if updated_anything:
            db.session.commit()
            log_activity('WEBSITE_CMS_UPDATED', 'SystemSetting', setting.id, 'Updated public website CMS settings/pages')
            flash(_('Website settings and pages updated successfully!'), 'success')
        return redirect(url_for('website.admin_dashboard'))

    existing_pages = {
        p.slug: p
        for p in scope_model_query(WebsitePage.query, WebsitePage, include_branch=False).all()
    }
    stats = {
        'notices': scope_model_query(WebsiteNotice.query, WebsiteNotice).count(),
        'gallery': scope_model_query(WebsiteGallery.query, WebsiteGallery).count(),
        'pending_admissions': scope_model_query(OnlineAdmission.query, OnlineAdmission)
        .filter_by(status='Pending')
        .count(),
    }

    return render_template(
        'public_site/admin_dashboard.html',
        setting=setting,
        pages=existing_pages,
        standard_slugs=_STANDARD_PAGE_SLUGS,
        stats=stats,
    )


@website_bp.route('/admin/website/notices', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_notices():
    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            flash(_('Notice title is required.'), 'danger')
            return redirect(url_for('website.admin_notices'))

        attachment_path = None
        att_file = request.files.get('attachment')
        if att_file and att_file.filename:
            saved_att, err = _save_uploaded_file(att_file, 'notice', _DOC_EXTS)
            if err:
                flash(err, 'danger')
                return redirect(url_for('website.admin_notices'))
            attachment_path = f"uploads/{saved_att}"

        if 'publish_flag_present' in request.form:
            is_published = bool(request.form.get('is_published'))
        else:
            raw_pub = request.form.get('is_published')
            is_published = True if raw_pub is None else str(raw_pub).lower() in ('1', 'true', 'on', 'yes')

        notice = WebsiteNotice(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            title=title[:200],
            title_bn=(request.form.get('title_bn') or '').strip()[:200] or None,
            category=(request.form.get('category') or 'General').strip()[:40] or 'General',
            content=(request.form.get('content') or '').strip() or None,
            attachment=attachment_path,
            is_pinned=bool(request.form.get('is_pinned')),
            is_published=is_published,
            published_at=(request.form.get('published_at') or '').strip()[:20] or datetime.now().strftime('%Y-%m-%d'),
        )
        db.session.add(notice)
        db.session.commit()
        log_activity('NOTICE_CREATED', 'WebsiteNotice', notice.id, f"Published notice: {notice.title}")
        flash(_('Notice added successfully!'), 'success')
        return redirect(url_for('website.admin_notices'))

    notice_list = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc())
        .all()
    )
    return render_template('public_site/admin_notices.html', notices=notice_list)


@website_bp.route('/admin/website/notices/<int:id>/delete', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def delete_notice(id):
    notice = get_scoped_or_404(WebsiteNotice, id)
    title = notice.title
    db.session.delete(notice)
    db.session.commit()
    log_activity('NOTICE_DELETED', 'WebsiteNotice', id, f"Deleted notice: {title}")
    flash(_('Notice deleted.'), 'info')
    return redirect(url_for('website.admin_notices'))


@website_bp.route('/admin/website/gallery', methods=['GET', 'POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_gallery():
    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            flash(_('Photo title is required.'), 'danger')
            return redirect(url_for('website.admin_gallery'))

        image_file = request.files.get('image') or request.files.get('image_file')
        image_path = (request.form.get('image_path') or '').strip()
        if image_file and image_file.filename:
            saved_img, err = _save_uploaded_file(image_file, 'gallery', _IMAGE_EXTS)
            if err:
                flash(err, 'danger')
                return redirect(url_for('website.admin_gallery'))
            image_path = f"uploads/{saved_img}"

        if not image_path:
            flash(_('Please upload an image file.'), 'danger')
            return redirect(url_for('website.admin_gallery'))

        item = WebsiteGallery(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            title=title[:150],
            category=(request.form.get('category') or 'Campus').strip()[:50] or 'Campus',
            image_path=image_path[:255],
            caption=(request.form.get('caption') or '').strip()[:255] or None,
            sort_order=_safe_int(request.form.get('sort_order')) or 0,
        )
        db.session.add(item)
        db.session.commit()
        log_activity('GALLERY_ADDED', 'WebsiteGallery', item.id, f"Added gallery photo: {item.title}")
        flash(_('Gallery photo added successfully!'), 'success')
        return redirect(url_for('website.admin_gallery'))

    items = (
        scope_model_query(WebsiteGallery.query, WebsiteGallery)
        .order_by(WebsiteGallery.sort_order.asc(), WebsiteGallery.id.desc())
        .all()
    )
    return render_template('public_site/admin_gallery.html', gallery_items=items)


@website_bp.route('/admin/website/gallery/<int:id>/delete', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def delete_gallery(id):
    item = get_scoped_or_404(WebsiteGallery, id)
    title = item.title
    db.session.delete(item)
    db.session.commit()
    log_activity('GALLERY_DELETED', 'WebsiteGallery', id, f"Deleted gallery photo: {title}")
    flash(_('Gallery photo deleted.'), 'info')
    return redirect(url_for('website.admin_gallery'))


@website_bp.route('/admin/website/admissions')
@login_required
@admin_required
@module_required('website_cms')
def admin_admissions():
    status_filter = (request.args.get('status') or 'all').strip()
    base_q = scope_model_query(OnlineAdmission.query, OnlineAdmission)
    all_rows = base_q.order_by(OnlineAdmission.id.desc()).all()

    counts = {
        'all': len(all_rows),
        'Pending': sum(1 for r in all_rows if r.status == 'Pending'),
        'Approved': sum(1 for r in all_rows if r.status == 'Approved'),
        'Rejected': sum(1 for r in all_rows if r.status == 'Rejected'),
    }

    if status_filter in ('Pending', 'Approved', 'Rejected'):
        admissions = [r for r in all_rows if r.status == status_filter]
    else:
        status_filter = 'all'
        admissions = all_rows

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    return render_template(
        'public_site/admin_admissions.html',
        admissions=admissions,
        counts=counts,
        status_filter=status_filter,
        classes=classes,
    )


@website_bp.route('/admin/website/admissions/<int:id>/approve', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def approve_admission(id):
    adm = get_scoped_or_404(OnlineAdmission, id)
    if adm.status != 'Pending':
        flash(
            f"Application {adm.tracking_no} is already {adm.status}. No duplicate student was created.",
            'info',
        )
        return redirect(url_for('website.admin_admissions'))

    target_class_id = _safe_int(request.form.get('class_id')) or adm.class_id
    cls = None
    if target_class_id:
        cls = scope_model_query(
            ClassLevel.query.filter_by(id=target_class_id),
            ClassLevel,
            include_branch=False,
        ).first()
    if not cls:
        flash(_('Valid class is required to approve this admission.'), 'danger')
        return redirect(url_for('website.admin_admissions'))

    session_yr = str(adm.session_year or datetime.utcnow().year).strip()

    # Compute next 2-digit roll in class + session (scoped to tenant/branch)
    roll_q = scope_model_query(
        Student.query.filter_by(class_id=cls.id, session_year=session_yr),
        Student,
        include_branch=True,
    )
    max_roll = 0
    for st in roll_q.all():
        r_num = _safe_int(st.roll_number)
        if r_num and r_num > max_roll:
            max_roll = r_num
    next_roll = f"{max_roll + 1:02d}"

    eff_tenant_id = adm.tenant_id if adm.tenant_id is not None else getattr(g, 'current_tenant_id', None)
    eff_branch_id = adm.branch_id if adm.branch_id is not None else getattr(g, 'current_branch_id', None)

    student_uid = generate_student_uid(
        session_yr,
        cls.id,
        next_roll,
        tenant_id=eff_tenant_id,
    )

    student = Student(
        tenant_id=eff_tenant_id,
        branch_id=eff_branch_id,
        student_uid=student_uid,
        session_year=session_yr,
        name_en=adm.applicant_name,
        name_bn=adm.applicant_name_bn,
        roll_number=next_roll,
        class_id=cls.id,
        photo=adm.photo or 'default.png',
        previous_class=adm.previous_school,
        dob=adm.dob,
        gender=adm.gender,
        religion=adm.religion,
        blood_group=adm.blood_group,
        father_name=adm.father_name,
        mother_name=adm.mother_name,
        guardian_name=adm.guardian_name,
        phone=adm.phone,
        guardian_phone=adm.guardian_phone,
        address=adm.address,
        status='Active',
    )
    db.session.add(student)
    db.session.flush()

    adm.class_id = cls.id
    adm.student_id = student.id
    adm.status = 'Approved'
    adm.reviewed_by = getattr(current_user, 'username', None) or getattr(current_user, 'name', 'admin')
    adm.reviewed_at = datetime.utcnow()
    remarks = (request.form.get('remarks') or '').strip()
    if remarks:
        adm.remarks = remarks[:250]

    db.session.commit()
    log_activity(
        'ADMISSION_APPROVED',
        'OnlineAdmission',
        adm.id,
        f"Approved {adm.tracking_no} -> Student {student.student_uid} (Roll {next_roll})",
    )
    flash(
        f"Approved {adm.tracking_no}! Student created: {student.name_en} (ID: {student.student_uid}, Roll: {next_roll})",
        'success',
    )
    return redirect(url_for('website.admin_admissions'))


@website_bp.route('/admin/website/admissions/<int:id>/reject', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def reject_admission(id):
    adm = get_scoped_or_404(OnlineAdmission, id)
    if adm.status != 'Pending':
        flash(
            f"Application {adm.tracking_no} is already {adm.status}.",
            'info',
        )
        return redirect(url_for('website.admin_admissions'))

    adm.status = 'Rejected'
    adm.reviewed_by = getattr(current_user, 'username', None) or getattr(current_user, 'name', 'admin')
    adm.reviewed_at = datetime.utcnow()
    remarks = (request.form.get('remarks') or '').strip()
    if remarks:
        adm.remarks = remarks[:250]

    db.session.commit()
    log_activity('ADMISSION_REJECTED', 'OnlineAdmission', adm.id, f"Rejected {adm.tracking_no}")
    flash(f"Application {adm.tracking_no} has been rejected.", 'warning')
    return redirect(url_for('website.admin_admissions'))
