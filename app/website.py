import json
import math
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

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
    url_for,
)
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    Branch,
    ClassFeeStructure,
    ClassLevel,
    CommitteeGroup,
    CommitteeMember,
    Exam,
    FeePayment,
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
from app.services.accounting_service import create_credit_voucher_for_fee
from app.services.sslcommerz import generate_receipt_no
from app.paths import get_uploads_dir
from app.services.auth_service import admin_required, has_permission, permission_required
from app.services.governance_service import can_manage_nav_json, can_manage_technical_seo
from app.services.calendar_service import get_header_calendar_dates
from app.services.i18n import translate as _
from app.services.media_service import generate_og_card_png, save_compressed_image, save_webp_optimized_image
from app.services.module_service import is_module_enabled, module_required
from app.services.seo_service import (
    build_notices_rss_xml,
    build_robots_txt,
    build_seo_context,
    build_sitemap_xml,
    clean_google_verification_token,
    sanitize_og_image_url,
)
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)

website_bp = Blueprint('website', __name__)

_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
_DOC_EXTS = {'.pdf', '.png', '.jpg', '.jpeg', '.webp', '.doc', '.docx'}
_STANDARD_PAGE_SLUGS = ('about', 'principal', 'history', 'contact')


def _safe_int(value, default=None):
    try:
        if value is None or str(value).strip() == '':
            return default
        return int(float(value))
    except (ValueError, TypeError):
        return default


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
        saved_path = save_webp_optimized_image(file_storage, dest_path)
        final_name = os.path.basename(saved_path)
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


_INSTITUTION_TERMS = {
    'bn': {
        'school': {
            'type': 'school',
            'head_title': 'প্রধান শিক্ষক',
            'head_msg_title': 'প্রধান শিক্ষকের বাণী',
            'committee_title': 'পরিচালনা কমিটি',
            'about_title': 'বিদ্যালয় পরিচিতি',
            'student_label': 'নিয়মিত শিক্ষার্থী',
            'program_label': 'একাডেমিক প্রোগ্রামসমূহ',
            'teacher_label': 'শিক্ষকমণ্ডলী',
            'institution_word': 'বিদ্যালয়',
        },
        'qawmi': {
            'type': 'qawmi',
            'head_title': 'মুহতামিম',
            'head_msg_title': 'মুহতামিমের বাণী',
            'committee_title': 'মজলিসে শূরা',
            'about_title': 'মাদ্রাসা পরিচিতি',
            'student_label': 'তালিবে ইলম',
            'program_label': 'তালীমি বিভাগসমূহ',
            'teacher_label': 'আসাতিযায়ে কেরাম',
            'institution_word': 'মাদ্রাসা',
        },
        'alia': {
            'type': 'alia',
            'head_title': 'অধ্যক্ষ',
            'head_msg_title': 'অধ্যক্ষের বাণী',
            'committee_title': 'গভর্নিং বডি',
            'about_title': 'মাদ্রাসা পরিচিতি',
            'student_label': 'নিয়মিত শিক্ষার্থী',
            'program_label': 'দ্বীনি ও আধুনিক বিভাগসমূহ',
            'teacher_label': 'শিক্ষকমণ্ডলী',
            'institution_word': 'মাদ্রাসা',
        },
    },
    'en': {
        'school': {
            'type': 'school',
            'head_title': 'Head Teacher',
            'head_msg_title': "Head Teacher's Message",
            'committee_title': 'Managing Committee',
            'about_title': 'About Our School',
            'student_label': 'Active Students',
            'program_label': 'Academic Programs',
            'teacher_label': 'Faculty & Teachers',
            'institution_word': 'School',
        },
        'qawmi': {
            'type': 'qawmi',
            'head_title': 'Muhtamim',
            'head_msg_title': "Muhtamim's Message",
            'committee_title': 'Majlis-e-Shura',
            'about_title': 'About Our Madrasa',
            'student_label': 'Talib-e-Ilm',
            'program_label': 'Talimi Departments',
            'teacher_label': 'Asatiza-e-Keram',
            'institution_word': 'Madrasa',
        },
        'alia': {
            'type': 'alia',
            'head_title': 'Principal',
            'head_msg_title': "Principal's Message",
            'committee_title': 'Governing Body',
            'about_title': 'About Our Madrasa',
            'student_label': 'Active Students',
            'program_label': 'Islamic & Modern Departments',
            'teacher_label': 'Faculty & Teachers',
            'institution_word': 'Madrasa',
        },
    },
}


def _get_institution_terms(setting=None, lang=None):
    from app.services.i18n import get_current_lang
    active_lang = 'bn' if (lang or get_current_lang()) == 'bn' else 'en'
    itype = ((getattr(setting, 'institution_type', None) or 'school') if setting else 'school').strip().lower()
    bucket = _INSTITUTION_TERMS[active_lang]
    return bucket.get(itype, bucket['school'])


def _infer_staff_subjects(staff_obj, assigned_map, inst_type='school', lang='en'):
    tags = list(assigned_map.get(staff_obj.user_id, [])) if staff_obj.user_id else []
    if tags:
        return tags[:4]
    is_bn = (lang == 'bn')
    text = f"{staff_obj.designation or ''} {staff_obj.department or ''}".lower()
    if 'principal' in text and 'vice' not in text:
        if inst_type == 'qawmi':
            return ['সহীহ বুখারী', 'তাফসীর ও আদব'] if is_bn else ['Sahih Bukhari', 'Tafsir & Adab']
        return ['শিক্ষা প্রশাসন', 'নৈতিক শিক্ষা'] if is_bn else ['Education Admin', 'Moral Studies']
    if 'vice' in text:
        if inst_type == 'qawmi':
            return ['ফিকহ ও উসূল', 'ইসলামি আদব'] if is_bn else ['Fiqh & Usul', 'Islamic Ethics']
        return ['একাডেমিক তত্ত্বাবধান', 'বাংলা সাহিত্য'] if is_bn else ['Academic Supervision', 'Bangla Literature']
    if any(k in text for k in ('hifz', 'qirat', 'quran', 'arabic', 'islamic')):
        return ['হিফজুল কুরআন', 'তাজবিদ', 'আরবি ভাষা'] if is_bn else ['Hifzul Quran', 'Tajweed', 'Arabic Language']
    if any(k in text for k in ('math', 'science', 'physics', 'chem')):
        return ['গণিত', 'সাধারণ বিজ্ঞান', 'আইসিটি'] if is_bn else ['Mathematics', 'General Science', 'ICT']
    if 'english' in text:
        return ['ইংরেজি ১ম পত্র', 'ইংরেজি গ্রামার'] if is_bn else ['English 1st Paper', 'English Grammar']
    if any(k in text for k in ('account', 'admin', 'office')):
        return ['হিসাব ও অর্থ', 'দাপ্তরিক ব্যবস্থাপনা'] if is_bn else ['Finance & Accounts', 'Office Administration']
    return ['বাংলা', 'গণিত', 'ইসলাম ও নৈতিক শিক্ষা'] if is_bn else ['Bangla', 'Mathematics', 'Islamic Studies']


def _build_teacher_cards(staff_rows, user_rows, linked_uids, inst_type='school'):
    from app.services.i18n import get_current_lang
    lang = get_current_lang()
    is_bn = (lang == 'bn')
    assigned_map = {}
    try:
        from app.models import Subject, TeacherSubject
        ts_rows = scope_model_query(TeacherSubject.query, TeacherSubject).all()
        sub_ids = {r.subject_id for r in ts_rows if r.subject_id}
        sub_map = {s.id: s.name for s in Subject.query.filter(Subject.id.in_(sub_ids)).all()} if sub_ids else {}
        for r in ts_rows:
            sname = sub_map.get(r.subject_id)
            if sname:
                assigned_map.setdefault(r.user_id, [])
                if sname not in assigned_map[r.user_id]:
                    assigned_map[r.user_id].append(sname)
    except Exception:
        assigned_map = {}

    cards = []
    for idx, st in enumerate(staff_rows):
        avatar = (getattr(st, 'photo_path', None) or '').strip() or None
        cards.append({
            'name': st.name,
            'name_bn': st.name_bn,
            'designation': st.designation or st.department or ('শিক্ষক' if is_bn else 'Teacher'),
            'department': st.department or ('শিক্ষাবিভাগ' if is_bn else 'Academic Dept.'),
            'phone': st.phone,
            'joining_date': st.joining_date,
            'avatar_path': avatar,
            'subjects': _infer_staff_subjects(st, assigned_map, inst_type=inst_type, lang=lang),
        })
    for u in user_rows:
        if u.id not in linked_uids:
            cards.append({
                'name': u.name,
                'name_bn': None,
                'designation': 'সহকারী শিক্ষক' if is_bn else 'Assistant Teacher',
                'department': 'শিক্ষাবিভাগ' if is_bn else 'Academic Dept.',
                'phone': u.phone,
                'joining_date': None,
                'avatar_path': None,
                'subjects': assigned_map.get(u.id, ['সাধারণ শিক্ষা' if is_bn else 'General Studies'])[:4],
            })
    return cards


def _build_upcoming_events(inst_type='school'):
    from app.services.i18n import get_current_lang
    is_bn = (get_current_lang() == 'bn')
    today = datetime.now().date()
    bn_months = ['জানু', 'ফেব্রু', 'মার্চ', 'এপ্রিল', 'মে', 'জুন', 'জুলাই', 'আগস্ট', 'সেপ্টে', 'অক্টো', 'নভে', 'ডিসে']
    en_months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    if inst_type == 'qawmi':
        specs = [
            (5, 'অভিভাবক ও মুশায়েরা সমাবেশ' if is_bn else 'Guardians & Mushaira Assembly', 'মাদ্রাসা মিলনায়তন' if is_bn else 'Madrasa Auditorium', 'সভা' if is_bn else 'Meeting'),
            (12, 'বার্ষিক ইসলামি মাহফিল ও দস্তারবন্দি' if is_bn else 'Annual Islamic Mahfil & Dastarbandi', 'মাদ্রাসা কেন্দ্রীয় মাঠ' if is_bn else 'Central Campus Field', 'মাহফিল' if is_bn else 'Mahfil'),
            (21, 'নূরানী ও হিফজ বিভাগের সবক অনুষ্ঠান' if is_bn else 'Noorani & Hifz Soboq Ceremony', 'নূরানী ভবন' if is_bn else 'Noorani Building', 'তালীমি' if is_bn else 'Academic'),
            (34, 'কিরাত ও হামদ-নাত প্রতিযোগিতা' if is_bn else 'Qirat & Hamd-Naat Competition', 'মিলনায়তন হল' if is_bn else 'Auditorium Hall', 'অনুষ্ঠান' if is_bn else 'Event'),
        ]
    elif inst_type == 'alia':
        specs = [
            (6, 'অভিভাবক সমাবেশ ও মূল্যায়ন পর্যালোচনা' if is_bn else 'Guardian Assembly & Progress Review', 'মাদ্রাসা মিলনায়তন' if is_bn else 'Madrasa Auditorium', 'সভা' if is_bn else 'Meeting'),
            (14, 'দাখিল পরীক্ষার্থীদের দোয়া ও বিদায় মাহফিল' if is_bn else 'Dakhil Examinees Dua & Farewell', 'কেন্দ্রীয় অডিটোরিয়াম' if is_bn else 'Central Auditorium', 'মাহফিল' if is_bn else 'Mahfil'),
            (24, 'বার্ষিক ক্রীড়া ও কিরাত প্রতিযোগিতা' if is_bn else 'Annual Sports & Qirat Competition', 'মাদ্রাসা খেলার মাঠ' if is_bn else 'Campus Sports Ground', 'অনুষ্ঠান' if is_bn else 'Event'),
            (38, 'বিজ্ঞান ও আরবি ক্যালিগ্রাফি প্রদর্শনী' if is_bn else 'Science & Arabic Calligraphy Fair', 'একাডেমিক ভবন' if is_bn else 'Academic Building', 'প্রদর্শনী' if is_bn else 'Exhibition'),
        ]
    else:
        specs = [
            (6, 'অভিভাবক সমাবেশ ও প্রোগ্রেস রিপোর্ট' if is_bn else 'Parent-Teacher Assembly & Progress Review', 'বিদ্যালয় মিলনায়তন' if is_bn else 'School Auditorium', 'সভা' if is_bn else 'Meeting'),
            (14, 'বার্ষিক ক্রীড়া ও সাংস্কৃতিক প্রতিযোগিতা' if is_bn else 'Annual Sports & Cultural Competition', 'ক্যাম্পাস খেলার মাঠ' if is_bn else 'Campus Sports Ground', 'ক্রীড়া' if is_bn else 'Sports'),
            (24, 'বিজ্ঞান মেলা ও প্রজেক্ট প্রদর্শনী' if is_bn else 'Science Fair & Project Exhibition', 'বিজ্ঞানাগার ও হলরুম' if is_bn else 'Science Lab & Hall', 'একাডেমিক' if is_bn else 'Academic'),
            (36, 'কৃতি শিক্ষার্থী সংবর্ধনা ও পুরস্কার বিতরণী' if is_bn else 'Meritorious Student Prize Giving', 'কেন্দ্রীয় মিলনায়তন' if is_bn else 'Central Auditorium', 'অনুষ্ঠান' if is_bn else 'Ceremony'),
        ]
    events = []
    for offset, title, venue, cat in specs:
        ev_date = today + timedelta(days=offset)
        events.append({
            'day': ev_date.day,
            'month_bn': bn_months[ev_date.month - 1],
            'month_label': bn_months[ev_date.month - 1] if is_bn else en_months[ev_date.month - 1],
            'date_str': ev_date.strftime('%Y-%m-%d'),
            'title': title,
            'venue': venue,
            'category': cat,
            'days_left': offset,
        })
    return events


