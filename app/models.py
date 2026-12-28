from app import db
from flask_login import UserMixin
from datetime import datetime


def format_roll_2digit(roll_val):
    """ক্লাস রোল সবসময় ২ ডিজিট (যেমন: 01, 02, 10) ফরম্যাটে রূপান্তর করবে।"""
    if roll_val is None:
        return "01"
    s = str(roll_val).strip()
    try:
        n = int(float(s))
        return f"{n:02d}"
    except (ValueError, TypeError):
        return s.zfill(2) if s else "01"


def get_class_code_for_id(class_id):
    """২০২৫ ডাটার নিয়ম অনুযায়ী ক্লাস কোড (Play=10, Nursery=20, One=30 ... Five=70)।"""
    if not class_id:
        return "00"
    cls = ClassLevel.query.get(int(class_id))
    if cls and cls.class_code:
        return str(cls.class_code).strip()
    name_map = {
        'play': '10', 'nursery': '20',
        'one': '30', 'class 1': '30', '1': '30',
        'two': '40', 'class 2': '40', '2': '40',
        'three': '50', 'class 3': '50', '3': '50',
        'four': '60', 'class 4': '60', '4': '60',
        'five': '70', 'class 5': '70', '5': '70',
        'six': '80', 'class 6': '80', '6': '80',
        'seven': '90', 'class 7': '90', '7': '90',
        'eight': '99', 'class 8': '99', '8': '99',
    }
    if cls and cls.name:
        key = cls.name.strip().lower()
        if key in name_map:
            return name_map[key]
    return f"{int(class_id) * 10:02d}"


def _resolve_tenant_id_for_uid(class_id=None, tenant_id=None):
    if tenant_id is not None:
        try:
            return int(tenant_id)
        except (ValueError, TypeError):
            pass
    try:
        from flask import g, has_app_context
        if has_app_context():
            g_tid = getattr(g, 'current_tenant_id', None)
            if g_tid is not None:
                return int(g_tid)
    except Exception:
        pass
    if class_id:
        try:
            cls = ClassLevel.query.get(int(class_id))
            if cls and cls.tenant_id is not None:
                return int(cls.tenant_id)
        except Exception:
            pass
    return None


def generate_student_uid(session_year, class_id, roll_number, exclude_student_id=None, tenant_id=None):
    """
    ২০২৫ ডাটার আদলে অটো-জেনারেটেড ইউনিক স্টুডেন্ট আইডি তৈরি করবে:
    Format: Session (4 digit) + Class Code (2 digit) + Roll (2 digit) -> যেমন: 20251001, 20261001
    Non-default tenants (tenant_id > 1) get prefix `T{tenant_id}-` to prevent global unique collisions.
    """
    yr = str(session_year or datetime.utcnow().year).strip()
    if '.' in yr:
        yr = yr.split('.')[0]
    cc = get_class_code_for_id(class_id)
    rr = format_roll_2digit(roll_number)
    resolved_tid = _resolve_tenant_id_for_uid(class_id=class_id, tenant_id=tenant_id)
    if resolved_tid is not None and resolved_tid > 1:
        base_uid = f"T{resolved_tid}-{yr}{cc}{rr}"
    else:
        base_uid = f"{yr}{cc}{rr}"

    query = Student.query.filter_by(student_uid=base_uid)
    if exclude_student_id:
        query = query.filter(Student.id != exclude_student_id)
    if not query.first():
        return base_uid

    suffix = 1
    while True:
        candidate = f"{base_uid}-{suffix}"
        q2 = Student.query.filter_by(student_uid=candidate)
        if exclude_student_id:
            q2 = q2.filter(Student.id != exclude_student_id)
        if not q2.first():
            return candidate
        suffix += 1


