import json
import os
from unittest.mock import MagicMock, patch
import urllib.error

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AccountHead,
    Attendance,
    Branch,
    ClassLevel,
    ClassRoutine,
    Exam,
    ExamRoutine,
    FeePayment,
    Homework,
    NotificationLog,
    SchoolTenant,
    Section,
    StaffLeave,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    TeacherSubject,
    User,
    WebsiteNotice,
)
from app.paths import get_bundle_root
from app.services.notification_service import send_sms
from app.services.tenant_service import ensure_default_tenant_and_branch, tenant_db_context
from tests.base import BaseTestCase


class TestPWAPortalsAndSuperAdmin(BaseTestCase):
    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def _seed_portal_data(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    school_name="Portal Academy",
                    school_address="Dhaka",
                    results_published=True,
                    setup_completed=True,
                )
            )
            super_admin = User(
                tenant_id=None,
                branch_id=b1.id,
                name="Platform Admin",
                username="superadmin1",
                password_hash=generate_password_hash("pass123"),
                role="superadmin",
            )
            teacher_u = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Salma Teacher",
                username="teach1",
                password_hash=generate_password_hash("pass123"),
                role="teacher",
            )
            parent_u = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Parent User",
                username="20263001",
                password_hash=generate_password_hash("pass123"),
                role="parent",
                phone="01712345678",
            )
            db.session.add_all([super_admin, teacher_u, parent_u])
            db.session.flush()

            cls = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="One", class_code="30")
            db.session.add(cls)
            db.session.flush()

            sec = Section(name="A", class_id=cls.id)
            sub = Subject(name="Mathematics", class_id=cls.id, full_marks=100)
            exam = Exam(tenant_id=t1.id, branch_id=b1.id, name="Mid Term", year="2026", term_weight=25)
            db.session.add_all([sec, sub, exam])
            db.session.flush()

            db.session.add(TeacherSubject(tenant_id=t1.id, branch_id=b1.id, user_id=teacher_u.id, class_id=cls.id, subject_id=sub.id))
            staff = StaffProfile(
                tenant_id=t1.id,
                branch_id=b1.id,
                user_id=teacher_u.id,
                staff_code="STF-001",
                name="Salma Teacher",
                basic_salary=20000.0,
            )
            student = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid="20263001",
                session_year="2026",
                name_en="Arif Hasan",
                roll_number="01",
                class_id=cls.id,
                section_id=sec.id,
                phone="01712345678",
                guardian_phone="01812345678",
            )
            db.session.add_all([staff, student])
            db.session.flush()

            db.session.add(Attendance(tenant_id=t1.id, branch_id=b1.id, student_id=student.id, class_id=cls.id, date="2026-05-01", status="Present"))
            db.session.add(
                FeePayment(
                    tenant_id=t1.id, branch_id=b1.id, receipt_no="RCP-2026-0001",
                    student_id=student.id, fee_type="Monthly Tuition",
                    amount=1000.0, paid_amount=1000.0, payment_date="2026-05-02",
                )
            )
            db.session.add(
                WebsiteNotice(
                    tenant_id=t1.id, branch_id=b1.id, title="Summer Vacation",
                    is_published=True, published_at="2026-05-01",
                )
            )
            db.session.add(
                StaffLeave(
                    tenant_id=t1.id, branch_id=b1.id, staff_id=staff.id,
                    leave_type="Casual", start_date="2026-05-10", end_date="2026-05-10",
                    total_days=1, status="Pending",
                )
            )
            db.session.commit()
            return {
                "t1_id": t1.id,
                "b1_id": b1.id,
                "cls_id": cls.id,
                "sec_id": sec.id,
                "sub_id": sub.id,
                "exam_id": exam.id,
                "student_id": student.id,
            }

    def test_pwa_static_assets_valid_files(self):
        static_dir = os.path.join(get_bundle_root(), "app", "static")
        manifest_path = os.path.join(static_dir, "manifest.json")
        sw_path = os.path.join(static_dir, "sw.js")
        icon192_path = os.path.join(static_dir, "img", "pwa-192.png")
        icon512_path = os.path.join(static_dir, "img", "pwa-512.png")

        for p in (manifest_path, sw_path, icon192_path, icon512_path):
            self.assertTrue(os.path.isfile(p), f"Missing PWA asset: {p}")

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest.get("start_url"), "/")
        self.assertEqual(manifest.get("display"), "standalone")
        self.assertGreaterEqual(len(manifest.get("icons", [])), 2)

        with open(sw_path, "r", encoding="utf-8") as f:
            sw_text = f.read()
        self.assertIn("CACHE_NAME", sw_text)
        self.assertIn("addEventListener('fetch'", sw_text)

        for icon_path in (icon192_path, icon512_path):
            with open(icon_path, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

        # Static serving via /static/
        with self.client.get("/static/manifest.json") as r_m:
            self.assertEqual(r_m.status_code, 200)
        with self.client.get("/static/sw.js") as r_s:
            self.assertEqual(r_s.status_code, 200)

    def test_pwa_root_endpoints_if_registered(self):
        if "main.pwa_manifest" not in self.app.view_functions or "main.pwa_sw" not in self.app.view_functions:
            self.skipTest("M3 /manifest.json and /sw.js routes not yet wired in app/routes.py")

        with self.client.get("/manifest.json") as r_m:
            self.assertEqual(r_m.status_code, 200)
            self.assertIn("manifest+json", r_m.content_type)
            data = json.loads(r_m.get_data(as_text=True))
            self.assertEqual(data["start_url"], "/")

        with self.client.get("/sw.js") as r_sw:
            self.assertEqual(r_sw.status_code, 200)
            self.assertIn("javascript", r_sw.content_type)
            self.assertEqual(r_sw.headers.get("Service-Worker-Allowed"), "/")
            self.assertEqual(r_sw.headers.get("Cache-Control"), "no-cache")

    def test_teacher_portal_homework_and_routines_crud_and_idor(self):
        ids = self._seed_portal_data()
        self._login("teach1")

        # Teacher portal dashboard
        with self.client.get("/portal/teacher") as dash:
            self.assertEqual(dash.status_code, 200)
            html = dash.get_data(as_text=True)
            self.assertIn("Mathematics", html)

        # Post homework
        with self.client.post(
            "/portal/homework",
            data={
                "title": "Chapter 3 Exercises",
                "class_id": str(ids["cls_id"]),
                "section_id": str(ids["sec_id"]),
                "subject_id": str(ids["sub_id"]),
                "due_date": "2026-05-15",
                "description": "Solve problems 1 to 10",
            },
            follow_redirects=True,
        ) as hw_post:
            self.assertEqual(hw_post.status_code, 200)
            self.assertIn("Chapter 3 Exercises", hw_post.get_data(as_text=True))

        with self.app.app_context():
            hw = Homework.query.filter_by(title="Chapter 3 Exercises").first()
            self.assertIsNotNone(hw)
            hw_id = hw.id

        # Add Class Routine & Exam Routine
        self.client.post(
            "/academic/routines",
            data={
                "action": "add_class_routine",
                "class_id": str(ids["cls_id"]),
                "section_id": str(ids["sec_id"]),
                "day_of_week": "Sunday",
                "period_no": "1",
                "start_time": "09:00",
                "end_time": "09:45",
                "subject_id": str(ids["sub_id"]),
                "teacher_name": "Salma Teacher",
                "room_no": "101",
            },
        )
        self.client.post(
            "/academic/routines",
            data={
                "action": "add_exam_routine",
                "exam_id": str(ids["exam_id"]),
                "class_id": str(ids["cls_id"]),
                "subject_id": str(ids["sub_id"]),
                "exam_date": "2026-06-10",
                "start_time": "10:00",
                "end_time": "12:00",
                "room_no": "Hall-1",
            },
        )

        with self.app.app_context():
            cr = ClassRoutine.query.filter_by(class_id=ids["cls_id"]).first()
            er = ExamRoutine.query.filter_by(exam_id=ids["exam_id"]).first()
            self.assertIsNotNone(cr)
            self.assertIsNotNone(er)
            self.assertEqual(cr.subject_name, "Mathematics")
            self.assertEqual(er.room_no, "Hall-1")
            cr_id, er_id = cr.id, er.id

        # Cross-tenant IDOR check: Tenant 2 admin gets 404 deleting Tenant 1's homework or routines
        with self.app.app_context():
            t2 = SchoolTenant(name="Other School", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            db.session.add(SystemSetting(tenant_id=t2.id, school_name="Other School", setup_completed=True))
            db.session.add(
                User(
                    tenant_id=t2.id, name="T2 Admin", username="admin2",
                    password_hash=generate_password_hash("pass123"), role="admin",
                )
            )
            db.session.commit()

        self.client.get("/logout")
        self._login("admin2", host="school2.example.com")
        for del_path in (
            f"/portal/homework/{hw_id}/delete",
            f"/academic/routines/class/{cr_id}/delete",
            f"/academic/routines/exam/{er_id}/delete",
        ):
            with self.client.post(del_path, headers={"Host": "school2.example.com"}) as r_idor:
                self.assertEqual(r_idor.status_code, 404)

        # Original teacher can delete their own homework & routines
        self.client.get("/logout")
        self._login("teach1")
        self.client.post(f"/portal/homework/{hw_id}/delete")
        self.client.post(f"/academic/routines/class/{cr_id}/delete")
        self.client.post(f"/academic/routines/exam/{er_id}/delete")
        with self.app.app_context():
            self.assertIsNone(db.session.get(Homework, hw_id))
            self.assertIsNone(db.session.get(ClassRoutine, cr_id))
            self.assertIsNone(db.session.get(ExamRoutine, er_id))

    def test_parent_guardian_portal_lookup_reset_and_authenticated(self):
        ids = self._seed_portal_data()
        with self.app.app_context():
            db.session.add(
                Homework(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    class_id=ids["cls_id"], section_id=ids["sec_id"],
                    title="Read Page 12", due_date="2026-05-20",
                )
            )
            db.session.add(
                ClassRoutine(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    class_id=ids["cls_id"], day_of_week="Monday", period_no=2,
                    subject_name="Mathematics",
                )
            )
            db.session.commit()

        # Wrong phone fails verification
        with self.client.post(
            "/portal/guardian",
            data={"student_uid": "20263001", "phone": "01999999999"},
            follow_redirects=True,
        ) as bad_resp:
            self.assertEqual(bad_resp.status_code, 200)
            self.assertNotIn("Arif Hasan", bad_resp.get_data(as_text=True))

        # Matching student_uid + guardian_phone logs session into portal
        with self.client.post(
            "/portal/guardian",
            data={"student_uid": "20263001", "phone": "01812345678"},
            follow_redirects=True,
        ) as ok_resp:
            self.assertEqual(ok_resp.status_code, 200)
            html = ok_resp.get_data(as_text=True)
            self.assertIn("Arif Hasan", html)
            self.assertIn("Read Page 12", html)
            self.assertIn("RCP-2026-0001", html)
            self.assertIn("Summer Vacation", html)

        # ?reset=1 clears guardian session
        with self.client.get("/portal/parent?reset=1", follow_redirects=True) as reset_resp:
            self.assertEqual(reset_resp.status_code, 200)
            self.assertNotIn("Read Page 12", reset_resp.get_data(as_text=True))

        # Logged-in parent/student user resolves child automatically
        self._login("20263001")
        with self.client.get("/portal/parent") as auth_resp:
            self.assertEqual(auth_resp.status_code, 200)
            self.assertIn("Arif Hasan", auth_resp.get_data(as_text=True))

        # Parent cannot access teacher portal (redirects to parent/guardian portal)
        with self.client.get("/portal/teacher", follow_redirects=False) as redir:
            self.assertEqual(redir.status_code, 302)
            self.assertTrue(
                redir.headers.get("Location", "").endswith(("/portal/parent", "/portal/guardian"))
            )

    def test_superadmin_tenants_suspension_update_and_branches(self):
        self._seed_portal_data()
        self._login("superadmin1")

        # Create new SaaS tenant via SuperAdmin
        with self.client.post(
            "/superadmin/tenants",
            data={
                "name": "Greenfield Model School",
                "slug": "greenfield",
                "custom_domain": "www.greenfield.edu.bd",
                "plan": "PRO",
                "max_students": "500",
                "expires_at": "2027-12-31",
                "contact_phone": "01755556666",
                "admin_username": "greenfield_admin",
                "admin_password": "secret123",
            },
            follow_redirects=True,
        ) as create_resp:
            self.assertEqual(create_resp.status_code, 200)
            self.assertIn("Greenfield Model School", create_resp.get_data(as_text=True))

        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="greenfield").first()
            self.assertIsNotNone(t)
            self.assertEqual(t.status, "active")
            self.assertEqual(t.max_students, 500)
            self.assertIsNone(User.query.filter_by(username="greenfield_admin").first())
            self.assertEqual(AccountHead.query.filter_by(tenant_id=t.id).count(), 0)
            with tenant_db_context(self.app, t):
                self.assertIsNotNone(User.query.filter_by(username="greenfield_admin", tenant_id=t.id).first())
                self.assertEqual(AccountHead.query.filter_by(tenant_id=t.id).count(), 8)
            t_id = t.id

        # Update tenant plan & max_students
        self.client.post(
            f"/superadmin/tenants/{t_id}/update",
            data={
                "name": "Greenfield International",
                "plan": "ENTERPRISE",
                "custom_domain": "www.greenfield.edu.bd",
                "max_students": "1200",
                "expires_at": "2028-01-01",
            },
        )
        with self.app.app_context():
            t_upd = db.session.get(SchoolTenant, t_id)
            self.assertEqual(t_upd.name, "Greenfield International")
            self.assertEqual(t_upd.plan, "ENTERPRISE")
            self.assertEqual(t_upd.max_students, 1200)

        # Toggle status -> suspended -> tenant subdomain returns 503
        self.client.post(f"/superadmin/tenants/{t_id}/toggle-status")
        with self.app.app_context():
            self.assertEqual(db.session.get(SchoolTenant, t_id).status, "suspended")

        with self.client.get("/results", headers={"Host": "greenfield.example.com"}) as susp_resp:
            self.assertEqual(susp_resp.status_code, 503)

        # Toggle status back -> active -> /results returns 200
        self.client.post(f"/superadmin/tenants/{t_id}/toggle-status")
        with self.client.get("/results", headers={"Host": "greenfield.example.com"}) as ok_resp:
            self.assertEqual(ok_resp.status_code, 200)

        # Branch Manager & Switcher
        self.client.post(
            "/superadmin/branches",
            data={"name": "South Campus", "code": "SOUTH", "address": "Uttara"},
        )
        with self.app.app_context():
            south = Branch.query.filter_by(code="SOUTH").first()
            self.assertIsNotNone(south)
            south_id = south.id

        self.client.post("/superadmin/switch-branch", data={"branch_id": str(south_id)})
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("active_branch_id"), south_id)

        self.client.post("/superadmin/switch-branch", data={"branch_id": "all"})
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("active_branch_id"), "all")

        # Secondary tenant admin cannot access /superadmin/tenants
        self.client.get("/logout")
        self._login("greenfield_admin", password="secret123", host="greenfield.example.com")
        with self.client.get("/superadmin/tenants", headers={"Host": "greenfield.example.com"}, follow_redirects=False) as deny_resp:
            self.assertEqual(deny_resp.status_code, 302)

    def test_send_sms_logs_without_crashing_on_unreachable_gateway(self):
        ids = self._seed_portal_data()
        with self.app.app_context():
            # 1. No gateway configured -> logged locally
            log1 = send_sms("01711000111", "Exam starts tomorrow.", tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            self.assertEqual(log1.status, "logged")
            self.assertEqual(log1.recipient, "01711000111")

            # 2. Unreachable gateway -> safely catches network failure and logs 'failed'
            setting = SystemSetting.query.filter_by(tenant_id=ids["t1_id"]).first()
            setting.sms_gateway_url = "https://sms.invalid.local/send?to={to}&msg={message}"
            setting.sms_api_key = "k123"
            db.session.commit()

            with patch("app.services.notification_service.urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
                log2 = send_sms("01711000222", "Fee due reminder.", setting=setting, tenant_id=ids["t1_id"])
            self.assertEqual(log2.status, "failed")
            self.assertIn("Gateway error", log2.provider_response)

            # 3. Successful mocked HTTP 200 dispatch -> logs 'sent'
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = b'{"ok":true}'
            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value = mock_resp
            mock_ctx.__exit__.return_value = False

            with patch("app.services.notification_service.urllib.request.urlopen", return_value=mock_ctx):
                log3 = send_sms("01711000333", "Result published!", setting=setting, tenant_id=ids["t1_id"])
            self.assertEqual(log3.status, "sent")
            self.assertIn("HTTP 200", log3.provider_response)
            self.assertEqual(NotificationLog.query.count(), 3)