def _parse_json_list(raw_text):
    if raw_text is None:
        return None
    txt = str(raw_text).strip()
    if not txt:
        return None
    try:
        data = json.loads(txt)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return None


def _get_default_header_menu(inst_terms=None):
    terms = inst_terms or _INSTITUTION_TERMS['en']['school']
    return [
        {'label_en': 'Home', 'label_bn': 'হোম', 'url': '/', 'location': 'main', 'visible': True},
        {'label_en': 'Notices', 'label_bn': 'নোটিশ', 'url': '/notices', 'location': 'main', 'visible': True},
        {'label_en': 'Admission', 'label_bn': 'ভর্তি', 'url': '/admission', 'location': 'main', 'visible': True},
        {'label_en': 'Results', 'label_bn': 'ফলাফল', 'url': '/results', 'location': 'main', 'visible': True},
        {'label_en': 'Teacher Portal', 'label_bn': 'শিক্ষক পোর্টাল', 'url': '/portal/teacher', 'location': 'main', 'visible': True},
        {'label_en': 'Parent Portal', 'label_bn': 'অভিভাবক পোর্টাল', 'url': '/portal/parent', 'location': 'main', 'visible': True},
        {'label_en': terms.get('teacher_label', 'Teachers'), 'label_bn': 'শিক্ষকমণ্ডলী', 'url': '/teachers', 'location': 'more', 'visible': True},
        {'label_en': 'Download Corner', 'label_bn': 'ডাউনলোড কর্নার', 'url': '/downloads', 'location': 'more', 'visible': True},
        {'label_en': 'Upcoming Events', 'label_bn': 'আসন্ন ইভেন্ট', 'url': '/events', 'location': 'more', 'visible': True},
        {'label_en': 'Gallery', 'label_bn': 'গ্যালারি', 'url': '/gallery', 'location': 'more', 'visible': True},
        {'label_en': 'Donate & Zakat', 'label_bn': 'দান ও যাকাত', 'url': '/donate', 'location': 'more', 'visible': True},
        {'label_en': 'About Us', 'label_bn': 'প্রতিষ্ঠান পরিচিতি', 'url': '/page/about', 'location': 'more', 'visible': True},
        {'label_en': 'Principal Message', 'label_bn': 'প্রধান শিক্ষকের বাণী', 'url': '/page/principal', 'location': 'more', 'visible': True},
        {'label_en': 'Committee', 'label_bn': 'পরিচালনা কমিটি', 'url': '/committee', 'location': 'more', 'visible': True},
        {'label_en': 'History', 'label_bn': 'ইতিহাস', 'url': '/page/history', 'location': 'more', 'visible': True},
        {'label_en': 'Contact', 'label_bn': 'যোগাযোগ', 'url': '/page/contact', 'location': 'more', 'visible': True},
    ]


def _get_default_footer_menu(inst_terms=None):
    return [
        {'label_en': 'Notice Board', 'label_bn': 'নোটিশ বোর্ড', 'url': '/notices', 'column': 'quick', 'visible': True},
        {'label_en': 'Online Admission', 'label_bn': 'অনলাইন ভর্তি', 'url': '/admission', 'column': 'quick', 'visible': True},
        {'label_en': 'Results', 'label_bn': 'ফলাফল', 'url': '/results', 'column': 'quick', 'visible': True},
        {'label_en': 'Teacher Portal', 'label_bn': 'শিক্ষক পোর্টাল', 'url': '/portal/teacher', 'column': 'quick', 'visible': True},
        {'label_en': 'Parent Portal', 'label_bn': 'অভিভাবক পোর্টাল', 'url': '/portal/parent', 'column': 'quick', 'visible': True},
        {'label_en': 'Download Corner', 'label_bn': 'ডাউনলোড কর্নার', 'url': '/downloads', 'column': 'quick', 'visible': True},
        {'label_en': 'About Us', 'label_bn': 'প্রতিষ্ঠান পরিচিতি', 'url': '/page/about', 'column': 'institution', 'visible': True},
        {'label_en': 'Teachers', 'label_bn': 'শিক্ষকমণ্ডলী', 'url': '/teachers', 'column': 'institution', 'visible': True},
        {'label_en': 'Committee', 'label_bn': 'পরিচালনা কমিটি', 'url': '/committee', 'column': 'institution', 'visible': True},
        {'label_en': 'Upcoming Events', 'label_bn': 'আসন্ন ইভেন্ট', 'url': '/events', 'column': 'institution', 'visible': True},
        {'label_en': 'Gallery', 'label_bn': 'ফটো গ্যালারি', 'url': '/gallery', 'column': 'institution', 'visible': True},
        {'label_en': 'Donate & Zakat', 'label_bn': 'দান ও যাকাত', 'url': '/donate', 'column': 'institution', 'visible': True},
    ]


def _get_public_header_menu(setting, inst_terms=None):
    parsed = _parse_json_list(getattr(setting, 'public_header_menu', None) if setting else None)
    if parsed is None:
        return _get_default_header_menu(inst_terms)
    return parsed


def _get_public_footer_menu(setting, inst_terms=None):
    parsed = _parse_json_list(getattr(setting, 'public_footer_menu', None) if setting else None)
    if parsed is None:
        return _get_default_footer_menu(inst_terms)
    return parsed


def _get_default_hero_slides(setting=None):
    sess = (getattr(setting, 'active_session', None) or '2026') if setting else '2026'
    tagline = (getattr(setting, 'website_tagline', None) or '').strip() if setting else ''
    return [
        {
            'image': 'img/demo/hero_campus.jpg',
            'badge_en': f'Session {sess} · Green Academic Campus',
            'badge_bn': f'শিক্ষাবর্ষ {sess} · সবুজ ও মনোরম ক্যাম্পাস',
            'title_en': (getattr(setting, 'school_name', None) or 'SB EduSuite') if setting else 'SB EduSuite',
            'title_bn': (getattr(setting, 'school_name_bn', None) or getattr(setting, 'school_name', None) or 'SB EduSuite') if setting else 'SB EduSuite',
            'subtitle_en': tagline or 'Building a bright, disciplined, and value-driven generation through modern education and digital campus care.',
            'subtitle_bn': tagline or 'আধুনিক শিক্ষা, নৈতিক মূল্যবোধ এবং প্রযুক্তিনির্ভর সুশৃঙ্খল পাঠদানের মাধ্যমে গড়ে উঠুক আগামী দিনের আলোকিত প্রজন্ম।',
            'cta_label_en': 'Apply for Admission',
            'cta_label_bn': 'অনলাইন ভর্তি আবেদন',
            'cta_url': '/admission',
            'cta2_label_en': 'About Us',
            'cta2_label_bn': 'প্রতিষ্ঠান পরিচিতি',
            'cta2_url': '/page/about',
        },
        {
            'image': 'img/demo/hero_classroom.jpg',
            'badge_en': 'Smart Classrooms',
            'badge_bn': 'স্মার্ট ক্লাসরুম',
            'title_en': 'Modern & Interactive Classrooms',
            'title_bn': 'আধুনিক ও আনন্দময় শ্রেণিকক্ষ',
            'subtitle_en': 'Guided learning under experienced and caring teachers for every learner.',
            'subtitle_bn': 'অভিজ্ঞ শিক্ষকমণ্ডলীর নিবিড় তত্ত্বাবধানে প্রতিটি শিক্ষার্থীর জন্য যত্নশীল ও মানসম্মত পাঠদান।',
            'cta_label_en': 'Faculty & Teachers',
            'cta_label_bn': 'শিক্ষকমণ্ডলী',
            'cta_url': '/teachers',
            'cta2_label_en': '',
            'cta2_label_bn': '',
            'cta2_url': '',
        },
        {
            'image': 'img/demo/hero_madrasa.jpg',
            'badge_en': 'Islamic & Hifz Wing',
            'badge_bn': 'দ্বীনি ও নৈতিক শিক্ষা',
            'title_en': 'Noorani, Nazera & Hifzul Quran',
            'title_bn': 'নূরানী, নাজেরা ও হিফজুল কুরআন বিভাগ',
            'subtitle_en': 'Authentic Tajweed paired with strong moral character in a serene residential environment.',
            'subtitle_bn': 'বিশুদ্ধ তাজবিদ, মাখরাজ ও উত্তম চরিত্র গঠনের সমন্বয়ে নিরিবিলি আবাসিক ও অনাবাসিক শিক্ষা।',
            'cta_label_en': 'Admission Info',
            'cta_label_bn': 'ভর্তি তথ্য দেখুন',
            'cta_url': '/admission',
            'cta2_label_en': '',
            'cta2_label_bn': '',
            'cta2_url': '',
        },
        {
            'image': 'img/demo/gallery_lab.jpg',
            'badge_en': 'Science & ICT',
            'badge_bn': 'প্রযুক্তি ও বিজ্ঞান',
            'title_en': 'Modern Computer & Science Lab',
            'title_bn': 'আধুনিক কম্পিউটার ও বিজ্ঞান ল্যাব',
            'subtitle_en': 'Hands-on practical science experiments and modern digital literacy.',
            'subtitle_bn': 'হাতে-কলমে প্রযুক্তিনির্ভর ব্যবহারিক শিক্ষা ও ভবিষ্যৎ প্রজন্মের দক্ষতা উন্নয়ন।',
            'cta_label_en': '',
            'cta_label_bn': '',
            'cta_url': '',
            'cta2_label_en': '',
            'cta2_label_bn': '',
            'cta2_url': '',
        },
        {
            'image': 'img/demo/gallery_library.jpg',
            'badge_en': 'Central Library',
            'badge_bn': 'সমৃদ্ধ পাঠাগার',
            'title_en': 'Rich Central Library & Reading Room',
            'title_bn': 'সমৃদ্ধ কেন্দ্রীয় লাইব্রেরি ও পাঠাগার',
            'subtitle_en': 'Open access to academic, literary, and Islamic books in a calm reading hall.',
            'subtitle_bn': 'বাংলা, ইংরেজি ও ইসলামি জ্ঞানচর্চার উন্মুক্ত ভুবন এবং শান্ত পাঠ-পরিবেশ।',
            'cta_label_en': '',
            'cta_label_bn': '',
            'cta_url': '',
            'cta2_label_en': '',
            'cta2_label_bn': '',
            'cta2_url': '',
        },
    ]


def _get_hero_slides(setting):
    parsed = _parse_json_list(getattr(setting, 'hero_slides_json', None) if setting else None)
    if parsed is None:
        return _get_default_hero_slides(setting)
    return parsed


def _get_default_academic_programs():
    return [
        {
            'shift_en': 'Morning Shift',
            'shift_bn': 'প্রভাতি শিফট',
            'title_en': 'Pre-Primary & Primary',
            'title_bn': 'প্রাক-প্রাথমিক ও প্রাথমিক',
            'desc_en': 'Strong foundations in language, mathematics, science, and handwriting from Play to Class 5.',
            'desc_bn': 'প্লে থেকে ৫ম শ্রেণি পর্যন্ত আনন্দময় পরিবেশে ভাষা, গণিত, বিজ্ঞান ও সুন্দর হাতের লেখার দৃঢ় ভিত্তি।',
            'bullets_en': ['Play, Nursery & KG', 'Class 1 to Class 5'],
            'bullets_bn': ['প্লে, নার্সারি ও কেজি', '১ম থেকে ৫ম শ্রেণি'],
        },
        {
            'shift_en': 'Day Shift',
            'shift_bn': 'দিবা শিফট',
            'title_en': 'Secondary & Science Wing',
            'title_bn': 'মাধ্যমিক ও বিজ্ঞান বিভাগ',
            'desc_en': 'Creative instruction for Classes 6–10 with practical science labs, ICT, and regular model tests.',
            'desc_bn': '৬ষ্ঠ থেকে ১০ম শ্রেণিতে সৃজনশীল পাঠদান, ব্যবহারিক বিজ্ঞান ও কম্পিউটার ল্যাব এবং নিয়মিত মডেল টেস্ট।',
            'bullets_en': ['Science, Humanities & Business', 'Weekly Progress Assessments'],
            'bullets_bn': ['বিজ্ঞান, মানবিক ও ব্যবসায় শিক্ষা', 'নিয়মিত সাপ্তাহিক মূল্যায়ন'],
        },
        {
            'shift_en': 'Residential & Day',
            'shift_bn': 'আবাসিক ও অনাবাসিক',
            'title_en': 'Noorani, Nazera & Hifz',
            'title_bn': 'নূরানী, নাজেরা ও হিফজ',
            'desc_en': 'Authentic Tajweed, Quran memorization, Arabic language, and Islamic etiquette with dedicated care.',
            'desc_bn': 'বিশুদ্ধ তাজবিদসহ কুরআন শিক্ষা, হিফজুল কুরআন এবং আরবি ভাষা ও ইসলামি আদব-কায়দার নিবিড় প্রশিক্ষণ।',
            'bullets_en': ['Tajweed & Makhraj Training', 'Peaceful Residential Boarding'],
            'bullets_bn': ['তাজবিদ ও মাখরাজ প্রশিক্ষণ', 'নিরিবিলি আবাসিক বোর্ডিং'],
        },
    ]


def _get_academic_programs(setting):
    raw = getattr(setting, 'academic_programs_json', None) if setting else None
    if raw is None:
        return _get_default_academic_programs()
    parsed = _parse_json_list(raw)
    if parsed is None:
        return _get_default_academic_programs()
    return parsed