# ০. School Tenant Table (SaaS মাল্টি-স্কুল ও সাবডোমেইন/কাস্টম ডোমেইন)
class SchoolTenant(db.Model):
    __tablename__ = 'school_tenant'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False, index=True)
    custom_domain = db.Column(db.String(150), unique=True, nullable=True, index=True)
    plan = db.Column(db.String(30), default='PRO')
    status = db.Column(db.String(20), default='active')
    max_students = db.Column(db.Integer, nullable=True)
    expires_at = db.Column(db.String(20), nullable=True)
    contact_phone = db.Column(db.String(30), nullable=True)
    enabled_modules = db.Column(db.Text, nullable=True)
    monthly_rate = db.Column(db.Float, nullable=True)
    rate_override = db.Column(db.Boolean, default=False)
    module_rates = db.Column(db.Text, nullable=True)
    storage_quota_mb = db.Column(db.Float, default=500.0, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ০.১ Tenant Subscription Invoice Table (SaaS মাসিক বিলিং ও ইনভয়েস)
class TenantInvoice(db.Model):
    __tablename__ = 'tenant_invoice'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=False, index=True)
    invoice_no = db.Column(db.String(40), unique=True, nullable=False, index=True)
    billing_month = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM
    plan = db.Column(db.String(30), default='PRO')
    amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), default='unpaid', index=True)  # unpaid | paid | cancelled
    due_date = db.Column(db.String(20), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    payment_method = db.Column(db.String(40), nullable=True)
    payment_ref = db.Column(db.String(100), nullable=True)
    submitted_method = db.Column(db.String(40), nullable=True)
    submitted_sender_phone = db.Column(db.String(30), nullable=True)
    submitted_trx_id = db.Column(db.String(100), nullable=True)
    payment_submitted_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    tenant = db.relationship('SchoolTenant', foreign_keys=[tenant_id], backref=db.backref('invoices', lazy=True))


# ০.২ Platform Global Governance Settings (Master DB Only — Footer, Copyright, White-Label, Maintenance, Announcement)
class PlatformSetting(db.Model):
    __tablename__ = 'platform_setting'
    id = db.Column(db.Integer, primary_key=True)
    # Global Footer & Copyright
    copyright_year_mode = db.Column(db.String(20), default='auto')           # 'auto' | 'manual'
    copyright_year_text = db.Column(db.String(30), nullable=True)            # e.g. '2026', '2025–2027'
    footer_copyright_text = db.Column(db.String(250), nullable=True)         # Optional custom EN text
    footer_copyright_text_bn = db.Column(db.String(250), nullable=True)      # Optional custom BN text
    show_powered_by = db.Column(db.Boolean, default=True)
    powered_by_name = db.Column(db.String(100), default='SB EduSuite')
    powered_by_url = db.Column(db.String(255), nullable=True)
    show_platform_link = db.Column(db.Boolean, default=True)
    show_developer_credit = db.Column(db.Boolean, default=True)
    developer_name = db.Column(db.String(100), default='Siam Billah')
    developer_url = db.Column(db.String(255), default='https://github.com/siambillah')
    # Global Maintenance Mode
    maintenance_enabled = db.Column(db.Boolean, default=False)
    maintenance_title = db.Column(db.String(160), nullable=True)
    maintenance_title_bn = db.Column(db.String(160), nullable=True)
    maintenance_message = db.Column(db.Text, nullable=True)
    maintenance_message_bn = db.Column(db.Text, nullable=True)
    maintenance_eta = db.Column(db.String(80), nullable=True)
    # Global Announcement Banner (Dashboard Top Banner)
    announcement_enabled = db.Column(db.Boolean, default=False)
    announcement_level = db.Column(db.String(20), default='info')            # 'info' | 'warning' | 'danger' | 'success'
    announcement_text = db.Column(db.String(300), nullable=True)
    announcement_text_bn = db.Column(db.String(300), nullable=True)
    announcement_link_url = db.Column(db.String(255), nullable=True)
    announcement_link_label = db.Column(db.String(80), nullable=True)
    # Phase 6: Storage Quota & Offsite Backup Alert Thresholds
    storage_warn_pct = db.Column(db.Integer, default=80)
    backup_alert_days = db.Column(db.Integer, default=7)
    # Zero-Cost Voice Call & Push Notification (Global VAPID + FCM + Companion APK)
    vapid_public_key = db.Column(db.Text, nullable=True)
    vapid_private_key_pem = db.Column(db.Text, nullable=True)
    vapid_subject = db.Column(db.String(160), default='mailto:admin@sbedusuite.local')
    fcm_project_id = db.Column(db.String(120), nullable=True)
    android_apk_url = db.Column(db.String(300), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ১. Branch Table (শাখার তথ্য)
class Branch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    code = db.Column(db.String(20), nullable=True)
    address = db.Column(db.String(250), nullable=True)
    phone = db.Column(db.String(30), nullable=True)
    is_main = db.Column(db.Boolean, default=True)
    is_active = db.Column(db.Boolean, default=True)
    enabled_modules = db.Column(db.Text, nullable=True)  # JSON list; NULL = inherit tenant modules
    feature_flags = db.Column(db.Text, nullable=True)    # JSON dict of per-branch rollout flags

    classes = db.relationship('ClassLevel', backref='branch', lazy=True, cascade="all, delete")


# ২. Class Table (শ্রেণির তথ্য)
class ClassLevel(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    name = db.Column(db.String(50), nullable=False)
    class_code = db.Column(db.String(10), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)

    sections = db.relationship('Section', backref='class_level', lazy=True, cascade="all, delete")
    subjects = db.relationship('Subject', backref='class_level', lazy=True, cascade="all, delete")


# ৩. Section Table (সেকশনের তথ্য)
class Section(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)

    students = db.relationship('Student', backref='section', lazy=True, cascade="all, delete")


# ৪. Subject Table (বিষয়ের তথ্য)
class Subject(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)

    has_monthly_exam = db.Column(db.Boolean, default=True)
    monthly_full_marks = db.Column(db.Integer, default=30, nullable=True)
    full_marks = db.Column(db.Integer, default=100)

    marks = db.relationship('Mark', backref='subject', lazy=True, cascade="all, delete")

    @property
    def effective_monthly_marks(self):
        if not self.has_monthly_exam:
            return 0
        fm = int(self.full_marks or 100)
        mfm = int(self.monthly_full_marks if self.monthly_full_marks is not None else 30)
        if mfm < 1:
            mfm = min(30, max(1, fm - 1)) if fm > 1 else 1
        if fm > 1 and mfm >= fm:
            mfm = fm - 1
        elif mfm > fm:
            mfm = fm
        return mfm

    @property
    def effective_semester_marks(self):
        fm = int(self.full_marks or 100)
        if not self.has_monthly_exam:
            return fm
        rem = fm - self.effective_monthly_marks
        return rem if rem > 0 else 0


# ৫. Student Table (শিক্ষার্থীর তথ্য)
class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_uid = db.Column(db.String(30), unique=True, nullable=True)
    session_year = db.Column(db.String(10), default='2026')
    name_en = db.Column(db.String(100), nullable=False)
    name_bn = db.Column(db.String(100))
    roll_number = db.Column(db.String(20), nullable=False)

    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=True)
    class_info = db.relationship('ClassLevel', foreign_keys=[class_id], backref='all_students')
    section_id = db.Column(db.Integer, db.ForeignKey('section.id'), nullable=True)

    photo = db.Column(db.String(255), default='default.png')
    previous_class = db.Column(db.String(150), nullable=True)
    dob = db.Column(db.String(20), nullable=True)
    gender = db.Column(db.String(10), nullable=True)
    religion = db.Column(db.String(50), nullable=True)
    blood_group = db.Column(db.String(5), nullable=True)

    father_name = db.Column(db.String(100), nullable=True)
    mother_name = db.Column(db.String(100), nullable=True)
    guardian_name = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    guardian_phone = db.Column(db.String(20), nullable=True)
    address = db.Column(db.Text, nullable=True)

    status = db.Column(db.String(20), default='Active')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    marks = db.relationship('Mark', backref='student', lazy=True, cascade="all, delete")


# ৬. Exam Table (পরীক্ষার তথ্য)
class Exam(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    year = db.Column(db.String(10), nullable=False)
    term_weight = db.Column(db.Integer, default=25)

    marks = db.relationship('Mark', backref='exam', lazy=True, cascade="all, delete")


# ৭. Marks Table (মার্কস স্টোর করার টেবিল)
class Mark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    subject_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=False)
    exam_id = db.Column(db.Integer, db.ForeignKey('exam.id'), nullable=False)

    monthly_mark = db.Column(db.Float, default=0.0)
    semester_mark = db.Column(db.Float, default=0.0)
    is_absent = db.Column(db.Boolean, default=False)


DEFAULT_ADMIT_RULES = (
    "১। পরীক্ষার্থীদের পরীক্ষা শুরুর অন্তত ১৫ মিনিট পূর্বে আসন গ্রহণ করতে হবে।\n"
    "২। প্রবেশপত্র (Admit Card) ব্যতীত পরীক্ষার হলে প্রবেশ করা যাবে না।\n"
    "৩। পরীক্ষার হলে মোবাইল ফোন বা কোনো ইলেকট্রনিক ডিভাইস বহন সম্পূর্ণ নিষিদ্ধ।"
)


# ৮. System Settings
class SystemSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    school_name = db.Column(db.String(150), default="Your School Name Here")
    school_name_bn = db.Column(db.String(180), nullable=True)
    school_address = db.Column(db.String(250), default="123 School Road, City Name, Bangladesh")
    school_address_bn = db.Column(db.String(300), nullable=True)
    pass_marks_percentage = db.Column(db.Float, default=33.0)
    enable_google_sync = db.Column(db.Boolean, default=False)
    school_logo = db.Column(db.String(255), nullable=True)
    principal_signature = db.Column(db.String(255), nullable=True)
    class_teacher_signature = db.Column(db.String(255), nullable=True)
    marksheet_department = db.Column(db.String(120), nullable=True)
    marksheet_publish_date = db.Column(db.String(40), nullable=True)
    marksheet_template = db.Column(db.String(30), default='classic')      # 'classic', 'modern', 'royal', 'madrasa_pad'
    marksheet_accent_color = db.Column(db.String(20), default='#1e3a8a')
    marksheet_language = db.Column(db.String(10), default='auto')         # 'auto', 'en', 'bn'
    # Phase 1 & Phase 3 Settings
    active_session = db.Column(db.String(10), default='2026')
    id_card_color = db.Column(db.String(20), default='#0d3b66')
    id_card_orientation = db.Column(db.String(20), default='portrait')  # 'portrait' or 'landscape'
    id_card_language = db.Column(db.String(10), default='en')           # 'en' or 'bn'
    id_card_template = db.Column(db.String(30), default='classic')      # 'classic', 'wave', 'royal', 'minimal'
    id_card_custom_label_1 = db.Column(db.String(40), nullable=True)
    id_card_custom_value_1 = db.Column(db.String(80), nullable=True)
    id_card_custom_label_2 = db.Column(db.String(40), nullable=True)
    id_card_custom_value_2 = db.Column(db.String(80), nullable=True)
    admit_rules = db.Column(db.Text, default=DEFAULT_ADMIT_RULES)
    show_watermark = db.Column(db.Boolean, default=True)
    results_published = db.Column(db.Boolean, default=True)
    # Commercial Licensing, Trial & Setup Wizard
    setup_completed = db.Column(db.Boolean, default=True)
    license_key = db.Column(db.Text, nullable=True)
    trial_started_at = db.Column(db.String(30), nullable=True)
    is_demo_mode = db.Column(db.Boolean, default=False)
    # Language, Public Website, Payment & SMS Gateway Settings
    language = db.Column(db.String(10), default='en')
    phone = db.Column(db.String(30), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    website_tagline = db.Column(db.String(200), nullable=True)
    principal_name = db.Column(db.String(100), nullable=True)
    principal_message = db.Column(db.Text, nullable=True)
    bkash_number = db.Column(db.String(30), nullable=True)
    nagad_number = db.Column(db.String(30), nullable=True)
    rocket_number = db.Column(db.String(30), nullable=True)
    payment_instructions = db.Column(db.Text, nullable=True)
    sslc_store_id = db.Column(db.String(100), nullable=True)
    sslc_store_pass = db.Column(db.String(150), nullable=True)
    sslc_is_sandbox = db.Column(db.Boolean, default=True)
    sms_gateway_url = db.Column(db.String(300), nullable=True)
    sms_api_key = db.Column(db.String(150), nullable=True)
    # Minimalist UI Theme, Typography & Custom Letterhead/Pad Settings
    institution_type = db.Column(db.String(30), default='school')             # school, qawmi, alia
    ui_theme_preset = db.Column(db.String(30), default='slate_blue')          # slate_blue, madrasa_emerald, warm_indigo, minimal_charcoal
    bangla_font_choice = db.Column(db.String(120), default='custom:Bornomala-Regular.ttf')   # custom:Bornomala-Regular.ttf, hind_siliguri, tiro_bangla, noto_sans_bengali, custom:<filename>
    letterhead_image = db.Column(db.String(255), nullable=True)
    letterhead_mode = db.Column(db.String(20), default='header_only')         # header_only, full_page_bg
    letterhead_top_margin_mm = db.Column(db.Integer, default=38)
    # Website CMS Dynamic Customization (Header/Footer Nav, Principal Photo, Hero Slider, Academic Programs)
    principal_photo = db.Column(db.String(255), nullable=True)
    public_header_menu = db.Column(db.Text, nullable=True)                    # JSON list of header nav items
    public_footer_menu = db.Column(db.Text, nullable=True)                    # JSON list of footer nav items
    hero_slides_json = db.Column(db.Text, nullable=True)                      # JSON list of hero slides
    academic_programs_json = db.Column(db.Text, nullable=True)                # JSON list of academic programs/shifts
    office_hours_en = db.Column(db.String(180), nullable=True)
    office_hours_bn = db.Column(db.String(180), nullable=True)
    id_card_font_choice = db.Column(db.String(120), nullable=True)            # Custom font for Student ID cards
    # Institution / Madrasa Profile Metadata
    eiin_number = db.Column(db.String(40), nullable=True)
    established_year = db.Column(db.String(20), nullable=True)
    board_affiliation = db.Column(db.String(150), nullable=True)
    institution_history_bn = db.Column(db.Text, nullable=True)
    institution_history_en = db.Column(db.Text, nullable=True)
    # Custom SEO & Search Engine Indexing
    seo_meta_title = db.Column(db.String(160), nullable=True)
    seo_meta_description = db.Column(db.String(320), nullable=True)
    seo_meta_keywords = db.Column(db.String(500), nullable=True)
    seo_og_image = db.Column(db.String(255), nullable=True)
    seo_google_verification = db.Column(db.String(150), nullable=True)
    seo_allow_indexing = db.Column(db.Boolean, default=True)
    # SMTP Outbound Email Configuration (Password Reset & Notifications)
    smtp_enabled = db.Column(db.Boolean, default=False)
    smtp_host = db.Column(db.String(150), nullable=True)
    smtp_port = db.Column(db.Integer, default=587)
    smtp_security = db.Column(db.String(15), default='tls')                   # tls, ssl, none
    smtp_username = db.Column(db.String(150), nullable=True)
    smtp_password = db.Column(db.String(255), nullable=True)
    smtp_from_email = db.Column(db.String(150), nullable=True)
    smtp_from_name = db.Column(db.String(120), nullable=True)
    # Phase 5: Per-Tenant Footer/White-Label Overrides, Maintenance & Technical Delegation
    footer_override_enabled = db.Column(db.Boolean, default=False)
    copyright_year_mode = db.Column(db.String(20), nullable=True)             # None/'inherit' | 'auto' | 'manual'
    copyright_year_text = db.Column(db.String(30), nullable=True)
    footer_custom_text = db.Column(db.String(250), nullable=True)
    footer_custom_text_bn = db.Column(db.String(250), nullable=True)
    hide_powered_by = db.Column(db.Boolean, default=False)
    hide_platform_link = db.Column(db.Boolean, default=False)
    hide_developer_credit = db.Column(db.Boolean, default=False)
    maintenance_enabled = db.Column(db.Boolean, default=False)
    maintenance_message = db.Column(db.Text, nullable=True)
    maintenance_message_bn = db.Column(db.Text, nullable=True)
    # SuperAdmin Technical Delegation Toggles (default locked for institution Admin)
    allow_admin_technical_seo = db.Column(db.Boolean, default=False)
    allow_admin_integrations = db.Column(db.Boolean, default=False)
    allow_admin_nav_json = db.Column(db.Boolean, default=False)
    allow_admin_backup_restore = db.Column(db.Boolean, default=False)
    # Phase 6: Scheduled Admission Banner
    admission_banner_enabled = db.Column(db.Boolean, default=False)
    admission_banner_title = db.Column(db.String(160), nullable=True)
    admission_banner_title_bn = db.Column(db.String(160), nullable=True)
    admission_banner_publish_at = db.Column(db.String(20), nullable=True)
    admission_banner_expires_at = db.Column(db.String(20), nullable=True)
    # Zero-Cost Voice Call & Push Alerts
    enable_voice_push = db.Column(db.Boolean, default=True)
    auto_push_on_attendance_present = db.Column(db.Boolean, default=False)
    auto_push_on_attendance_absent = db.Column(db.Boolean, default=True)
    voice_push_sender_name_bn = db.Column(db.String(150), nullable=True)


# ৯. User Table (অ্যাডমিন বা ইউজার লগইন এর জন্য)
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), default='admin')
    preferred_lang = db.Column(db.String(10), default='en')
    phone = db.Column(db.String(30), nullable=True)
    email = db.Column(db.String(120), nullable=True, index=True)
    password_changed_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    permission_overrides = db.Column(db.Text, nullable=True)  # JSON: {"grant": [...], "revoke": [...]}
    totp_secret = db.Column(db.String(64), nullable=True)
    totp_enabled = db.Column(db.Boolean, default=False, nullable=False)

    assigned_subjects = db.relationship('TeacherSubject', backref='teacher', lazy=True, cascade="all, delete")

    def __init__(self, **kwargs):
        kwargs.setdefault('is_active', True)
        kwargs.setdefault('must_change_password', False)
        kwargs.setdefault('totp_enabled', False)
        super().__init__(**kwargs)


# ৯.১ Active User Sessions (Phase 7.5 Security Session Manager)
class UserSession(db.Model):
    __tablename__ = 'user_session'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    session_token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    ip_address = db.Column(db.String(60), nullable=True)
    user_agent = db.Column(db.String(220), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow)
    revoked_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship('User', foreign_keys=[user_id])


# ১০. Teacher Subject Assignment Table (শিক্ষকদের বিষয়ভিত্তিক পারমিশন)
class TeacherSubject(db.Model):
    __tablename__ = 'teacher_subject'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)
    subject_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=False)

    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    subject_info = db.relationship('Subject', foreign_keys=[subject_id])


