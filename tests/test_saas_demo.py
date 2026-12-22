import os
import re

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AccountHead,
    BiometricDevice,
    ClassLevel,
    ClassRoutine,
    Exam,
    ExamRoutine,
    FeePayment,
    Homework,
    OnlineAdmission,
    PaymentTransaction,
    SalaryPayment,
    SchoolTenant,
    StaffAttendance,
    StaffLeave,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    TeacherSubject,
    User,
    Voucher,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
)
from app.paths import get_tenant_db_path, tenant_db_exists
from app.services.accounting_service import (
    DEFAULT_ACCOUNT_HEADS,
    MADRASA_PRESET_ACCOUNT_HEADS,
    ensure_madrasa_account_heads,
)
from app.services.license_service import get_license_status
from app.services.tenant_service import ensure_default_tenant_and_branch, tenant_db_context
from tests.base import BaseTestCase


class TestSaasDemoAndMadrasaHeads(BaseTestCase):
    def setUp(self):
        self._saved_root_mode = os.environ.get("SB_ROOT_MODE")
        os.environ.pop("SB_ROOT_MODE", None)
        super().setUp()

    def tearDown(self):
        try:
            super().tearDown()
        finally:
            if self._saved_root_mode is None:
                os.environ.pop("SB_ROOT_MODE", None)
            else:
                os.environ["SB_ROOT_MODE"] = self._saved_root_mode

    def test_saas_showcase_routes_offline_and_calculator_payload(self):
        for path in ("/platform", "/features", "/pricing", "/demo"):
            with self.client.get(path) as resp:
                self.assertEqual(resp.status_code, 200, f"Failed GET {path}")
                html = resp.get_data(as_text=True)
                # Ensure zero external CDN links
                self.assertNotRegex(html, re.compile(r'<script[^>]+src=["\']https?://', re.I))
                self.assertNotRegex(html, re.compile(r'<link[^>]+href=["\']https?://', re.I))

        with self.client.get("/platform") as r_plat:
            html = r_plat.get_data(as_text=True)
            self.assertIn("১-ক্লিকে লাইভ ডেমো দেখুন", html)
            self.assertIn("STARTER", html)
            self.assertIn("STANDARD", html)
            self.assertIn("PRO", html)
            self.assertIn("ENTERPRISE", html)
            self.assertIn("Build Your Plan Calculator", html)
            self.assertIn("results_cards", html)
            self.assertIn("multi_branch", html)

    def test_root_mode_saas_preserves_post_lookup_and_demo_preview_home(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name="Default Home School",
                    setup_completed=True,
                    results_published=True,
                )
            )
            cls = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="Class One", class_code="30")
            db.session.add(cls)
            db.session.flush()
            db.session.add(Subject(name="Bangla", class_id=cls.id, full_marks=100))
            db.session.add(Exam(tenant_id=t1.id, branch_id=b1.id, name="1st Sem", year="2026", term_weight=25))
            db.session.add(
                Student(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    student_uid="20263001",
                    session_year="2026",
                    name_en="Default Student",
                    roll_number="01",
                    class_id=cls.id,
                    guardian_phone="01700000001",
                )
            )
            db.session.commit()
            cls_id = cls.id

        # Default (SB_ROOT_MODE unset): GET / renders school homepage
        with self.client.get("/") as r_default:
            self.assertEqual(r_default.status_code, 200)
            self.assertIn("Default Home School", r_default.get_data(as_text=True))

        # SB_ROOT_MODE=saas: GET / on default host renders SaaS landing page
        os.environ["SB_ROOT_MODE"] = "saas"
        with self.client.get("/") as r_saas:
            self.assertEqual(r_saas.status_code, 200)
            html_saas = r_saas.get_data(as_text=True)
            self.assertIn("স্মার্ট স্কুল ও মাদ্রাসা ম্যানেজমেন্ট সফটওয়্যার", html_saas)

        # POST / quick result lookup MUST still work under SB_ROOT_MODE=saas
        with self.client.post(
            "/",
            data={
                "class_id": str(cls_id),
                "roll_number": "01",
                "phone": "01700000001",
            },
        ) as r_lookup:
            self.assertEqual(r_lookup.status_code, 200)
            self.assertIn("Default Student", r_lookup.get_data(as_text=True))

    def test_one_click_demo_start_all_roles_rich_seeding_and_exit(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name="Primary Prod School",
                    setup_completed=True,
                )
            )
            db.session.commit()

        os.environ["SB_ROOT_MODE"] = "saas"

        # 1. Admin Dashboard 1-click launch
        r_admin = self.client.post(
            "/demo/start",
            data={"role": "admin", "target": "dashboard"},
            follow_redirects=True,
        )
        self.assertEqual(r_admin.status_code, 200)
        self.assertIn("Sunrise Model School", r_admin.get_data(as_text=True))

        self.assertTrue(tenant_db_exists("demo"))
        self.assertTrue(os.path.isfile(get_tenant_db_path("demo")))

        with self.app.app_context():
            # Primary DB remains completely untouched by demo records
            self.assertEqual(Student.query.count(), 0)
            demo_t = SchoolTenant.query.filter_by(slug="demo").first()
            self.assertIsNotNone(demo_t)
            self.assertEqual(demo_t.plan, "ENTERPRISE")

            with tenant_db_context(self.app, demo_t):
                self.assertEqual(Student.query.count(), 35)
                self.assertGreaterEqual(WebsiteNotice.query.count(), 5)
                self.assertEqual(WebsitePage.query.count(), 4)
                self.assertEqual(WebsiteGallery.query.count(), 6)
                self.assertEqual(OnlineAdmission.query.count(), 4)
                self.assertEqual(AccountHead.query.count(), 13)
                self.assertGreaterEqual(Voucher.query.count(), 10)
                self.assertGreaterEqual(PaymentTransaction.query.count(), 2)
                self.assertGreaterEqual(StaffProfile.query.count(), 5)
                self.assertEqual(BiometricDevice.query.filter_by(serial_number="ZK-DEMO-01").count(), 1)
                self.assertGreater(StaffAttendance.query.count(), 0)
                self.assertGreater(StaffLeave.query.count(), 0)
                self.assertGreater(SalaryPayment.query.count(), 0)
                self.assertGreater(ClassRoutine.query.count(), 0)
                self.assertGreater(ExamRoutine.query.count(), 0)
                self.assertGreater(Homework.query.count(), 0)
                self.assertGreater(TeacherSubject.query.count(), 0)

                # Demo sandbox is exempt from 7-day trial expiration even if trial_started_at is old
                demo_setting = SystemSetting.query.first()
                self.assertTrue(demo_setting.is_demo_mode)
                demo_setting.trial_started_at = "2020-01-01"
                db.session.commit()
                lic = get_license_status(setting=demo_setting, db_ext=db)
                self.assertFalse(lic["trial_expired"])

                # Demo gallery image path exists and serves 200
                gal = WebsiteGallery.query.first()
                self.assertTrue(gal.image_path.startswith("uploads/"))
                gal_img_rel = gal.image_path

        # Even with SB_ROOT_MODE=saas, GET / while preview_tenant_slug='demo' renders demo school homepage
        with self.client.get("/") as r_demo_home:
            self.assertEqual(r_demo_home.status_code, 200)
            home_html = r_demo_home.get_data(as_text=True)
            self.assertIn("Sunrise Model School", home_html)
            self.assertIn("Quick Result Lookup", home_html)

        with self.client.get(f"/static/{gal_img_rel}") as r_gal_img:
            self.assertEqual(r_gal_img.status_code, 200)

        # 2. Teacher Portal 1-click launch
        with self.client.post("/demo/start", data={"role": "teacher", "target": "teacher"}, follow_redirects=True) as r_teach:
            self.assertEqual(r_teach.status_code, 200)
            t_html = r_teach.get_data(as_text=True)
            self.assertIn("Ustad Tariqul Islam", t_html)
            self.assertIn("Practice Worksheet", t_html)

        # 3. Parent Portal 1-click launch
        with self.client.post("/demo/start", data={"role": "parent", "target": "parent"}, follow_redirects=True) as r_par:
            self.assertEqual(r_par.status_code, 200)
            p_html = r_par.get_data(as_text=True)
            self.assertIn("Ayman Rahman", p_html)
            self.assertIn("Practice Worksheet", p_html)

        # 4. Accountant Portal 1-click launch
        with self.client.post("/demo/start", data={"role": "accountant", "target": "accounting"}, follow_redirects=True) as r_acc:
            self.assertEqual(r_acc.status_code, 200)
            a_html = r_acc.get_data(as_text=True)
            self.assertIn("Donation", a_html)

        # 5. Reset demo sandbox works cleanly
        with self.client.post(
            "/demo/start",
            data={"role": "admin", "target": "dashboard", "reset": "1"},
            follow_redirects=True,
        ) as r_reset:
            self.assertEqual(r_reset.status_code, 200)

        # 6. Exit demo clears session and returns to /platform
        with self.client.get("/demo/exit", follow_redirects=False) as r_exit:
            self.assertEqual(r_exit.status_code, 302)
            self.assertTrue(r_exit.headers.get("Location", "").endswith("/platform"))
        with self.client.session_transaction() as sess:
            self.assertIsNone(sess.get("preview_tenant_slug"))
            self.assertIsNone(sess.get("_auth_tenant_slug"))

    def test_madrasa_preset_account_heads_idempotent_and_route(self):
        self.assertEqual(len(DEFAULT_ACCOUNT_HEADS), 8)
        self.assertEqual(len(MADRASA_PRESET_ACCOUNT_HEADS), 5)

        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name="Madrasa Test",
                    setup_completed=True,
                )
            )
            db.session.add(
                User(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    name="Admin",
                    username="m_admin",
                    password_hash=generate_password_hash("pass123"),
                    role="admin",
                )
            )
            db.session.commit()

            heads_first = ensure_madrasa_account_heads(tenant_id=t1.id, branch_id=b1.id)
            self.assertEqual(len(heads_first), 13)
            heads_second = ensure_madrasa_account_heads(tenant_id=t1.id, branch_id=b1.id)
            self.assertEqual(len(heads_second), 13)
            names = {h.name for h in heads_second}
            for expected in (
                "Donation & Sadaqah",
                "Zakat & Fitrah Fund",
                "Lillah Boarding Fee",
                "Boarding & Kitchen (Khoraki)",
                "Bazar & Mess Expense",
            ):
                self.assertIn(expected, names)

        # Also test /accounting/heads POST action='load_madrasa_heads'
        self.client.post("/login", data={"username": "m_admin", "password": "pass123"})
        with self.client.post(
            "/accounting/heads",
            data={"action": "load_madrasa_heads"},
            follow_redirects=True,
        ) as r_heads:
            self.assertEqual(r_heads.status_code, 200)
            html = r_heads.get_data(as_text=True)
            self.assertIn("Zakat &amp; Fitrah Fund", html)
            self.assertIn("Bazar &amp; Mess Expense", html)