@website_bp.app_context_processor
def inject_website_helpers():
    site_setting = get_tenant_setting()
    inst_terms = _get_institution_terms(site_setting)
    header_items = _get_public_header_menu(site_setting, inst_terms)
    footer_items = _get_public_footer_menu(site_setting, inst_terms)
    return {
        'safe_url_for': _safe_url_for,
        'media_url': _media_url,
        'site_setting': site_setting,
        'inst_terms': inst_terms,
        'calendar_dates': get_header_calendar_dates(),
        'public_header_main': [i for i in header_items if i.get('visible', True) and i.get('location', 'main') == 'main'],
        'public_header_more': [i for i in header_items if i.get('visible', True) and i.get('location') == 'more'],
        'public_footer_quick': [i for i in footer_items if i.get('visible', True) and i.get('column', 'quick') == 'quick'],
        'public_footer_inst': [i for i in footer_items if i.get('visible', True) and i.get('column') == 'institution'],
    }


TRASH_RETENTION_DAYS = 30


def _not_deleted(model):
    return model.deleted_at.is_(None)


def _parse_schedule_dt(raw_val: str | None, *, end_of_day: bool = False) -> datetime | None:
    s = (raw_val or '').strip()
    if not s:
        return None
    s = s.replace(' ', 'T')
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(s[:19], fmt)
            if fmt == '%Y-%m-%d' and end_of_day:
                return dt.replace(hour=23, minute=59, second=59)
            return dt
        except ValueError:
            continue
    return None


def is_within_schedule(publish_at: str | None, expires_at: str | None, now: datetime | None = None) -> bool:
    """Phase 6.2: Returns True if `now` is >= publish_at (if set) and <= expires_at (if set)."""
    cur = now or datetime.now()
    start_dt = _parse_schedule_dt(publish_at, end_of_day=False)
    if start_dt and cur < start_dt:
        return False
    end_dt = _parse_schedule_dt(expires_at, end_of_day=True)
    if end_dt and cur > end_dt:
        return False
    return True


def _is_pub_review(model):
    """Filter expression matching published or legacy NULL review_status rows."""
    return (model.review_status == 'published') | (model.review_status.is_(None))


def _can_creator_edit_item(item) -> bool:
    if has_permission(current_user, 'cms.publish'):
        return True
    if not current_user.is_authenticated or item is None:
        return False
    return (
        getattr(item, 'created_by_id', None) == current_user.id
        and (getattr(item, 'review_status', None) or 'draft') in ('draft', 'rejected', 'pending_review')
    )


def _resolve_creator_review_status(form) -> str:
    action = (form.get('submit_action') or 'submit_review').strip().lower()
    return 'draft' if action == 'draft' else 'pending_review'


def build_public_site_home_context():
    """Returns tenant/branch-scoped context for the school public homepage."""
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.asc()).all()

    raw_notices = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsiteNotice))
        .filter(_not_deleted(WebsiteNotice))
        .order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc())
        .limit(30)
        .all()
    )
    notices = [n for n in raw_notices if is_within_schedule(n.publish_at, n.expires_at)][:10]

    today_str = datetime.now().strftime('%Y-%m-%d')
    popup_notices = []
    try:
        popup_candidates = (
            scope_model_query(WebsiteNotice.query, WebsiteNotice)
            .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
            .filter(_is_pub_review(WebsiteNotice))
            .filter(_not_deleted(WebsiteNotice))
            .filter(WebsiteNotice.show_as_popup == True)  # noqa: E712
            .order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc())
            .limit(10)
            .all()
        )
        popup_notices = [
            n for n in popup_candidates
            if is_within_schedule(n.publish_at, n.expires_at)
            and (not n.popup_expires_at or str(n.popup_expires_at).strip() >= today_str)
        ][:5]
    except Exception:
        popup_notices = []

    gallery_items = (
        scope_model_query(WebsiteGallery.query, WebsiteGallery)
        .filter(_is_pub_review(WebsiteGallery))
        .filter(_not_deleted(WebsiteGallery))
        .order_by(WebsiteGallery.sort_order.asc(), WebsiteGallery.id.desc())
        .limit(8)
        .all()
    )

    page_rows = (
        scope_model_query(WebsitePage.query, WebsitePage, include_branch=False)
        .filter((WebsitePage.is_active == True) | (WebsitePage.is_active.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsitePage))
        .filter(_not_deleted(WebsitePage))
        .all()
    )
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
        total_expr = func.sum(
            func.coalesce(Mark.monthly_mark, 0.0) + func.coalesce(Mark.semester_mark, 0.0)
        )
        top_rows = (
            scope_model_query(Student.query, Student)
            .join(Mark, Mark.student_id == Student.id)
            .filter((Mark.is_absent == False) | (Mark.is_absent.is_(None)))  # noqa: E712
            .with_entities(Student.id, total_expr.label('agg_total'))
            .group_by(Student.id)
            .order_by(total_expr.desc())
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
                        'name': st_obj.name_en,
                        'class_name': cls_map.get(st_obj.class_id, ''),
                        'roll': st_obj.roll_number,
                        'total_marks': round(float(agg_total or 0), 1),
                    })
    except Exception:
        top_performers = []

    inst_type = ((getattr(setting, 'institution_type', None) or 'school') if setting else 'school').strip().lower()
    leadership_cards = _build_teacher_cards(staff_teachers[:4], [], linked_user_ids, inst_type=inst_type)
    upcoming_events = _build_upcoming_events(inst_type=inst_type)

    active_committee_groups = (
        scope_model_query(CommitteeGroup.query, CommitteeGroup, include_branch=False)
        .filter((CommitteeGroup.is_active == True) | (CommitteeGroup.is_active.is_(None)))  # noqa: E712
        .filter(_is_pub_review(CommitteeGroup))
        .filter(_not_deleted(CommitteeGroup))
        .order_by(CommitteeGroup.sort_order.asc(), CommitteeGroup.id.asc())
        .all()
    )
    active_group_ids = [grp.id for grp in active_committee_groups]
    featured_committee_members = []
    if active_group_ids:
        grp_order_map = {grp.id: (grp.sort_order or 0, grp.id) for grp in active_committee_groups}
        raw_featured = (
            scope_model_query(CommitteeMember.query, CommitteeMember, include_branch=False)
            .filter(
                CommitteeMember.group_id.in_(active_group_ids),
                CommitteeMember.show_on_home == True,  # noqa: E712
                (CommitteeMember.is_active == True) | (CommitteeMember.is_active.is_(None)),  # noqa: E712
                _is_pub_review(CommitteeMember),
                _not_deleted(CommitteeMember),
            )
            .all()
        )
        raw_featured.sort(key=lambda m: (grp_order_map.get(m.group_id, (999, 999)), m.sort_order or 0, m.id))
        featured_committee_members = raw_featured[:8]

    admission_banner_active = bool(
        setting
        and getattr(setting, 'admission_banner_enabled', False)
        and is_within_schedule(
            getattr(setting, 'admission_banner_publish_at', None),
            getattr(setting, 'admission_banner_expires_at', None),
        )
    )

    return {
        'classes': classes,
        'exams': exams,
        'notices': notices,
        'popup_notices': popup_notices,
        'admission_banner_active': admission_banner_active,
        'gallery_items': gallery_items,
        'pages': pages,
        'leadership_staff': staff_teachers[:4],
        'leadership_cards': leadership_cards,
        'upcoming_events': upcoming_events,
        'top_performers': top_performers,
        'featured_committee_members': featured_committee_members,
        'committee_groups_count': len(active_committee_groups),
        'hero_slides': _get_hero_slides(setting),
        'academic_programs': _get_academic_programs(setting),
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
    q = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsiteNotice))
        .filter(_not_deleted(WebsiteNotice))
    )
    if category:
        q = q.filter(WebsiteNotice.category == category)
    notice_list = [
        n for n in q.order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc()).all()
        if is_within_schedule(n.publish_at, n.expires_at)
    ]

    all_cats_rows = [
        n for n in scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsiteNotice))
        .filter(_not_deleted(WebsiteNotice))
        .all()
        if is_within_schedule(n.publish_at, n.expires_at)
    ]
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
    if notice.deleted_at is not None:
        abort(404)
    not_live = (
        (notice.is_published is False)
        or (notice.review_status and notice.review_status != 'published')
        or (not is_within_schedule(notice.publish_at, notice.expires_at))
    )
    if not_live and not (current_user.is_authenticated and has_permission(current_user, 'cms.draft')):
        abort(404)
    setting = get_tenant_setting()
    notice_seo = build_seo_context(
        setting=setting,
        tenant=getattr(g, 'current_tenant', None),
        page_title=(notice.meta_title or notice.title),
        page_description=(notice.meta_description or (notice.content or '')[:220]),
        og_type='article',
    )
    return render_template('public_site/notice_detail.html', notice=notice, seo=notice_seo)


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

    setting = get_tenant_setting()
    inst_type = ((getattr(setting, 'institution_type', None) or 'school') if setting else 'school').strip().lower()
    teacher_cards = _build_teacher_cards(staff_rows, user_rows, linked_uids, inst_type=inst_type)
    return render_template('public_site/teachers.html', teachers=teacher_cards)


@website_bp.route('/downloads')
@module_required('website_cms')
def downloads():
    raw_files = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsiteNotice))
        .filter(_not_deleted(WebsiteNotice))
        .filter(WebsiteNotice.attachment.isnot(None))
        .order_by(WebsiteNotice.id.desc())
        .all()
    )
    notices_with_files = [n for n in raw_files if is_within_schedule(n.publish_at, n.expires_at)]
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    return render_template(
        'public_site/downloads.html',
        notice_files=notices_with_files,
        classes=classes,
    )


@website_bp.route('/events')
@module_required('website_cms')
def events():
    setting = get_tenant_setting()
    inst_type = ((getattr(setting, 'institution_type', None) or 'school') if setting else 'school').strip().lower()
    return render_template(
        'public_site/events.html',
        upcoming_events=_build_upcoming_events(inst_type=inst_type),
    )


@website_bp.route('/committee')
@module_required('website_cms')
def committee():
    setting = get_tenant_setting()
    committee_groups = (
        scope_model_query(CommitteeGroup.query, CommitteeGroup, include_branch=False)
        .filter((CommitteeGroup.is_active == True) | (CommitteeGroup.is_active.is_(None)))  # noqa: E712
        .filter(_is_pub_review(CommitteeGroup))
        .filter(_not_deleted(CommitteeGroup))
        .order_by(CommitteeGroup.sort_order.asc(), CommitteeGroup.id.asc())
        .all()
    )
    group_ids = [grp.id for grp in committee_groups]
    members_by_group = {gid: [] for gid in group_ids}
    if group_ids:
        active_members = (
            scope_model_query(CommitteeMember.query, CommitteeMember, include_branch=False)
            .filter(
                CommitteeMember.group_id.in_(group_ids),
                (CommitteeMember.is_active == True) | (CommitteeMember.is_active.is_(None)),  # noqa: E712
                _is_pub_review(CommitteeMember),
                _not_deleted(CommitteeMember),
            )
            .order_by(CommitteeMember.sort_order.asc(), CommitteeMember.id.asc())
            .all()
        )
        for m in active_members:
            members_by_group.setdefault(m.group_id, []).append(m)

    group_param = (request.args.get('group') or '').strip().lower()
    selected_group = None
    if group_param:
        for grp in committee_groups:
            if (grp.slug and grp.slug.lower() == group_param) or str(grp.id) == group_param:
                selected_group = grp
                break
    visible_groups = [selected_group] if selected_group else committee_groups

    return render_template(
        'public_site/committee.html',
        site_setting=setting,
        committee_groups=committee_groups,
        visible_groups=visible_groups,
        members_by_group=members_by_group,
        selected_group=selected_group,
    )


@website_bp.route('/donate')
@module_required('website_cms')
def donate():
    setting = get_tenant_setting()
    return render_template('public_site/donate.html', setting=setting)