# ১১. Attendance Table (দৈনিক হাজিরা)
class Attendance(db.Model):
    __tablename__ = 'attendance'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)
    section_id = db.Column(db.Integer, db.ForeignKey('section.id'), nullable=True)
    date = db.Column(db.String(15), nullable=False, index=True)  # YYYY-MM-DD
    status = db.Column(db.String(15), default='Present')         # Present, Absent, Late
    remarks = db.Column(db.String(150), nullable=True)
    recorded_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('student_id', 'date', name='uq_attendance_student_date'),
    )

    student = db.relationship('Student', backref=db.backref('attendances', lazy=True, cascade="all, delete"))
    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])


# ১২. Audit Log Table (অ্যাক্টিভিটি লগ)
class AuditLog(db.Model):
    __tablename__ = 'audit_log'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    username = db.Column(db.String(80), nullable=True)
    action = db.Column(db.String(100), nullable=False, index=True)
    entity_type = db.Column(db.String(50), nullable=True)
    entity_id = db.Column(db.String(50), nullable=True)
    details = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(60), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


# ১৩. Fee Payment Table (ফি কালেকশন ও রসিদ)
class FeePayment(db.Model):
    __tablename__ = 'fee_payment'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    receipt_no = db.Column(db.String(35), unique=True, nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    session_year = db.Column(db.String(10), default='2026')
    fee_type = db.Column(db.String(60), nullable=False)          # Monthly Tuition, Admission Fee, Exam Fee, etc.
    month_name = db.Column(db.String(25), nullable=True)
    amount = db.Column(db.Float, default=0.0)
    discount = db.Column(db.Float, default=0.0)
    paid_amount = db.Column(db.Float, default=0.0)
    payment_method = db.Column(db.String(30), default='Cash')    # Cash, bKash, Nagad, Bank
    payment_date = db.Column(db.String(15), nullable=False)      # YYYY-MM-DD
    remarks = db.Column(db.String(200), nullable=True)
    collected_by = db.Column(db.String(80), nullable=True)
    voucher_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', backref=db.backref('fee_payments', lazy=True, cascade="all, delete"))


# ==========================================
# ১৪. Website & Online Admission Models
# ==========================================
class WebsiteNotice(db.Model):
    __tablename__ = 'website_notice'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    title_bn = db.Column(db.String(200), nullable=True)
    category = db.Column(db.String(40), default='General')
    content = db.Column(db.Text, nullable=True)
    attachment = db.Column(db.String(255), nullable=True)
    is_pinned = db.Column(db.Boolean, default=False)
    is_published = db.Column(db.Boolean, default=True)
    show_as_popup = db.Column(db.Boolean, default=False)
    popup_expires_at = db.Column(db.String(20), nullable=True)
    published_at = db.Column(db.String(20), nullable=True)
    publish_at = db.Column(db.String(20), nullable=True)
    expires_at = db.Column(db.String(20), nullable=True)
    meta_title = db.Column(db.String(160), nullable=True)
    meta_description = db.Column(db.String(320), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_status = db.Column(db.String(20), default='published', index=True)  # draft | pending_review | published | rejected
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_note = db.Column(db.String(300), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    creator = db.relationship('User', foreign_keys=[created_by_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])
    deleted_by = db.relationship('User', foreign_keys=[deleted_by_id])


class WebsiteGallery(db.Model):
    __tablename__ = 'website_gallery'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    title = db.Column(db.String(150), nullable=False)
    category = db.Column(db.String(50), default='Campus')
    image_path = db.Column(db.String(255), nullable=False)
    caption = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, default=0)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_status = db.Column(db.String(20), default='published', index=True)  # draft | pending_review | published | rejected
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_note = db.Column(db.String(300), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    creator = db.relationship('User', foreign_keys=[created_by_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])
    deleted_by = db.relationship('User', foreign_keys=[deleted_by_id])


class OnlineAdmission(db.Model):
    __tablename__ = 'online_admission'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    tracking_no = db.Column(db.String(35), unique=True, nullable=False, index=True)
    session_year = db.Column(db.String(10), default='2026')
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=True)
    applicant_name = db.Column(db.String(100), nullable=False)
    applicant_name_bn = db.Column(db.String(100), nullable=True)
    dob = db.Column(db.String(20), nullable=True)
    gender = db.Column(db.String(15), nullable=True)
    religion = db.Column(db.String(50), nullable=True)
    blood_group = db.Column(db.String(10), nullable=True)
    father_name = db.Column(db.String(100), nullable=True)
    mother_name = db.Column(db.String(100), nullable=True)
    guardian_name = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(20), nullable=False)
    guardian_phone = db.Column(db.String(20), nullable=True)
    address = db.Column(db.Text, nullable=True)
    previous_school = db.Column(db.String(150), nullable=True)
    photo = db.Column(db.String(255), nullable=True)
    document_file = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), default='Pending', index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True)
    remarks = db.Column(db.String(250), nullable=True)
    reviewed_by = db.Column(db.String(80), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    student = db.relationship('Student', foreign_keys=[student_id])


class WebsitePage(db.Model):
    __tablename__ = 'website_page'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    slug = db.Column(db.String(60), nullable=False, index=True)
    title = db.Column(db.String(150), nullable=False)
    title_bn = db.Column(db.String(150), nullable=True)
    content = db.Column(db.Text, nullable=True)
    image_path = db.Column(db.String(255), nullable=True)
    meta_title = db.Column(db.String(160), nullable=True)
    meta_description = db.Column(db.String(320), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_status = db.Column(db.String(20), default='published', index=True)  # draft | pending_review | published | rejected
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_note = db.Column(db.String(300), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    creator = db.relationship('User', foreign_keys=[created_by_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])
    deleted_by = db.relationship('User', foreign_keys=[deleted_by_id])

    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'slug', name='uq_website_page_tenant_slug'),
    )


class CommitteeGroup(db.Model):
    __tablename__ = 'committee_group'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name_en = db.Column(db.String(150), nullable=False)
    name_bn = db.Column(db.String(150), nullable=True)
    slug = db.Column(db.String(80), nullable=True, index=True)
    description_en = db.Column(db.Text, nullable=True)
    description_bn = db.Column(db.Text, nullable=True)
    term_period = db.Column(db.String(60), nullable=True)
    sort_order = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_status = db.Column(db.String(20), default='published', index=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_note = db.Column(db.String(300), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    creator = db.relationship('User', foreign_keys=[created_by_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])
    deleted_by = db.relationship('User', foreign_keys=[deleted_by_id])

    members = db.relationship(
        'CommitteeMember',
        backref='group',
        lazy=True,
        cascade='all, delete-orphan',
        order_by='CommitteeMember.sort_order.asc(), CommitteeMember.id.asc()',
    )


class CommitteeMember(db.Model):
    __tablename__ = 'committee_member'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    group_id = db.Column(db.Integer, db.ForeignKey('committee_group.id'), nullable=False, index=True)
    name_en = db.Column(db.String(120), nullable=False)
    name_bn = db.Column(db.String(120), nullable=True)
    designation_en = db.Column(db.String(120), nullable=False)
    designation_bn = db.Column(db.String(120), nullable=True)
    photo_path = db.Column(db.String(255), nullable=True)
    bio_en = db.Column(db.Text, nullable=True)
    bio_bn = db.Column(db.Text, nullable=True)
    phone = db.Column(db.String(30), nullable=True)
    term_period = db.Column(db.String(60), nullable=True)
    sort_order = db.Column(db.Integer, default=0)
    show_on_home = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_status = db.Column(db.String(20), default='published', index=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    review_note = db.Column(db.String(300), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    creator = db.relationship('User', foreign_keys=[created_by_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])
    deleted_by = db.relationship('User', foreign_keys=[deleted_by_id])


class PasswordResetRequest(db.Model):
    __tablename__ = 'password_reset_request'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    requested_identifier = db.Column(db.String(150), nullable=True)
    source = db.Column(db.String(30), default='portal')          # portal, forgot_fallback, forgot_manual
    reason = db.Column(db.String(300), nullable=True)
    status = db.Column(db.String(20), default='pending', nullable=False, index=True)  # pending, approved, rejected, completed
    admin_note = db.Column(db.String(300), nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    reviewed_by = db.Column(db.String(80), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    request_ip = db.Column(db.String(60), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    user = db.relationship('User', foreign_keys=[user_id])
    reviewer = db.relationship('User', foreign_keys=[reviewed_by_id])


class PasswordResetToken(db.Model):
    __tablename__ = 'password_reset_token'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    sent_to_email = db.Column(db.String(150), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)
    invalidated_at = db.Column(db.DateTime, nullable=True)
    request_ip = db.Column(db.String(60), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', foreign_keys=[user_id])


# ==========================================
# ১৫. HR, Staff Attendance & Biometric Models
# ==========================================
class StaffProfile(db.Model):
    __tablename__ = 'staff_profile'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    staff_code = db.Column(db.String(30), unique=True, nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    name_bn = db.Column(db.String(100), nullable=True)
    designation = db.Column(db.String(80), nullable=True)
    department = db.Column(db.String(60), default='Teaching')
    phone = db.Column(db.String(25), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    biometric_user_id = db.Column(db.String(40), nullable=True, index=True)
    basic_salary = db.Column(db.Float, default=0.0)
    house_allowance = db.Column(db.Float, default=0.0)
    medical_allowance = db.Column(db.Float, default=0.0)
    shift_start = db.Column(db.String(10), default='08:00')
    shift_end = db.Column(db.String(10), default='14:00')
    late_grace_minutes = db.Column(db.Integer, default=15)
    joining_date = db.Column(db.String(20), nullable=True)
    photo_path = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', foreign_keys=[user_id])


class BiometricDevice(db.Model):
    __tablename__ = 'biometric_device'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    serial_number = db.Column(db.String(80), unique=True, nullable=False, index=True)
    device_type = db.Column(db.String(40), default='ZKTeco')
    api_key = db.Column(db.String(80), nullable=True)
    ip_address = db.Column(db.String(60), nullable=True)
    last_sync_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class StaffAttendance(db.Model):
    __tablename__ = 'staff_attendance'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    staff_id = db.Column(db.Integer, db.ForeignKey('staff_profile.id'), nullable=False)
    date = db.Column(db.String(15), nullable=False, index=True)
    in_time = db.Column(db.String(15), nullable=True)
    out_time = db.Column(db.String(15), nullable=True)
    late_minutes = db.Column(db.Integer, default=0)
    status = db.Column(db.String(20), default='Present')
    source = db.Column(db.String(20), default='manual')
    device_sn = db.Column(db.String(80), nullable=True)
    latitude = db.Column(db.String(30), nullable=True)
    longitude = db.Column(db.String(30), nullable=True)
    remarks = db.Column(db.String(150), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('staff_id', 'date', name='uq_staff_att_staff_date'),
    )

    staff = db.relationship(
        'StaffProfile',
        foreign_keys=[staff_id],
        backref=db.backref('attendances', lazy=True, cascade="all, delete")
    )


class StaffLeave(db.Model):
    __tablename__ = 'staff_leave'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    staff_id = db.Column(db.Integer, db.ForeignKey('staff_profile.id'), nullable=False)
    leave_type = db.Column(db.String(30), default='Casual')
    start_date = db.Column(db.String(15), nullable=False)
    end_date = db.Column(db.String(15), nullable=False)
    total_days = db.Column(db.Integer, default=1)
    reason = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default='Pending')
    approved_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    staff = db.relationship(
        'StaffProfile',
        foreign_keys=[staff_id],
        backref=db.backref('leaves', lazy=True, cascade="all, delete")
    )


class SalaryPayment(db.Model):
    __tablename__ = 'salary_payment'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    staff_id = db.Column(db.Integer, db.ForeignKey('staff_profile.id'), nullable=False)
    salary_month = db.Column(db.String(10), nullable=False, index=True)
    basic_salary = db.Column(db.Float, default=0.0)
    allowances = db.Column(db.Float, default=0.0)
    deductions = db.Column(db.Float, default=0.0)
    net_paid = db.Column(db.Float, default=0.0)
    present_days = db.Column(db.Integer, default=0)
    late_days = db.Column(db.Integer, default=0)
    absent_days = db.Column(db.Integer, default=0)
    leave_days = db.Column(db.Integer, default=0)
    payment_method = db.Column(db.String(30), default='Cash')
    payment_date = db.Column(db.String(15), nullable=False)
    voucher_id = db.Column(db.Integer, nullable=True)
    paid_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('staff_id', 'salary_month', name='uq_salary_staff_month'),
    )

    staff = db.relationship(
        'StaffProfile',
        foreign_keys=[staff_id],
        backref=db.backref('salary_payments', lazy=True, cascade="all, delete")
    )


# ==========================================
# ১৬. Accounting & Vouchers Models
# ==========================================
class AccountHead(db.Model):
    __tablename__ = 'account_head'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    name_bn = db.Column(db.String(100), nullable=True)
    type = db.Column(db.String(20), nullable=False)  # 'income' | 'expense'
    code = db.Column(db.String(20), nullable=True)
    is_system = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)


class Voucher(db.Model):
    __tablename__ = 'voucher'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    voucher_no = db.Column(db.String(35), unique=True, nullable=False, index=True)
    voucher_type = db.Column(db.String(15), nullable=False)  # 'credit' | 'debit'
    head_id = db.Column(db.Integer, db.ForeignKey('account_head.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(30), default='Cash')
    party_name = db.Column(db.String(120), nullable=True)
    description = db.Column(db.Text, nullable=True)
    date = db.Column(db.String(15), nullable=False, index=True)
    ref_type = db.Column(db.String(30), default='Manual')
    ref_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), default='Approved')
    created_by = db.Column(db.String(80), nullable=True)
    approved_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    head = db.relationship('AccountHead', foreign_keys=[head_id], backref=db.backref('vouchers', lazy=True))


# ==========================================
# ১৭. Online & Manual Payment Models
# ==========================================
class PaymentTransaction(db.Model):
    __tablename__ = 'payment_transaction'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    tran_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    val_id = db.Column(db.String(80), nullable=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True)
    admission_id = db.Column(db.Integer, db.ForeignKey('online_admission.id'), nullable=True)
    gateway = db.Column(db.String(30), nullable=False)
    purpose = db.Column(db.String(30), default='fee')
    fee_type = db.Column(db.String(60), default='Monthly Tuition')
    month_name = db.Column(db.String(25), nullable=True)
    amount = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='PENDING', index=True)
    manual_sender_phone = db.Column(db.String(30), nullable=True)
    manual_trx_id = db.Column(db.String(80), nullable=True)
    screenshot_path = db.Column(db.String(255), nullable=True)
    payer_name = db.Column(db.String(100), nullable=True)
    payer_phone = db.Column(db.String(30), nullable=True)
    fee_payment_id = db.Column(db.Integer, db.ForeignKey('fee_payment.id'), nullable=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey('voucher.id'), nullable=True)
    raw_response = db.Column(db.Text, nullable=True)
    verified_by = db.Column(db.String(80), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])
    admission = db.relationship('OnlineAdmission', foreign_keys=[admission_id])
    fee_payment = db.relationship('FeePayment', foreign_keys=[fee_payment_id])
    voucher = db.relationship('Voucher', foreign_keys=[voucher_id])


# ==========================================
# ১৮. Routines, Homework & Notification Models
# ==========================================
class ClassRoutine(db.Model):
    __tablename__ = 'class_routine'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)
    section_id = db.Column(db.Integer, db.ForeignKey('section.id'), nullable=True)
    day_of_week = db.Column(db.String(15), nullable=False)
    period_no = db.Column(db.Integer, default=1)
    start_time = db.Column(db.String(15), nullable=True)
    end_time = db.Column(db.String(15), nullable=True)
    subject_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=True)
    subject_name = db.Column(db.String(100), nullable=True)
    teacher_name = db.Column(db.String(100), nullable=True)
    room_no = db.Column(db.String(30), nullable=True)

    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    section = db.relationship('Section', foreign_keys=[section_id])
    subject = db.relationship('Subject', foreign_keys=[subject_id])


class ExamRoutine(db.Model):
    __tablename__ = 'exam_routine'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey('exam.id'), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)
    subject_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=True)
    subject_name = db.Column(db.String(100), nullable=True)
    exam_date = db.Column(db.String(20), nullable=False)
    start_time = db.Column(db.String(15), nullable=True)
    end_time = db.Column(db.String(15), nullable=True)
    room_no = db.Column(db.String(30), nullable=True)

    exam = db.relationship('Exam', foreign_keys=[exam_id])
    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    subject = db.relationship('Subject', foreign_keys=[subject_id])


class Homework(db.Model):
    __tablename__ = 'homework'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False)
    section_id = db.Column(db.Integer, db.ForeignKey('section.id'), nullable=True)
    subject_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    due_date = db.Column(db.String(20), nullable=True)
    attachment = db.Column(db.String(255), nullable=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    teacher_name = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    section = db.relationship('Section', foreign_keys=[section_id])
    subject = db.relationship('Subject', foreign_keys=[subject_id])
    teacher = db.relationship('User', foreign_keys=[teacher_id])


class NotificationLog(db.Model):
    __tablename__ = 'notification_log'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    channel = db.Column(db.String(20), default='sms')
    recipient = db.Column(db.String(40), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='logged')
    provider_response = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ParentDeviceToken(db.Model):
    """অভিভাবকের ব্রাউজার (Web Push VAPID) অথবা Android Parent App (FCM) ডিভাইস টোকেন।"""
    __tablename__ = 'parent_device_token'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True, index=True)
    guardian_phone = db.Column(db.String(30), nullable=True, index=True)
    platform = db.Column(db.String(20), nullable=False, default='web_push')  # 'web_push' | 'android_fcm'
    token_or_endpoint = db.Column(db.Text, nullable=False)
    p256dh = db.Column(db.String(200), nullable=True)
    auth_key = db.Column(db.String(100), nullable=True)
    device_label = db.Column(db.String(120), nullable=True)
    api_token_hash = db.Column(db.String(128), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    fail_count = db.Column(db.Integer, default=0, nullable=False)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])


