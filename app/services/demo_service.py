"""
Factory Reset (Fresh School Setup), 1-Year Complete Demo Data Seeder,
and Isolated 1-Click Live Demo Sandbox Provisioner for SB EduSuite.
"""

import json
import os
import random
import shutil
from datetime import datetime, timedelta

from flask import g, has_app_context
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AccountHead,
    Attendance,
    AuditLog,
    BiometricDevice,
    Branch,
    ClassFeeStructure,
    ClassLevel,
    ClassRoutine,
    CommitteeGroup,
    CommitteeMember,
    Exam,
    ExamRoutine,
    FeePayment,
    Homework,
    Mark,
    NotificationLog,
    OnlineAdmission,
    ParentDeviceToken,
    PasswordResetRequest,
    PasswordResetToken,
    PaymentTransaction,
    QuestionPaper,
    SalaryPayment,
    SchoolTenant,
    Section,
    StaffAttendance,
    StaffLeave,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    TeacherSubject,
    User,
    VoiceAlertLog,
    Voucher,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
    DEFAULT_ADMIT_RULES,
    format_roll_2digit,
    generate_student_uid,
)
from app.paths import (
    get_bundle_root,
    get_client_secret_path,
    get_token_path,
    get_uploads_dir,
    tenant_db_exists,
)
from app.services.accounting_service import (
    create_credit_voucher_for_fee,
    create_debit_voucher_for_salary,
    ensure_madrasa_account_heads,
    generate_voucher_no,
)
from app.services.module_service import ALL_MODULE_KEYS
from app.services.tenant_service import (
    ensure_default_tenant_and_branch,
    get_tenant_engine,
    provision_tenant_database,
    sync_tenant_mirror_row,
    tenant_db_context,
)


def _resolve_target_tenant_and_branch(db_ext, tenant=None, branch=None):
    target_tenant = tenant or (getattr(g, 'current_tenant', None) if has_app_context() else None)
    if target_tenant is None or getattr(target_tenant, 'slug', None) == 'default' or getattr(target_tenant, 'id', None) == 1:
        t, b = ensure_default_tenant_and_branch()
        return t, branch or b

    target_branch = branch
    if target_branch is None:
        target_branch = (
            Branch.query.filter_by(tenant_id=target_tenant.id)
            .order_by(Branch.is_main.desc(), Branch.id.asc())
            .first()
        )
    if target_branch is None:
        target_branch = Branch(
            tenant_id=target_tenant.id,
            name='Main Campus',
            code='MAIN',
            phone=target_tenant.contact_phone,
            is_main=True,
            is_active=True,
        )
        db_ext.session.add(target_branch)
        db_ext.session.flush()
    return target_tenant, target_branch


def _install_demo_assets_to_uploads() -> dict[str, str]:
    """
    Copies offline SVG demo assets from app/static/img/demo/ into the active uploads directory
    so both `uploads/<name>` and `media_url(...)` serve cleanly with zero broken images.
    """
    demo_src_dir = os.path.join(get_bundle_root(), 'app', 'static', 'img', 'demo')
    uploads_dir = get_uploads_dir()
    os.makedirs(uploads_dir, exist_ok=True)
    installed = {}
    if not os.path.isdir(demo_src_dir):
        return installed

    for fname in os.listdir(demo_src_dir):
        if not fname.lower().endswith(('.svg', '.png', '.jpg', '.jpeg', '.webp')):
            continue
        src = os.path.join(demo_src_dir, fname)
        dst_name = f"demo_{fname}"
        dst = os.path.join(uploads_dir, dst_name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, dst)
                installed[fname] = f"uploads/{dst_name}"
            except OSError:
                pass
    return installed


