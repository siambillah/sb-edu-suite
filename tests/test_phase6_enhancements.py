import io
import os
import unittest
from datetime import datetime, timedelta

from PIL import Image
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AuditLog,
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
from app.paths import get_tenant_uploads_dir
from tests.base import BaseTestCase


def _make_png(w=200, h=150):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(30, 90, 150)).save(buf, format="PNG")
    buf.seek(0)
    return buf


class TestPhase6ProductionEnhancements(BaseTestCase):
    def _seed_base(self):
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="default").first()
            b = Branch.query.filter_by(tenant_id=t.id).first() if t else Branch.query.first()
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(
                    tenant_id=t.id if t else 1,
                    branch_id=b.id if b else 1,
                    school_name="Darul Uloom Model Madrasa",
                    website_tagline="Excellence in Modern & Islamic Education",
                    eiin_number="134890",
                    established_year="2005",
                    setup_completed=True,
                )
                db.session.add(s)
            else:
                s.school_name = "Darul Uloom Model Madrasa"
                s.website_tagline = "Excellence in Modern & Islamic Education"
                s.eiin_number = "134890"
                s.established_year = "2005"
                s.setup_completed = True

            users_spec = [
                ("superadmin", "superadmin", None),
                ("inst_admin", "admin", t.id),
                ("creator1", "content_creator", t.id),
                ("teacher1", "teacher", t.id),
            ]
            ids = {}
            for uname, role, tid in users_spec:
                u = User.query.filter_by(username=uname).first()
                if not u:
                    u = User(
                        tenant_id=tid,
                        branch_id=b.id if b else None,
                        name=uname.title(),
                        username=uname,
                        password_hash=generate_password_hash("Pass1234!"),
                        role=role,
                        is_active=True,
                    )
                    db.session.add(u)
                    db.session.flush()
                ids[uname] = u.id
            db.session.commit()
            return t.id, b.id, ids

    def _login(self, client, username, password="Pass1234!", host=None):
        headers = {"Host": host} if host else {}
        return client.post(
            "/login",
            data={"username": username, "password": password},
            headers=headers,
            follow_redirects=False,
        )

    # ------------------------------------------------------------------
    # 6.1 SuperAdmin Impersonation ("Login as Institution Admin")
    # ------------------------------------------------------------------
    def test_superadmin_impersonation_banner_audit_and_exit(self):
        self._seed_base()
        sa = self.app.test_client()
        adm = self.app.test_client()
        self.assertEqual(self._login(sa, "superadmin").status_code, 302)
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Create isolated secondary tenant "barakah"
        sa.post(
            "/superadmin/tenants",
            data={
                "name": "Barakah Academy",
                "slug": "barakah",
                "plan": "PRO",
                "storage_quota_mb": "250",
                "admin_username": "barakah_admin",
                "admin_password": "BarakahPass123",
            },
            follow_redirects=True,
        )
        with self.app.app_context():
            barakah = SchoolTenant.query.filter_by(slug="barakah").first()
            self.assertIsNotNone(barakah)
            self.assertEqual(barakah.storage_quota_mb, 250.0)
            barakah_id = barakah.id

        # Regular admin CANNOT impersonate
        r_deny = adm.post(f"/superadmin/tenants/{barakah_id}/impersonate", follow_redirects=False)
        self.assertEqual(r_deny.status_code, 302)

        # SuperAdmin impersonates Barakah Academy without knowing barakah_admin password!
        r_imp = sa.post(f"/superadmin/tenants/{barakah_id}/impersonate", follow_redirects=True)
        self.assertEqual(r_imp.status_code, 200)
        html_imp = r_imp.get_data(as_text=True)
        self.assertIn("Barakah Academy", html_imp)
        self.assertIn("barakah_admin", html_imp)
        self.assertIn("Exit Impersonation", html_imp)

        # Exit Impersonation -> back to SuperAdmin session and /superadmin/tenants!
        r_exit = sa.post("/superadmin/exit-impersonation", follow_redirects=True)
        self.assertEqual(r_exit.status_code, 200)
        html_exit = r_exit.get_data(as_text=True)
        self.assertNotIn("Impersonation Mode Active", html_exit)
        self.assertIn("Registered Schools", html_exit)

        with self.app.app_context():
            starts = AuditLog.query.filter_by(action="SUPERADMIN_IMPERSONATE_START").count()
            ends = AuditLog.query.filter_by(action="SUPERADMIN_IMPERSONATE_END").count()
            self.assertGreaterEqual(starts, 1)
            self.assertGreaterEqual(ends, 1)

    # ------------------------------------------------------------------
    # 6.2 Scheduled Publishing & Auto-Expiry (Notices & Admission Banner)
    # ------------------------------------------------------------------
    def test_scheduled_publishing_and_auto_expiry_for_notices_and_banner(self):
        self._seed_base()
        adm = self.app.test_client()
        pub = self.app.test_client()
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%dT00:00")
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT00:00")
        next_week = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%dT23:59")
        last_week = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%dT00:00")

        # 1. Future scheduled notice -> hidden from public
        adm.post(
            "/admin/website/notices",
            data={
                "title": "Future Scheduled Notice",
                "content": "Will appear tomorrow.",
                "publish_flag_present": "1",
                "is_published": "1",
                "publish_at": tomorrow,
                "expires_at": next_week,
            },
        )
        # 2. Expired notice -> hidden from public
        adm.post(
            "/admin/website/notices",
            data={
                "title": "Already Expired Notice",
                "content": "Expired yesterday.",
                "publish_flag_present": "1",
                "is_published": "1",
                "publish_at": last_week,
                "expires_at": yesterday,
            },
        )
        # 3. Active window notice -> visible on public + RSS + sitemap
        adm.post(
            "/admin/website/notices",
            data={
                "title": "Currently Active Window Notice",
                "content": "Active right now.",
                "publish_flag_present": "1",
                "is_published": "1",
                "publish_at": yesterday,
                "expires_at": tomorrow,
            },
        )

        notices_html = pub.get("/notices").get_data(as_text=True)
        self.assertIn("Currently Active Window Notice", notices_html)
        self.assertNotIn("Future Scheduled Notice", notices_html)
        self.assertNotIn("Already Expired Notice", notices_html)

        with self.app.app_context():
            fut_n = WebsiteNotice.query.filter_by(title="Future Scheduled Notice").first()
            exp_n = WebsiteNotice.query.filter_by(title="Already Expired Notice").first()
            act_n = WebsiteNotice.query.filter_by(title="Currently Active Window Notice").first()
            self.assertEqual(pub.get(f"/notices/{fut_n.id}").status_code, 404)
            self.assertEqual(pub.get(f"/notices/{exp_n.id}").status_code, 404)
            self.assertEqual(pub.get(f"/notices/{act_n.id}").status_code, 200)

        # Scheduled Homepage Admission Banner: active window -> visible, expired -> hidden
        adm.post(
            "/admin/website",
            data={
                "admission_banner_present": "1",
                "admission_banner_enabled": "1",
                "admission_banner_title": "Spring 2027 Admission Open!",
                "admission_banner_publish_at": yesterday,
                "admission_banner_expires_at": tomorrow,
            },
        )
        self.assertIn("Spring 2027 Admission Open!", pub.get("/").get_data(as_text=True))

        adm.post(
            "/admin/website",
            data={
                "admission_banner_present": "1",
                "admission_banner_enabled": "1",
                "admission_banner_title": "Spring 2027 Admission Open!",
                "admission_banner_publish_at": last_week,
                "admission_banner_expires_at": yesterday,
            },
        )
        self.assertNotIn("Spring 2027 Admission Open!", pub.get("/").get_data(as_text=True))

    # ------------------------------------------------------------------
    # 6.3 30-Day Soft Delete Recycle Bin (Trash) & Restore / Purge
    # ------------------------------------------------------------------
    def test_soft_delete_30_day_recycle_bin_restore_and_expiry(self):
        self._seed_base()
        adm = self.app.test_client()
        pub = self.app.test_client()
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Create notice, custom page, gallery photo & committee group
        adm.post(
            "/admin/website/notices",
            data={"title": "Recoverable Notice", "content": "Do not lose me.", "publish_flag_present": "1", "is_published": "1"},
        )
        adm.post(
            "/admin/website",
            data={"slug": "recoverable-page", "title": "Recoverable Page", "content": "Safe content", "page_active_flag_present": "1", "is_active": "1"},
        )
        adm.post(
            "/admin/website/gallery",
            data={"title": "Recoverable Photo", "category": "Campus", "image": (_make_png(), "campus.png")},
            content_type="multipart/form-data",
        )
        adm.post("/admin/website/committee/groups", data={"name_en": "Recoverable Council"})

        with self.app.app_context():
            n_id = WebsiteNotice.query.filter_by(title="Recoverable Notice").first().id
            p_id = WebsitePage.query.filter_by(slug="recoverable-page").first().id
            g_id = WebsiteGallery.query.filter_by(title="Recoverable Photo").first().id
            c_id = CommitteeGroup.query.filter_by(name_en="Recoverable Council").first().id

        # Soft-delete all 4
        adm.post(f"/admin/website/notices/{n_id}/delete")
        adm.post(f"/admin/website/pages/{p_id}/delete")
        adm.post(f"/admin/website/gallery/{g_id}/delete")
        adm.post(f"/admin/website/committee/groups/{c_id}/delete")

        # All 4 hidden from public immediately
        self.assertNotIn("Recoverable Notice", pub.get("/notices").get_data(as_text=True))
        self.assertEqual(pub.get("/page/recoverable-page").status_code, 404)
        self.assertNotIn("Recoverable Photo", pub.get("/gallery").get_data(as_text=True))
        self.assertNotIn("Recoverable Council", pub.get("/committee").get_data(as_text=True))

        # All 4 appear in Recycle Bin (/admin/website/trash)
        trash_html = adm.get("/admin/website/trash").get_data(as_text=True)
        for name in ("Recoverable Notice", "Recoverable Page", "Recoverable Photo", "Recoverable Council"):
            self.assertIn(name, trash_html)

        # 1-click Restore notice & page -> immediately live again!
        adm.post(f"/admin/website/trash/notice/{n_id}/restore", follow_redirects=True)
        adm.post(f"/admin/website/trash/page/{p_id}/restore", follow_redirects=True)
        self.assertIn("Recoverable Notice", pub.get("/notices").get_data(as_text=True))
        self.assertEqual(pub.get("/page/recoverable-page").status_code, 200)

        # Age gallery item > 30 days -> Restore blocked, Purge Expired removes it permanently
        with self.app.app_context():
            gal = db.session.get(WebsiteGallery, g_id)
            gal.deleted_at = datetime.utcnow() - timedelta(days=35)
            db.session.commit()

        adm.post(f"/admin/website/trash/gallery/{g_id}/restore", follow_redirects=True)
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(WebsiteGallery, g_id).deleted_at)

        adm.post("/admin/website/trash/purge-expired", follow_redirects=True)
        with self.app.app_context():
            self.assertIsNone(db.session.get(WebsiteGallery, g_id))

    # ------------------------------------------------------------------
    # 6.4 Per-User Permission Overrides (JSON Grant / Revoke)
    # ------------------------------------------------------------------
    def test_per_user_permission_overrides_grant_and_revoke(self):
        _, _, uids = self._seed_base()
        adm = self.app.test_client()
        cc = self.app.test_client()
        tch = self.app.test_client()

        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)
        self.assertEqual(self._login(cc, "creator1").status_code, 302)
        self.assertEqual(self._login(tch, "teacher1").status_code, 302)

        # Before override: teacher1 CANNOT access /admin/website/notices
        self.assertEqual(tch.get("/admin/website/notices", follow_redirects=False).status_code, 302)

        # Admin grants `cms.gallery_publish` to creator1, and `cms.draft` to teacher1 (while revoking `questions.manage`)
        adm.post(
            f"/admin/users/{uids['creator1']}/update-role",
            data={"role": "content_creator", "overrides_submitted": "1", "grant_perms": ["cms.gallery_publish"]},
        )
        adm.post(
            f"/admin/users/{uids['teacher1']}/update-role",
            data={"role": "teacher", "overrides_submitted": "1", "grant_perms": ["cms.draft"], "revoke_perms": ["questions.manage"]},
        )

        # Now creator1 uploads gallery photo -> published DIRECTLY!
        cc.post(
            "/admin/website/gallery",
            data={"title": "Direct Override Photo", "category": "Campus", "image": (_make_png(), "ov.png")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        with self.app.app_context():
            gal = WebsiteGallery.query.filter_by(title="Direct Override Photo").first()
            self.assertIsNotNone(gal)
            self.assertEqual(gal.review_status, "published")

        # Now teacher1 CAN access /admin/website/notices and submit a draft notice!
        self.assertEqual(tch.get("/admin/website/notices").status_code, 200)
        tch.post("/admin/website/notices", data={"title": "Teacher Draft Notice", "submit_action": "draft"})
        with self.app.app_context():
            tn = WebsiteNotice.query.filter_by(title="Teacher Draft Notice").first()
            self.assertIsNotNone(tn)
            self.assertEqual(tn.review_status, "draft")

    # ------------------------------------------------------------------
    # 6.6 Tenant Storage Quota (>=80% Warning) & Automated Offsite Backup Alerts
    # ------------------------------------------------------------------
    def test_storage_quota_80_pct_warning_and_backup_alerts(self):
        self._seed_base()
        sa = self.app.test_client()
        self.assertEqual(self._login(sa, "superadmin").status_code, 302)

        # Create tenant with tiny 1 MB quota (and write a 0.9 MB file in its uploads dir -> >= 80% warning!)
        sa.post(
            "/superadmin/tenants",
            data={
                "name": "Quota Alert School",
                "slug": "quotaschool",
                "plan": "PRO",
                "storage_quota_mb": "1",
                "admin_username": "quota_admin",
                "admin_password": "QuotaPass123",
            },
        )
        up_dir = get_tenant_uploads_dir("quotaschool")
        os.makedirs(up_dir, exist_ok=True)
        with open(os.path.join(up_dir, "big_blob.bin"), "wb") as f:
            f.write(b"0" * (900 * 1024))  # 0.88 MB + SQLite DB -> > 95% critical!

        r_html = sa.get("/superadmin/health")
        self.assertEqual(r_html.status_code, 200)
        html = r_html.get_data(as_text=True)
        self.assertIn("Storage Quota Warning", html)
        self.assertIn("Quota Alert School", html)
        self.assertIn("Automated &amp; Offsite Backup Alerts", html)

        r_json = sa.get("/superadmin/health.json")
        self.assertEqual(r_json.status_code, 200)
        payload = r_json.get_json()
        self.assertTrue(payload["ok"])
        alerted_slugs = [a["slug"] for a in payload["storage_alerts"]]
        self.assertIn("quotaschool", alerted_slugs)
        bk_alert_slugs = [a["slug"] for a in payload["backup_alerts"]]
        self.assertIn("quotaschool", bk_alert_slugs)

    # ------------------------------------------------------------------
    # 6.7 Public Performance & Reach: RSS Feed, Auto WebP & Dynamic OG Card
    # ------------------------------------------------------------------
    def test_rss_feed_auto_webp_conversion_and_dynamic_og_card(self):
        self._seed_base()
        adm = self.app.test_client()
        pub = self.app.test_client()
        self.assertEqual(self._login(adm, "inst_admin").status_code, 302)

        # Upload a real PNG gallery photo -> auto-converted to .webp!
        adm.post(
            "/admin/website/gallery",
            data={"title": "WebP Campus Shot", "category": "Campus", "image": (_make_png(600, 400), "shot.png")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        with self.app.app_context():
            gal = WebsiteGallery.query.filter_by(title="WebP Campus Shot").first()
            self.assertIsNotNone(gal)
            self.assertTrue(gal.image_path.endswith(".webp"), f"Expected auto WebP path, got {gal.image_path}")

        # Publish a notice -> appears in RSS feed /notices.xml
        adm.post(
            "/admin/website/notices",
            data={"title": "RSS Feed Announcement", "content": "Important exam update.", "publish_flag_present": "1", "is_published": "1"},
        )
        r_rss = pub.get("/notices.xml", headers={"Host": "madrasa.edu.bd"})
        self.assertEqual(r_rss.status_code, 200)
        self.assertIn("rss+xml", r_rss.content_type)
        rss_xml = r_rss.get_data(as_text=True)
        self.assertIn('<rss version="2.0"', rss_xml)
        self.assertIn("RSS Feed Announcement", rss_xml)
        self.assertIn("http://madrasa.edu.bd/notices/", rss_xml)

        # Homepage advertises RSS feed and auto-optimized /og-card.png fallback
        home_html = pub.get("/", headers={"Host": "madrasa.edu.bd"}).get_data(as_text=True)
        self.assertIn('application/rss+xml', home_html)
        self.assertIn('/og-card.png', home_html)

        # Dynamic OG card endpoint returns valid 1200x630 PNG
        r_og = pub.get("/og-card.png")
        self.assertEqual(r_og.status_code, 200)
        self.assertEqual(r_og.mimetype, "image/png")
        with Image.open(io.BytesIO(r_og.data)) as og_img:
            self.assertEqual(og_img.size, (1200, 630))


if __name__ == "__main__":
    unittest.main()