class VoiceAlertLog(db.Model):
    """জিরো-কস্ট ভয়েস কল ও পুশ অ্যালার্ট ডেলিভারি ও কল-রিসিভ লগ।"""
    __tablename__ = 'voice_alert_log'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True, index=True)
    guardian_phone = db.Column(db.String(30), nullable=True)
    event_type = db.Column(db.String(30), nullable=False, default='custom')
    event_dedup_key = db.Column(db.String(120), nullable=True, index=True)
    title_bn = db.Column(db.String(200), nullable=False)
    voice_text_bn = db.Column(db.Text, nullable=False)
    audio_clip_path = db.Column(db.String(255), nullable=True)
    channel_summary = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='queued')  # queued|sent|answered|missed|failed|no_device
    provider_response = db.Column(db.Text, nullable=True)
    answered_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])


def get_student_attendance_summary(student_id, session_year=None):
    """শিক্ষার্থীর মোট উপস্থিতি, অনুপস্থিতি, লেট এবং উপস্থিতির শতকরা হার রিটার্ন করে।"""
    q = Attendance.query.filter_by(student_id=student_id)
    if session_year:
        yr_str = str(session_year).strip()
        if yr_str:
            q = q.filter(Attendance.date.like(f"{yr_str}-%"))
    records = q.all()
    total_days = len(records)
    if total_days == 0:
        return {'total_days': 0, 'present': 0, 'late': 0, 'absent': 0, 'effective_present': 0, 'percentage': None}
    present = sum(1 for r in records if r.status == 'Present')
    late = sum(1 for r in records if r.status == 'Late')
    absent = sum(1 for r in records if r.status == 'Absent')
    effective_present = present + late
    pct = round((effective_present / total_days) * 100.0, 1)
    return {
        'total_days': total_days,
        'present': present,
        'late': late,
        'absent': absent,
        'effective_present': effective_present,
        'percentage': pct,
    }


