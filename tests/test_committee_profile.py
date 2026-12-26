import io
import unittest

from PIL import Image
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Branch,
    CommitteeGroup,
    CommitteeMember,
    SchoolTenant,
    SystemSetting,
    User,
)
from app.services.demo_service import factory_reset_database, load_one_year_demo_data
from tests.base import BaseTestCase


def _make_png_bytes(color=(16, 120, 90)):
    buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=color).save(buf, format="PNG")
    buf.seek(0)
    return buf


class TestCommitteeAndProfile(BaseTestCase):
    def _create_admin(self, username="admin", password="password123", tenant_id=None, branch_id=None):
        with self.app.app_context():
            t = SchoolTenant.query.first()
            tid = tenant_id if tenant_id is not None else (t.id if t else None)
            b = Branch.query.filter_by(tenant_id=tid).first() if tid else Branch.query.first()
            bid = branch_id if branch_id is not None else (b.id if b else None)
            u = User(
                tenant_id=tid,
                branch_id=bid,
                name="Admin User",
                username=username,
                password_hash=generate_password_hash(password),
                role="admin",
            )
            db.session.add(u)
            s = SystemSetting.query.filter_by(tenant_id=tid).first()
            if s:
                s.setup_completed = True
            db.session.commit()
            return u.id, tid, bid

    def _login(self, username="admin", password="password123"):
        resp = self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

    def test_committee_presets_crud_photo_and_public_tabs(self):
        self._create_admin()
        self._login()

        # 1. Admin committee page loads cleanly
        resp = self.client.get("/admin/website/committee")
        self.assertEqual(resp.status_code, 200)

        # 2. Apply Madrasa presets (idempotent)
        resp = self.client.post(
            "/admin/website/committee/presets",
            data={"preset": "madrasa"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            groups = CommitteeGroup.query.order_by(CommitteeGroup.id.asc()).all()
            self.assertGreaterEqual(len(groups), 3)
            first_group_id = groups[0].id
            first_group_slug = groups[0].slug

        # Calling preset again should be idempotent (no duplicate slugs)
        self.client.post("/admin/website/committee/presets", data={"preset": "madrasa"})
        with self.app.app_context():
            groups_after = CommitteeGroup.query.all()
            self.assertEqual(len(groups_after), len(groups))

        # 3. Create custom committee group
        resp = self.client.post(
            "/admin/website/committee/groups",
            data={
                "name_en": "Waqf & Development Committee",
                "name_bn": "ওয়াকফ ও উন্নয়ন কমিটি",
                "description_bn": "মাদ্রাসার অবকাঠামো উন্নয়ন তদারকি কমিটি।",
                "sort_order": "5",
                "is_active": "on",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            custom_g = CommitteeGroup.query.filter_by(name_en="Waqf & Development Committee").first()
            self.assertIsNotNone(custom_g)
            custom_g_id = custom_g.id

        # 4. Edit group
        resp = self.client.post(
            f"/admin/website/committee/groups/{custom_g_id}/edit",
            data={
                "name_en": "Waqf Committee",
                "name_bn": "ওয়াকফ কমিটি",
                "sort_order": "2",
                "is_active": "on",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(CommitteeGroup.query.get(custom_g_id).name_en, "Waqf Committee")

        # 5. Add member with photo + show_on_home
        resp = self.client.post(
            "/admin/website/committee/members",
            data={
                "group_id": str(first_group_id),
                "name_en": "Maulana Abdul Karim",
                "name_bn": "মাওলানা আব্দুল করিম",
                "designation_en": "Chairman of Advisory Board",
                "designation_bn": "উপদেষ্টা মন্ডলীর সভাপতি",
                "phone": "01711000001",
                "bio_bn": "বিশিষ্ট আলেমে দ্বীন ও শিক্ষানুরাগী।",
                "term_period": "2025-2028",
                "sort_order": "1",
                "show_on_home": "on",
                "is_active": "on",
                "photo": (_make_png_bytes(), "chairman.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            member = CommitteeMember.query.filter_by(name_en="Maulana Abdul Karim").first()
            self.assertIsNotNone(member)
            self.assertTrue(member.show_on_home)
            self.assertTrue((member.photo_path or "").startswith("uploads/"))
            member_id = member.id

        # 6. Public /committee renders tabs & member; filtering by ?group=<slug> works
        pub = self.client.get("/committee")
        self.assertEqual(pub.status_code, 200)
        body = pub.get_data(as_text=True)
        self.assertIn("Maulana Abdul Karim", body)
        self.assertIn("tel:01711000001", body)

        pub_tab = self.client.get(f"/committee?group={first_group_slug}")
        self.assertEqual(pub_tab.status_code, 200)
        self.assertIn("Maulana Abdul Karim", pub_tab.get_data(as_text=True))

        # 7. Public homepage shows featured committee member
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("Maulana Abdul Karim", home.get_data(as_text=True))

        # 8. Toggle show_on_home off and delete member/group
        self.client.post(f"/admin/website/committee/members/{member_id}/toggle-home")
        with self.app.app_context():
            self.assertFalse(CommitteeMember.query.get(member_id).show_on_home)

        self.client.post(f"/admin/website/committee/members/{member_id}/delete")
        with self.app.app_context():
            m_del = db.session.get(CommitteeMember, member_id)
            self.assertIsNotNone(m_del)
            self.assertIsNotNone(m_del.deleted_at)

        self.client.post(f"/admin/website/committee/groups/{custom_g_id}/delete")
        with self.app.app_context():
            g_del = db.session.get(CommitteeGroup, custom_g_id)
            self.assertIsNotNone(g_del)
            self.assertIsNotNone(g_del.deleted_at)

    def test_institution_profile_saved_in_settings_and_cms_and_shown_on_home(self):
        self._create_admin()
        self._login()

        # Save via Website CMS
        resp = self.client.post(
            "/admin/website",
            data={
                "school_name": "Jamia Rahmania Madrasa",
                "school_name_bn": "জামিয়া রাহমানিয়া মাদ্রাসা",
                "eiin_number": "139876",
                "established_year": "1998",
                "board_affiliation": "Bangladesh Madrasah Education Board",
                "institution_history_bn": "১৯৯৮ সালে প্রতিষ্ঠিত একটি ঐতিহ্যবাহী দ্বীনি ও আধুনিক শিক্ষা প্রতিষ্ঠান।",
                "institution_history_en": "Founded in 1998 to combine authentic Islamic and modern education.",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)
        self.assertIn("139876", html)
        self.assertIn("1998", html)
        self.assertIn("Bangladesh Madrasah Education Board", html)
        self.assertIn("Founded in 1998", html)

        # Also update via /settings
        resp2 = self.client.post(
            "/settings",
            data={
                "school_name": "Jamia Rahmania Madrasa",
                "eiin_number": "140001",
                "established_year": "1999",
                "board_affiliation": "Befaqul Madarisil Arabia",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp2.status_code, 200)
        with self.app.app_context():
            s = SystemSetting.query.first()
            self.assertEqual(s.eiin_number, "140001")
            self.assertEqual(s.established_year, "1999")
            self.assertEqual(s.board_affiliation, "Befaqul Madarisil Arabia")

    def test_demo_seed_and_factory_reset_handle_committees_cleanly(self):
        with self.app.app_context():
            load_one_year_demo_data(db, session_year="2026")
            self.assertGreaterEqual(CommitteeGroup.query.count(), 2)
            self.assertGreaterEqual(CommitteeMember.query.count(), 4)
            s = SystemSetting.query.first()
            self.assertTrue(bool(s.eiin_number))

            # Factory reset must cleanly remove committee tables and profile fields without FK errors
            factory_reset_database(db)
            self.assertEqual(CommitteeGroup.query.count(), 0)
            self.assertEqual(CommitteeMember.query.count(), 0)
            s_after = SystemSetting.query.first()
            self.assertIsNone(s_after.eiin_number)
            self.assertIsNone(s_after.seo_meta_title)

    def test_committee_tenant_idor_protection(self):
        self._create_admin()
        with self.app.app_context():
            t2 = SchoolTenant(name="Other Madrasa", slug="other-madrasa", status="active")
            db.session.add(t2)
            db.session.flush()
            other_grp = CommitteeGroup(
                tenant_id=t2.id,
                name_en="Other Secret Group",
                slug="other-secret",
                is_active=True,
            )
            db.session.add(other_grp)
            db.session.commit()
            other_grp_id = other_grp.id

        self._login()
        # Trying to edit or delete another tenant's committee group must 404
        r1 = self.client.post(f"/admin/website/committee/groups/{other_grp_id}/edit", data={"name_en": "Hacked"})
        self.assertEqual(r1.status_code, 404)
        r2 = self.client.post(f"/admin/website/committee/groups/{other_grp_id}/delete")
        self.assertEqual(r2.status_code, 404)


if __name__ == "__main__":
    unittest.main()
