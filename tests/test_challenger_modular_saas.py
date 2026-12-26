"""
Gate 2 Challenger Empirical Probes & Regression Tests for:
- Cross-tenant & DB-per-tenant isolation (auth collision, uploads, WAL concurrency, backup/restore, slug fuzzing)
- Modular pricing & @module_required guard bypass + RSA intersection + SuperAdmin non-finite inputs
- SaaS root mode, 1-click demo all roles, public website asset integrity (zero 404s, zero external CDNs)
- Calendar boundary dates & Pillow media edge cases
"""

import base64
import io
import json
import os
import re
import sqlite3
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Branch,
    ClassLevel,
    Exam,
    FeePayment,
    OnlineAdmission,
    PaymentTransaction,
    SchoolTenant,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    User,
    WebsiteNotice,
)
from app.paths import get_tenant_uploads_dir, sanitize_tenant_slug, tenant_db_exists
from app.services import license_service
from app.services.calendar_service import get_bangla_date, get_header_calendar_dates, get_hijri_date
from app.services.media_service import save_compressed_image
from app.services.module_service import ALL_MODULE_KEYS, get_effective_modules, invalidate_module_cache
from app.services.notification_service import send_sms
from app.services.tenant_service import (
    dispose_tenant_engines,
    ensure_default_tenant_and_branch,
    tenant_db_context,
)
from tests.base import BaseTestCase