def get_bulk_attendance_summaries(student_ids, session_year=None):
    """একক কুয়েরিতে একাধিক শিক্ষার্থীর উপস্থিতির সামারি রিটার্ন করে (N+1 এড়াতে)।"""
    ids = [int(sid) for sid in (student_ids or []) if sid is not None]
    if not ids:
        return {}

    q = Attendance.query.filter(Attendance.student_id.in_(ids))
    if session_year:
        yr_str = str(session_year).strip()
        if yr_str:
            q = q.filter(Attendance.date.like(f"{yr_str}-%"))

    records = q.all()
    grouped = {sid: [] for sid in ids}
    for rec in records:
        grouped.setdefault(rec.student_id, []).append(rec)

    result = {}
    for sid in ids:
        recs = grouped.get(sid, [])
        total_days = len(recs)
        if total_days == 0:
            result[sid] = {
                'total_days': 0,
                'present': 0,
                'late': 0,
                'absent': 0,
                'effective_present': 0,
                'percentage': None,
            }
        else:
            present = sum(1 for r in recs if r.status == 'Present')
            late = sum(1 for r in recs if r.status == 'Late')
            absent = sum(1 for r in recs if r.status == 'Absent')
            effective_present = present + late
            pct = round((effective_present / total_days) * 100.0, 1)
            result[sid] = {
                'total_days': total_days,
                'present': present,
                'late': late,
                'absent': absent,
                'effective_present': effective_present,
                'percentage': pct,
            }
    return result


