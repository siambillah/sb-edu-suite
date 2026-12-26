import io
import unittest

from PIL import Image
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Branch,
    CommitteeGroup,
    CommitteeMember,
    PlatformSetting,
    SchoolTenant,
    SystemSetting,
    User,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
)
from app.services.tenant_service import tenant_db_context
from tests.base import BaseTestCase


def _make_png():
    buf = io.BytesIO()
    Image.new("RGB", (120, 90), color=(40, 120, 80)).save(buf, format="PNG")
    buf.seek(0)
    return buf


class TestPhase5GovernanceAndRBAC(BaseTestCase):
    def _seed_users_and_tenant(self):
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="default").first()
            b = Branch.query.filter_by(tenant_id=t.id).first() if t else Branch.query.first()
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(
                    tenant_id=t.id if t else 1,
                    branch_id=b.id if b else 1,
                    school_name="Al-Hikmah Academy",
                    setup_completed=True,
                )
                db.session.add(s)
            else:
                s.school_name = "Al-Hikmah Academy"
                s.setup_completed = True

            users = [
                ("superadmin", "superadmin", None),
                ("inst_admin", "admin", t.id),
                ("inst_admin2", "admin", t.id),
                ("editor1", "editor", t.id),
                ("creator1", "content_creator", t.id),
                ("creator2", "content_creator", t.id),
                ("teacher1", "teacher", t.id),
                ("accountant1", "accountant", t.id),
            ]
            created = {}
            for uname, role, tid in users:
                u = User.query.filter_by(username=uname).first()
                if not u:
                    u = User(
                        tenant_id=tid,
                        branch_id=b.id if b else None,
                        name=f"{uname.title()} User",
                        username=uname,
                        password_hash=generate_password_hash("Pass1234!"),
                        role=role,
                        is_active=True,
                        must_change_password=False,
                    )
                    db.session.add(u)
                    db.session.flush()
                created[uname] = u.id
            db.session.commit()
            return t.id, b.id, created

    def _login(self, client, username, password="Pass1234!", host=None):
        headers = {"Host": host} if host else {}
        return client.post(
            "/login",
            data={"username": username, "password": password},
            headers=headers,
            follow_redirects=False,
        )

    # ------------------------------------------------------------------
    # 1. SuperAdmin Platform Settings: Footer, Copyright, White-Label, Banner & Maintenance
    # ------------------------------------------------------------------
    def test_platform_footer_whitelabel_banner_and_maintenance(self):
        self._seed_users_and_tenant()
        sa = self.app.test_client()
        adm = self.app.test_client()
        pub = self.app.test_client()

        self.assertEqual(self._login(sa, "superadmin").status_code, 302)
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Institution admin cannot access /superadmin/platform-settings
        r_deny = adm.get("/superadmin/platform-settings", follow_redirects=False)
        self.assertEqual(r_deny.status_code, 302)

        # SuperAdmin configures manual copyright year range, custom text, and white-label mode
        r_save = sa.post(
            "/superadmin/platform-settings",
            data={
                "section": "footer",
                "copyright_year_mode": "manual",
                "copyright_year_text": "2025-2027",
                "footer_copyright_text": "Al-Hikmah Global Trust",
                "powered_by_name": "SB EduSuite",
                # Omit show_powered_by, show_platform_link, show_developer_credit -> White-label!
            },
            follow_redirects=True,
        )
        self.assertEqual(r_save.status_code, 200)

        # Verify Public Website, Admin Dashboard & Login page all reflect manual year & white-label
        pub_html = pub.get("/").get_data(as_text=True)
        self.assertIn("2025-2027", pub_html)
        self.assertIn("Al-Hikmah Global Trust", pub_html)
        self.assertNotIn("Powered by", pub_html)
        self.assertNotIn("SB EduSuite Platform", pub_html)

        dash_html = adm.get("/dashboard").get_data(as_text=True)
        self.assertIn("2025-2027", dash_html)
        self.assertIn("Al-Hikmah Global Trust", dash_html)
        self.assertNotIn("Siam Billah", dash_html)

        login_html = pub.get("/login").get_data(as_text=True)
        self.assertIn("2025-2027", login_html)
        self.assertIn("Al-Hikmah Global Trust", login_html)
        self.assertNotIn("Siam Billah", login_html)

        # Enable Global Announcement Banner -> appears on Admin Dashboard
        sa.post(
            "/superadmin/platform-settings",
            data={
                "section": "announcement",
                "announcement_enabled": "1",
                "announcement_level": "warning",
                "announcement_text": "Scheduled server upgrade tonight at 11 PM.",
                "announcement_link_url": "/settings",
                "announcement_link_label": "Check Now",
            },
            follow_redirects=True,
        )
        dash_with_banner = adm.get("/dashboard").get_data(as_text=True)
        self.assertIn("Scheduled server upgrade tonight at 11 PM.", dash_with_banner)
        self.assertIn("Check Now", dash_with_banner)

        # Enable Global Maintenance Mode -> public & institution admin get 503; SuperAdmin & /login still work!
        sa.post(
            "/superadmin/platform-settings",
            data={
                "section": "maintenance",
                "maintenance_enabled": "1",
                "maintenance_title": "System Upgrade",
                "maintenance_message": "We are upgrading servers.",
                "maintenance_eta": "11:30 PM",
            },
            follow_redirects=True,
        )
        r_pub_m = pub.get("/")
        self.assertEqual(r_pub_m.status_code, 503)
        self.assertIn("System Upgrade", r_pub_m.get_data(as_text=True))
        self.assertIn("11:30 PM", r_pub_m.get_data(as_text=True))

        r_adm_m = adm.get("/dashboard")
        self.assertEqual(r_adm_m.status_code, 503)

        # /login remains accessible and SuperAdmin bypasses maintenance
        self.assertEqual(pub.get("/login").status_code, 200)
        self.assertEqual(sa.get("/superadmin/platform-settings").status_code, 200)
        self.assertEqual(sa.get("/dashboard").status_code, 200)

        # Turn Maintenance OFF -> public returns 200 again
        sa.post("/superadmin/platform-settings", data={"section": "maintenance"}, follow_redirects=True)
        self.assertEqual(pub.get("/").status_code, 200)

    # ------------------------------------------------------------------
    # 2. Technical & Danger-Zone Locks + Per-Tenant Delegation
    # ------------------------------------------------------------------
    def test_danger_zone_and_technical_locks_with_delegation(self):
        t_id, _, _ = self._seed_users_and_tenant()
        sa = self.app.test_client()
        adm = self.app.test_client()
        self.assertEqual(self._login(sa, "superadmin").status_code, 302)
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Regular Admin CANNOT run Factory Reset or Load Demo Data
        r_fr = adm.post("/admin/factory-reset", data={"confirm_reset": "RESET"}, follow_redirects=False)
        self.assertEqual(r_fr.status_code, 302)
        r_demo = adm.post("/admin/load-demo", data={"demo_session": "2026"}, follow_redirects=False)
        self.assertEqual(r_demo.status_code, 302)

        # Regular Admin CAN download backup ZIP, but CANNOT restore without delegation
        r_dl = adm.get("/admin/backup/download")
        self.assertEqual(r_dl.status_code, 200)
        zip_bytes = r_dl.data
        r_dl.close()

        r_res_locked = adm.post(
            "/admin/backup/restore",
            data={"backup_zip": (io.BytesIO(zip_bytes), "bk.zip")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("SuperAdmin", r_res_locked.get_data(as_text=True))

        # Clean Admin UI hides Danger Zone, Restore form, SMTP/SSLCommerz/SMS integrations
        settings_html = adm.get("/settings").get_data(as_text=True)
        self.assertNotIn("Wipe Data &amp; Start Fresh School", settings_html)
        self.assertNotIn("Restore Backup ZIP", settings_html)
        self.assertNotIn('name="smtp_host"', settings_html)
        self.assertNotIn('name="sslc_store_id"', settings_html)

        # Technical SEO Lock: Admin can update meta_title, CANNOT alter GSC token or flip indexing OFF
        adm.post(
            "/admin/website/seo",
            data={
                "seo_meta_title": "Al-Hikmah Official",
                "seo_google_verification": "hacked_token_123",
                # omitting seo_allow_indexing should NOT turn off indexing while locked!
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            st = SystemSetting.query.first()
            self.assertEqual(st.seo_meta_title, "Al-Hikmah Official")
            self.assertIsNone(st.seo_google_verification)
            self.assertTrue(st.seo_allow_indexing)

        # System Integrations Lock: Admin cannot save SMTP / SSLCommerz / SMS or test SMTP
        adm.post(
            "/settings",
            data={
                "school_name": "Al-Hikmah Academy",
                "school_address": "Dhaka",
                "sslc_store_id": "evil_store",
                "sms_api_key": "evil_key",
                "smtp_section_present": "1",
                "smtp_enabled": "1",
                "smtp_host": "smtp.evil.com",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            st = SystemSetting.query.first()
            self.assertIsNone(st.sslc_store_id)
            self.assertIsNone(st.sms_api_key)
            self.assertFalse(bool(st.smtp_enabled))
            self.assertIsNone(st.smtp_host)

        # Navigation JSON Lock: Admin cannot save navigation menu while locked
        r_nav_locked = adm.post(
            "/admin/website/navigation",
            data={"target": "header", "action": "save", "menu_json": '[{"label_en":"X","url":"/x"}]'},
            follow_redirects=True,
        )
        with self.app.app_context():
            self.assertIsNone(SystemSetting.query.first().public_header_menu)

        # SuperAdmin delegates Technical SEO, Integrations & Nav JSON to this tenant!
        sa.post(
            f"/superadmin/platform-settings/tenant/{t_id}",
            data={
                "allow_admin_technical_seo": "1",
                "allow_admin_integrations": "1",
                "allow_admin_nav_json": "1",
                "allow_admin_backup_restore": "1",
            },
            follow_redirects=True,
        )

        # Now Admin CAN update Technical SEO, Integrations, and Nav JSON!
        adm.post(
            "/admin/website/seo",
            data={
                "seo_meta_title": "Al-Hikmah Official",
                "seo_google_verification": "delegated_gsc_token",
                "seo_allow_indexing": "1",
            },
            follow_redirects=True,
        )
        adm.post(
            "/settings",
            data={
                "school_name": "Al-Hikmah Academy",
                "school_address": "Dhaka",
                "sslc_store_id": "delegated_store",
                "smtp_section_present": "1",
                "smtp_enabled": "1",
                "smtp_host": "smtp.school.edu.bd",
            },
            follow_redirects=True,
        )
        adm.post(
            "/admin/website/navigation",
            data={"target": "header", "action": "save", "menu_json": '[{"label_en":"Home","label_bn":"হোম","url":"/","visible":true}]'},
            follow_redirects=True,
        )
        with self.app.app_context():
            st = SystemSetting.query.first()
            self.assertEqual(st.seo_google_verification, "delegated_gsc_token")
            self.assertEqual(st.sslc_store_id, "delegated_store")
            self.assertTrue(st.smtp_enabled)
            self.assertEqual(st.smtp_host, "smtp.school.edu.bd")
            self.assertIn("Home", st.public_header_menu or "")

    # ------------------------------------------------------------------
    # 3. Granular RBAC Matrix & User Management (/admin/users)
    # ------------------------------------------------------------------
    def test_user_management_privilege_guards_suspend_and_force_pw_change(self):
        _, _, uids = self._seed_users_and_tenant()
        adm = self.app.test_client()
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Admin creates a new editor with force password change
        r_cr = adm.post(
            "/admin/users",
            data={
                "name": "New Editor",
                "username": "editor_new",
                "role": "editor",
                "email": "editor_new@example.com",
                "password_mode": "custom",
                "password": "TempPass123",
                "must_change_password": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_cr.status_code, 200)

        with self.app.app_context():
            new_u = User.query.filter_by(username="editor_new").first()
            self.assertIsNotNone(new_u)
            self.assertEqual(new_u.role, "editor")
            self.assertTrue(new_u.must_change_password)
            new_u_id = new_u.id

        # Login as new editor -> forced to /account/password before accessing CMS!
        ed_c = self.app.test_client()
        r_login = self._login(ed_c, "editor_new", "TempPass123")
        self.assertEqual(r_login.status_code, 302)
        self.assertIn("/account/password", r_login.headers["Location"])

        r_blocked = ed_c.get("/admin/website/notices", follow_redirects=False)
        self.assertEqual(r_blocked.status_code, 302)
        self.assertIn("/account/password", r_blocked.headers["Location"])

        # Change own password -> must_change_password clears and CMS becomes accessible
        ed_c.post(
            "/portal/teacher/change-password",
            data={
                "redirect_to": "account",
                "current_password": "TempPass123",
                "new_password": "MySecret99!",
                "confirm_password": "MySecret99!",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            self.assertFalse(db.session.get(User, new_u_id).must_change_password)
        self.assertEqual(ed_c.get("/admin/website/notices").status_code, 200)

        # Admin suspends editor_new -> active session immediately invalidated & login blocked!
        adm.post(f"/admin/users/{new_u_id}/toggle-active", follow_redirects=True)
        with self.app.app_context():
            self.assertFalse(db.session.get(User, new_u_id).is_active)

        r_after_susp = ed_c.get("/admin/website/notices", follow_redirects=False)
        self.assertEqual(r_after_susp.status_code, 302)
        self.assertIn("/login", r_after_susp.headers["Location"])

        r_login_susp = self._login(self.app.test_client(), "editor_new", "MySecret99!")
        self.assertEqual(r_login_susp.status_code, 200)  # stays on login page with error

        # Privilege-escalation guards: regular Admin CANNOT create admin/superadmin or touch other admin/superadmin
        adm.post(
            "/admin/users",
            data={
                "name": "Fake Super",
                "username": "fake_super",
                "role": "superadmin",
                "password_mode": "custom",
                "password": "TempPass123",
            },
            follow_redirects=True,
        )
        adm.post(
            f"/admin/users/{uids['inst_admin2']}/update-role",
            data={"role": "teacher"},
            follow_redirects=True,
        )
        adm.post(f"/admin/users/{uids['inst_admin2']}/toggle-active", follow_redirects=True)
        adm.post(f"/admin/users/{uids['superadmin']}/reset-password", data={"mode": "auto"}, follow_redirects=True)
        adm.post(f"/admin/users/{uids['inst_admin']}/toggle-active", follow_redirects=True)

        with self.app.app_context():
            self.assertIsNone(User.query.filter_by(username="fake_super").first())
            self.assertEqual(db.session.get(User, uids["inst_admin2"]).role, "admin")
            self.assertTrue(db.session.get(User, uids["inst_admin2"]).is_active)
            self.assertTrue(db.session.get(User, uids["inst_admin"]).is_active)

    def test_rbac_role_matrix_boundaries(self):
        self._seed_users_and_tenant()
        ed = self.app.test_client()
        cc = self.app.test_client()
        self.assertEqual(self._login(ed, "editor1").status_code, 302)
        self.assertEqual(self._login(cc, "creator1").status_code, 302)

        # Editor CAN access CMS & Review Queue & own password, CANNOT access students/academic/admissions/fees/settings/users
        self.assertEqual(ed.get("/admin/website").status_code, 200)
        self.assertEqual(ed.get("/admin/website/notices").status_code, 200)
        self.assertEqual(ed.get("/admin/website/gallery").status_code, 200)
        self.assertEqual(ed.get("/admin/website/committee").status_code, 200)
        self.assertEqual(ed.get("/admin/website/review-queue").status_code, 200)
        self.assertEqual(ed.get("/account/password").status_code, 200)

        for forbidden in ("/students", "/academic/setup", "/admin/website/admissions", "/fees", "/settings", "/admin/users"):
            r = ed.get(forbidden, follow_redirects=False)
            self.assertEqual(r.status_code, 302, f"Editor should be denied on {forbidden}")

        # Content Creator CAN access notices/pages/gallery/committee drafts & own password, CANNOT access Review Queue or Admissions or Settings
        self.assertEqual(cc.get("/admin/website/notices").status_code, 200)
        self.assertEqual(cc.get("/admin/website").status_code, 200)
        self.assertEqual(cc.get("/admin/website/gallery").status_code, 200)
        self.assertEqual(cc.get("/admin/website/committee").status_code, 200)
        self.assertEqual(cc.get("/account/password").status_code, 200)

        for forbidden in ("/admin/website/review-queue", "/admin/website/admissions", "/students", "/settings", "/admin/users"):
            r = cc.get(forbidden, follow_redirects=False)
            self.assertEqual(r.status_code, 302, f"Content Creator should be denied on {forbidden}")

    # ------------------------------------------------------------------
    # 4. Editorial Review Workflow (Content Creator -> Editor -> Public)
    # ------------------------------------------------------------------
    def test_editorial_workflow_draft_review_reject_resubmit_and_publish(self):
        self._seed_users_and_tenant()
        cc1 = self.app.test_client()
        cc2 = self.app.test_client()
        ed = self.app.test_client()
        pub = self.app.test_client()

        self.assertEqual(self._login(cc1, "creator1").status_code, 302)
        self.assertEqual(self._login(cc2, "creator2").status_code, 302)
        self.assertEqual(self._login(ed, "editor1").status_code, 302)

        # 1. Content Creator submits a Notice (even if trying to forge is_published=1!) -> MUST go to pending_review
        cc1.post(
            "/admin/website/notices",
            data={
                "title": "Annual Sports Draft Notice",
                "content": "Sports day schedule draft.",
                "publish_flag_present": "1",
                "is_published": "1",
                "show_as_popup": "1",
                "submit_action": "submit_review",
            },
            follow_redirects=True,
        )
        # Also create a custom page and gallery photo as content_creator
        cc1.post(
            "/admin/website",
            data={
                "slug": "library-guide",
                "title": "Library Guide Draft",
                "content": "Borrowing rules.",
                "is_active": "1",
                "submit_action": "submit_review",
            },
            follow_redirects=True,
        )
        cc1.post(
            "/admin/website/gallery",
            data={
                "title": "Science Fair Photo",
                "category": "Events",
                "image": (_make_png(), "fair.png"),
                "submit_action": "submit_review",
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        with self.app.app_context():
            n = WebsiteNotice.query.filter_by(title="Annual Sports Draft Notice").first()
            pg = WebsitePage.query.filter_by(slug="library-guide").first()
            gal = WebsiteGallery.query.filter_by(title="Science Fair Photo").first()
            self.assertIsNotNone(n)
            self.assertFalse(n.is_published)
            self.assertFalse(n.show_as_popup)
            self.assertEqual(n.review_status, "pending_review")
            self.assertEqual(pg.review_status, "pending_review")
            self.assertFalse(pg.is_active)
            self.assertEqual(gal.review_status, "pending_review")
            n_id, pg_id, gal_id = n.id, pg.id, gal.id

        # 2. Public visitors MUST NOT see pending_review items anywhere (including /sitemap.xml)
        self.assertNotIn("Annual Sports Draft Notice", pub.get("/notices").get_data(as_text=True))
        self.assertEqual(pub.get(f"/notices/{n_id}").status_code, 404)
        self.assertEqual(pub.get("/page/library-guide").status_code, 404)
        self.assertNotIn("Science Fair Photo", pub.get("/gallery").get_data(as_text=True))
        sitemap_before = pub.get("/sitemap.xml").get_data(as_text=True)
        self.assertNotIn("library-guide", sitemap_before)
        self.assertNotIn(f"/notices/{n_id}", sitemap_before)

        # 3. Another content_creator (creator2) CANNOT edit creator1's draft; creator1 CANNOT delete
        cc2.post(f"/admin/website/notices/{n_id}/edit", data={"title": "Hijacked Title"}, follow_redirects=True)
        cc1.post(f"/admin/website/notices/{n_id}/delete", follow_redirects=False)
        with self.app.app_context():
            self.assertEqual(db.session.get(WebsiteNotice, n_id).title, "Annual Sports Draft Notice")

        # 4. Editor sees all 3 items in Review Queue, sends Notice back to Draft with note
        q_html = ed.get("/admin/website/review-queue").get_data(as_text=True)
        self.assertIn("Annual Sports Draft Notice", q_html)
        self.assertIn("Library Guide Draft", q_html)
        self.assertIn("Science Fair Photo", q_html)

        ed.post(
            f"/admin/website/review-queue/notice/{n_id}/reject",
            data={"target_status": "draft", "review_note": "Please add exact time."},
            follow_redirects=True,
        )
        with self.app.app_context():
            n = db.session.get(WebsiteNotice, n_id)
            self.assertEqual(n.review_status, "draft")
            self.assertEqual(n.review_note, "Please add exact time.")
            self.assertFalse(n.is_published)

        # 5. Creator1 revises own draft & re-submits for review
        cc1.post(
            f"/admin/website/notices/{n_id}/edit",
            data={
                "title": "Annual Sports Notice (9 AM)",
                "content": "Starts at 9:00 AM sharp.",
                "submit_action": "draft",
            },
            follow_redirects=True,
        )
        cc1.post(f"/admin/website/submit-review/notice/{n_id}", follow_redirects=True)
        with self.app.app_context():
            n = db.session.get(WebsiteNotice, n_id)
            self.assertEqual(n.title, "Annual Sports Notice (9 AM)")
            self.assertEqual(n.review_status, "pending_review")

        # 6. Editor approves & publishes Notice, Page & Gallery -> all appear live on public site & sitemap!
        ed.post(f"/admin/website/review-queue/notice/{n_id}/approve", follow_redirects=True)
        ed.post(f"/admin/website/review-queue/page/{pg_id}/approve", follow_redirects=True)
        ed.post(f"/admin/website/review-queue/gallery/{gal_id}/approve", follow_redirects=True)

        self.assertIn("Annual Sports Notice (9 AM)", pub.get("/notices").get_data(as_text=True))
        self.assertEqual(pub.get(f"/notices/{n_id}").status_code, 200)
        self.assertEqual(pub.get("/page/library-guide").status_code, 200)
        self.assertIn("Science Fair Photo", pub.get("/gallery").get_data(as_text=True))
        sitemap_after = pub.get("/sitemap.xml").get_data(as_text=True)
        self.assertIn("library-guide", sitemap_after)
        self.assertIn(f"/notices/{n_id}", sitemap_after)

    # ------------------------------------------------------------------
    # 5. Per-Tenant Isolation for Maintenance & Footer Override
    # ------------------------------------------------------------------
    def test_per_tenant_maintenance_and_footer_override_isolation(self):
        self._seed_users_and_tenant()
        sa = self.app.test_client()
        pub = self.app.test_client()
        self.assertEqual(self._login(sa, "superadmin").status_code, 302)

        # Create isolated tenant "noor"
        sa.post(
            "/superadmin/tenants",
            data={
                "name": "Noor Madrasa",
                "slug": "noor",
                "plan": "PRO",
                "admin_username": "noor_admin",
                "admin_password": "NoorPass123",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            noor = SchoolTenant.query.filter_by(slug="noor").first()
            self.assertIsNotNone(noor)
            noor_id = noor.id

        # Enable Per-Tenant Footer Override + White-Label + Maintenance ONLY on "noor"
        sa.post(
            f"/superadmin/platform-settings/tenant/{noor_id}",
            data={
                "footer_override_enabled": "1",
                "copyright_year_mode": "manual",
                "copyright_year_text": "2024-2029",
                "footer_custom_text": "Noor Madrasa Exclusive",
                "hide_powered_by": "1",
                "maintenance_enabled": "1",
                "maintenance_message": "Noor Madrasa upgrading.",
            },
            follow_redirects=True,
        )

        # Noor returns 503 Maintenance with custom footer; Default tenant stays 200 unaffected!
        r_noor = pub.get("/", headers={"Host": "noor.localhost"})
        self.assertEqual(r_noor.status_code, 503)
        noor_html = r_noor.get_data(as_text=True)
        self.assertIn("Noor Madrasa upgrading.", noor_html)
        self.assertIn("2024-2029", noor_html)
        self.assertIn("Noor Madrasa Exclusive", noor_html)
        self.assertNotIn("Powered by", noor_html)

        r_def = pub.get("/", headers={"Host": "localhost"})
        self.assertEqual(r_def.status_code, 200)
        self.assertNotIn("Noor Madrasa Exclusive", r_def.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