def factory_reset_database(
    db_ext,
    clear_google=False,
    create_skeleton=True,
    launch_wizard=True,
    session_year='2026',
    tenant=None,
):
    """
    সব স্কুলের ডাটা (স্টুডেন্ট, মার্কস, হাজিরা, ফি, লোগো, টিচার) মুছে নতুন প্রতিষ্ঠানের জন্য ফ্রেশ করে।
    অ্যাডমিন একাউন্ট ও লাইসেন্স কী নিরাপদে অক্ষুণ্ণ থাকে।
    """
    # Strict child-first deletion order (PRAGMA foreign_keys=ON safe)
    PasswordResetToken.query.delete(synchronize_session=False)
    PasswordResetRequest.query.delete(synchronize_session=False)
    CommitteeMember.query.delete(synchronize_session=False)
    CommitteeGroup.query.delete(synchronize_session=False)
    QuestionPaper.query.delete(synchronize_session=False)
    NotificationLog.query.delete(synchronize_session=False)
    VoiceAlertLog.query.delete(synchronize_session=False)
    ParentDeviceToken.query.delete(synchronize_session=False)
    Homework.query.delete(synchronize_session=False)
    ExamRoutine.query.delete(synchronize_session=False)
    ClassRoutine.query.delete(synchronize_session=False)
    PaymentTransaction.query.delete(synchronize_session=False)
    SalaryPayment.query.delete(synchronize_session=False)
    StaffLeave.query.delete(synchronize_session=False)
    StaffAttendance.query.delete(synchronize_session=False)
    BiometricDevice.query.delete(synchronize_session=False)
    StaffProfile.query.delete(synchronize_session=False)
    Voucher.query.delete(synchronize_session=False)
    AccountHead.query.delete(synchronize_session=False)
    OnlineAdmission.query.delete(synchronize_session=False)
    WebsiteGallery.query.delete(synchronize_session=False)
    WebsiteNotice.query.delete(synchronize_session=False)
    WebsitePage.query.delete(synchronize_session=False)
    Mark.query.delete(synchronize_session=False)
    Attendance.query.delete(synchronize_session=False)
    FeePayment.query.delete(synchronize_session=False)
    TeacherSubject.query.delete(synchronize_session=False)
    AuditLog.query.delete(synchronize_session=False)
    ClassFeeStructure.query.delete(synchronize_session=False)
    Student.query.delete(synchronize_session=False)
    Subject.query.delete(synchronize_session=False)
    Section.query.delete(synchronize_session=False)
    Exam.query.delete(synchronize_session=False)
    ClassLevel.query.delete(synchronize_session=False)

    # Detach nullable branch FKs on preserved SystemSetting / admin Users before deleting Branch
    SystemSetting.query.update({SystemSetting.branch_id: None}, synchronize_session=False)
    User.query.filter(~User.role.in_(['admin', 'superadmin'])).delete(synchronize_session=False)
    User.query.update({User.branch_id: None}, synchronize_session=False)
    Branch.query.delete(synchronize_session=False)
    db_ext.session.commit()

    tenant_obj, branch = _resolve_target_tenant_and_branch(db_ext, tenant=tenant)

    setting = SystemSetting.query.order_by(SystemSetting.id.asc()).first()
    if not setting:
        setting = SystemSetting(tenant_id=tenant_obj.id, branch_id=branch.id)
        db_ext.session.add(setting)

    setting.tenant_id = tenant_obj.id
    setting.branch_id = branch.id
    setting.school_name = "New School Name"
    setting.school_address = "School Address, Bangladesh"
    setting.school_logo = None
    setting.principal_signature = None
    setting.active_session = str(session_year)
    setting.enable_google_sync = False
    setting.is_demo_mode = False
    setting.results_published = True
    setting.admit_rules = DEFAULT_ADMIT_RULES
    setting.setup_completed = not launch_wizard
    # Reset Institution Profile, SEO & SMTP fields
    setting.eiin_number = None
    setting.established_year = None
    setting.board_affiliation = None
    setting.institution_history_bn = None
    setting.institution_history_en = None
    setting.seo_meta_title = None
    setting.seo_meta_description = None
    setting.seo_meta_keywords = None
    setting.seo_og_image = None
    setting.seo_google_verification = None
    setting.seo_allow_indexing = True
    setting.smtp_enabled = False
    setting.smtp_host = None
    setting.smtp_port = 587
    setting.smtp_security = 'tls'
    setting.smtp_username = None
    setting.smtp_password = None
    setting.smtp_from_email = None
    setting.smtp_from_name = None

    if clear_google:
        for p in (get_token_path(), get_client_secret_path()):
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    if create_skeleton:
        base_classes = [
            ("Play", "10"),
            ("Nursery", "20"),
            ("Class 1", "30"),
            ("Class 2", "40"),
            ("Class 3", "50"),
            ("Class 4", "60"),
            ("Class 5", "70"),
        ]
        for cname, ccode in base_classes:
            db_ext.session.add(ClassLevel(
                tenant_id=tenant_obj.id,
                branch_id=branch.id,
                name=cname,
                class_code=ccode,
            ))

        for ex_name, wt in [("1st Semester", 25), ("2nd Semester", 25), ("3rd Semester", 50)]:
            db_ext.session.add(Exam(
                tenant_id=tenant_obj.id,
                branch_id=branch.id,
                name=ex_name,
                year=str(session_year),
                term_weight=wt,
            ))

    db_ext.session.commit()