def log_activity(action, entity_type='', entity_id='', details='', commit=True, user_id_override=None, username_override=None):
    """অ্যাডমিন বা শিক্ষকের কার্যক্রম AuditLog টেবিলে নিরাপদে সংরক্ষণ করে।"""
    try:
        from flask import request as flask_request, g, has_app_context
        from flask_login import current_user as fl_user

        uid = user_id_override
        uname = username_override
        try:
            if fl_user and getattr(fl_user, 'is_authenticated', False):
                if uid is None:
                    try:
                        uid = fl_user.id
                    except Exception:
                        raw_uid = fl_user.get_id() if hasattr(fl_user, 'get_id') else None
                        uid = int(raw_uid) if raw_uid and str(raw_uid).isdigit() else None
                if uname is None:
                    try:
                        uname = fl_user.username
                    except Exception:
                        uname = 'System'
        except Exception:
            pass
        if uname is None:
            uname = 'System'
        ip_addr = ''
        try:
            ip_addr = flask_request.remote_addr or ''
        except RuntimeError:
            ip_addr = ''

        tid = None
        bid = None
        if has_app_context():
            tid = getattr(g, 'current_tenant_id', None)
            bid = getattr(g, 'current_branch_id', None)

        entry = AuditLog(
            tenant_id=tid,
            branch_id=bid,
            user_id=uid,
            username=uname,
            action=str(action)[:100],
            entity_type=str(entity_type)[:50] if entity_type else None,
            entity_id=str(entity_id)[:50] if entity_id not in (None, '') else None,
            details=str(details) if details else None,
            ip_address=ip_addr[:60],
        )
        db.session.add(entry)
        if commit:
            db.session.commit()
    except Exception:
        # লগিং এর কারণে যেন কখনো মূল কাজ ব্যর্থ না হয়
        try:
            db.session.rollback()
        except Exception:
            pass


# ২২. Question Paper Frame Builder (বাংলা, আরবি RTL ও ইংরেজি প্রশ্নপত্র)
class QuestionPaper(db.Model):
    __tablename__ = 'question_paper'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    exam_name = db.Column(db.String(150), nullable=True)
    class_name = db.Column(db.String(100), nullable=True)
    subject_name = db.Column(db.String(120), nullable=True)
    language_mode = db.Column(db.String(20), default='bn')       # bn, ar, en, mixed
    frame_type = db.Column(db.String(30), default='standard_bn') # standard_bn, mcq_2col, cq_bn, madrasa_ar, mixed_bn_ar
    bismillah_text = db.Column(db.String(150), nullable=True)
    duration_text = db.Column(db.String(60), default='২ ঘণ্টা ৩০ মিনিট')
    full_marks = db.Column(db.Float, default=100.0)
    pass_marks = db.Column(db.Float, default=33.0)
    instructions = db.Column(db.Text, nullable=True)
    paper_size = db.Column(db.String(20), default='A4')          # A4, Legal
    columns_count = db.Column(db.Integer, default=1)             # 1 or 2
    use_letterhead = db.Column(db.Boolean, default=True)
    sections_json = db.Column(db.Text, nullable=False, default='[]')
    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.String(30), default=lambda: datetime.now().strftime('%Y-%m-%d %H:%M'))
    updated_at = db.Column(db.String(30), default=lambda: datetime.now().strftime('%Y-%m-%d %H:%M'))


# ২৩. Class-wise Fee Structure (ক্লাস ভেদে মাসিক, পরীক্ষা ও অন্যান্য ফি সেটআপ)
class ClassFeeStructure(db.Model):
    __tablename__ = 'class_fee_structure'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=False, index=True)
    session_year = db.Column(db.String(10), default='2026')
    monthly_fee = db.Column(db.Float, default=0.0)
    exam_fee = db.Column(db.Float, default=0.0)
    admission_fee = db.Column(db.Float, default=0.0)
    session_fee = db.Column(db.Float, default=0.0)
    other_fee = db.Column(db.Float, default=0.0)
    other_fee_label = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    class_level = db.relationship('ClassLevel', backref='fee_structures')