@website_bp.route('/gallery')
@module_required('website_cms')
def gallery():
    category = (request.args.get('category') or '').strip()
    base_q = (
        scope_model_query(WebsiteGallery.query, WebsiteGallery)
        .filter(_is_pub_review(WebsiteGallery))
        .filter(_not_deleted(WebsiteGallery))
    )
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

    status_seo = build_seo_context(
        setting=get_tenant_setting(),
        tenant=getattr(g, 'current_tenant', None),
        noindex=True,
    )
    return render_template(
        'public_site/admission_status.html',
        tracking_no=tracking_no,
        phone=phone,
        searched=searched,
        admission=admission_record,
        error_msg=error_msg,
        seo=status_seo,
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
        from app.services.session_service import get_school_default_session

        target_sess = None
        exam_id_int = _safe_int(exam_raw)
        if exam_id_int:
            ex_obj = scope_model_query(Exam.query.filter_by(id=exam_id_int), Exam, include_branch=False).first()
            if ex_obj and ex_obj.year:
                target_sess = str(ex_obj.year).strip()
        if not target_sess:
            target_sess = get_school_default_session(setting=setting)

        student = find_student_by_roll_or_uid(class_id, roll_or_uid, session_year=target_sess)
        if not student:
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


@website_bp.route('/robots.txt')
def robots_txt():
    setting = get_tenant_setting()
    tenant = getattr(g, 'current_tenant', None)
    body = build_robots_txt(setting=setting, tenant=tenant)
    resp = Response(body, mimetype='text/plain; charset=utf-8')
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@website_bp.route('/sitemap.xml')
def sitemap_xml():
    setting = get_tenant_setting()
    tenant = getattr(g, 'current_tenant', None)
    cms_on = is_module_enabled('website_cms')
    pub_notices = []
    all_pages = []
    if cms_on:
        raw_pub_notices = (
            scope_model_query(WebsiteNotice.query, WebsiteNotice, include_branch=False)
            .filter_by(is_published=True)
            .filter(_is_pub_review(WebsiteNotice))
            .filter(_not_deleted(WebsiteNotice))
            .order_by(WebsiteNotice.id.desc())
            .all()
        )
        pub_notices = [n for n in raw_pub_notices if is_within_schedule(n.publish_at, n.expires_at)]
        all_pages = (
            scope_model_query(WebsitePage.query, WebsitePage, include_branch=False)
            .filter((WebsitePage.is_active == True) | (WebsitePage.is_active.is_(None)))  # noqa: E712
            .filter(_is_pub_review(WebsitePage))
            .filter(_not_deleted(WebsitePage))
            .all()
        )
    xml_body = build_sitemap_xml(
        setting=setting,
        tenant=tenant,
        cms_enabled=cms_on,
        notices=pub_notices,
        pages=all_pages,
        standard_slugs=_STANDARD_PAGE_SLUGS,
    )
    resp = Response(xml_body, mimetype='application/xml; charset=utf-8')
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@website_bp.route('/notices.xml')
def notices_rss():
    """Phase 6.7: Public RSS 2.0 feed for published, active, schedule-eligible notices."""
    setting = get_tenant_setting()
    tenant = getattr(g, 'current_tenant', None)
    pub_notices = []
    if is_module_enabled('website_cms'):
        raw_pub_notices = (
            scope_model_query(WebsiteNotice.query, WebsiteNotice, include_branch=False)
            .filter((WebsiteNotice.is_published == True) | (WebsiteNotice.is_published.is_(None)))  # noqa: E712
            .filter(_is_pub_review(WebsiteNotice))
            .filter(_not_deleted(WebsiteNotice))
            .order_by(WebsiteNotice.id.desc())
            .limit(40)
            .all()
        )
        pub_notices = [n for n in raw_pub_notices if is_within_schedule(n.publish_at, n.expires_at)][:25]
    xml_body = build_notices_rss_xml(setting=setting, tenant=tenant, notices=pub_notices)
    resp = Response(xml_body, mimetype='application/rss+xml; charset=utf-8')
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@website_bp.route('/og-card.png')
def og_card_image():
    """Phase 6.7: Auto-optimized 1200x630 Open Graph PNG card for WhatsApp/Facebook sharing."""
    setting = get_tenant_setting()
    tenant = getattr(g, 'current_tenant', None)
    school_name = (
        (getattr(setting, 'school_name', None) or '').strip()
        or (getattr(tenant, 'name', None) or '').strip()
        or 'SB EduSuite'
    )
    tagline = (getattr(setting, 'website_tagline', None) or '').strip()
    meta_parts = []
    if getattr(setting, 'eiin_number', None):
        meta_parts.append(f"EIIN: {setting.eiin_number.strip()}")
    if getattr(setting, 'established_year', None):
        meta_parts.append(f"Est. {setting.established_year.strip()}")
    if getattr(setting, 'phone', None):
        meta_parts.append(setting.phone.strip())
    meta_line = "  |  ".join(meta_parts)
    accent = (getattr(setting, 'ui_theme_preset', None) or 'slate_blue').strip()

    logo_abs = None
    raw_logo = (getattr(setting, 'school_logo', None) or '').strip()
    if raw_logo:
        fname = raw_logo[len('uploads/'):] if raw_logo.startswith('uploads/') else raw_logo
        cand = os.path.join(get_uploads_dir(), fname)
        if os.path.isfile(cand):
            logo_abs = cand

    png_bytes = generate_og_card_png(
        school_name=school_name,
        tagline=tagline,
        meta_line=meta_line,
        accent=accent,
        logo_path=logo_abs,
    )
    resp = Response(png_bytes, mimetype='image/png')
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@website_bp.route('/page/<slug>')
@module_required('website_cms')
def page_view(slug):
    clean_slug = (slug or '').strip().lower()
    page = scope_model_query(
        WebsitePage.query.filter_by(slug=clean_slug).filter(_not_deleted(WebsitePage)),
        WebsitePage,
        include_branch=False,
    ).first()

    setting = get_tenant_setting()
    page_not_live = page and (
        page.is_active is False
        or (page.review_status and page.review_status != 'published')
    )
    if page_not_live and not (
        current_user.is_authenticated and has_permission(current_user, 'cms.draft')
    ):
        abort(404)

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
                (setting.institution_history_en if setting and setting.institution_history_en else '')
                or f"{school_name} serves the community with quality education, modern classrooms, and moral values.",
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
        for p in scope_model_query(WebsitePage.query, WebsitePage, include_branch=False)
        .filter((WebsitePage.is_active == True) | (WebsitePage.is_active.is_(None)))  # noqa: E712
        .filter(_is_pub_review(WebsitePage))
        .filter(_not_deleted(WebsitePage))
        .all()
    }
    page_seo = build_seo_context(
        setting=setting,
        tenant=getattr(g, 'current_tenant', None),
        page_title=(page.meta_title or page.title),
        page_description=(page.meta_description or (page.content or '')[:220]),
        page_image=page.image_path,
        og_type='article',
    )
    return render_template('public_site/page.html', page=page, slug=clean_slug, all_pages=all_pages, seo=page_seo)