def load_one_year_demo_data(db_ext, session_year='2026', tenant=None, branch=None):
    """
    ক্লায়েন্টকে দেখানো বা টেস্ট করার জন্য ১ ক্লিকে পূর্ণাঙ্গ ১ বছরের (Academic + Website + HR +
    Accounting + Payments + Portals + Madrasa Heads) বাস্তবসম্মত ডেমো ডাটাবেজ তৈরি করে।
    """
    target_tenant = tenant or (getattr(g, 'current_tenant', None) if has_app_context() else None)
    factory_reset_database(
        db_ext,
        clear_google=False,
        create_skeleton=False,
        launch_wizard=False,
        session_year=session_year,
        tenant=target_tenant,
    )
    tenant_obj, branch_obj = _resolve_target_tenant_and_branch(db_ext, tenant=target_tenant, branch=branch)
    tid = tenant_obj.id
    bid = branch_obj.id
    is_non_default = (tenant_obj.slug != 'default') and (tid is not None and tid > 1)
    prefix_tag = f"T{tid}-" if is_non_default else ""

    demo_assets = _install_demo_assets_to_uploads()
    rng = random.Random(2026)

    setting = SystemSetting.query.order_by(SystemSetting.id.asc()).first()
    if not setting:
        setting = SystemSetting(tenant_id=tid, branch_id=bid)
        db_ext.session.add(setting)

    setting.tenant_id = tid
    setting.branch_id = bid
    setting.school_name = "Sunrise Model School & Madrasa (Demo)"
    setting.school_address = "120 Education Avenue, Mirpur-10, Dhaka-1216"
    setting.phone = "01711-000111"
    setting.email = "info@sunrisedemo.edu.bd"
    setting.website_tagline = "আধুনিক ও নৈতিক শিক্ষার সমন্বিত আদর্শ বিদ্যাপীঠ | Modern & Islamic Education"
    setting.principal_name = "Maulana Prof. Abdur Rahman"
    setting.principal_message = (
        "বিসমিল্লাহির রাহমানির রাহিম। সুশিক্ষা ও নৈতিক চরিত্র গঠনে আমাদের প্রতিষ্ঠান প্রতিশ্রুতিবদ্ধ। "
        "We blend modern academic excellence with moral values, digital portals, and transparent parent communication."
    )
    setting.bkash_number = "01711-223344"
    setting.nagad_number = "01811-223344"
    setting.rocket_number = "01911-223344"
    setting.payment_instructions = "Send Tuition or Admission Fee via bKash/Nagad Merchant and submit your TrxID below."
    setting.active_session = str(session_year)
    setting.is_demo_mode = True
    setting.setup_completed = True
    setting.results_published = True

    exams = []
    for ex_name, wt in [("1st Semester", 25), ("2nd Semester", 25), ("3rd Semester", 50)]:
        ex = Exam(
            tenant_id=tid,
            branch_id=bid,
            name=ex_name,
            year=str(session_year),
            term_weight=wt,
        )
        db_ext.session.add(ex)
        exams.append(ex)
    db_ext.session.flush()

    class_defs = [
        ("Play", "10", "Rose", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Drawing", 50, False)]),
        ("Nursery", "20", "Lily", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("GK", 50, False)]),
        ("Class 1", "30", "Padma", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Islam & Arabic", 100, True), ("Drawing", 50, False)]),
        ("Class 2", "40", "Meghna", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Islam & Arabic", 100, True), ("Physical Edu", 50, False)]),
        ("Class 3", "50", "Jamuna", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Science", 100, True), ("BGS", 100, True), ("Islam & Arabic", 100, True)]),
        ("Class 4", "60", "Surma", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Science", 100, True), ("BGS", 100, True), ("Islam & Arabic", 100, True)]),
        ("Class 5", "70", "Teesta", [("Bangla", 100, True), ("English", 100, True), ("Math", 100, True), ("Science", 100, True), ("BGS", 100, True), ("Islam & Arabic", 100, True)]),
    ]

    boy_names = [
        ("Ayman Rahman", "আয়মান রহমান"), ("Tawsif Ahmed", "তাওসিফ আহমেদ"), ("Zayan Karim", "জায়ান করিম"),
        ("Rafid Hasan", "রাফিদ হাসান"), ("Mahir Islam", "মাহির ইসলাম"), ("Farhan Kabir", "ফারহান কবির"),
        ("Nafis Chowdhury", "নাফিস চৌধুরী"), ("Arham Hossain", "আরহাম হোসেন"), ("Siam Mahmud", "সিয়াম মাহমুদ"),
        ("Tanvir Alam", "তানভীর আলম"), ("Irfan Siddiqui", "ইরফান সিদ্দিকী"), ("Rayan Uddin", "রায়ান উদ্দিন"),
        ("Abrar Faisal", "আবরার ফয়সাল"), ("Sajid Mia", "সাজিদ মিয়া"), ("Saad Abdullah", "সাদ আব্দুল্লাহ"),
        ("Ashfaq Nabil", "আশফাক নাবিল"), ("Fahim Shahriar", "ফাহিম শাহরিয়ার"), ("Yusuf Ali", "ইউসুফ আলী"),
    ]
    girl_names = [
        ("Tasnim Akter", "তাসনিম আক্তার"), ("Nusrat Jahan", "নুসরাত জাহান"), ("Anika Tabassum", "আনিকা তাবাসসুম"),
        ("Meherima Noor", "মেহেরিমা নূর"), ("Sadia Afrin", "সাদিয়া আফরিন"), ("Maliha Sultana", "মালিহা সুলতানা"),
        ("Fabiha Rahman", "ফাবিহা রহমান"), ("Zara Islam", "জারা ইসলাম"), ("Humaira Begum", "হুমায়রা বেগম"),
        ("Lamia Chowdhury", "লামিয়া চৌধুরী"), ("Samira Khan", "সামিরা খান"), ("Raisa Ahmed", "রাইসা আহমেদ"),
        ("Ayesha Siddika", "আয়েশা সিদ্দিকা"), ("Nabila Haque", "নাবিলা হক"), ("Maisha Karim", "মাইশা করিম"),
        ("Tanjila Parvin", "তানজিলা পারভীন"), ("Afra Nawar", "আফরা নাওয়ার"),
    ]
    fathers = ["Md. Abdul Karim", "Md. Kamrul Hasan", "Md. Rafiqul Islam", "Md. Nazrul Islam", "Md. Shamsul Alam", "Md. Jahangir Alam", "Md. Mizanur Rahman"]
    mothers = ["Mst. Nasrin Akter", "Mst. Salma Begum", "Mst. Fatema Khatun", "Mst. Shirina Akter", "Mst. Rokeya Begum", "Mst. Farida Yasmin"]
    bloods = ["A+", "B+", "O+", "AB+", "A-", "O-"]

    boy_idx = 0
    girl_idx = 0
    created_students = []
    created_classes = []
    total_marks = 0

    for cls_i, (cname, ccode, sec_name, sub_defs) in enumerate(class_defs):
        cls_obj = ClassLevel(tenant_id=tid, branch_id=bid, name=cname, class_code=ccode)
        db_ext.session.add(cls_obj)
        db_ext.session.flush()

        sec_obj = Section(name=sec_name, class_id=cls_obj.id)
        db_ext.session.add(sec_obj)
        db_ext.session.flush()

        sub_objs = []
        for sname, fmarks, has_m in sub_defs:
            sub = Subject(name=sname, class_id=cls_obj.id, full_marks=fmarks, has_monthly_exam=has_m)
            db_ext.session.add(sub)
            sub_objs.append(sub)
        db_ext.session.flush()
        created_classes.append((cls_obj, sec_obj, sub_objs))

        for roll_num in range(1, 6):
            is_boy = (roll_num + cls_i) % 2 == 1
            if is_boy:
                en_name, bn_name = boy_names[boy_idx % len(boy_names)]
                boy_idx += 1
                gender = "Male"
            else:
                en_name, bn_name = girl_names[girl_idx % len(girl_names)]
                girl_idx += 1
                gender = "Female"

            roll_2d = format_roll_2digit(roll_num)
            uid = generate_student_uid(session_year, cls_obj.id, roll_2d, tenant_id=tid)
            g_phone = "01799000101" if (cls_i == 0 and roll_num == 1) else f"017{rng.randint(10000000, 99999999)}"
            st = Student(
                tenant_id=tid,
                branch_id=bid,
                student_uid=uid,
                session_year=str(session_year),
                name_en=en_name,
                name_bn=bn_name,
                roll_number=roll_2d,
                class_id=cls_obj.id,
                section_id=sec_obj.id,
                photo='default.png',
                dob=f"{2020 - cls_i}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
                gender=gender,
                religion="Islam",
                blood_group=rng.choice(bloods),
                father_name=rng.choice(fathers),
                mother_name=rng.choice(mothers),
                guardian_phone=g_phone,
                address=f"House #{rng.randint(10, 95)}, Sector {rng.randint(1, 12)}, Dhaka",
            )
            db_ext.session.add(st)
            db_ext.session.flush()
            created_students.append((st, sub_objs))

            tier_base = {1: 0.90, 2: 0.81, 3: 0.72, 4: 0.62, 5: 0.45}[roll_num]
            for ex in exams:
                for sub in sub_objs:
                    jitter = rng.uniform(-0.08, 0.08)
                    pct = max(0.24, min(0.98, tier_base + jitter))
                    if sub.has_monthly_exam:
                        m_val = round(min(30.0, max(6.0, 30.0 * pct)), 0)
                        s_val = round(min(70.0, max(12.0, 70.0 * pct)), 0)
                    else:
                        m_val = 0.0
                        s_val = round(min(float(sub.full_marks), max(14.0, float(sub.full_marks) * pct)), 0)
                    db_ext.session.add(Mark(
                        student_id=st.id,
                        subject_id=sub.id,
                        exam_id=ex.id,
                        monthly_mark=m_val,
                        semester_mark=s_val,
                        is_absent=False,
                    ))
                    total_marks += 1

    # 15 recent school days of Attendance records
    today = datetime.now().date()
    att_days = [today - timedelta(days=i) for i in range(15)]
    for d in att_days:
        d_str = d.strftime("%Y-%m-%d")
        for st, _ in created_students:
            r = rng.random()
            status = "Present" if r < 0.84 else ("Late" if r < 0.92 else "Absent")
            db_ext.session.add(Attendance(
                tenant_id=tid,
                branch_id=bid,
                student_id=st.id,
                class_id=st.class_id,
                section_id=st.section_id,
                date=d_str,
                status=status,
            ))

    # Account Heads (8 default + 5 Madrasa/Boarding heads)
    heads_all = ensure_madrasa_account_heads(tenant_id=tid, branch_id=bid)
    head_by_name = {h.name: h for h in heads_all}

    # 15 realistic Fee Payment receipts + Credit Vouchers
    fee_types = [("Admission Fee", 2500.0, None), ("Monthly Tuition", 800.0, "January"), ("Exam Fee", 500.0, "March")]
    methods = ["Cash", "bKash", "Nagad", "Bank"]
    created_fees = []
    for idx, (st, _) in enumerate(created_students[:15], start=1):
        ftype, amt, mname = fee_types[idx % len(fee_types)]
        disc = 100.0 if idx % 4 == 0 else 0.0
        fp = FeePayment(
            tenant_id=tid,
            branch_id=bid,
            receipt_no=f"{prefix_tag}RCP-{session_year}-{idx:04d}",
            student_id=st.id,
            session_year=str(session_year),
            fee_type=ftype,
            month_name=mname,
            amount=amt,
            discount=disc,
            paid_amount=amt - disc,
            payment_method=methods[idx % len(methods)],
            payment_date=(today - timedelta(days=idx % 10)).strftime("%Y-%m-%d"),
            collected_by="Demo Accountant",
            remarks="Demo receipt",
        )
        db_ext.session.add(fp)
        db_ext.session.flush()
        create_credit_voucher_for_fee(fp, created_by="Demo Accountant")
        created_fees.append(fp)

    # Demo Users (demo_admin, demo_teacher, demo_accountant, demo_parent)
    demo_users = {}
    demo_pw = generate_password_hash("demo123")
    demo_user_specs = [
        ("demo_admin", "Demo Principal / Admin", "admin", "01711000111"),
        ("demo_teacher", "Ustad Tariqul Islam", "teacher", "01711000222"),
        ("demo_accountant", "Md. Kamrul Accountant", "accountant", "01711000333"),
        ("demo_parent", "Guardian of Ayman Rahman", "parent", "01799000101"),
    ]
    for uname, full_name, role, phone in demo_user_specs:
        u_obj = User.query.filter_by(username=uname).first()
        if not u_obj:
            u_obj = User(
                tenant_id=tid,
                branch_id=bid,
                name=full_name,
                username=uname,
                password_hash=demo_pw,
                role=role,
                phone=phone,
            )
            db_ext.session.add(u_obj)
            db_ext.session.flush()
        else:
            u_obj.tenant_id = tid
            u_obj.branch_id = bid
            u_obj.role = role
            u_obj.phone = phone
        demo_users[uname] = u_obj

    # Staff Profiles + Biometric Device + Staff Attendance + Leaves + Payroll
    staff_specs = [
        ("Maulana Prof. Abdur Rahman", "মাওলানা প্রফেসর আব্দুর রহমান", "Principal / Muhtamim", "Administration", "01711000111", "1001", 32000.0, 8000.0, 2000.0, None),
        ("Mst. Farhana Yasmin", "মোছাঃ ফারহানা ইয়াসমিন", "Vice Principal", "Administration", "01711000112", "1002", 24000.0, 6000.0, 1500.0, None),
        ("Ustad Tariqul Islam", "ওস্তাদ তারিকুল ইসলাম", "Senior Teacher (Math & Science)", "Teaching", "01711000222", "1003", 18000.0, 4500.0, 1500.0, demo_users["demo_teacher"].id),
        ("Hafez Maulana Yunus Ali", "হাফেজ মাওলানা ইউনুস আলী", "Hifz & Arabic Teacher", "Hifz & Islamic", "01711000114", "1004", 17000.0, 4000.0, 1500.0, None),
        ("Mst. Nusrat Sultana", "মোছাঃ নুসরাত সুলতানা", "Assistant Teacher (English)", "Teaching", "01711000115", "1005", 16000.0, 4000.0, 1200.0, None),
        ("Md. Kamrul Hasan", "মোঃ কামরুল হাসান", "Accounts Officer", "Accounts", "01711000333", "1006", 17500.0, 4000.0, 1500.0, demo_users["demo_accountant"].id),
    ]
    staff_objs = []
    for idx, (sname, sname_bn, desig, dept, phone, bio_id, basic, house, med, uid) in enumerate(staff_specs, start=1):
        stf = StaffProfile(
            tenant_id=tid,
            branch_id=bid,
            user_id=uid,
            staff_code=f"{prefix_tag}STF-{idx:03d}",
            name=sname,
            name_bn=sname_bn,
            designation=desig,
            department=dept,
            phone=phone,
            biometric_user_id=bio_id,
            basic_salary=basic,
            house_allowance=house,
            medical_allowance=med,
            shift_start="08:00",
            shift_end="14:00",
            late_grace_minutes=15,
            joining_date="2023-01-10",
            is_active=True,
        )
        db_ext.session.add(stf)
        staff_objs.append(stf)
    db_ext.session.flush()

    # Link demo_teacher to TeacherSubject & StaffLeave
    teacher_staff = staff_objs[2]
    for cls_obj, _sec_obj, sub_objs in created_classes[:2]:
        if sub_objs:
            db_ext.session.add(TeacherSubject(
                tenant_id=tid,
                branch_id=bid,
                user_id=demo_users["demo_teacher"].id,
                class_id=cls_obj.id,
                subject_id=sub_objs[0].id,
            ))

    dev_sn = "ZK-DEMO-01" if (not is_non_default or tenant_db_exists(tenant_obj.slug)) else f"{prefix_tag}ZK-DEMO-01"
    db_ext.session.add(BiometricDevice(
        tenant_id=tid,
        branch_id=bid,
        name="Main Gate ZKTeco K40",
        serial_number=dev_sn,
        device_type="ZKTeco",
        api_key="demo-adms-key",
        ip_address="192.168.1.201",
        last_sync_at=datetime.utcnow(),
        is_active=True,
    ))

    for d_off in range(5):
        d_str = (today - timedelta(days=d_off)).strftime("%Y-%m-%d")
        for s_idx, stf in enumerate(staff_objs):
            is_late = (s_idx + d_off) % 5 == 0
            db_ext.session.add(StaffAttendance(
                tenant_id=tid,
                branch_id=bid,
                staff_id=stf.id,
                date=d_str,
                in_time="08:22:00" if is_late else "07:55:00",
                out_time="14:05:00",
                late_minutes=7 if is_late else 0,
                status="Late" if is_late else "Present",
                source="biometric",
                device_sn=dev_sn,
            ))

    db_ext.session.add(StaffLeave(
        tenant_id=tid,
        branch_id=bid,
        staff_id=teacher_staff.id,
        leave_type="Casual",
        start_date=(today + timedelta(days=2)).strftime("%Y-%m-%d"),
        end_date=(today + timedelta(days=3)).strftime("%Y-%m-%d"),
        total_days=2,
        reason="Family event in hometown",
        status="Pending",
    ))

    sal_month = today.strftime("%Y-%m")
    for stf in staff_objs[:3]:
        gross_allow = float(stf.house_allowance + stf.medical_allowance)
        sp = SalaryPayment(
            tenant_id=tid,
            branch_id=bid,
            staff_id=stf.id,
            salary_month=sal_month,
            basic_salary=stf.basic_salary,
            allowances=gross_allow,
            deductions=0.0,
            net_paid=stf.basic_salary + gross_allow,
            present_days=22,
            late_days=1,
            absent_days=0,
            leave_days=0,
            payment_method="Bank",
            payment_date=today.strftime("%Y-%m-%d"),
            paid_by="Demo Principal / Admin",
        )
        db_ext.session.add(sp)
        db_ext.session.flush()
        create_debit_voucher_for_salary(sp, stf.name, created_by="Demo Principal / Admin")

    # Madrasa & Boarding Vouchers (Donation, Zakat, Lillah Boarding, Bazar/Khoraki)
    extra_vouchers = [
        ("credit", "Donation & Sadaqah", 25000.0, "Bank", "Al-Khair Foundation", "Monthly Sadaqah & Madrasa development grant"),
        ("credit", "Zakat & Fitrah Fund", 18000.0, "bKash", "Haji Mohammad Ali", "Zakat contribution for Lillah Boarding students"),
        ("credit", "Lillah Boarding Fee", 12000.0, "Cash", "Boarding Guardians", "Monthly hostel meal & accommodation collection"),
        ("debit", "Boarding & Kitchen (Khoraki)", 9500.0, "Cash", "Madrasa Kitchen", "Hostel dining rice, lentils, and cooking essentials"),
        ("debit", "Bazar & Mess Expense", 4200.0, "Cash", "Mirpur Kitchen Market", "Fresh vegetables, fish, and daily bazar"),
    ]
    for offset, (vtype, hname, amt, method, party, desc) in enumerate(extra_vouchers, start=1):
        head_obj = head_by_name.get(hname)
        if head_obj:
            v_date = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            db_ext.session.add(Voucher(
                tenant_id=tid,
                branch_id=bid,
                voucher_no=generate_voucher_no(vtype, year=v_date[:4], tenant_id=tid),
                voucher_type=vtype,
                head_id=head_obj.id,
                amount=amt,
                payment_method=method,
                party_name=party,
                description=desc,
                date=v_date,
                ref_type="Manual",
                status="Approved",
                created_by="Demo Accountant",
                approved_by="Demo Principal / Admin",
            ))

    # Website Notices (6 bilingual notices)
    notice_specs = [
        ("Admission Open 2026 (Play to Class 5 & Hifz)", "ভর্তি চলছে ২০২৬ (প্লে থেকে ৫ম শ্রেণি ও হিফজ বিভাগ)", "Admission", True, "Online admission forms are open for General & Hifz sections. Apply online to receive an instant tracking ID."),
        ("Final Semester Examination Schedule Published", "বার্ষিক পরীক্ষার সময়সূচি প্রকাশিত হয়েছে", "Exam", True, "All students are requested to collect their Admit Cards from the school portal or office before exam week."),
        ("Annual Sports & Prize Giving Ceremony", "বার্ষিক ক্রীড়া ও পুরস্কার বিতরণী অনুষ্ঠান", "Event", False, "Parents and guardians are cordially invited to join our annual prize giving ceremony at the main campus ground."),
        ("Parent-Teacher Academic Progress Meeting", "অভিভাবক সমাবেশ ও প্রোগ্রেস রিপোর্ট পর্যালোচনা", "Academic", False, "Monthly progress review meeting will be held on Saturday at 10:00 AM."),
        ("Ramadan & Eid Holiday Notification", "পবিত্র রমজান ও ঈদুল ফিতর ছুটির নোটিশ", "Holiday", False, "Classes will remain closed during the announced Eid vacation; online homework board stays active."),
        ("Hifz-ul-Quran Competition & Dua Mahfil", "বার্ষিক হিফজুল কুরআন প্রতিযোগিতা ও দোয়া মাহফিল", "Madrasa", False, "Annual Qirat & Hifz competition will take place in the central auditorium."),
    ]
    for i, (t_en, t_bn, cat, pinned, body) in enumerate(notice_specs):
        db_ext.session.add(WebsiteNotice(
            tenant_id=tid,
            branch_id=bid,
            title=t_en,
            title_bn=t_bn,
            category=cat,
            content=body,
            is_pinned=pinned,
            is_published=True,
            published_at=(today - timedelta(days=i)).strftime("%Y-%m-%d"),
        ))

    # Website Pages (about, principal, history, contact)
    page_specs = [
        (
            "about",
            "About Sunrise Model School & Madrasa",
            "সানরাইজ মডেল স্কুল ও মাদ্রাসা সম্পর্কে",
            "Our institution combines modern general curriculum (Play to Class 5) with Noorani & Hifz-ul-Quran education in a disciplined, caring campus.",
            demo_assets.get("hero_campus.jpg") or "img/demo/hero_campus.jpg",
        ),
        (
            "principal",
            "Principal's Message",
            "প্রিন্সিপাল / মুহতামিমের বাণী",
            setting.principal_message,
            demo_assets.get("principal_portrait.jpg") or "img/demo/principal_portrait.jpg",
        ),
        (
            "history",
            "History & Heritage",
            "প্রতিষ্ঠানের ইতিহাস ও ঐতিহ্য",
            "Founded to empower students with both academic excellence and strong ethical foundations, now powered by full digital ERP & parent portals.",
            demo_assets.get("hero_madrasa.jpg") or "img/demo/hero_madrasa.jpg",
        ),
        (
            "contact",
            "Contact & Campus Location",
            "যোগাযোগ ও ক্যাম্পাস ঠিকানা",
            f"Address: {setting.school_address}\nPhone: {setting.phone}\nEmail: {setting.email}",
            demo_assets.get("hero_classroom.jpg") or "img/demo/hero_classroom.jpg",
        ),
    ]
    for p_slug, p_en, p_bn, p_body, p_img in page_specs:
        db_ext.session.add(WebsitePage(
            tenant_id=tid,
            branch_id=bid,
            slug=p_slug,
            title=p_en,
            title_bn=p_bn,
            content=p_body,
            image_path=p_img,
        ))

    # Institution Profile Metadata & Demo Committee Groups / Members
    setting.eiin_number = "134890"
    setting.established_year = "2008"
    setting.board_affiliation = "Dhaka Education Board & Bangladesh Madrasah Education Board"
    setting.institution_history_en = (
        "Established in 2008, Sunrise Model School & Madrasa combines modern academic rigor "
        "with strong ethical and Islamic values, serving students from Play through Class 10."
    )
    setting.institution_history_bn = (
        "২০০৮ সালে প্রতিষ্ঠিত সানরাইজ মডেল স্কুল অ্যান্ড মাদরাসা আধুনিক মানসম্মত শিক্ষা ও "
        "নৈতিক আদর্শের সমন্বয়ে শিক্ষার্থীদের সুপ্ত প্রতিভা বিকাশে নিরলসভাবে কাজ করে যাচ্ছে।"
    )

    grp_advisory = CommitteeGroup(
        tenant_id=tid,
        branch_id=bid,
        name_en="Advisory Committee",
        name_bn="উপদেষ্টা কমিটি",
        slug="advisory-committee",
        description_en="Senior patrons and scholars guiding strategic vision and values.",
        description_bn="প্রতিষ্ঠানের সার্বিক দিকনির্দেশনা ও মান উন্নয়নে সম্মানিত উপদেষ্টামণ্ডলী।",
        term_period="2025–2027",
        sort_order=1,
        is_active=True,
    )
    grp_governing = CommitteeGroup(
        tenant_id=tid,
        branch_id=bid,
        name_en="Governing Body",
        name_bn="গভর্নিং বডি / পরিচালনা পর্ষদ",
        slug="governing-body",
        description_en="Executive management committee overseeing administration and academic policy.",
        description_bn="প্রশাসনিক ও একাডেমিক কার্যক্রম পরিচালনাকারী কার্যনির্বাহী পর্ষদ।",
        term_period="2025–2027",
        sort_order=2,
        is_active=True,
    )
    db_ext.session.add_all([grp_advisory, grp_governing])
    db_ext.session.flush()

    p_demo_img = demo_assets.get("principal_portrait.jpg") or "img/demo/principal_portrait.jpg"
    t1_demo_img = demo_assets.get("teacher_1.jpg") or "img/demo/teacher_1.jpg"
    t2_demo_img = demo_assets.get("teacher_2.jpg") or "img/demo/teacher_2.jpg"
    db_ext.session.add_all([
        CommitteeMember(
            tenant_id=tid,
            branch_id=bid,
            group_id=grp_advisory.id,
            name_en="Hazi Md. Abdus Salam",
            name_bn="হাজী মোঃ আব্দুস সালাম",
            designation_en="President, Advisory Board",
            designation_bn="উপদেষ্টা মণ্ডলীর সভাপতি",
            photo_path=p_demo_img,
            bio_en="Founder patron and dedicated supporter of quality education.",
            bio_bn="প্রতিষ্ঠাতা পৃষ্ঠপোষক ও শিক্ষানুরাগী ব্যক্তিত্ব।",
            term_period="2025–2027",
            sort_order=1,
            show_on_home=True,
            is_active=True,
        ),
        CommitteeMember(
            tenant_id=tid,
            branch_id=bid,
            group_id=grp_advisory.id,
            name_en="Maulana Mufti Ibrahim Khalil",
            name_bn="মাওলানা মুফতি ইব্রাহীম খলিল",
            designation_en="Chief Religious Advisor",
            designation_bn="প্রধান দ্বীনি উপদেষ্টা",
            photo_path=t1_demo_img,
            bio_en="Islamic scholar advising curriculum and moral discipline.",
            bio_bn="পাঠ্যক্রম ও নৈতিক শিক্ষা বিষয়ক প্রধান উপদেষ্টা।",
            term_period="2025–2027",
            sort_order=2,
            show_on_home=False,
            is_active=True,
        ),
        CommitteeMember(
            tenant_id=tid,
            branch_id=bid,
            group_id=grp_governing.id,
            name_en="Alhaj Md. Rafiqul Islam",
            name_bn="আলহাজ্ব মোঃ রফিকুল ইসলাম",
            designation_en="Chairman, Governing Body",
            designation_bn="সভাপতি, গভর্নিং বডি",
            photo_path=p_demo_img,
            bio_en="Overseeing institutional development and governance.",
            bio_bn="প্রতিষ্ঠানের অবকাঠামো ও সার্বিক উন্নয়ন তত্ত্বাবধায়ক।",
            term_period="2025–2027",
            sort_order=1,
            show_on_home=True,
            is_active=True,
        ),
        CommitteeMember(
            tenant_id=tid,
            branch_id=bid,
            group_id=grp_governing.id,
            name_en="Prof. Dr. Farhana Akter",
            name_bn="অধ্যাপক ডাঃ ফারহানা আক্তার",
            designation_en="Academic Member",
            designation_bn="শিক্ষা ও মান উন্নয়ন সদস্য",
            photo_path=t2_demo_img,
            bio_en="Academic quality assurance and parent liaison.",
            bio_bn="একাডেমিক মান উন্নয়ন ও অভিভাবক সমন্বয়ক।",
            term_period="2025–2027",
            sort_order=2,
            show_on_home=False,
            is_active=True,
        ),
    ])

    # Website Gallery (6 realistic items)
    gallery_specs = [
        ("Main Academic Campus", "Campus", "hero_campus.jpg", "Green campus and multi-story academic building"),
        ("Science & Computer Lab", "Lab", "gallery_lab.jpg", "Interactive computer & science lab session"),
        ("Central Library & Study Hall", "Academic", "gallery_library.jpg", "Rich collection of Bangla, English & Islamic books"),
        ("Modern Interactive Classroom", "Academic", "hero_classroom.jpg", "Bright, student-centered classroom learning environment"),
        ("Merit Prize Giving Ceremony", "Events", "gallery_prize.jpg", "Honoring top merit rankers and talent pool winners"),
        ("Hifz & Qirat Program", "Madrasa", "hero_madrasa.jpg", "Peaceful Quran recitation & Hifz-ul-Quran study hall"),
    ]
    for sort_i, (g_title, g_cat, photo_name, g_cap) in enumerate(gallery_specs, start=1):
        img_val = demo_assets.get(photo_name) or f"img/demo/{photo_name}"
        db_ext.session.add(WebsiteGallery(
            tenant_id=tid,
            branch_id=bid,
            title=g_title,
            category=g_cat,
            image_path=img_val,
            caption=g_cap,
            sort_order=sort_i,
        ))

    # Online Admissions (4 sample applications)
    first_cls = created_classes[0][0]
    third_cls = created_classes[2][0]
    first_student = created_students[0][0]
    adm_specs = [
        ("Hasibul Islam", "হাসিবুল ইসলাম", "01755110001", "Pending", None, third_cls.id),
        ("Sumaiya Jannat", "সুমাইয়া জান্নাত", "01755110002", "Pending", None, first_cls.id),
        ("Ayman Rahman", "আয়মান রহমান", "01799000101", "Approved", first_student.id, first_cls.id),
        ("Tahmid Hossain", "তাহমিদ হোসেন", "01755110004", "Rejected", None, third_cls.id),
    ]
    for idx, (aname, aname_bn, aphone, astatus, linked_st, cid) in enumerate(adm_specs, start=1):
        db_ext.session.add(OnlineAdmission(
            tenant_id=tid,
            branch_id=bid,
            tracking_no=f"{prefix_tag}ADM-{session_year}-{idx:04d}",
            session_year=str(session_year),
            class_id=cid,
            applicant_name=aname,
            applicant_name_bn=aname_bn,
            gender="Male" if idx != 2 else "Female",
            father_name="Md. Guardian",
            phone=aphone,
            guardian_phone=aphone,
            address="Mirpur, Dhaka",
            status=astatus,
            student_id=linked_st,
            remarks="Sample online admission",
        ))

    # Payment Transactions (verified & pending bKash/Nagad)
    db_ext.session.add(PaymentTransaction(
        tenant_id=tid,
        branch_id=bid,
        tran_id=f"{prefix_tag}DEMO-TX-001",
        student_id=first_student.id,
        gateway="bkash_manual",
        purpose="fee",
        fee_type="Monthly Tuition",
        month_name="February",
        amount=800.0,
        status="VALID",
        manual_sender_phone="01799000101",
        manual_trx_id="BK9DEMO101",
        payer_name="Guardian of Ayman Rahman",
        payer_phone="01799000101",
        fee_payment_id=created_fees[0].id if created_fees else None,
        voucher_id=created_fees[0].voucher_id if created_fees else None,
        verified_by="Demo Accountant",
        verified_at=datetime.utcnow(),
    ))
    db_ext.session.add(PaymentTransaction(
        tenant_id=tid,
        branch_id=bid,
        tran_id=f"{prefix_tag}DEMO-TX-002",
        student_id=created_students[1][0].id if len(created_students) > 1 else first_student.id,
        gateway="nagad_manual",
        purpose="fee",
        fee_type="Exam Fee",
        month_name="March",
        amount=500.0,
        status="PENDING",
        manual_sender_phone="01811223399",
        manual_trx_id="NG8DEMO202",
        payer_name="Demo Guardian",
        payer_phone="01811223399",
    ))

    # ClassRoutine, ExamRoutine & Homework (linked to first student's class & demo_teacher)
    first_sec = created_classes[0][1]
    first_subs = created_classes[0][2]
    routine_days = ["Saturday", "Sunday", "Monday"]
    for d_idx, day_name in enumerate(routine_days):
        for p_no, sub in enumerate(first_subs[:3], start=1):
            db_ext.session.add(ClassRoutine(
                tenant_id=tid,
                branch_id=bid,
                class_id=first_cls.id,
                section_id=first_sec.id,
                day_of_week=day_name,
                period_no=p_no,
                start_time=f"{8 + p_no - 1:02d}:30",
                end_time=f"{9 + p_no - 1:02d}:15",
                subject_id=sub.id,
                subject_name=sub.name,
                teacher_name="Ustad Tariqul Islam",
                room_no=f"Room {101 + d_idx}",
            ))

    for s_idx, sub in enumerate(first_subs[:3]):
        db_ext.session.add(ExamRoutine(
            tenant_id=tid,
            branch_id=bid,
            exam_id=exams[-1].id,
            class_id=first_cls.id,
            subject_id=sub.id,
            subject_name=sub.name,
            exam_date=(today + timedelta(days=10 + s_idx * 2)).strftime("%Y-%m-%d"),
            start_time="10:00",
            end_time="12:30",
            room_no="Hall A",
        ))

    # Sample Question Papers (1 Bangla Standard/CQ + 1 Madrasa Arabic RTL)
    from app.questions import STARTER_FRAMES
    bn_frame = STARTER_FRAMES['standard_bn']
    ar_frame = STARTER_FRAMES['madrasa_ar']
    db_ext.session.add(QuestionPaper(
        tenant_id=tid,
        branch_id=bid,
        title="বাংলা প্রথম পত্র — অর্ধবার্ষিক পরীক্ষা ২০২৬",
        exam_name=f"অর্ধবার্ষিক পরীক্ষা {session_year}",
        class_name="পঞ্চম শ্রেণি",
        subject_name="বাংলা",
        language_mode="bn",
        frame_type="standard_bn",
        bismillah_text=bn_frame['bismillah_text'],
        duration_text=bn_frame['duration_text'],
        full_marks=100.0,
        pass_marks=33.0,
        instructions=bn_frame['instructions'],
        paper_size="A4",
        columns_count=1,
        use_letterhead=True,
        sections_json=json.dumps(bn_frame['sections'], ensure_ascii=False),
        created_by="Demo Principal / Admin",
    ))
    db_ext.session.add(QuestionPaper(
        tenant_id=tid,
        branch_id=bid,
        title="الامتحان النصفي — القرآن والفقه (মাদ্রাসা আরবি প্রশ্নপত্র)",
        exam_name=f"الامتحان النصفي {session_year}",
        class_name="الصف الخامس",
        subject_name="القرآن والفقه",
        language_mode="ar",
        frame_type="madrasa_ar",
        bismillah_text=ar_frame['bismillah_text'],
        duration_text=ar_frame['duration_text'],
        full_marks=100.0,
        pass_marks=33.0,
        instructions=ar_frame['instructions'],
        paper_size="A4",
        columns_count=1,
        use_letterhead=True,
        sections_json=json.dumps(ar_frame['sections'], ensure_ascii=False),
        created_by="Demo Principal / Admin",
    ))

    for hw_idx, sub in enumerate(first_subs[:2], start=1):
        db_ext.session.add(Homework(
            tenant_id=tid,
            branch_id=bid,
            class_id=first_cls.id,
            section_id=first_sec.id,
            subject_id=sub.id,
            title=f"{sub.name} Practice Worksheet #{hw_idx}",
            description=f"Complete exercises 1-5 from Chapter {hw_idx} and bring notebook tomorrow.",
            due_date=(today + timedelta(days=hw_idx + 1)).strftime("%Y-%m-%d"),
            teacher_id=demo_users["demo_teacher"].id,
            teacher_name="Ustad Tariqul Islam",
        ))

    db_ext.session.commit()
    return {
        "students": len(created_students),
        "marks": total_marks,
        "classes": len(class_defs),
        "attendance_days": len(att_days),
        "receipts": len(created_fees),
        "notices": len(notice_specs),
        "gallery": len(gallery_specs),
        "admissions": len(adm_specs),
        "account_heads": len(heads_all),
        "staff": len(staff_objs),
    }


def provision_demo_sandbox(app, reset: bool = False):
    """
    Ensures an isolated `demo` SchoolTenant (ENTERPRISE, all 9 modules) exists with
    `tenants/demo/school_data.db` + rich seeded data. Returns `(demo_tenant, summary)`.
    """
    all_mods_json = json.dumps(list(ALL_MODULE_KEYS))

    with app.app_context():
        demo_tenant = SchoolTenant.query.filter_by(slug='demo').first()
        if not demo_tenant:
            demo_tenant = SchoolTenant(
                name='Sunrise Model School & Madrasa (Live Demo)',
                slug='demo',
                plan='ENTERPRISE',
                status='active',
                enabled_modules=all_mods_json,
                monthly_rate=5000.0,
            )
            db.session.add(demo_tenant)
            db.session.commit()
        else:
            changed = False
            if demo_tenant.status != 'active':
                demo_tenant.status = 'active'
                changed = True
            if demo_tenant.plan != 'ENTERPRISE':
                demo_tenant.plan = 'ENTERPRISE'
                changed = True
            if demo_tenant.enabled_modules != all_mods_json:
                demo_tenant.enabled_modules = all_mods_json
                changed = True
            if changed:
                db.session.commit()

        if not tenant_db_exists('demo'):
            provision_tenant_database(
                app,
                demo_tenant,
                admin_name='Demo Principal / Admin',
                admin_username='demo_admin',
                admin_password=os.environ.get('SB_DEMO_PASSWORD', 'demo123'),
                contact_phone='01711-000111',
            )
        else:
            sync_tenant_mirror_row(get_tenant_engine(app, 'demo'), demo_tenant)

        with tenant_db_context(app, demo_tenant):
            needs_seed = bool(
                reset
                or Student.query.count() == 0
                or WebsiteNotice.query.count() == 0
                or User.query.filter_by(username='demo_teacher').first() is None
            )
            if needs_seed:
                summary = load_one_year_demo_data(db, session_year='2026', tenant=demo_tenant)
            else:
                summary = {
                    'students': Student.query.count(),
                    'classes': ClassLevel.query.count(),
                    'already_seeded': True,
                }

        return demo_tenant, summary