# ==========================================
# ২৪. Phase 7: Hifz/Nazera, Hostel/Boarding, Question Bank, Exam Hall Roster & Student Leave
# ==========================================
class HifzProgress(db.Model):
    __tablename__ = 'hifz_progress'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    date = db.Column(db.String(15), nullable=False, index=True)   # YYYY-MM-DD
    sabaq_para = db.Column(db.String(40), nullable=True)
    sabaq_surah = db.Column(db.String(100), nullable=True)
    sabaq_pages = db.Column(db.Float, default=0.0)
    sabqi_para = db.Column(db.String(60), nullable=True)
    manzil_para = db.Column(db.String(60), nullable=True)
    quality_rating = db.Column(db.String(30), default='Good')    # Excellent | Good | Needs Practice
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    remarks = db.Column(db.String(250), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])
    teacher = db.relationship('User', foreign_keys=[teacher_id])


class HostelRoom(db.Model):
    __tablename__ = 'hostel_room'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    room_no = db.Column(db.String(40), nullable=False)
    building_name = db.Column(db.String(100), nullable=True)
    capacity = db.Column(db.Integer, default=4)
    monthly_fee = db.Column(db.Float, default=0.0)
    warden_name = db.Column(db.String(100), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class HostelAllocation(db.Model):
    __tablename__ = 'hostel_allocation'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey('hostel_room.id'), nullable=False, index=True)
    seat_no = db.Column(db.String(20), nullable=True)
    join_date = db.Column(db.String(15), nullable=True)
    monthly_fee = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='Active', index=True)  # Active | Vacated
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])
    room = db.relationship('HostelRoom', foreign_keys=[room_id], backref=db.backref('allocations', lazy=True))


class HostelMealExpense(db.Model):
    __tablename__ = 'hostel_meal_expense'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    date = db.Column(db.String(15), nullable=False, index=True)
    item_description = db.Column(db.String(200), nullable=False)
    meal_count = db.Column(db.Integer, default=0)
    amount = db.Column(db.Float, default=0.0)
    recorded_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class QuestionBankItem(db.Model):
    __tablename__ = 'question_bank_item'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    class_name = db.Column(db.String(80), nullable=True, index=True)
    subject_name = db.Column(db.String(100), nullable=False, index=True)
    chapter = db.Column(db.String(120), nullable=True)
    q_type = db.Column(db.String(25), default='mcq', index=True)    # mcq | short | cq | essay | arabic
    language_mode = db.Column(db.String(15), default='bn')          # bn | ar | en
    question_text = db.Column(db.Text, nullable=False)
    options_json = db.Column(db.Text, nullable=True)                # JSON list for MCQ
    sub_questions_json = db.Column(db.Text, nullable=True)          # JSON list for CQ
    answer_key = db.Column(db.String(250), nullable=True)
    marks = db.Column(db.Float, default=1.0)
    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ExamHallDuty(db.Model):
    __tablename__ = 'exam_hall_duty'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey('exam.id'), nullable=False, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey('class_level.id'), nullable=True)
    exam_date = db.Column(db.String(20), nullable=False)
    time_slot = db.Column(db.String(60), nullable=True)
    room_no = db.Column(db.String(40), nullable=False)
    roll_range = db.Column(db.String(60), nullable=True)
    invigilator_name = db.Column(db.String(120), nullable=False)
    invigilator_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    remarks = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    exam = db.relationship('Exam', foreign_keys=[exam_id])
    class_info = db.relationship('ClassLevel', foreign_keys=[class_id])
    invigilator = db.relationship('User', foreign_keys=[invigilator_user_id])


class StudentLeaveRequest(db.Model):
    __tablename__ = 'student_leave_request'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    start_date = db.Column(db.String(15), nullable=False)
    end_date = db.Column(db.String(15), nullable=False)
    total_days = db.Column(db.Integer, default=1)
    reason = db.Column(db.Text, nullable=False)
    guardian_phone = db.Column(db.String(30), nullable=True)
    status = db.Column(db.String(20), default='Pending', index=True)  # Pending | Approved | Rejected
    reviewed_by = db.Column(db.String(80), nullable=True)
    admin_note = db.Column(db.String(250), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])


# =========================================================
# PHASE 8: CAMPUS SUITE MODELS (DONATIONS, LIBRARY, WAIVERS, TRANSPORT, INVENTORY, CALENDAR, FEEDBACK)
# =========================================================
class DonationRecord(db.Model):
    __tablename__ = 'donation_record'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    receipt_no = db.Column(db.String(40), unique=True, nullable=False, index=True)
    fund_type = db.Column(db.String(60), default='General Donation', index=True)
    donor_name = db.Column(db.String(140), nullable=False)
    donor_phone = db.Column(db.String(30), nullable=True)
    donor_address = db.Column(db.String(220), nullable=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    payment_method = db.Column(db.String(40), default='Cash')
    donation_date = db.Column(db.String(15), nullable=False, index=True)
    remarks = db.Column(db.String(250), nullable=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey('voucher.id'), nullable=True)
    received_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class LibraryBook(db.Model):
    __tablename__ = 'library_book'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    author = db.Column(db.String(140), nullable=True)
    isbn_or_code = db.Column(db.String(60), nullable=True, index=True)
    category = db.Column(db.String(80), default='General')
    shelf_no = db.Column(db.String(40), nullable=True)
    language = db.Column(db.String(30), default='Bangla')
    total_copies = db.Column(db.Integer, default=1)
    available_copies = db.Column(db.Integer, default=1)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class LibraryIssue(db.Model):
    __tablename__ = 'library_issue'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    book_id = db.Column(db.Integer, db.ForeignKey('library_book.id'), nullable=False, index=True)
    borrower_type = db.Column(db.String(20), default='student')  # student | staff
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True, index=True)
    borrower_name = db.Column(db.String(140), nullable=False)
    borrower_phone = db.Column(db.String(30), nullable=True)
    issue_date = db.Column(db.String(15), nullable=False)
    due_date = db.Column(db.String(15), nullable=False)
    return_date = db.Column(db.String(15), nullable=True)
    daily_fine_rate = db.Column(db.Float, default=5.0)
    fine_amount = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='Issued', index=True)  # Issued | Returned
    issued_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    book = db.relationship('LibraryBook', foreign_keys=[book_id])
    student = db.relationship('Student', foreign_keys=[student_id])


class StudentFeeWaiver(db.Model):
    __tablename__ = 'student_fee_waiver'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    waiver_type = db.Column(db.String(60), default='Merit Scholarship')  # Orphan / Lillah | Sibling Discount | Merit Scholarship | Staff Ward
    discount_mode = db.Column(db.String(15), default='percent')          # percent | fixed
    discount_value = db.Column(db.Float, default=0.0)
    session_year = db.Column(db.String(20), nullable=True)
    reason = db.Column(db.String(250), nullable=True)
    is_active = db.Column(db.Boolean, default=True, index=True)
    approved_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])


class TransportRoute(db.Model):
    __tablename__ = 'transport_route'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    route_name = db.Column(db.String(120), nullable=False)
    vehicle_no = db.Column(db.String(60), nullable=True)
    driver_name = db.Column(db.String(100), nullable=True)
    driver_phone = db.Column(db.String(30), nullable=True)
    stops_text = db.Column(db.String(300), nullable=True)
    monthly_fee = db.Column(db.Float, default=0.0)
    capacity = db.Column(db.Integer, default=30)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class TransportAllocation(db.Model):
    __tablename__ = 'transport_allocation'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    route_id = db.Column(db.Integer, db.ForeignKey('transport_route.id'), nullable=False, index=True)
    pickup_stop = db.Column(db.String(120), nullable=True)
    monthly_fee = db.Column(db.Float, default=0.0)
    join_date = db.Column(db.String(15), nullable=True)
    status = db.Column(db.String(20), default='Active', index=True)  # Active | Stopped
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])
    route = db.relationship('TransportRoute', foreign_keys=[route_id])


