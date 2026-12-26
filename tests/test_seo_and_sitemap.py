import io
import unittest

from PIL import Image
from werkzeug.security import generate_password_hash

from app import db
from app.models import Branch, SchoolTenant, SystemSetting, User, WebsiteNotice, WebsitePage
from tests.base import BaseTestCase


def _make_og_png():
    buf = io.BytesIO()
    Image.new("RGB", (400, 210), color=(20, 60, 120)).save(buf, format="PNG")
    buf.seek(0)
    return buf


class TestSeoAndSitemap(BaseTestCase):
    def _setup_admin(self):
        with self.app.app_context():
            t = SchoolTenant.query.first()
            tid = t.id if t else None
            b = Branch.query.filter_by(tenant_id=tid).first() if tid else Branch.query.first()
            bid = b.id if b else None
            u = User(
                tenant_id=tid,
                branch_id=bid,
                name="SEO Admin",
                username="admin",
                password_hash=generate_password_hash("password123"),
                role="admin",
            )
            db.session.add(u)
            s = SystemSetting.query.filter_by(tenant_id=tid).first()
            if s:
                s.setup_completed = True
                s.allow_admin_technical_seo = True
            else:
                s = SystemSetting(tenant_id=tid, branch_id=bid, setup_completed=True, allow_admin_technical_seo=True)
                db.session.add(s)
            db.session.commit()

    def _login(self):
        resp = self.client.post(
            "/login",
            data={"username": "admin", "password": "password123"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

    def test_sitewide_seo_meta_gsc_sanitization_and_jsonld_xss_safety(self):
        self._setup_admin()
        self._login()

        # Save SEO settings including full Google meta tag snippet + XSS payload in school name
        with self.app.app_context():
            t = SchoolTenant.query.first()
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(tenant_id=t.id if t else None, school_name="Temp", setup_completed=True)
                db.session.add(s)
            s.school_name = 'Al-Noor </script><script>alert(1)</script> Madrasa'
            db.session.commit()

        resp = self.client.post(
            "/admin/website/seo",
            data={
                "seo_meta_title": "Al-Noor Madrasa — Official Portal",
                "seo_meta_description": "Best Qawmi and Alia Madrasa in Dhaka with online results.",
                "seo_meta_keywords": "madrasa, dhaka, admission, results",
                "seo_google_verification": '<meta name="google-site-verification" content="abcXYZ_123-verify" />',
                "seo_allow_indexing": "on",
                "seo_og_image_file": (_make_og_png(), "og.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        with self.app.app_context():
            s = SystemSetting.query.first()
            self.assertEqual(s.seo_google_verification, "abcXYZ_123-verify")
            self.assertTrue((s.seo_og_image or "").startswith("uploads/"))

        # Request with a real domain host so canonical URL is emitted
        home = self.client.get("/", headers={"Host": "alnoor.edu.bd"})
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)

        self.assertIn("<title>Al-Noor Madrasa — Official Portal</title>", html)
        self.assertIn('name="description" content="Best Qawmi and Alia Madrasa in Dhaka with online results."', html)
        self.assertIn('name="keywords" content="madrasa, dhaka, admission, results"', html)
        self.assertIn('name="google-site-verification" content="abcXYZ_123-verify"', html)
        self.assertIn('property="og:image"', html)
        self.assertIn('rel="canonical" href="http://alnoor.edu.bd/"', html)
        self.assertIn('application/ld+json', html)
        self.assertIn('EducationalOrganization', html)
        # Ensure raw unescaped </script> does NOT break out of JSON-LD script block
        self.assertNotIn("</script><script>alert(1)", html)

    def test_noindex_toggle_robots_and_private_pages(self):
        self._setup_admin()
        self._login()

        # Indexing allowed -> robots.txt has Allow: / and Sitemap:
        r_ok = self.client.get("/robots.txt")
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("text/plain", r_ok.content_type)
        txt = r_ok.get_data(as_text=True)
        self.assertIn("Allow: /", txt)
        self.assertIn("Disallow: /admin", txt)
        self.assertIn("Sitemap:", txt)

        # Turn indexing OFF
        self.client.post(
            "/admin/website/seo",
            data={"seo_meta_title": "Private Staging Site"},
            follow_redirects=True,
        )
        r_off = self.client.get("/robots.txt")
        self.assertEqual(r_off.status_code, 200)
        self.assertIn("Disallow: /", r_off.get_data(as_text=True))

        home = self.client.get("/")
        self.assertIn('name="robots" content="noindex, nofollow"', home.get_data(as_text=True))

        # Private/status pages ALWAYS have noindex even when indexing is enabled
        self.client.post(
            "/admin/website/seo",
            data={"seo_meta_title": "Live Site", "seo_allow_indexing": "on"},
        )
        status_page = self.client.get("/admission/status")
        self.assertEqual(status_page.status_code, 200)
        self.assertIn('name="robots" content="noindex, nofollow"', status_page.get_data(as_text=True))

        self.client.get("/logout")
        login_page = self.client.get("/login")
        self.assertIn('name="robots" content="noindex, nofollow"', login_page.get_data(as_text=True))

    def test_per_page_per_notice_seo_and_dynamic_sitemap(self):
        self._setup_admin()
        self._login()

        # Create custom page with SEO metadata
        self.client.post(
            "/admin/website",
            data={
                "slug": "hifz-department",
                "title": "Hifz Department",
                "content": "Full Hifz curriculum details.",
                "meta_title": "Hifz Department SEO Title",
                "meta_description": "Hifz Department SEO Description",
                "page_active_flag_present": "1",
                "is_active": "on",
            },
            follow_redirects=True,
        )

        # Create published notice with SEO metadata
        self.client.post(
            "/admin/website/notices",
            data={
                "title": "Admission Open 2026",
                "category": "Admission",
                "content": "Apply online now.",
                "meta_title": "Admission 2026 Custom Meta Title",
                "meta_description": "Custom meta description for 2026 admission notice.",
                "publish_flag_present": "1",
                "is_published": "on",
            },
            follow_redirects=True,
        )

        # Create draft notice (must NOT appear in sitemap)
        self.client.post(
            "/admin/website/notices",
            data={
                "title": "Secret Draft Notice",
                "category": "General",
                "content": "Internal draft only.",
                "publish_flag_present": "1",
            },
            follow_redirects=True,
        )

        with self.app.app_context():
            pub_notice = WebsiteNotice.query.filter_by(title="Admission Open 2026").first()
            draft_notice = WebsiteNotice.query.filter_by(title="Secret Draft Notice").first()
            self.assertIsNotNone(pub_notice)
            self.assertIsNotNone(draft_notice)
            self.assertTrue(pub_notice.is_published)
            self.assertFalse(draft_notice.is_published)
            pub_nid = pub_notice.id
            draft_nid = draft_notice.id

        # Check custom page SEO override
        p_resp = self.client.get("/page/hifz-department")
        self.assertEqual(p_resp.status_code, 200)
        p_html = p_resp.get_data(as_text=True)
        self.assertIn("<title>Hifz Department SEO Title</title>", p_html)
        self.assertIn("Hifz Department SEO Description", p_html)

        # Check notice detail SEO override
        n_resp = self.client.get(f"/notices/{pub_nid}")
        self.assertEqual(n_resp.status_code, 200)
        n_html = n_resp.get_data(as_text=True)
        self.assertIn("<title>Admission 2026 Custom Meta Title</title>", n_html)
        self.assertIn("Custom meta description for 2026 admission notice.", n_html)

        # Edit notice SEO via new edit endpoint
        self.client.post(
            f"/admin/website/notices/{pub_nid}/edit",
            data={
                "title": "Admission Open 2026 Updated",
                "category": "Admission",
                "content": "Updated notice content.",
                "meta_title": "Updated Notice Meta Title",
                "meta_description": "Updated notice description.",
                "is_published": "on",
            },
            follow_redirects=True,
        )
        n_resp2 = self.client.get(f"/notices/{pub_nid}")
        self.assertIn("<title>Updated Notice Meta Title</title>", n_resp2.get_data(as_text=True))

        # Check /sitemap.xml
        sm = self.client.get("/sitemap.xml")
        self.assertEqual(sm.status_code, 200)
        self.assertIn("xml", sm.content_type)
        xml_txt = sm.get_data(as_text=True)
        self.assertIn("<urlset", xml_txt)
        self.assertIn("/committee</loc>", xml_txt)
        self.assertIn("/page/hifz-department</loc>", xml_txt)
        self.assertIn(f"/notices/{pub_nid}</loc>", xml_txt)
        self.assertNotIn(f"/notices/{draft_nid}</loc>", xml_txt)

        # Deactivating custom page returns 404 to public visitors and hides it from sitemap
        with self.app.app_context():
            wp = WebsitePage.query.filter_by(slug="hifz-department").first()
            wp.is_active = False
            db.session.commit()
        anon_client = self.app.test_client()
        self.assertEqual(anon_client.get("/page/hifz-department").status_code, 404)
        self.assertNotIn("/page/hifz-department</loc>", anon_client.get("/sitemap.xml").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