# ==========================================
# ADMIN WEBSITE CMS ROUTES
# ==========================================
@website_bp.route('/admin/website', methods=['GET', 'POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_dashboard():
    setting = _get_or_create_tenant_setting()
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    can_publish = has_permission(current_user, 'cms.publish')
    can_site_profile = has_permission(current_user, 'cms.site_profile')

    if request.method == 'POST':
        updated_anything = False

        setting_fields = (
            'website_tagline', 'principal_name', 'principal_message',
            'phone', 'email', 'office_hours_en', 'office_hours_bn', 'remove_principal_photo',
            'eiin_number', 'established_year', 'board_affiliation',
            'institution_history_bn', 'institution_history_en',
            'admission_banner_present', 'admission_banner_title', 'admission_banner_title_bn',
            'admission_banner_publish_at', 'admission_banner_expires_at',
        )
        if any(f in request.form for f in setting_fields) or ('principal_photo' in request.files):
            if not can_site_profile:
                flash('❌ প্রতিষ্ঠানের প্রোফাইল আপডেট করার পারমিশন আপনার নেই (শুধুমাত্র Editor/Admin)।', 'danger')
                return redirect(url_for('website.admin_dashboard'))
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
            if 'office_hours_en' in request.form:
                setting.office_hours_en = (request.form.get('office_hours_en') or '').strip()[:180] or None
            if 'office_hours_bn' in request.form:
                setting.office_hours_bn = (request.form.get('office_hours_bn') or '').strip()[:180] or None
            if 'eiin_number' in request.form:
                setting.eiin_number = (request.form.get('eiin_number') or '').strip()[:40] or None
            if 'established_year' in request.form:
                setting.established_year = (request.form.get('established_year') or '').strip()[:20] or None
            if 'board_affiliation' in request.form:
                setting.board_affiliation = (request.form.get('board_affiliation') or '').strip()[:150] or None
            if 'institution_history_bn' in request.form:
                setting.institution_history_bn = (request.form.get('institution_history_bn') or '').strip() or None
            if 'institution_history_en' in request.form:
                setting.institution_history_en = (request.form.get('institution_history_en') or '').strip() or None
            if 'admission_banner_present' in request.form or 'admission_banner_enabled' in request.form:
                setting.admission_banner_enabled = bool(request.form.get('admission_banner_enabled'))
            if 'admission_banner_title' in request.form:
                setting.admission_banner_title = (request.form.get('admission_banner_title') or '').strip()[:160] or None
            if 'admission_banner_title_bn' in request.form:
                setting.admission_banner_title_bn = (request.form.get('admission_banner_title_bn') or '').strip()[:160] or None
            if 'admission_banner_publish_at' in request.form:
                setting.admission_banner_publish_at = (request.form.get('admission_banner_publish_at') or '').strip()[:20] or None
            if 'admission_banner_expires_at' in request.form:
                setting.admission_banner_expires_at = (request.form.get('admission_banner_expires_at') or '').strip()[:20] or None
            if request.form.get('remove_principal_photo') == '1':
                setting.principal_photo = None
                principal_pg = scope_model_query(
                    WebsitePage.query.filter_by(slug='principal'), WebsitePage, include_branch=False
                ).first()
                if principal_pg:
                    principal_pg.image_path = None
            p_photo = request.files.get('principal_photo')
            if p_photo and p_photo.filename:
                saved_photo, err = _save_uploaded_file(p_photo, 'principal_photo', _IMAGE_EXTS)
                if err:
                    flash(err, 'danger')
                    return redirect(url_for('website.admin_dashboard'))
                setting.principal_photo = f"uploads/{saved_photo}"
                principal_pg = scope_model_query(
                    WebsitePage.query.filter_by(slug='principal'), WebsitePage, include_branch=False
                ).first()
                if principal_pg:
                    principal_pg.image_path = f"uploads/{saved_photo}"
            updated_anything = True

        # Single-page upsert via explicit slug field
        single_slug = (request.form.get('slug') or '').strip().lower()
        if single_slug:
            single_slug = re.sub(r'[^a-z0-9_-]+', '-', single_slug).strip('-')[:60]
        if single_slug:
            page = scope_model_query(
                WebsitePage.query.filter_by(slug=single_slug),
                WebsitePage,
                include_branch=False,
            ).first()
            is_new_page = page is None
            if page is not None and page.deleted_at is not None:
                # Re-creating a soft-deleted slug revives it cleanly
                page.deleted_at = None
                page.deleted_by_id = None
                is_new_page = True
            elif page is not None and not _can_creator_edit_item(page):
                flash('❌ আপনি শুধুমাত্র নিজের তৈরি করা ড্রাফট পেজ এডিট করতে পারবেন।', 'danger')
                return redirect(url_for('website.admin_dashboard'))
            if is_new_page:
                page = WebsitePage(
                    tenant_id=tid,
                    branch_id=bid,
                    slug=single_slug[:60],
                    title=(request.form.get('title') or single_slug.title()).strip()[:150],
                    created_by_id=current_user.id,
                )
                db.session.add(page)
            if 'title' in request.form and request.form.get('title').strip():
                page.title = request.form.get('title').strip()[:150]
            if 'title_bn' in request.form:
                page.title_bn = (request.form.get('title_bn') or '').strip()[:150] or None
            if 'content' in request.form:
                page.content = (request.form.get('content') or '').strip() or None
            if 'meta_title' in request.form:
                page.meta_title = (request.form.get('meta_title') or '').strip()[:160] or None
            if 'meta_description' in request.form:
                page.meta_description = (request.form.get('meta_description') or '').strip()[:320] or None
            if can_publish:
                if 'page_active_flag_present' in request.form:
                    page.is_active = bool(request.form.get('is_active'))
                elif is_new_page:
                    page.is_active = True
                page.review_status = 'published' if page.is_active else 'draft'
                page.reviewed_by_id = current_user.id
                page.reviewed_at = datetime.utcnow()
            else:
                page.is_active = False
                page.review_status = _resolve_creator_review_status(request.form)
            img_file = request.files.get('image') or request.files.get('image_file')
            if img_file and img_file.filename:
                saved_img, err = _save_uploaded_file(img_file, f"page_{single_slug}", _IMAGE_EXTS)
                if err:
                    flash(err, 'danger')
                    return redirect(url_for('website.admin_dashboard'))
                page.image_path = f"uploads/{saved_img}"
                if single_slug == 'principal' and can_site_profile:
                    setting.principal_photo = f"uploads/{saved_img}"
            page.updated_at = datetime.utcnow()
            updated_anything = True

        # Batch upsert for standard slugs if prefixed fields are submitted
        for p_slug in _STANDARD_PAGE_SLUGS:
            title_key = f"page_{p_slug}_title"
            title_bn_key = f"page_{p_slug}_title_bn"
            content_key = f"page_{p_slug}_content"
            if any(k in request.form for k in (title_key, title_bn_key, content_key)):
                if not can_site_profile:
                    flash('❌ স্ট্যান্ডার্ড পেজ সরাসরি এডিট করার পারমিশন শুধুমাত্র Editor/Admin-এর।', 'danger')
                    return redirect(url_for('website.admin_dashboard'))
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
                        created_by_id=current_user.id,
                        review_status='published',
                    )
                    db.session.add(page)
                if title_key in request.form and request.form.get(title_key).strip():
                    page.title = request.form.get(title_key).strip()[:150]
                if title_bn_key in request.form:
                    page.title_bn = (request.form.get(title_bn_key) or '').strip()[:150] or None
                if content_key in request.form:
                    page.content = (request.form.get(content_key) or '').strip() or None
                page.review_status = 'published' if (page.is_active is None or page.is_active) else 'draft'
                page.updated_at = datetime.utcnow()
                updated_anything = True

        if updated_anything:
            db.session.commit()
            log_activity('WEBSITE_CMS_UPDATED', 'SystemSetting', setting.id, 'Updated public website CMS settings/pages')
            if can_publish:
                flash(_('Website settings and pages updated successfully!'), 'success')
            else:
                flash('📝 আপনার পেজ ড্রাফট/রিভিউ কিউতে সংরক্ষণ করা হয়েছে। Editor বা Admin অনুমোদন করলে এটি পাবলিশ হবে।', 'info')
        return redirect(url_for('website.admin_dashboard'))

    all_pages_list = (
        scope_model_query(WebsitePage.query, WebsitePage, include_branch=False)
        .filter(_not_deleted(WebsitePage))
        .order_by(WebsitePage.id.asc())
        .all()
    )
    existing_pages = {p.slug: p for p in all_pages_list}
    custom_pages = [p for p in all_pages_list if p.slug not in _STANDARD_PAGE_SLUGS]
    stats = {
        'notices': scope_model_query(WebsiteNotice.query, WebsiteNotice).filter(_not_deleted(WebsiteNotice)).count(),
        'gallery': scope_model_query(WebsiteGallery.query, WebsiteGallery).filter(_not_deleted(WebsiteGallery)).count(),
        'pending_admissions': scope_model_query(OnlineAdmission.query, OnlineAdmission)
        .filter_by(status='Pending')
        .count(),
        'committee_groups': scope_model_query(CommitteeGroup.query, CommitteeGroup, include_branch=False).filter(_not_deleted(CommitteeGroup)).count(),
    }
    inst_terms = _get_institution_terms(setting)

    return render_template(
        'public_site/admin_dashboard.html',
        setting=setting,
        pages=existing_pages,
        custom_pages=custom_pages,
        standard_slugs=_STANDARD_PAGE_SLUGS,
        stats=stats,
        header_menu=_get_public_header_menu(setting, inst_terms),
        footer_menu=_get_public_footer_menu(setting, inst_terms),
        hero_slides=_get_hero_slides(setting),
        academic_programs=_get_academic_programs(setting),
        can_publish=can_publish,
        can_site_profile=can_site_profile,
    )


def _slugify_committee(name_en: str, name_bn: str, tid, exclude_id=None) -> str:
    base = re.sub(r'[^a-z0-9]+', '-', (name_en or '').strip().lower()).strip('-')[:60]
    if not base:
        base = 'committee'
    cand = base
    idx = 2
    while True:
        q = scope_model_query(
            CommitteeGroup.query.filter_by(slug=cand), CommitteeGroup, include_branch=False
        )
        if exclude_id is not None:
            q = q.filter(CommitteeGroup.id != exclude_id)
        if not q.first():
            return cand
        cand = f"{base[:52]}-{idx}"
        idx += 1


@website_bp.route('/admin/website/committee', methods=['GET'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_committee():
    groups = (
        scope_model_query(CommitteeGroup.query, CommitteeGroup, include_branch=False)
        .filter(_not_deleted(CommitteeGroup))
        .order_by(CommitteeGroup.sort_order.asc(), CommitteeGroup.id.asc())
        .all()
    )
    group_ids = [grp.id for grp in groups]
    members_by_group = {gid: [] for gid in group_ids}
    if group_ids:
        all_members = (
            scope_model_query(CommitteeMember.query, CommitteeMember, include_branch=False)
            .filter(CommitteeMember.group_id.in_(group_ids))
            .filter(_not_deleted(CommitteeMember))
            .order_by(CommitteeMember.sort_order.asc(), CommitteeMember.id.asc())
            .all()
        )
        for m in all_members:
            members_by_group.setdefault(m.group_id, []).append(m)
    return render_template(
        'public_site/admin_committee.html',
        groups=groups,
        members_by_group=members_by_group,
        can_publish=has_permission(current_user, 'cms.publish'),
    )


@website_bp.route('/admin/website/committee/presets', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def admin_committee_presets():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    preset = (request.form.get('preset') or 'school').strip().lower()
    if preset == 'madrasa':
        specs = [
            ('Advisory Committee', 'উপদেষ্টা কমিটি', 'Senior advisors and patrons of the institution.', 'প্রতিষ্ঠানের সার্বিক দিকনির্দেশনায় সম্মানিত উপদেষ্টামণ্ডলী।'),
            ('Majlis-e-Shura', 'মজলিসে শূরা', 'Supreme policy-making Shura council.', 'সর্বোচ্চ নীতিনির্ধারণী মজলিসে শূরা।'),
            ('Majlis-e-Amela', 'মজলিসে আমেলা (কার্যনির্বাহী কমিটি)', 'Executive working committee for daily governance.', 'প্রশাসনিক ও দৈনন্দিন কার্যক্রম পরিচালনাকারী কার্যনির্বাহী কমিটি।'),
            ('Guardian Committee', 'অভিভাবক কমিটি', 'Guardian representatives and parent liaison.', 'অভিভাবক প্রতিনিধি ও সমন্বয় কমিটি।'),
        ]
    else:
        specs = [
            ('Advisory Committee', 'উপদেষ্টা কমিটি', 'Senior advisors and patrons guiding institutional vision.', 'প্রতিষ্ঠানের সার্বিক দিকনির্দেশনায় সম্মানিত উপদেষ্টামণ্ডলী।'),
            ('Governing Body', 'গভর্নিং বডি / পরিচালনা পর্ষদ', 'Executive governing body overseeing management and quality.', 'প্রতিষ্ঠান পরিচালনাকারী কার্যনির্বাহী গভর্নিং বডি।'),
            ('Parent-Teacher Association', 'অভিভাবক ও শিক্ষক কমিটি', 'Collaborative committee for student welfare and discipline.', 'শিক্ষার্থীদের কল্যাণ ও শৃঙ্খলায় অভিভাবক-শিক্ষক সমন্বয় কমিটি।'),
        ]

    existing_names = {
        (grp.name_en or '').strip().lower()
        for grp in scope_model_query(CommitteeGroup.query, CommitteeGroup, include_branch=False).all()
    }
    order_base = len(existing_names)
    added = 0
    for idx, (en, bn, d_en, d_bn) in enumerate(specs, start=1):
        if en.lower() in existing_names:
            continue
        grp = CommitteeGroup(
            tenant_id=tid,
            branch_id=bid,
            name_en=en,
            name_bn=bn,
            slug=_slugify_committee(en, bn, tid),
            description_en=d_en,
            description_bn=d_bn,
            sort_order=order_base + idx,
            is_active=True,
        )
        db.session.add(grp)
        db.session.flush()
        added += 1
    db.session.commit()
    flash(f"✅ {added}টি কমিটি প্রিসেট যুক্ত হয়েছে!" if added else "ℹ️ এই প্রিসেট কমিটিগুলো ইতিমধ্যেই তৈরি করা আছে।", 'success' if added else 'info')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/groups', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_create_committee_group():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    can_publish = has_permission(current_user, 'cms.publish')
    name_en = (request.form.get('name_en') or '').strip()[:150]
    name_bn = (request.form.get('name_bn') or '').strip()[:150]
    if not name_en and not name_bn:
        flash(_('Committee name (English or Bangla) is required.'), 'danger')
        return redirect(url_for('website.admin_committee'))
    if not name_en:
        name_en = name_bn

    if can_publish:
        is_act = bool(request.form.get('is_active', '1')) if 'is_active' in request.form else True
        rev_status = 'published' if is_act else 'draft'
    else:
        is_act = False
        rev_status = _resolve_creator_review_status(request.form)

    grp = CommitteeGroup(
        tenant_id=tid,
        branch_id=bid,
        name_en=name_en,
        name_bn=name_bn or None,
        slug=_slugify_committee(name_en, name_bn, tid),
        description_en=(request.form.get('description_en') or '').strip() or None,
        description_bn=(request.form.get('description_bn') or '').strip() or None,
        term_period=(request.form.get('term_period') or '').strip()[:60] or None,
        sort_order=max(0, _safe_int(request.form.get('sort_order'), 0) or 0),
        is_active=is_act,
        created_by_id=current_user.id,
        review_status=rev_status,
        reviewed_by_id=current_user.id if can_publish else None,
        reviewed_at=datetime.utcnow() if can_publish else None,
    )
    db.session.add(grp)
    db.session.commit()
    log_activity('COMMITTEE_GROUP_CREATED', 'CommitteeGroup', grp.id, f"Created committee group: {grp.name_en} (status={rev_status})")
    if can_publish:
        flash(_('Committee group created successfully!'), 'success')
    else:
        flash('📝 কমিটি গ্রুপ রিভিউ কিউতে জমা দেওয়া হয়েছে।', 'info')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/groups/<int:id>/edit', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_edit_committee_group(id):
    grp = get_scoped_or_404(CommitteeGroup, id, include_branch=False)
    if not _can_creator_edit_item(grp):
        flash('❌ আপনি শুধুমাত্র নিজের তৈরি করা ড্রাফট কমিটি গ্রুপ এডিট করতে পারবেন।', 'danger')
        return redirect(url_for('website.admin_committee'))
    can_publish = has_permission(current_user, 'cms.publish')
    name_en = (request.form.get('name_en') or '').strip()[:150]
    name_bn = (request.form.get('name_bn') or '').strip()[:150]
    if not name_en and not name_bn:
        flash(_('Committee name (English or Bangla) is required.'), 'danger')
        return redirect(url_for('website.admin_committee'))
    grp.name_en = name_en or name_bn
    grp.name_bn = name_bn or None
    grp.slug = _slugify_committee(grp.name_en, grp.name_bn or '', grp.tenant_id, exclude_id=grp.id)
    grp.description_en = (request.form.get('description_en') or '').strip() or None
    grp.description_bn = (request.form.get('description_bn') or '').strip() or None
    grp.term_period = (request.form.get('term_period') or '').strip()[:60] or None
    grp.sort_order = max(0, _safe_int(request.form.get('sort_order'), grp.sort_order or 0) or 0)
    if can_publish:
        grp.is_active = bool(request.form.get('is_active'))
        grp.review_status = 'published' if grp.is_active else 'draft'
    else:
        grp.is_active = False
        grp.review_status = _resolve_creator_review_status(request.form)
    db.session.commit()
    log_activity('COMMITTEE_GROUP_UPDATED', 'CommitteeGroup', grp.id, f"Updated committee group: {grp.name_en}")
    flash(_('Committee group updated!'), 'success')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/groups/<int:id>/delete', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def admin_delete_committee_group(id):
    grp = get_scoped_or_404(CommitteeGroup, id, include_branch=False)
    gname = grp.name_en
    now = datetime.utcnow()
    grp.deleted_at = now
    grp.deleted_by_id = current_user.id
    CommitteeMember.query.filter_by(group_id=grp.id).filter(_not_deleted(CommitteeMember)).update(
        {CommitteeMember.deleted_at: now, CommitteeMember.deleted_by_id: current_user.id},
        synchronize_session=False,
    )
    db.session.commit()
    log_activity('COMMITTEE_GROUP_SOFT_DELETED', 'CommitteeGroup', id, f"Moved committee group to Trash: {gname}")
    flash(_('Committee group moved to 30-day Recycle Bin.'), 'info')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/members', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_create_committee_member():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    can_publish = has_permission(current_user, 'cms.publish')
    group_id = _safe_int(request.form.get('group_id'))
    if not group_id:
        flash(_('Please select a committee group.'), 'danger')
        return redirect(url_for('website.admin_committee'))
    grp = get_scoped_or_404(CommitteeGroup, group_id, include_branch=False)

    name_en = (request.form.get('name_en') or '').strip()[:120]
    name_bn = (request.form.get('name_bn') or '').strip()[:120]
    desig_en = (request.form.get('designation_en') or '').strip()[:120]
    desig_bn = (request.form.get('designation_bn') or '').strip()[:120]
    if (not name_en and not name_bn) or (not desig_en and not desig_bn):
        flash(_('Member name and designation are required.'), 'danger')
        return redirect(url_for('website.admin_committee'))

    photo_path = None
    photo_file = request.files.get('photo')
    if photo_file and photo_file.filename:
        saved, err = _save_uploaded_file(photo_file, 'committee', _IMAGE_EXTS)
        if err:
            flash(err, 'danger')
            return redirect(url_for('website.admin_committee'))
        photo_path = f"uploads/{saved}"

    if can_publish:
        is_act = bool(request.form.get('is_active', '1')) if 'is_active' in request.form else True
        rev_status = 'published' if is_act else 'draft'
        show_home = bool(request.form.get('show_on_home'))
    else:
        is_act = False
        rev_status = _resolve_creator_review_status(request.form)
        show_home = False

    member = CommitteeMember(
        tenant_id=tid,
        branch_id=bid,
        group_id=grp.id,
        name_en=name_en or name_bn,
        name_bn=name_bn or None,
        designation_en=desig_en or desig_bn,
        designation_bn=desig_bn or None,
        photo_path=photo_path,
        bio_en=(request.form.get('bio_en') or '').strip() or None,
        bio_bn=(request.form.get('bio_bn') or '').strip() or None,
        phone=(request.form.get('phone') or '').strip()[:30] or None,
        term_period=(request.form.get('term_period') or '').strip()[:60] or None,
        sort_order=max(0, _safe_int(request.form.get('sort_order'), 0) or 0),
        show_on_home=show_home,
        is_active=is_act,
        created_by_id=current_user.id,
        review_status=rev_status,
        reviewed_by_id=current_user.id if can_publish else None,
        reviewed_at=datetime.utcnow() if can_publish else None,
    )
    db.session.add(member)
    db.session.commit()
    log_activity('COMMITTEE_MEMBER_CREATED', 'CommitteeMember', member.id, f"Added {member.name_en} to {grp.name_en} (status={rev_status})")
    if can_publish:
        flash(_('Committee member added successfully!'), 'success')
    else:
        flash('📝 কমিটি সদস্য রিভিউ কিউতে জমা দেওয়া হয়েছে।', 'info')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/members/<int:id>/edit', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_edit_committee_member(id):
    member = get_scoped_or_404(CommitteeMember, id, include_branch=False)
    if not _can_creator_edit_item(member):
        flash('❌ আপনি শুধুমাত্র নিজের তৈরি করা ড্রাফট সদস্য এডিট করতে পারবেন।', 'danger')
        return redirect(url_for('website.admin_committee'))
    can_publish = has_permission(current_user, 'cms.publish')
    new_gid = _safe_int(request.form.get('group_id'))
    if new_gid and new_gid != member.group_id:
        grp = get_scoped_or_404(CommitteeGroup, new_gid, include_branch=False)
        member.group_id = grp.id

    name_en = (request.form.get('name_en') or '').strip()[:120]
    name_bn = (request.form.get('name_bn') or '').strip()[:120]
    desig_en = (request.form.get('designation_en') or '').strip()[:120]
    desig_bn = (request.form.get('designation_bn') or '').strip()[:120]
    if (not name_en and not name_bn) or (not desig_en and not desig_bn):
        flash(_('Member name and designation are required.'), 'danger')
        return redirect(url_for('website.admin_committee'))

    member.name_en = name_en or name_bn
    member.name_bn = name_bn or None
    member.designation_en = desig_en or desig_bn
    member.designation_bn = desig_bn or None
    member.bio_en = (request.form.get('bio_en') or '').strip() or None
    member.bio_bn = (request.form.get('bio_bn') or '').strip() or None
    member.phone = (request.form.get('phone') or '').strip()[:30] or None
    member.term_period = (request.form.get('term_period') or '').strip()[:60] or None
    member.sort_order = max(0, _safe_int(request.form.get('sort_order'), member.sort_order or 0) or 0)
    if can_publish:
        member.show_on_home = bool(request.form.get('show_on_home'))
        member.is_active = bool(request.form.get('is_active'))
        member.review_status = 'published' if member.is_active else 'draft'
    else:
        member.is_active = False
        member.review_status = _resolve_creator_review_status(request.form)

    if request.form.get('remove_photo') == '1':
        member.photo_path = None
    photo_file = request.files.get('photo')
    if photo_file and photo_file.filename:
        saved, err = _save_uploaded_file(photo_file, f'committee_{member.id}', _IMAGE_EXTS)
        if err:
            flash(err, 'danger')
            return redirect(url_for('website.admin_committee'))
        member.photo_path = f"uploads/{saved}"

    db.session.commit()
    log_activity('COMMITTEE_MEMBER_UPDATED', 'CommitteeMember', member.id, f"Updated committee member: {member.name_en}")
    flash(_('Committee member updated!'), 'success')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/members/<int:id>/toggle-home', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def admin_toggle_committee_member_home(id):
    member = get_scoped_or_404(CommitteeMember, id, include_branch=False)
    member.show_on_home = not bool(member.show_on_home)
    db.session.commit()
    log_activity('COMMITTEE_MEMBER_HOME_TOGGLED', 'CommitteeMember', member.id, f"show_on_home={member.show_on_home}")
    flash(_('Homepage highlight status updated.'), 'success')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/committee/members/<int:id>/delete', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def admin_delete_committee_member(id):
    member = get_scoped_or_404(CommitteeMember, id, include_branch=False)
    mname = member.name_en
    member.deleted_at = datetime.utcnow()
    member.deleted_by_id = current_user.id
    db.session.commit()
    log_activity('COMMITTEE_MEMBER_SOFT_DELETED', 'CommitteeMember', id, f"Moved committee member to Trash: {mname}")
    flash(_('Committee member moved to 30-day Recycle Bin.'), 'info')
    return redirect(url_for('website.admin_committee'))


@website_bp.route('/admin/website/navigation', methods=['POST'])
@login_required
@permission_required('cms.site_profile')
@module_required('website_cms')
def admin_save_navigation():
    setting = _get_or_create_tenant_setting()
    if not can_manage_nav_json(current_user, setting):
        flash('🔒 হেডার/ফুটার নেভিগেশন JSON এডিটর SuperAdmin দ্বারা লক করা আছে।', 'danger')
        return redirect(url_for('website.admin_dashboard'))
    action = (request.form.get('action') or 'save').strip().lower()
    target = (request.form.get('target') or 'header').strip().lower()

    if action == 'reset':
        if target == 'footer':
            setting.public_footer_menu = None
        else:
            setting.public_header_menu = None
        db.session.commit()
        log_activity('WEBSITE_NAV_RESET', 'SystemSetting', setting.id, f'Reset public {target} menu to defaults')
        flash(_('Navigation menu reset to default.'), 'info')
        return redirect(url_for('website.admin_dashboard') + '#cms-nav-section')

    raw_json = (request.form.get('menu_json') or '').strip()
    try:
        items = json.loads(raw_json)
        if not isinstance(items, list):
            raise ValueError('Menu must be a list')
    except Exception:
        flash(_('Invalid navigation menu data.'), 'danger')
        return redirect(url_for('website.admin_dashboard') + '#cms-nav-section')

    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            continue
        label_en = str(item.get('label_en') or '').strip()[:80]
        label_bn = str(item.get('label_bn') or '').strip()[:80]
        url_val = str(item.get('url') or '').strip()[:250]
        if not url_val or (not label_en and not label_bn):
            continue
        if not url_val.startswith(('/', 'http://', 'https://', '#')):
            url_val = '/' + url_val
        entry = {
            'label_en': label_en or label_bn,
            'label_bn': label_bn or label_en,
            'url': url_val,
            'visible': bool(item.get('visible', True)),
        }
        if target == 'footer':
            col = str(item.get('column') or 'quick').strip().lower()
            entry['column'] = col if col in ('quick', 'institution') else 'quick'
        else:
            loc = str(item.get('location') or 'main').strip().lower()
            entry['location'] = loc if loc in ('main', 'more') else 'main'
        cleaned.append(entry)

    if target == 'footer':
        setting.public_footer_menu = json.dumps(cleaned, ensure_ascii=False)
    else:
        setting.public_header_menu = json.dumps(cleaned, ensure_ascii=False)
    db.session.commit()
    log_activity('WEBSITE_NAV_UPDATED', 'SystemSetting', setting.id, f'Updated public {target} navigation ({len(cleaned)} items)')
    flash(_('Navigation menu saved successfully!'), 'success')
    return redirect(url_for('website.admin_dashboard') + '#cms-nav-section')


def _sanitize_cta_url(raw_url: str) -> str:
    url = (raw_url or '').strip()[:200]
    if not url:
        return ''
    if url.startswith('/') or url.startswith('#'):
        if url.startswith('//'):
            return ''
        return url
    parsed = urlparse(url)
    if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
        return url
    return ''


@website_bp.route('/admin/website/hero-slides', methods=['POST'])
@login_required
@permission_required('cms.site_profile')
@module_required('website_cms')
def admin_save_hero_slides():
    setting = _get_or_create_tenant_setting()
    action = (request.form.get('action') or 'save').strip().lower()

    if action == 'reset':
        setting.hero_slides_json = None
        db.session.commit()
        flash(_('Hero slider reset to default slides.'), 'info')
        return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')

    slides = list(_get_hero_slides(setting))

    if action == 'delete':
        idx = _safe_int(request.form.get('slide_index'))
        if idx is not None and 0 <= idx < len(slides):
            slides.pop(idx)
            setting.hero_slides_json = json.dumps(slides, ensure_ascii=False)
            db.session.commit()
            flash(_('Hero slide removed.'), 'warning')
        return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')

    if action == 'add':
        img_path = 'img/demo/hero_campus.jpg'
        img_file = request.files.get('image')
        if img_file and img_file.filename:
            saved_img, err = _save_uploaded_file(img_file, 'hero_slide', _IMAGE_EXTS)
            if err:
                flash(err, 'danger')
                return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')
            img_path = f"uploads/{saved_img}"
        slides.append({
            'image': img_path,
            'badge_en': (request.form.get('badge_en') or '').strip()[:100],
            'badge_bn': (request.form.get('badge_bn') or '').strip()[:100],
            'title_en': (request.form.get('title_en') or '').strip()[:160],
            'title_bn': (request.form.get('title_bn') or '').strip()[:160],
            'subtitle_en': (request.form.get('subtitle_en') or '').strip()[:300],
            'subtitle_bn': (request.form.get('subtitle_bn') or '').strip()[:300],
            'cta_label_en': (request.form.get('cta_label_en') or '').strip()[:60],
            'cta_label_bn': (request.form.get('cta_label_bn') or '').strip()[:60],
            'cta_url': _sanitize_cta_url(request.form.get('cta_url')),
            'cta2_label_en': (request.form.get('cta2_label_en') or '').strip()[:60],
            'cta2_label_bn': (request.form.get('cta2_label_bn') or '').strip()[:60],
            'cta2_url': _sanitize_cta_url(request.form.get('cta2_url')),
        })
        setting.hero_slides_json = json.dumps(slides, ensure_ascii=False)
        db.session.commit()
        log_activity('WEBSITE_HERO_ADDED', 'SystemSetting', setting.id, 'Added new hero slider item')
        flash(_('New hero slide added!'), 'success')
        return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')

    # Update single slide by index
    idx = _safe_int(request.form.get('slide_index'))
    if idx is not None and 0 <= idx < len(slides):
        sl = dict(slides[idx])
        img_file = request.files.get('image')
        if img_file and img_file.filename:
            saved_img, err = _save_uploaded_file(img_file, f'hero_slide_{idx}', _IMAGE_EXTS)
            if err:
                flash(err, 'danger')
                return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')
            sl['image'] = f"uploads/{saved_img}"
        for field in (
            'badge_en', 'badge_bn', 'title_en', 'title_bn',
            'subtitle_en', 'subtitle_bn', 'cta_label_en', 'cta_label_bn',
            'cta_url', 'cta2_label_en', 'cta2_label_bn', 'cta2_url',
        ):
            if field in request.form:
                if field in ('cta_url', 'cta2_url'):
                    sl[field] = _sanitize_cta_url(request.form.get(field))
                else:
                    sl[field] = (request.form.get(field) or '').strip()[:300]
        slides[idx] = sl
        setting.hero_slides_json = json.dumps(slides, ensure_ascii=False)
        db.session.commit()
        log_activity('WEBSITE_HERO_UPDATED', 'SystemSetting', setting.id, f'Updated hero slide #{idx + 1}')
        flash(_('Hero slide updated successfully!'), 'success')
    return redirect(url_for('website.admin_dashboard') + '#cms-hero-section')


@website_bp.route('/admin/website/programs', methods=['POST'])
@login_required
@permission_required('cms.site_profile')
@module_required('website_cms')
def admin_save_programs():
    setting = _get_or_create_tenant_setting()
    action = (request.form.get('action') or 'save').strip().lower()

    if action == 'reset':
        setting.academic_programs_json = None
        db.session.commit()
        flash(_('Academic programs reset to default.'), 'info')
        return redirect(url_for('website.admin_dashboard') + '#cms-programs-section')

    if action == 'clear_all':
        setting.academic_programs_json = json.dumps([], ensure_ascii=False)
        db.session.commit()
        log_activity('WEBSITE_PROGRAMS_CLEARED', 'SystemSetting', setting.id, 'Cleared all academic program demo items')
        flash(_('All demo academic programs cleared!'), 'warning')
        return redirect(url_for('website.admin_dashboard') + '#cms-programs-section')

    programs = list(_get_academic_programs(setting))

    if action == 'delete':
        idx = _safe_int(request.form.get('program_index'))
        if idx is not None and 0 <= idx < len(programs):
            programs.pop(idx)
            setting.academic_programs_json = json.dumps(programs, ensure_ascii=False)
            db.session.commit()
            flash(_('Academic program deleted.'), 'warning')
        return redirect(url_for('website.admin_dashboard') + '#cms-programs-section')

    def _split_lines(val):
        return [line.strip() for line in (val or '').splitlines() if line.strip()]

    entry = {
        'shift_en': (request.form.get('shift_en') or '').strip()[:80],
        'shift_bn': (request.form.get('shift_bn') or '').strip()[:80],
        'title_en': (request.form.get('title_en') or '').strip()[:120],
        'title_bn': (request.form.get('title_bn') or '').strip()[:120],
        'desc_en': (request.form.get('desc_en') or '').strip()[:400],
        'desc_bn': (request.form.get('desc_bn') or '').strip()[:400],
        'bullets_en': _split_lines(request.form.get('bullets_en')),
        'bullets_bn': _split_lines(request.form.get('bullets_bn')),
    }

    if action == 'add':
        if entry['title_en'] or entry['title_bn']:
            programs.append(entry)
            setting.academic_programs_json = json.dumps(programs, ensure_ascii=False)
            db.session.commit()
            log_activity('WEBSITE_PROGRAM_ADDED', 'SystemSetting', setting.id, 'Added academic program card')
            flash(_('Academic program added!'), 'success')
        return redirect(url_for('website.admin_dashboard') + '#cms-programs-section')

    idx = _safe_int(request.form.get('program_index'))
    if idx is not None and 0 <= idx < len(programs):
        programs[idx] = entry
        setting.academic_programs_json = json.dumps(programs, ensure_ascii=False)
        db.session.commit()
        log_activity('WEBSITE_PROGRAM_UPDATED', 'SystemSetting', setting.id, f'Updated academic program #{idx + 1}')
        flash(_('Academic program updated!'), 'success')
    return redirect(url_for('website.admin_dashboard') + '#cms-programs-section')


@website_bp.route('/admin/website/seo', methods=['POST'])
@login_required
@permission_required('cms.site_profile')
@module_required('website_cms')
def admin_save_seo():
    setting = _get_or_create_tenant_setting()
    setting.seo_meta_title = (request.form.get('seo_meta_title') or '').strip()[:160] or None
    setting.seo_meta_description = (request.form.get('seo_meta_description') or '').strip()[:320] or None
    setting.seo_meta_keywords = (request.form.get('seo_meta_keywords') or '').strip()[:500] or None
    if can_manage_technical_seo(current_user, setting):
        setting.seo_google_verification = clean_google_verification_token(request.form.get('seo_google_verification'))
        setting.seo_allow_indexing = bool(request.form.get('seo_allow_indexing'))

    if request.form.get('remove_seo_og_image') == '1':
        setting.seo_og_image = None

    og_file = request.files.get('seo_og_image_file')
    if og_file and og_file.filename:
        saved_og, err = _save_uploaded_file(og_file, 'seo_og', _IMAGE_EXTS)
        if err:
            flash(err, 'danger')
            return redirect(url_for('website.admin_dashboard') + '#cms-seo-section')
        setting.seo_og_image = f"uploads/{saved_og}"
    elif 'seo_og_image_url' in request.form:
        raw_url = (request.form.get('seo_og_image_url') or '').strip()
        if raw_url:
            clean_url = sanitize_og_image_url(raw_url)
            if not clean_url:
                flash(_('Invalid Open Graph image URL. Please use a valid http(s) URL.'), 'danger')
                return redirect(url_for('website.admin_dashboard') + '#cms-seo-section')
            setting.seo_og_image = clean_url

    db.session.commit()
    log_activity('WEBSITE_SEO_UPDATED', 'SystemSetting', setting.id, f"Updated SEO (indexing={setting.seo_allow_indexing})")
    flash(_('Custom SEO settings updated successfully!'), 'success')
    return redirect(url_for('website.admin_dashboard') + '#cms-seo-section')


@website_bp.route('/admin/website/pages/<int:id>/delete', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def admin_delete_page(id):
    page = get_scoped_or_404(WebsitePage, id, include_branch=False)
    if page.slug in _STANDARD_PAGE_SLUGS:
        flash(_('Standard website pages cannot be deleted.'), 'warning')
        return redirect(url_for('website.admin_dashboard'))
    slug = page.slug
    page.deleted_at = datetime.utcnow()
    page.deleted_by_id = current_user.id
    db.session.commit()
    log_activity('WEBSITE_PAGE_SOFT_DELETED', 'WebsitePage', id, f"Moved custom page /page/{slug} to Trash")
    flash(_('Custom page moved to 30-day Recycle Bin.'), 'info')
    return redirect(url_for('website.admin_dashboard'))


@website_bp.route('/admin/website/notices', methods=['GET', 'POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_notices():
    can_publish = has_permission(current_user, 'cms.publish')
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

        if can_publish:
            if 'publish_flag_present' in request.form:
                is_published = bool(request.form.get('is_published'))
            else:
                raw_pub = request.form.get('is_published')
                is_published = True if raw_pub is None else str(raw_pub).lower() in ('1', 'true', 'on', 'yes')
            rev_status = 'published' if is_published else 'draft'
            is_pinned = bool(request.form.get('is_pinned'))
            show_popup = bool(request.form.get('show_as_popup'))
        else:
            is_published = False
            rev_status = _resolve_creator_review_status(request.form)
            is_pinned = False
            show_popup = False

        notice = WebsiteNotice(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            title=title[:200],
            title_bn=(request.form.get('title_bn') or '').strip()[:200] or None,
            category=(request.form.get('category') or 'General').strip()[:40] or 'General',
            content=(request.form.get('content') or '').strip() or None,
            attachment=attachment_path,
            is_pinned=is_pinned,
            is_published=is_published,
            show_as_popup=show_popup,
            popup_expires_at=(request.form.get('popup_expires_at') or '').strip()[:20] or None,
            published_at=(request.form.get('published_at') or '').strip()[:20] or datetime.now().strftime('%Y-%m-%d'),
            publish_at=(request.form.get('publish_at') or '').strip()[:20] or None,
            expires_at=(request.form.get('expires_at') or '').strip()[:20] or None,
            meta_title=(request.form.get('meta_title') or '').strip()[:160] or None,
            meta_description=(request.form.get('meta_description') or '').strip()[:320] or None,
            created_by_id=current_user.id,
            review_status=rev_status,
            reviewed_by_id=current_user.id if can_publish else None,
            reviewed_at=datetime.utcnow() if can_publish else None,
        )
        db.session.add(notice)
        db.session.commit()
        log_activity('NOTICE_CREATED', 'WebsiteNotice', notice.id, f"Created notice: {notice.title} (status={rev_status})")
        if can_publish:
            flash(_('Notice added successfully!'), 'success')
        else:
            if rev_status == 'pending_review':
                flash('📝 নোটিশটি রিভিউ কিউতে জমা দেওয়া হয়েছে। Editor/Admin অনুমোদন করলে এটি ওয়েবসাইটে প্রকাশ হবে।', 'info')
            else:
                flash('📝 নোটিশটি ড্রাফট হিসেবে সংরক্ষিত হয়েছে।', 'info')
        return redirect(url_for('website.admin_notices'))

    notice_list = (
        scope_model_query(WebsiteNotice.query, WebsiteNotice)
        .filter(_not_deleted(WebsiteNotice))
        .order_by(WebsiteNotice.is_pinned.desc(), WebsiteNotice.id.desc())
        .all()
    )
    return render_template(
        'public_site/admin_notices.html',
        notices=notice_list,
        can_publish=can_publish,
        is_within_schedule=is_within_schedule,
    )


@website_bp.route('/admin/website/notices/<int:id>/edit', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_edit_notice(id):
    notice = get_scoped_or_404(WebsiteNotice, id)
    if not _can_creator_edit_item(notice):
        flash('❌ আপনি শুধুমাত্র নিজের তৈরি করা ড্রাফট নোটিশ এডিট করতে পারবেন।', 'danger')
        return redirect(url_for('website.admin_notices'))
    can_publish = has_permission(current_user, 'cms.publish')
    title = (request.form.get('title') or '').strip()
    if not title:
        flash(_('Notice title is required.'), 'danger')
        return redirect(url_for('website.admin_notices'))

    notice.title = title[:200]
    if 'title_bn' in request.form:
        notice.title_bn = (request.form.get('title_bn') or '').strip()[:200] or None
    if 'category' in request.form:
        notice.category = (request.form.get('category') or 'General').strip()[:40] or 'General'
    if 'content' in request.form:
        notice.content = (request.form.get('content') or '').strip() or None
    if 'published_at' in request.form and (request.form.get('published_at') or '').strip():
        notice.published_at = request.form.get('published_at').strip()[:20]
    if 'publish_at' in request.form:
        notice.publish_at = (request.form.get('publish_at') or '').strip()[:20] or None
    if 'expires_at' in request.form:
        notice.expires_at = (request.form.get('expires_at') or '').strip()[:20] or None
    if 'meta_title' in request.form:
        notice.meta_title = (request.form.get('meta_title') or '').strip()[:160] or None
    if 'meta_description' in request.form:
        notice.meta_description = (request.form.get('meta_description') or '').strip()[:320] or None
    if can_publish:
        if 'publish_flag_present' in request.form:
            notice.is_pinned = bool(request.form.get('is_pinned'))
            notice.is_published = bool(request.form.get('is_published'))
            notice.show_as_popup = bool(request.form.get('show_as_popup'))
            notice.review_status = 'published' if notice.is_published else 'draft'
            notice.reviewed_by_id = current_user.id
            notice.reviewed_at = datetime.utcnow()
    else:
        notice.is_published = False
        notice.review_status = _resolve_creator_review_status(request.form)

    db.session.commit()
    log_activity('NOTICE_UPDATED', 'WebsiteNotice', notice.id, f"Updated notice: {notice.title} (status={notice.review_status})")
    flash(_('Notice updated successfully!'), 'success')
    return redirect(url_for('website.admin_notices'))


@website_bp.route('/admin/website/notices/<int:id>/toggle-popup', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def toggle_notice_popup(id):
    notice = get_scoped_or_404(WebsiteNotice, id)
    notice.show_as_popup = not bool(notice.show_as_popup)
    db.session.commit()
    log_activity(
        'NOTICE_POPUP_TOGGLED',
        'WebsiteNotice',
        notice.id,
        f"Popup={'on' if notice.show_as_popup else 'off'} for notice: {notice.title}",
    )
    flash(
        _('Notice popup enabled!') if notice.show_as_popup else _('Notice popup disabled.'),
        'success' if notice.show_as_popup else 'info',
    )
    return redirect(url_for('website.admin_notices'))


@website_bp.route('/admin/website/notices/<int:id>/delete', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def delete_notice(id):
    notice = get_scoped_or_404(WebsiteNotice, id)
    title = notice.title
    notice.deleted_at = datetime.utcnow()
    notice.deleted_by_id = current_user.id
    db.session.commit()
    log_activity('NOTICE_SOFT_DELETED', 'WebsiteNotice', id, f"Moved notice to Trash: {title}")
    flash(_('Notice moved to 30-day Recycle Bin.'), 'info')
    return redirect(url_for('website.admin_notices'))


@website_bp.route('/admin/website/gallery', methods=['GET', 'POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_gallery():
    can_publish = has_permission(current_user, 'cms.publish') or has_permission(current_user, 'cms.gallery_publish')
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

        rev_status = 'published' if can_publish else _resolve_creator_review_status(request.form)
        item = WebsiteGallery(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=getattr(g, 'current_branch_id', None),
            title=title[:150],
            category=(request.form.get('category') or 'Campus').strip()[:50] or 'Campus',
            image_path=image_path[:255],
            caption=(request.form.get('caption') or '').strip()[:255] or None,
            sort_order=_safe_int(request.form.get('sort_order')) or 0,
            created_by_id=current_user.id,
            review_status=rev_status,
            reviewed_by_id=current_user.id if can_publish else None,
            reviewed_at=datetime.utcnow() if can_publish else None,
        )
        db.session.add(item)
        db.session.commit()
        log_activity('GALLERY_ADDED', 'WebsiteGallery', item.id, f"Added gallery photo: {item.title} (status={rev_status})")
        if can_publish:
            flash(_('Gallery photo added successfully!'), 'success')
        else:
            flash('📝 গ্যালারি ছবিটি রিভিউ কিউতে জমা দেওয়া হয়েছে। Editor/Admin অনুমোদন করলে এটি ওয়েবসাইটে দেখাবে।', 'info')
        return redirect(url_for('website.admin_gallery'))

    items = (
        scope_model_query(WebsiteGallery.query, WebsiteGallery)
        .filter(_not_deleted(WebsiteGallery))
        .order_by(WebsiteGallery.sort_order.asc(), WebsiteGallery.id.desc())
        .all()
    )
    return render_template('public_site/admin_gallery.html', gallery_items=items, can_publish=can_publish)


@website_bp.route('/admin/website/gallery/<int:id>/delete', methods=['POST'])
@login_required
@permission_required('cms.publish')
@module_required('website_cms')
def delete_gallery(id):
    item = get_scoped_or_404(WebsiteGallery, id)
    title = item.title
    item.deleted_at = datetime.utcnow()
    item.deleted_by_id = current_user.id
    db.session.commit()
    log_activity('GALLERY_SOFT_DELETED', 'WebsiteGallery', id, f"Moved gallery photo to Trash: {title}")
    flash(_('Gallery photo moved to 30-day Recycle Bin.'), 'info')
    return redirect(url_for('website.admin_gallery'))


# ==========================================
# PHASE 5.4: EDITORIAL REVIEW QUEUE & WORKFLOW
# ==========================================
_REVIEW_ENTITY_MAP = {
    'notice': (WebsiteNotice, True, 'Notice'),
    'page': (WebsitePage, False, 'Page'),
    'gallery': (WebsiteGallery, True, 'Gallery'),
    'committee_group': (CommitteeGroup, False, 'Committee Group'),
    'committee_member': (CommitteeMember, False, 'Committee Member'),
}


@website_bp.route('/admin/website/review-queue', methods=['GET'])
@login_required
@permission_required('cms.review')
@module_required('website_cms')
def admin_review_queue():
    status_filter = (request.args.get('status') or 'pending_review').strip().lower()
    if status_filter not in ('pending_review', 'draft', 'rejected'):
        status_filter = 'pending_review'

    counts = {'pending_review': 0, 'draft': 0, 'rejected': 0}
    queue_items = []

    for e_key, (model, inc_branch, label) in _REVIEW_ENTITY_MAP.items():
        rows = (
            scope_model_query(model.query, model, include_branch=inc_branch)
            .filter(_not_deleted(model))
            .filter(model.review_status.in_(['pending_review', 'draft', 'rejected']))
            .order_by(model.id.desc())
            .all()
        )
        for obj in rows:
            st = (obj.review_status or 'draft').strip().lower()
            if st in counts:
                counts[st] += 1
            if st != status_filter:
                continue

            if e_key == 'notice':
                title = obj.title
                subtitle = obj.category
                preview_text = obj.content or ''
                image_path = None
                preview_url = url_for('website.notice_detail', id=obj.id)
                created_at = obj.created_at
            elif e_key == 'page':
                title = obj.title
                subtitle = f"/page/{obj.slug}"
                preview_text = obj.content or ''
                image_path = obj.image_path
                preview_url = url_for('website.page_view', slug=obj.slug)
                created_at = obj.updated_at
            elif e_key == 'gallery':
                title = obj.title
                subtitle = obj.category
                preview_text = obj.caption or ''
                image_path = obj.image_path
                preview_url = None
                created_at = obj.created_at
            elif e_key == 'committee_group':
                title = obj.name_en
                subtitle = obj.name_bn or obj.term_period or ''
                preview_text = obj.description_en or obj.description_bn or ''
                image_path = None
                preview_url = None
                created_at = obj.created_at
            else:
                title = obj.name_en
                subtitle = obj.designation_en
                preview_text = obj.bio_en or obj.bio_bn or ''
                image_path = obj.photo_path
                preview_url = None
                created_at = obj.created_at

            creator_name = ''
            if getattr(obj, 'creator', None):
                creator_name = obj.creator.name or obj.creator.username

            queue_items.append({
                'entity_type': e_key,
                'type_label': label,
                'id': obj.id,
                'title': title,
                'subtitle': subtitle,
                'preview_text': preview_text,
                'image_path': image_path,
                'preview_url': preview_url,
                'review_status': st,
                'review_note': obj.review_note,
                'creator_name': creator_name,
                'created_at': created_at,
            })

    return render_template(
        'public_site/admin_review_queue.html',
        queue_items=queue_items,
        counts=counts,
        status_filter=status_filter,
    )


@website_bp.route('/admin/website/review-queue/<entity_type>/<int:item_id>/approve', methods=['POST'])
@login_required
@permission_required('cms.review')
@module_required('website_cms')
def admin_review_approve(entity_type, item_id):
    spec = _REVIEW_ENTITY_MAP.get(entity_type)
    if not spec:
        abort(404)
    model, inc_branch, label = spec
    item = get_scoped_or_404(model, item_id, include_branch=inc_branch)
    item.review_status = 'published'
    item.reviewed_by_id = current_user.id
    item.reviewed_at = datetime.utcnow()
    note = (request.form.get('review_note') or '').strip()[:300] or None
    if note:
        item.review_note = note
    if hasattr(item, 'is_published'):
        item.is_published = True
    if hasattr(item, 'is_active'):
        item.is_active = True
    db.session.commit()
    log_activity(
        'EDITORIAL_APPROVED',
        model.__name__,
        item.id,
        f'Approved & published {label} #{item.id}',
    )
    flash(f'✅ {label} অনুমোদন ও পাবলিশ করা হয়েছে!', 'success')
    return redirect(url_for('website.admin_review_queue'))


@website_bp.route('/admin/website/review-queue/<entity_type>/<int:item_id>/reject', methods=['POST'])
@login_required
@permission_required('cms.review')
@module_required('website_cms')
def admin_review_reject(entity_type, item_id):
    spec = _REVIEW_ENTITY_MAP.get(entity_type)
    if not spec:
        abort(404)
    model, inc_branch, label = spec
    item = get_scoped_or_404(model, item_id, include_branch=inc_branch)
    target_status = (request.form.get('target_status') or 'draft').strip().lower()
    if target_status not in ('draft', 'rejected'):
        target_status = 'draft'
    item.review_status = target_status
    item.reviewed_by_id = current_user.id
    item.reviewed_at = datetime.utcnow()
    item.review_note = (request.form.get('review_note') or '').strip()[:300] or None
    if hasattr(item, 'is_published'):
        item.is_published = False
    if hasattr(item, 'is_active'):
        item.is_active = False
    db.session.commit()
    log_activity(
        'EDITORIAL_SENT_BACK',
        model.__name__,
        item.id,
        f'Set {label} #{item.id} to {target_status} (note={item.review_note or "-"})',
    )
    if target_status == 'rejected':
        flash(f'ℹ️ {label} বাতিল (Rejected) করা হয়েছে।', 'info')
    else:
        flash(f'↩️ {label} ড্রাফটে ফেরত পাঠানো হয়েছে (Send Back to Draft)।', 'warning')
    return redirect(url_for('website.admin_review_queue'))


@website_bp.route('/admin/website/submit-review/<entity_type>/<int:item_id>', methods=['POST'])
@login_required
@permission_required('cms.draft')
@module_required('website_cms')
def admin_submit_for_review(entity_type, item_id):
    spec = _REVIEW_ENTITY_MAP.get(entity_type)
    if not spec:
        abort(404)
    model, inc_branch, label = spec
    item = get_scoped_or_404(model, item_id, include_branch=inc_branch)
    if not _can_creator_edit_item(item):
        flash('❌ আপনি শুধুমাত্র নিজের ড্রাফট রিভিউয়ের জন্য সাবমিট করতে পারবেন।', 'danger')
        return redirect(url_for('website.admin_notices'))
    item.review_status = 'pending_review'
    if hasattr(item, 'is_published'):
        item.is_published = False
    if hasattr(item, 'is_active'):
        item.is_active = False
    db.session.commit()
    log_activity('EDITORIAL_SUBMITTED', model.__name__, item.id, f'Submitted {label} #{item.id} for editorial review')
    flash(f'📤 {label} রিভিউয়ের জন্য জমা দেওয়া হয়েছে!', 'success')
    fallback_map = {
        'notice': 'website.admin_notices',
        'page': 'website.admin_dashboard',
        'gallery': 'website.admin_gallery',
        'committee_group': 'website.admin_committee',
        'committee_member': 'website.admin_committee',
    }
    return redirect(url_for(fallback_map.get(entity_type, 'website.admin_notices')))


# ==========================================
# PHASE 6.3: 30-DAY SOFT DELETE RECYCLE BIN (TRASH)
# ==========================================
@website_bp.route('/admin/website/trash', methods=['GET'])
@login_required
@admin_required
@module_required('website_cms')
def admin_trash():
    now = datetime.utcnow()
    trash_items = []
    expired_count = 0

    for e_key, (model, inc_branch, label) in _REVIEW_ENTITY_MAP.items():
        rows = (
            scope_model_query(model.query, model, include_branch=inc_branch)
            .filter(model.deleted_at.isnot(None))
            .order_by(model.deleted_at.desc())
            .all()
        )
        for obj in rows:
            age_days = max(0, (now - obj.deleted_at).days) if obj.deleted_at else 0
            days_left = max(0, TRASH_RETENTION_DAYS - age_days)
            is_expired = age_days >= TRASH_RETENTION_DAYS
            if is_expired:
                expired_count += 1

            if e_key == 'notice':
                title, subtitle = obj.title, obj.category
            elif e_key == 'page':
                title, subtitle = obj.title, f"/page/{obj.slug}"
            elif e_key == 'gallery':
                title, subtitle = obj.title, obj.category
            elif e_key == 'committee_group':
                title, subtitle = obj.name_en, obj.name_bn or ''
            else:
                title, subtitle = obj.name_en, obj.designation_en

            del_by_name = ''
            if getattr(obj, 'deleted_by', None):
                del_by_name = obj.deleted_by.name or obj.deleted_by.username

            trash_items.append({
                'entity_type': e_key,
                'type_label': label,
                'id': obj.id,
                'title': title,
                'subtitle': subtitle,
                'deleted_at': obj.deleted_at,
                'deleted_by_name': del_by_name,
                'days_left': days_left,
                'is_expired': is_expired,
            })

    trash_items.sort(key=lambda x: x['deleted_at'] or datetime.min, reverse=True)
    return render_template('public_site/admin_trash.html', trash_items=trash_items, expired_count=expired_count)


@website_bp.route('/admin/website/trash/<entity_type>/<int:item_id>/restore', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_trash_restore(entity_type, item_id):
    spec = _REVIEW_ENTITY_MAP.get(entity_type)
    if not spec:
        abort(404)
    model, inc_branch, label = spec
    item = get_scoped_or_404(model, item_id, include_branch=inc_branch)
    if item.deleted_at is None:
        flash(f'ℹ️ {label} ইতিমধ্যেই সক্রিয় রয়েছে।', 'info')
        return redirect(url_for('website.admin_trash'))
    age_days = (datetime.utcnow() - item.deleted_at).days
    if age_days >= TRASH_RETENTION_DAYS:
        flash('⚠️ ৩০ দিনের রিটেনশন মেয়াদ শেষ হয়ে যাওয়ায় এটি আর Restore করা যাবে না।', 'danger')
        return redirect(url_for('website.admin_trash'))

    item.deleted_at = None
    item.deleted_by_id = None
    if entity_type == 'committee_group':
        CommitteeMember.query.filter_by(group_id=item.id).filter(CommitteeMember.deleted_at.isnot(None)).update(
            {CommitteeMember.deleted_at: None, CommitteeMember.deleted_by_id: None},
            synchronize_session=False,
        )
    db.session.commit()
    log_activity('TRASH_RESTORED', model.__name__, item.id, f'Restored {label} #{item.id} from 30-day Trash')
    flash(f'✅ {label} সফলভাবে Restore করা হয়েছে!', 'success')
    return redirect(url_for('website.admin_trash'))


@website_bp.route('/admin/website/trash/<entity_type>/<int:item_id>/purge', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_trash_purge(entity_type, item_id):
    spec = _REVIEW_ENTITY_MAP.get(entity_type)
    if not spec:
        abort(404)
    model, inc_branch, label = spec
    item = get_scoped_or_404(model, item_id, include_branch=inc_branch)
    if entity_type == 'committee_group':
        CommitteeMember.query.filter_by(group_id=item.id).delete(synchronize_session=False)
    db.session.delete(item)
    db.session.commit()
    log_activity('TRASH_PURGED', model.__name__, item_id, f'Permanently purged {label} #{item_id}')
    flash(f'🗑️ {label} স্থায়ীভাবে মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('website.admin_trash'))


@website_bp.route('/admin/website/trash/purge-expired', methods=['POST'])
@login_required
@admin_required
@module_required('website_cms')
def admin_trash_purge_expired():
    cutoff = datetime.utcnow() - timedelta(days=TRASH_RETENTION_DAYS)
    purged_total = 0
    for e_key, (model, inc_branch, _label) in _REVIEW_ENTITY_MAP.items():
        expired_rows = (
            scope_model_query(model.query, model, include_branch=inc_branch)
            .filter(model.deleted_at.isnot(None), model.deleted_at <= cutoff)
            .all()
        )
        for obj in expired_rows:
            if e_key == 'committee_group':
                CommitteeMember.query.filter_by(group_id=obj.id).delete(synchronize_session=False)
            db.session.delete(obj)
            purged_total += 1
    db.session.commit()
    log_activity('TRASH_PURGE_EXPIRED', 'WebsiteCMS', 'Trash', f'Purged {purged_total} expired items (>30 days)')
    flash(f'🧹 মেয়াদোত্তীর্ণ {purged_total}টি আইটেম স্থায়ীভাবে মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('website.admin_trash'))


@website_bp.route('/admin/website/admissions')
@login_required
@permission_required('admissions.manage')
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
    admission_fees_by_class = {}
    for fs in scope_model_query(ClassFeeStructure.query, ClassFeeStructure).order_by(ClassFeeStructure.id.asc()).all():
        if fs.admission_fee and fs.admission_fee > 0:
            admission_fees_by_class[fs.class_id] = round(float(fs.admission_fee), 2)
    return render_template(
        'public_site/admin_admissions.html',
        admissions=admissions,
        counts=counts,
        status_filter=status_filter,
        classes=classes,
        admission_fees_by_class=admission_fees_by_class,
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

    # Optional Admission Fee collection + Auto Credit Voucher
    voucher_msg = ''
    raw_adm_fee = (request.form.get('admission_fee_paid') or '').strip()
    try:
        adm_fee_paid = round(float(raw_adm_fee), 2) if raw_adm_fee else 0.0
        if not math.isfinite(adm_fee_paid):
            adm_fee_paid = 0.0
    except (ValueError, TypeError, OverflowError):
        adm_fee_paid = 0.0

    if adm_fee_paid > 0:
        pay_method = (request.form.get('payment_method') or 'Cash').strip()[:30]
        fs = scope_model_query(
            ClassFeeStructure.query.filter_by(class_id=cls.id, session_year=session_yr),
            ClassFeeStructure,
        ).first()
        expected_adm_fee = round(float(fs.admission_fee), 2) if (fs and fs.admission_fee and fs.admission_fee > 0) else adm_fee_paid
        receipt_no = generate_receipt_no(tenant_id=eff_tenant_id, session_year=session_yr)
        fee_payment = FeePayment(
            tenant_id=eff_tenant_id,
            branch_id=eff_branch_id,
            receipt_no=receipt_no,
            student_id=student.id,
            session_year=session_yr,
            fee_type='Admission Fee',
            amount=max(expected_adm_fee, adm_fee_paid),
            discount=0.0,
            paid_amount=adm_fee_paid,
            payment_method=pay_method,
            payment_date=datetime.now().strftime('%Y-%m-%d'),
            remarks=f"Online Admission {adm.tracking_no}",
            collected_by=getattr(current_user, 'name', None) or adm.reviewed_by,
        )
        db.session.add(fee_payment)
        db.session.flush()
        voucher = create_credit_voucher_for_fee(fee_payment, created_by=getattr(current_user, 'name', None) or adm.reviewed_by)
        voucher_msg = f" | Admission Fee ৳{adm_fee_paid:.0f} ({pay_method}) -> Receipt {receipt_no}, Auto-Voucher {voucher.voucher_no}"
    else:
        db.session.commit()

    log_activity(
        'ADMISSION_APPROVED',
        'OnlineAdmission',
        adm.id,
        f"Approved {adm.tracking_no} -> Student {student.student_uid} (Roll {next_roll}){voucher_msg}",
    )
    flash(
        f"Approved {adm.tracking_no}! Student created: {student.name_en} (ID: {student.student_uid}, Roll: {next_roll}){voucher_msg}",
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