class InventoryItem(db.Model):
    __tablename__ = 'inventory_item'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    name = db.Column(db.String(150), nullable=False)
    sku_code = db.Column(db.String(50), nullable=True, index=True)
    category = db.Column(db.String(60), default='Stationery')  # Uniform | Books & Kitab | Stationery | Furniture | Other
    unit = db.Column(db.String(25), default='pcs')
    stock_qty = db.Column(db.Integer, default=0)
    reorder_level = db.Column(db.Integer, default=5)
    unit_price = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class InventoryTransaction(db.Model):
    __tablename__ = 'inventory_transaction'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey('inventory_item.id'), nullable=False, index=True)
    tx_type = db.Column(db.String(15), default='IN', index=True)  # IN | OUT | SALE
    quantity = db.Column(db.Integer, nullable=False, default=1)
    unit_price = db.Column(db.Float, default=0.0)
    total_amount = db.Column(db.Float, default=0.0)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True)
    party_name = db.Column(db.String(140), nullable=True)
    tx_date = db.Column(db.String(15), nullable=False)
    remarks = db.Column(db.String(250), nullable=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey('voucher.id'), nullable=True)
    recorded_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    item = db.relationship('InventoryItem', foreign_keys=[item_id])
    student = db.relationship('Student', foreign_keys=[student_id])


class AcademicEvent(db.Model):
    __tablename__ = 'academic_event'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    title = db.Column(db.String(180), nullable=False)
    title_bn = db.Column(db.String(180), nullable=True)
    event_type = db.Column(db.String(30), default='Holiday', index=True)  # Holiday | Exam | Event | Vacation
    start_date = db.Column(db.String(15), nullable=False, index=True)
    end_date = db.Column(db.String(15), nullable=True)
    description = db.Column(db.Text, nullable=True)
    is_public = db.Column(db.Boolean, default=True)
    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class GuardianFeedback(db.Model):
    __tablename__ = 'guardian_feedback'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('school_tenant.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True, index=True)
    guardian_name = db.Column(db.String(120), nullable=False)
    guardian_phone = db.Column(db.String(30), nullable=True)
    category = db.Column(db.String(40), default='Academic')
    subject = db.Column(db.String(180), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='Open', index=True)  # Open | In Progress | Resolved
    staff_reply = db.Column(db.Text, nullable=True)
    replied_by = db.Column(db.String(80), nullable=True)
    replied_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    student = db.relationship('Student', foreign_keys=[student_id])


_MONTH_NAMES_ORDERED = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
]


def calculate_student_due_summary(student, payments=None):
    """Calculates a student's paid, partial due, unpaid monthly tuition, and total due."""
    if not student:
        return {
            'has_structure': False,
            'total_paid': 0.0,
            'total_discount': 0.0,
            'partial_due': 0.0,
            'monthly_due': 0.0,
            'total_due': 0.0,
            'unpaid_months': [],
            'monthly_fee': 0.0,
            'exam_fee': 0.0,
            'admission_fee': 0.0,
            'session_fee': 0.0,
            'other_fee': 0.0,
            'other_fee_label': '',
        }

    if payments is None:
        fp_q = FeePayment.query.filter_by(student_id=student.id)
        if getattr(student, 'tenant_id', None) is not None:
            fp_q = fp_q.filter((FeePayment.tenant_id == student.tenant_id) | (FeePayment.tenant_id.is_(None)))
        payments = fp_q.all()

    sess_year = str(student.session_year or datetime.now().year).strip()
    fs = None
    if student.class_id:
        st_tid = getattr(student, 'tenant_id', None)
        st_bid = getattr(student, 'branch_id', None)

        def _base_fs_q():
            q = ClassFeeStructure.query.filter_by(class_id=student.class_id)
            if st_tid is not None:
                q = q.filter((ClassFeeStructure.tenant_id == st_tid) | (ClassFeeStructure.tenant_id.is_(None)))
            return q

        # Prefer branch-specific structure for this session, then tenant-wide structure for this session
        if st_bid is not None:
            fs = _base_fs_q().filter_by(session_year=sess_year, branch_id=st_bid).first()
        if not fs:
            fs = _base_fs_q().filter_by(session_year=sess_year).order_by(ClassFeeStructure.id.desc()).first()
        if not fs and st_bid is not None:
            fs = _base_fs_q().filter_by(branch_id=st_bid).order_by(ClassFeeStructure.id.desc()).first()
        if not fs:
            fs = _base_fs_q().order_by(ClassFeeStructure.id.desc()).first()

    total_paid = 0.0
    total_discount = 0.0
    partial_due = 0.0
    due_settlement = 0.0
    paid_months = set()

    for fp in payments:
        amt = float(fp.amount or 0.0)
        disc = float(fp.discount or 0.0)
        paid = float(fp.paid_amount or 0.0)
        total_paid += paid
        total_discount += disc
        ftype_lo = (fp.fee_type or '').strip().lower()
        if ftype_lo in ('due payment', 'due', 'বকেয়া পরিশোধ', 'বকেয়া'):
            due_settlement += (paid + disc)
        else:
            net_due_item = max(0.0, (amt - disc) - paid)
            partial_due += net_due_item
        if ftype_lo in ('monthly tuition', 'monthly fee', 'tuition', 'মাসিক বেতন'):
            if fp.month_name and str(fp.month_name).strip():
                paid_months.add(str(fp.month_name).strip().lower())

    partial_due = max(0.0, partial_due - due_settlement)

    monthly_fee = float(fs.monthly_fee or 0.0) if fs else 0.0
    exam_fee = float(fs.exam_fee or 0.0) if fs else 0.0
    admission_fee = float(fs.admission_fee or 0.0) if fs else 0.0
    session_fee = float(fs.session_fee or 0.0) if fs else 0.0
    other_fee = float(fs.other_fee or 0.0) if fs else 0.0
    other_fee_label = (fs.other_fee_label or '').strip() if fs else ''

    unpaid_months = []
    monthly_due = 0.0
    waiver_label = ''
    waiver_discount_per_month = 0.0
    effective_monthly_fee = monthly_fee

    if monthly_fee > 0:
        try:
            active_waivers = StudentFeeWaiver.query.filter(
                StudentFeeWaiver.student_id == student.id,
                StudentFeeWaiver.is_active == True,  # noqa: E712
            ).order_by(StudentFeeWaiver.id.desc()).all()
            chosen = None
            for w in active_waivers:
                wy = (w.session_year or '').strip()
                if not wy or wy == sess_year:
                    chosen = w
                    break
            if chosen:
                val = float(chosen.discount_value or 0.0)
                if (chosen.discount_mode or 'percent').lower() == 'fixed':
                    waiver_discount_per_month = min(monthly_fee, max(0.0, val))
                    waiver_label = f"{chosen.waiver_type} (-{waiver_discount_per_month:.0f})"
                else:
                    pct = min(100.0, max(0.0, val))
                    waiver_discount_per_month = round(monthly_fee * (pct / 100.0), 2)
                    waiver_label = f"{chosen.waiver_type} ({pct:.0f}%)"
                effective_monthly_fee = max(0.0, round(monthly_fee - waiver_discount_per_month, 2))
        except Exception:
            effective_monthly_fee = monthly_fee

        now = datetime.now()
        try:
            sess_int = int(sess_year)
        except Exception:
            sess_int = now.year
        if sess_int < now.year:
            months_to_check = _MONTH_NAMES_ORDERED
        elif sess_int == now.year:
            months_to_check = _MONTH_NAMES_ORDERED[:now.month]
        else:
            months_to_check = []
        for m in months_to_check:
            if m.lower() not in paid_months:
                unpaid_months.append(m)
        monthly_due = round(len(unpaid_months) * effective_monthly_fee, 2)

    total_due = round(partial_due + monthly_due, 2)
    return {
        'has_structure': bool(fs),
        'total_paid': round(total_paid, 2),
        'total_discount': round(total_discount, 2),
        'partial_due': round(partial_due, 2),
        'monthly_due': monthly_due,
        'total_due': total_due,
        'unpaid_months': unpaid_months,
        'monthly_fee': monthly_fee,
        'effective_monthly_fee': effective_monthly_fee,
        'waiver_label': waiver_label,
        'waiver_discount_per_month': waiver_discount_per_month,
        'exam_fee': exam_fee,
        'admission_fee': admission_fee,
        'session_fee': session_fee,
        'other_fee': other_fee,
        'other_fee_label': other_fee_label,
    }
