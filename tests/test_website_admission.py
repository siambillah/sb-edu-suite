import io

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    ClassLevel,
    Exam,
    OnlineAdmission,
    SchoolTenant,
    StaffProfile,
    Student,
    SystemSetting,
    User,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
)
from app.services.tenant_service import ensure_default_tenant_and_branch
from app.website import build_public_site_home_context
from tests.base import BaseTestCase


class TestWebsiteAndAdmission(BaseTestCase):
    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def _seed_school_data(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    school_name="Sunrise Public School",
                    school_address="Mirpur, Dhaka",
                    website_tagline="Quality Education for All",
                    principal_name="Dr. Hasan",
                    principal_message="Welcome to Sunrise.",
                    results_published=True,
                    setup_completed=True,
                )
            )
            cls = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="One", class_code="30")
            exam = Exam(tenant_id=t1.id, branch_id=b1.id, name="Final Exam", year="2026", term_weight=50)
            admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Admin User",
                username="admin1",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            teacher = StaffProfile(
                tenant_id=t1.id,
                branch_id=b1.id,
                staff_code="STF-001",
                name="Teacher Rahman",
                designation="Senior Teacher",
                department="Teaching",
                is_active=True,
            )
            notice = WebsiteNotice(
                tenant_id=t1.id,
                branch_id=b1.id,
                title="Annual Sports Day",
                title_bn="বার্ষিক ক্রীড়া প্রতিযোগিতা",
                category="Event",
                content="Sports day on 20th March.",
                is_pinned=True,
                is_published=True,
                published_at="2026-03-01",
            )
            gallery = WebsiteGallery(
                tenant_id=t1.id,
                branch_id=b1.id,
                title="Main Building",
                category="Campus",
                image_path="img/avatar_neutral.svg",
                sort_order=1,
            )
            db.session.add_all([cls, exam, admin, teacher, notice, gallery])
            db.session.commit()
            return {
                "t1_id": t1.id,
                "b1_id": b1.id,
                "cls_id": cls.id,
                "exam_id": exam.id,
                "notice_id": notice.id,
                "gallery_id": gallery.id,
            }

    def test_public_website_routes_and_home_context_accessible_without_login(self):
        ids = self._seed_school_data()

        public_paths = [
            "/notices",
            f"/notices/{ids['notice_id']}",
            "/teachers",
            "/gallery",
            "/admission",
            "/admission/status",
            "/results",
            "/page/about",
            "/page/principal",
            "/page/history",
            "/page/contact",
        ]
        for path in public_paths:
            with self.client.get(path) as resp:
                self.assertEqual(resp.status_code, 200, f"Public route {path} failed")

        with self.client.get("/page/nonexistent-slug-xyz") as missing_resp:
            self.assertEqual(missing_resp.status_code, 404)

        with self.app.test_request_context("/"):
            self.app.preprocess_request()
            ctx = build_public_site_home_context()
            self.assertEqual(ctx["stats"]["teachers"], 1)
            self.assertEqual(ctx["stats"]["classes"], 1)
            self.assertEqual(len(ctx["notices"]), 1)
            self.assertEqual(len(ctx["gallery_items"]), 1)

    def test_online_admission_submit_status_approve_idempotent_and_reject(self):
        ids = self._seed_school_data()

        # Submit application publicly without login
        with self.client.post(
            "/admission",
            data={
                "applicant_name": "Nusrat Jahan",
                "applicant_name_bn": "নুসরাত জাহান",
                "class_id": str(ids["cls_id"]),
                "session_year": "2026",
                "phone": "01711223344",
                "father_name": "Kamrul Hasan",
                "mother_name": "Salma Begum",
                "gender": "Female",
            },
            follow_redirects=False,
        ) as post_resp:
            self.assertEqual(post_resp.status_code, 302)

        with self.app.app_context():
            adm = OnlineAdmission.query.filter_by(applicant_name="Nusrat Jahan").first()
            self.assertIsNotNone(adm)
            self.assertEqual(adm.status, "Pending")
            self.assertTrue(adm.tracking_no.startswith("ADM-2026-"))
            adm_id = adm.id
            tracking_no = adm.tracking_no

        # Public status lookup succeeds with matching phone, fails with wrong phone
        with self.client.get(f"/admission/status?tracking_no={tracking_no}&phone=01711223344") as ok_status:
            self.assertEqual(ok_status.status_code, 200)
            html = ok_status.get_data(as_text=True)
            self.assertIn("Nusrat Jahan", html)
            self.assertIn("Pending", html)

        with self.client.get(f"/admission/status?tracking_no={tracking_no}&phone=01999999999") as bad_status:
            self.assertEqual(bad_status.status_code, 200)
            self.assertNotIn("Nusrat Jahan", bad_status.get_data(as_text=True))

        # Admin 1-click approve creates Student + valid student_uid
        self._login("admin1")
        with self.client.post(f"/admin/website/admissions/{adm_id}/approve", follow_redirects=False) as app1:
            self.assertEqual(app1.status_code, 302)

        with self.app.app_context():
            adm_refreshed = db.session.get(OnlineAdmission, adm_id)
            self.assertEqual(adm_refreshed.status, "Approved")
            self.assertIsNotNone(adm_refreshed.student_id)
            st = db.session.get(Student, adm_refreshed.student_id)
            self.assertIsNotNone(st)
            self.assertEqual(st.name_en, "Nusrat Jahan")
            self.assertEqual(st.student_uid, "20263001")
            self.assertEqual(Student.query.count(), 1)

        # Repeat approve POST must be idempotent (no duplicate Student)
        with self.client.post(f"/admin/website/admissions/{adm_id}/approve", follow_redirects=False) as app2:
            self.assertEqual(app2.status_code, 302)
        with self.app.app_context():
            self.assertEqual(Student.query.count(), 1)

        # Rejecting an already Approved admission must NOT overwrite status
        self.client.post(f"/admin/website/admissions/{adm_id}/reject")
        with self.app.app_context():
            self.assertEqual(db.session.get(OnlineAdmission, adm_id).status, "Approved")

        # Second application can be rejected cleanly
        self.client.get("/logout")
        self.client.post(
            "/admission",
            data={
                "applicant_name": "Tareq Aziz",
                "class_id": str(ids["cls_id"]),
                "session_year": "2026",
                "phone": "01811002233",
            },
        )
        with self.app.app_context():
            adm2 = OnlineAdmission.query.filter_by(applicant_name="Tareq Aziz").first()
            adm2_id = adm2.id

        self._login("admin1")
        self.client.post(f"/admin/website/admissions/{adm2_id}/reject", data={"remarks": "Incomplete form"})
        with self.app.app_context():
            adm2_after = db.session.get(OnlineAdmission, adm2_id)
            self.assertEqual(adm2_after.status, "Rejected")
            self.assertIsNone(adm2_after.student_id)

    def test_admin_website_cms_notices_and_gallery(self):
        self._seed_school_data()
        self._login("admin1")

        # Update CMS settings & custom about page
        with self.client.post(
            "/admin/website",
            data={
                "website_tagline": "Updated Excellence Tagline",
                "principal_name": "Prof. Karim",
                "slug": "about",
                "title": "About Sunrise",
                "content": "Founded in 2010.",
            },
            follow_redirects=True,
        ) as cms_resp:
            self.assertEqual(cms_resp.status_code, 200)

        with self.client.get("/page/about") as about_resp:
            self.assertEqual(about_resp.status_code, 200)
            self.assertIn("Founded in 2010.", about_resp.get_data(as_text=True))

        # Add & delete notice
        self.client.post(
            "/admin/website/notices",
            data={"title": "Eid Holiday", "category": "Holiday", "content": "Closed next week."},
        )
        with self.app.app_context():
            n = WebsiteNotice.query.filter_by(title="Eid Holiday").first()
            self.assertIsNotNone(n)
            n_id = n.id
        self.client.post(f"/admin/website/notices/{n_id}/delete")
        with self.app.app_context():
            n_del = db.session.get(WebsiteNotice, n_id)
            self.assertIsNotNone(n_del)
            self.assertIsNotNone(n_del.deleted_at)

        # Upload gallery photo & delete
        self.client.post(
            "/admin/website/gallery",
            data={
                "title": "Science Lab",
                "category": "Campus",
                "image": (io.BytesIO(b"\x89PNG\r\n\x1a\nfake"), "lab.png"),
            },
            content_type="multipart/form-data",
        )
        with self.app.app_context():
            g_item = WebsiteGallery.query.filter_by(title="Science Lab").first()
            self.assertIsNotNone(g_item)
            g_id = g_item.id
        self.client.post(f"/admin/website/gallery/{g_id}/delete")
        with self.app.app_context():
            g_del = db.session.get(WebsiteGallery, g_id)
            self.assertIsNotNone(g_del)
            self.assertIsNotNone(g_del.deleted_at)

    def test_cross_tenant_website_and_admission_idor(self):
        ids = self._seed_school_data()
        with self.app.app_context():
            adm = OnlineAdmission(
                tenant_id=ids["t1_id"],
                branch_id=ids["b1_id"],
                tracking_no="ADM-2026-0099",
                session_year="2026",
                class_id=ids["cls_id"],
                applicant_name="T1 Applicant",
                phone="01700000099",
                status="Pending",
            )
            db.session.add(adm)

            t2 = SchoolTenant(name="Second School", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            db.session.add(SystemSetting(tenant_id=t2.id, school_name="Second School", setup_completed=True))
            admin2 = User(
                tenant_id=t2.id,
                name="Admin Two",
                username="admin2",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            db.session.add(admin2)
            db.session.commit()
            adm_id = adm.id

        # Public notice from Tenant 1 returns 404 on Tenant 2 host
        with self.client.get(f"/notices/{ids['notice_id']}", headers={"Host": "school2.example.com"}) as resp:
            self.assertEqual(resp.status_code, 404)

        self._login("admin2", host="school2.example.com")
        for path in (
            f"/admin/website/admissions/{adm_id}/approve",
            f"/admin/website/admissions/{adm_id}/reject",
            f"/admin/website/notices/{ids['notice_id']}/delete",
            f"/admin/website/gallery/{ids['gallery_id']}/delete",
        ):
            with self.client.post(path, headers={"Host": "school2.example.com"}) as r:
                self.assertEqual(r.status_code, 404, f"Expected 404 on cross-tenant {path}")