class TestChallengerModularSaas(BaseTestCase):
    def setUp(self):
        self._saved_root_mode = os.environ.get("SB_ROOT_MODE")
        os.environ.pop("SB_ROOT_MODE", None)
        super().setUp()

    def tearDown(self):
        try:
            if self.app is not None:
                dispose_tenant_engines(self.app)
            super().tearDown()
        finally:
            if self._saved_root_mode is None:
                os.environ.pop("SB_ROOT_MODE", None)
            else:
                os.environ["SB_ROOT_MODE"] = self._saved_root_mode

    def _seed_superadmin_and_default(self, trial_started_at=None):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            setting = SystemSetting.query.filter_by(tenant_id=t1.id).first()
            if not setting:
                setting = SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name="Default Primary School",
                    setup_completed=True,
                    results_published=True,
                    trial_started_at=trial_started_at,
                )
                db.session.add(setting)
            elif trial_started_at is not None:
                setting.trial_started_at = trial_started_at

            if not User.query.filter_by(username="superadmin").first():
                db.session.add(
                    User(
                        tenant_id=None,
                        branch_id=b1.id,
                        name="Platform SuperAdmin",
                        username="superadmin",
                        password_hash=generate_password_hash("pass123"),
                        role="superadmin",
                    )
                )
            if not User.query.filter_by(username="def_admin").first():
                db.session.add(
                    User(
                        tenant_id=t1.id,
                        branch_id=b1.id,
                        name="Default Admin",
                        username="def_admin",
                        password_hash=generate_password_hash("pass123"),
                        role="admin",
                    )
                )
            db.session.commit()
            return t1.id, b1.id

    def _login(self, username, password="pass123", host="localhost", client=None):
        cli = client or self.client
        return cli.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def test_cross_tenant_auth_uploads_wal_backup_and_slug_fuzzing(self):
        self._seed_superadmin_and_default()
        self.assertEqual(self._login("superadmin").status_code, 302)

        for slug, name in (("alpha", "Alpha Academy"), ("beta", "Beta Madrasa")):
            rp = self.client.post(
                "/superadmin/tenants",
                data={
                    "name": name,
                    "slug": slug,
                    "plan": "PRO",
                    "admin_name": f"{name} Admin",
                    "admin_username": "shared_admin",
                    "admin_password": "secret",
                },
                follow_redirects=True,
            )
            self.assertEqual(rp.status_code, 200)
            self.assertTrue(tenant_db_exists(slug))

        with self.app.test_client() as c_demo:
            self.assertEqual(
                c_demo.post("/demo/start", data={"role": "admin", "target": "dashboard"}).status_code,
                302,
            )
            self.assertTrue(tenant_db_exists("demo"))

        with self.app.app_context():
            alpha_t = SchoolTenant.query.filter_by(slug="alpha").first()
            beta_t = SchoolTenant.query.filter_by(slug="beta").first()
            with tenant_db_context(self.app, alpha_t):
                ca = ClassLevel(tenant_id=alpha_t.id, branch_id=1, name="Alpha Class", class_code="10")
                db.session.add(ca)
                db.session.flush()
                db.session.add(
                    Student(
                        tenant_id=alpha_t.id,
                        branch_id=1,
                        student_uid="ALPHA-01",
                        session_year="2026",
                        name_en="Alpha Student",
                        roll_number="01",
                        class_id=ca.id,
                    )
                )
                db.session.commit()
            with tenant_db_context(self.app, beta_t):
                cb = ClassLevel(tenant_id=beta_t.id, branch_id=1, name="Beta Class", class_code="10")
                db.session.add(cb)
                db.session.flush()
                db.session.add(
                    Student(
                        tenant_id=beta_t.id,
                        branch_id=1,
                        student_uid="BETA-01",
                        session_year="2026",
                        name_en="Beta Student",
                        roll_number="01",
                        class_id=cb.id,
                    )
                )
                db.session.commit()
            alpha_id = alpha_t.id
            beta_id = beta_t.id

        # 1. Cross-tenant session auth collision (id=1 on default -> alpha.localhost, and alpha -> beta/default)
        c_col = self.app.test_client()
        self.assertEqual(self._login("def_admin", host="localhost", client=c_col).status_code, 302)
        r_sw = c_col.get("/students", headers={"Host": "alpha.localhost"}, follow_redirects=False)
        self.assertEqual(r_sw.status_code, 302)
        self.assertIn("/login", r_sw.headers.get("Location", ""))

        c_ab = self.app.test_client()
        self.assertEqual(self._login("shared_admin", password="secret", host="alpha.localhost", client=c_ab).status_code, 302)
        r_b = c_ab.get("/students", headers={"Host": "beta.localhost"}, follow_redirects=False)
        self.assertEqual(r_b.status_code, 302)
        self.assertIn("/login", r_b.headers.get("Location", ""))

        c_al = self.app.test_client()
        self.assertEqual(self._login("shared_admin", password="secret", host="alpha.localhost", client=c_al).status_code, 302)
        r_loc = c_al.get("/dashboard", headers={"Host": "localhost"}, follow_redirects=False)
        self.assertEqual(r_loc.status_code, 302)
        self.assertIn("/login", r_loc.headers.get("Location", ""))

        # 2. Upload path isolation & missing-file 404
        with open(os.path.join(get_tenant_uploads_dir("alpha"), "only_alpha.png"), "wb") as f:
            f.write(b"ALPHA_PNG")
        with self.client.get("/static/uploads/only_alpha.png", headers={"Host": "alpha.localhost"}) as r1:
            self.assertEqual(r1.status_code, 200)
        with self.client.get("/static/uploads/only_alpha.png", headers={"Host": "beta.localhost"}) as r2:
            self.assertEqual(r2.status_code, 404)
        with self.client.get("/static/uploads/only_alpha.png", headers={"Host": "localhost"}) as r3:
            self.assertEqual(r3.status_code, 404)
        with self.client.get("/static/uploads/missing_file_999.png", headers={"Host": "alpha.localhost"}) as r4:
            self.assertEqual(r4.status_code, 404)

        # 3. Concurrent WAL read/write across alpha & beta
        def _rw(i):
            host = "alpha.localhost" if i % 2 == 0 else "beta.localhost"
            cli = self.app.test_client()
            if self._login("shared_admin", password="secret", host=host, client=cli).status_code != 302:
                return "login_fail"
            rs = cli.get("/students", headers={"Host": host})
            if rs.status_code != 200:
                return f"get_{rs.status_code}"
            html = rs.get_data(as_text=True)
            if i % 2 == 0 and ("Alpha Student" not in html or "Beta Student" in html):
                return "alpha_leak"
            if i % 2 == 1 and ("Beta Student" not in html or "Alpha Student" in html):
                return "beta_leak"
            rw = cli.post(
                "/academic/setup",
                data={"add_class": "1", "name": f"Conc_{i}", "class_code": str(30 + i)},
                headers={"Host": host},
                follow_redirects=False,
            )
            return "ok" if rw.status_code in (200, 302) else f"post_{rw.status_code}"

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(_rw, range(12)))
        self.assertEqual(outcomes, ["ok"] * 12)

        # 4. Backup .zip and .db integrity + restore isolation
        with self.client.get(f"/superadmin/tenants/{alpha_id}/backup") as r_zip:
            self.assertEqual(r_zip.status_code, 200)
            zip_bytes = r_zip.data
        with self.client.get(f"/superadmin/tenants/{alpha_id}/backup?format=db") as r_db:
            self.assertEqual(r_db.status_code, 200)
            db_bytes = r_db.data

        chk_path = os.path.join(self.temp_dir.name, "alpha_chk.db")
        with open(chk_path, "wb") as f:
            f.write(db_bytes)
        con = sqlite3.connect(chk_path)
        try:
            self.assertEqual(con.execute("PRAGMA integrity_check;").fetchone()[0], "ok")
            uids = [r[0] for r in con.execute("SELECT student_uid FROM student;").fetchall()]
            self.assertIn("ALPHA-01", uids)
            self.assertNotIn("BETA-01", uids)
        finally:
            con.close()

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertIn("school_data.db", zf.namelist())
            self.assertIn("uploads/only_alpha.png", zf.namelist())

        c_alpha = self.app.test_client()
        self._login("shared_admin", password="secret", host="alpha.localhost", client=c_alpha)
        with self.app.app_context():
            alpha_t = db.session.get(SchoolTenant, alpha_id)
            with tenant_db_context(self.app, alpha_t):
                alpha_cfg = SystemSetting.query.first()
                if alpha_cfg:
                    alpha_cfg.allow_admin_backup_restore = True
                Student.query.delete()
                db.session.commit()
        r_rest = c_alpha.post(
            "/admin/backup/restore",
            data={"backup_zip": (io.BytesIO(zip_bytes), "alpha.zip")},
            content_type="multipart/form-data",
            headers={"Host": "alpha.localhost"},
            follow_redirects=True,
        )
        self.assertEqual(r_rest.status_code, 200)
        with self.app.app_context():
            alpha_t = db.session.get(SchoolTenant, alpha_id)
            beta_t = db.session.get(SchoolTenant, beta_id)
            with tenant_db_context(self.app, alpha_t):
                self.assertEqual(Student.query.filter_by(student_uid="ALPHA-01").count(), 1)
            with tenant_db_context(self.app, beta_t):
                self.assertEqual(Student.query.filter_by(student_uid="BETA-01").count(), 1)
                self.assertEqual(Student.query.filter_by(student_uid="ALPHA-01").count(), 0)

        # 5. Slug path-traversal fuzzing
        for bad_slug in ("../evil", "..\\evil", "a/b", "", "   ", "%2e%2e/evil"):
            with self.assertRaises(ValueError):
                sanitize_tenant_slug(bad_slug)
            self.assertFalse(tenant_db_exists(bad_slug))
        for bad_host in ("../evil.localhost", "a/b.localhost"):
            self.assertLess(self.client.get("/", headers={"Host": bad_host}).status_code, 500)
        with self.client.session_transaction() as sess:
            sess["preview_tenant_slug"] = "../evil"
        self.assertLess(self.client.get("/", headers={"Host": "localhost"}).status_code, 500)

    def test_all_modules_disabled_403_html_json_and_zero_mutation(self):
        t1_id, b1_id = self._seed_superadmin_and_default()
        with self.app.app_context():
            cls = ClassLevel(tenant_id=t1_id, branch_id=b1_id, name="One", class_code="10")
            db.session.add(cls)
            db.session.flush()
            db.session.add(Subject(name="Bangla", class_id=cls.id, full_marks=100))
            db.session.add(Exam(tenant_id=t1_id, branch_id=b1_id, name="1st", year="2026"))
            db.session.add(
                Student(
                    tenant_id=t1_id,
                    branch_id=b1_id,
                    student_uid="20261001",
                    session_year="2026",
                    name_en="S1",
                    roll_number="01",
                    class_id=cls.id,
                    guardian_phone="01711111111",
                )
            )
            db.session.commit()
            cls_id = cls.id

        self.assertEqual(self._login("def_admin").status_code, 302)

        probes = {
            "results_cards": [
                ("GET", "/marks/entry", {}),
                ("POST", "/marks/entry", {"subject_id": "1", "exam_id": "1"}),
                ("GET", "/reports/tabulation", {}),
                ("GET", "/reports/id-cards", {}),
            ],
            "website_cms": [
                ("GET", "/admin/website", {}),
                ("POST", "/admin/website/notices", {"title": "ShouldNotSave"}),
                ("GET", "/notices", {}),
                ("POST", "/admission", {"applicant_name": "Blocked", "phone": "017"}),
            ],
            "fees_accounting": [
                ("GET", "/fees", {}),
                ("POST", "/fees", {"student_query": "20261001", "amount": "500", "paid_amount": "500"}),
                ("POST", "/accounting/heads", {"name": "BlockedHead", "type": "income"}),
            ],
            "online_payment": [
                ("GET", "/pay", {}),
                ("POST", "/pay/manual/submit", {"gateway": "bkash_manual", "manual_sender_phone": "017", "manual_trx_id": "B1", "amount": "100"}),
                ("GET", "/admin/payments", {}),
            ],
            "hr_biometric": [
                ("GET", "/hr/staff", {}),
                ("POST", "/hr/staff", {"name": "BlockedStaff"}),
                ("GET", "/iclock/cdata?SN=XX", {}),
            ],
            "portals_pwa": [
                ("GET", "/portal/teacher", {}),
                ("GET", "/portal/parent", {}),
                ("POST", "/portal/homework", {"title": "BlockedHW", "class_id": str(cls_id)}),
            ],
            "multi_branch": [
                ("GET", "/superadmin/branches", {}),
                ("POST", "/superadmin/branches", {"name": "BlockedBranch"}),
            ],
        }

        for mod_key, endpoints in probes.items():
            with self.app.app_context():
                t = db.session.get(SchoolTenant, t1_id)
                t.enabled_modules = json.dumps([m for m in ALL_MODULE_KEYS if m != mod_key])
                db.session.commit()
                invalidate_module_cache()

            for method, path, data in endpoints:
                rh = self.client.get(path) if method == "GET" else self.client.post(path, data=data)
                rj = (
                    self.client.get(path, headers={"Accept": "application/json"})
                    if method == "GET"
                    else self.client.post(path, data=data, headers={"Accept": "application/json"})
                )
                self.assertEqual(rh.status_code, 403, f"Expected 403 HTML for {method} {path}")
                self.assertEqual(rj.status_code, 403, f"Expected 403 JSON for {method} {path}")
                self.assertEqual(rj.get_json().get("module"), mod_key)

        with self.app.app_context():
            self.assertEqual(WebsiteNotice.query.count(), 0)
            self.assertEqual(OnlineAdmission.query.count(), 0)
            self.assertEqual(FeePayment.query.count(), 0)
            self.assertEqual(PaymentTransaction.query.count(), 0)
            self.assertEqual(StaffProfile.query.count(), 0)
            self.assertEqual(Branch.query.count(), 1)

            # sms_alerts disabled -> skip HTTP and log disabled
            t = db.session.get(SchoolTenant, t1_id)
            t.enabled_modules = json.dumps([m for m in ALL_MODULE_KEYS if m != "sms_alerts"])
            s = SystemSetting.query.filter_by(tenant_id=t1_id).first()
            s.sms_gateway_url = "https://127.0.0.1:9/send?to={to}&msg={message}"
            db.session.commit()
            invalidate_module_cache()
            with patch("app.services.notification_service.urllib.request.urlopen") as m_open:
                log_e = send_sms("01700000000", "Hi", setting=s, tenant_id=t1_id, branch_id=b1_id)
                m_open.assert_not_called()
                self.assertEqual(log_e.status, "disabled")

            # enabled_modules=None restores all 9
            t.enabled_modules = None
            db.session.commit()
            invalidate_module_cache()
            self.assertEqual(get_effective_modules(tenant=t), set(ALL_MODULE_KEYS))

        # RSA license intersection over HTTP
        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_nums = priv.private_numbers().public_numbers
        p_bytes = json.dumps(
            {
                "mid": "*",
                "school": "Default Primary School",
                "plan": "CUSTOM",
                "exp": "LIFETIME",
                "issued": "2026-12-21",
                "modules": ["core", "results_cards", "fees_accounting"],
            },
            separators=(",", ":"),
        ).encode("utf-8")
        sig = priv.sign(p_bytes, padding.PKCS1v15(), hashes.SHA256())
        key_str = (
            "SB1."
            + base64.urlsafe_b64encode(p_bytes).rstrip(b"=").decode("ascii")
            + "."
            + base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
        )
        with patch.object(license_service, "PUBLIC_N", pub_nums.n), patch.object(license_service, "PUBLIC_E", pub_nums.e):
            with self.app.app_context():
                t = db.session.get(SchoolTenant, t1_id)
                s = SystemSetting.query.filter_by(tenant_id=t1_id).first()
                s.license_key = key_str
                t.enabled_modules = json.dumps(["core", "results_cards", "website_cms"])
                db.session.commit()
                invalidate_module_cache()
            self.assertEqual(self.client.get("/marks/entry").status_code, 200)
            self.assertEqual(self.client.get("/fees").status_code, 403)
            self.assertEqual(self.client.get("/notices").status_code, 403)

    def test_superadmin_max_students_non_finite_does_not_500(self):
        """Regression test: max_students='inf'/'-inf'/'1e500' must not raise OverflowError."""
        t1_id, _ = self._seed_superadmin_and_default()
        self.assertEqual(self._login("superadmin").status_code, 302)

        for bad_ms in ("inf", "-inf", "1e500", "NaN", "abc"):
            resp = self.client.post(
                f"/superadmin/tenants/{t1_id}/update",
                data={"plan": "PRO", "max_students": bad_ms},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200, f"max_students={bad_ms!r} caused status {resp.status_code}")

        for bad_rate in ("NaN", "Inf", "-Inf", "1e500", "-100", "abc"):
            r_rate = self.client.post(
                f"/superadmin/tenants/{t1_id}/update",
                data={"plan": "CUSTOM", "rate_override_present": "1", "rate_override": "1", "monthly_rate": bad_rate},
                follow_redirects=True,
            )
            self.assertEqual(r_rate.status_code, 200)

    def test_superadmin_backup_tenant_accessible_when_default_trial_expired(self):
        """Regression test: SuperAdmin backup download must not be blocked when default trial expired."""
        t1_id, _ = self._seed_superadmin_and_default(trial_started_at="2020-01-01")
        self.assertEqual(self._login("superadmin").status_code, 302)

        with self.client.get(f"/superadmin/tenants/{t1_id}/backup", follow_redirects=False) as r_bk:
            self.assertEqual(
                r_bk.status_code,
                200,
                f"Expected 200 ZIP backup when default trial expired, got {r_bk.status_code} (Location={r_bk.headers.get('Location')})",
            )

    def test_saas_demo_all_roles_and_public_website_assets(self):
        self._seed_superadmin_and_default()
        os.environ["SB_ROOT_MODE"] = "saas"

        # GET / serves SaaS landing when SB_ROOT_MODE=saas
        r_root = self.client.get("/", headers={"Host": "localhost"})
        self.assertEqual(r_root.status_code, 200)
        self.assertIn("SB EduSuite", r_root.get_data(as_text=True))

        # All 4 demo roles start cleanly
        for role, target, marker in (
            ("admin", "dashboard", "Sunrise Model School"),
            ("teacher", "teacher", "Ustad Tariqul Islam"),
            ("parent", "parent", "Ayman Rahman"),
            ("accountant", "accounting", "Donation"),
        ):
            c_role = self.app.test_client()
            rd = c_role.post("/demo/start", data={"role": role, "target": target}, follow_redirects=True)
            self.assertEqual(rd.status_code, 200)
            self.assertIn(marker, rd.get_data(as_text=True))

        # Public website pages + zero broken images + zero external CDNs
        c_pub = self.app.test_client()
        c_pub.post("/demo/start", data={"role": "admin", "target": "public"}, follow_redirects=True)

        img_re = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.I)
        ext_re = re.compile(r'<(?:script|link|img)[^>]+(?:src|href)=["\'](https?://[^"\']+)["\']', re.I)

        checked = {}
        for page in (
            "/",
            "/notices",
            "/teachers",
            "/gallery",
            "/admission",
            "/results",
            "/page/about",
            "/page/principal",
            "/page/history",
            "/page/contact",
        ):
            rp = c_pub.get(page, headers={"Host": "localhost"})
            self.assertEqual(rp.status_code, 200, f"GET {page} failed")
            html = rp.get_data(as_text=True)
            self.assertEqual(ext_re.findall(html), [], f"External CDN URL in {page}")
            for src in img_re.findall(html):
                if src.startswith("data:"):
                    continue
                if src not in checked:
                    with c_pub.get(src, headers={"Host": "localhost"}) as ra:
                        checked[src] = ra.status_code
                self.assertEqual(checked[src], 200, f"Broken img {src} on {page}")

        self.assertGreater(len(checked), 0)

    def test_calendar_and_media_boundary_probes(self):
        self.assertEqual(get_bangla_date(date(2024, 4, 13))["month_en"], "Chaitra")
        self.assertEqual(get_bangla_date(date(2024, 4, 14))["month_en"], "Boishakh")
        self.assertEqual(get_bangla_date(date(2024, 2, 29))["month_en"], "Falgun")
        self.assertEqual(get_bangla_date(date(2024, 3, 14))["day"], 30)
        self.assertEqual(get_bangla_date(date(2025, 3, 14))["day"], 29)
        self.assertEqual(get_bangla_date(date(2026, 12, 31))["month_en"], "Poush")

        d0 = date(2024, 1, 1)
        prev_h = None
        for i in range(400):
            cur = d0 + timedelta(days=i)
            hd = get_hijri_date(cur)
            self.assertTrue(1 <= hd["month"] <= 12)
            self.assertTrue(1 <= hd["day"] <= 30)
            if prev_h is not None:
                if hd["day"] == 1:
                    self.assertEqual(hd["month"], (prev_h["month"] % 12) + 1)
                else:
                    self.assertEqual(hd["day"], prev_h["day"] + 1)
            prev_h = hd
        self.assertTrue(get_header_calendar_dates(date(2026, 12, 31))["bn_hijri"])

        with tempfile.TemporaryDirectory(prefix="sb_media_p_") as tmp:
            # Truncated / corrupted / empty fallback
            buf = io.BytesIO()
            Image.new("RGB", (100, 100), (1, 2, 3)).save(buf, format="PNG")
            trunc = buf.getvalue()[:30]
            for fname, raw in (("trunc.png", trunc), ("bad.jpg", b"not-an-image"), ("empty.png", b"")):
                dest = os.path.join(tmp, fname)
                save_compressed_image(FileStorage(stream=io.BytesIO(raw), filename=fname), dest)
                with open(dest, "rb") as f:
                    self.assertEqual(f.read(), raw)

            # 4000x3000 RGBA PNG saved to .jpg
            big = io.BytesIO()
            Image.new("RGBA", (4000, 3000), (50, 100, 150, 200)).save(big, format="PNG")
            big.seek(0)
            big_dest = os.path.join(tmp, "big.jpg")
            save_compressed_image(FileStorage(stream=big, filename="big.png"), big_dest, max_size=(1400, 1400))
            with Image.open(big_dest) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertEqual(im.mode, "RGB")
                self.assertLessEqual(im.width, 1400)
                self.assertLessEqual(im.height, 1400)

            # SVG pass-through
            svg = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
            svg_dest = os.path.join(tmp, "a.svg")
            save_compressed_image(FileStorage(stream=io.BytesIO(svg), filename="a.svg"), svg_dest)
            with open(svg_dest, "rb") as f:
                self.assertEqual(f.read(), svg)


if __name__ == "__main__":
    unittest.main()
