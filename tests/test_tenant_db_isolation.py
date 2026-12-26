import io
import os
import sqlite3
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select as sa_select
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import (
    AccountHead,
    AuditLog,
    Branch,
    ClassLevel,
    SchoolTenant,
    Student,
    SystemSetting,
    User,
)
from app.paths import (
    get_db_path,
    get_tenant_db_path,
    get_tenant_dir,
    get_tenant_uploads_dir,
    sanitize_tenant_slug,
    tenant_db_exists,
)
from app.services.tenant_service import (
    dispose_tenant_engines,
    ensure_default_tenant_and_branch,
    get_tenant_engine,
    tenant_db_context,
)
from tests.base import BaseTestCase


class TestTenantDBIsolation(BaseTestCase):
    def _seed_superadmin(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            if not SystemSetting.query.filter_by(tenant_id=t1.id).first():
                db.session.add(
                    SystemSetting(
                        tenant_id=t1.id,
                        branch_id=b1.id,
                        school_name="Default Primary School",
                        setup_completed=True,
                        results_published=True,
                    )
                )
            if not User.query.filter_by(username="superadmin1").first():
                db.session.add(
                    User(
                        tenant_id=None,
                        branch_id=b1.id,
                        name="Platform SuperAdmin",
                        username="superadmin1",
                        password_hash=generate_password_hash("pass123"),
                        role="superadmin",
                    )
                )
            if not User.query.filter_by(username="default_admin").first():
                db.session.add(
                    User(
                        tenant_id=t1.id,
                        branch_id=b1.id,
                        name="Default Admin",
                        username="default_admin",
                        password_hash=generate_password_hash("pass123"),
                        role="admin",
                    )
                )
            db.session.commit()
            return t1.id, b1.id

    def _login(self, username, password="pass123", host="localhost", client=None):
        c = client or self.client
        return c.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def test_slug_sanitization_blocks_path_traversal(self):
        for bad_slug in ("", "   ", "../etc", "..\\win", "a/b", "a\\b", "..", "-leading", "bad slug!"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_slug!r}"):
                sanitize_tenant_slug(bad_slug)
            with self.assertRaises(ValueError):
                get_tenant_dir(bad_slug)
            self.assertFalse(tenant_db_exists(bad_slug))

        self.assertEqual(sanitize_tenant_slug("Madrasa_1-A"), "madrasa_1-a")

    def test_db_per_tenant_provisioning_data_uploads_and_auth_isolation(self):
        self._seed_superadmin()
        self._login("superadmin1", host="localhost")

        # Create two isolated tenants that BOTH reuse admin_username='principal'
        for slug, name, domain in (
            ("madrasa1", "Darul Ulum Madrasa", "www.madrasa1.edu.bd"),
            ("madrasa2", "Al-Noor Academy", "www.madrasa2.edu.bd"),
        ):
            r = self.client.post(
                "/superadmin/tenants",
                data={
                    "name": name,
                    "slug": slug,
                    "custom_domain": domain,
                    "plan": "PRO",
                    "admin_name": f"{name} Principal",
                    "admin_username": "principal",
                    "admin_password": "secret123",
                },
                follow_redirects=True,
            )
            self.assertEqual(r.status_code, 200)

        # Verify physical isolated SQLite DBs & uploads dirs exist
        self.assertTrue(os.path.isfile(get_tenant_db_path("madrasa1")))
        self.assertTrue(os.path.isfile(get_tenant_db_path("madrasa2")))
        self.assertTrue(os.path.isdir(get_tenant_uploads_dir("madrasa1")))
        self.assertTrue(os.path.isdir(get_tenant_uploads_dir("madrasa2")))

        with self.app.app_context():
            m1 = SchoolTenant.query.filter_by(slug="madrasa1").first()
            m2 = SchoolTenant.query.filter_by(slug="madrasa2").first()
            self.assertIsNotNone(m1)
            self.assertIsNotNone(m2)
            # Master DB User table must NOT have 'principal' leaked into it
            self.assertIsNone(User.query.filter_by(username="principal").first())

            # Mirror SchoolTenant row exists inside each tenant DB & passes PRAGMA foreign_keys=ON
            for tenant_obj in (m1, m2):
                eng = get_tenant_engine(self.app, tenant_obj.slug)
                with eng.connect() as conn:
                    row = conn.execute(
                        sa_select(SchoolTenant.__table__.c.slug).where(SchoolTenant.__table__.c.id == tenant_obj.id)
                    ).first()
                    self.assertIsNotNone(row)
                    self.assertEqual(row[0], tenant_obj.slug)

            # Seed separate students and uploads in each tenant DB
            with tenant_db_context(self.app, m1):
                cls1 = ClassLevel(tenant_id=m1.id, branch_id=1, name="Hifz One", class_code="30")
                db.session.add(cls1)
                db.session.flush()
                db.session.add(
                    Student(
                        tenant_id=m1.id,
                        branch_id=1,
                        student_uid="M1-001",
                        session_year="2026",
                        name_en="Tariq Madrasa1",
                        roll_number="01",
                        class_id=cls1.id,
                    )
                )
                db.session.commit()
                self.assertEqual(AccountHead.query.count(), 8)

            with tenant_db_context(self.app, m2):
                cls2 = ClassLevel(tenant_id=m2.id, branch_id=1, name="Class Six", class_code="80")
                db.session.add(cls2)
                db.session.flush()
                db.session.add(
                    Student(
                        tenant_id=m2.id,
                        branch_id=1,
                        student_uid="M2-001",
                        session_year="2026",
                        name_en="Zayd Madrasa2",
                        roll_number="01",
                        class_id=cls2.id,
                    )
                )
                db.session.commit()

            # Primary DB remains completely free of madrasa1/madrasa2 students
            self.assertEqual(Student.query.count(), 0)

        # Separate uploads isolation via /static/uploads/<filename>
        with open(os.path.join(get_tenant_uploads_dir("madrasa1"), "m1_logo.txt"), "wb") as f:
            f.write(b"MADRASA1_LOGO")
        with open(os.path.join(get_tenant_uploads_dir("madrasa2"), "m2_logo.txt"), "wb") as f:
            f.write(b"MADRASA2_LOGO")

        with self.client.get("/static/uploads/m1_logo.txt", headers={"Host": "madrasa1.example.com"}) as r_up1:
            self.assertEqual(r_up1.status_code, 200)
            self.assertEqual(r_up1.data, b"MADRASA1_LOGO")

        with self.client.get("/static/uploads/m1_logo.txt", headers={"Host": "madrasa2.example.com"}) as r_up_leak:
            self.assertEqual(r_up_leak.status_code, 404)

        # SuperAdmin directory displays accurate per-tenant stats from isolated DBs
        r_list = self.client.get("/superadmin/tenants", headers={"Host": "localhost"})
        self.assertEqual(r_list.status_code, 200)
        html_list = r_list.get_data(as_text=True)
        self.assertIn("Darul Ulum Madrasa", html_list)
        self.assertIn("Al-Noor Academy", html_list)

        # Cross-tenant session auth guard: logging in on localhost (id=1) does NOT authenticate on madrasa1
        c_cross = self.app.test_client()
        r_def_login = self._login("default_admin", host="localhost", client=c_cross)
        self.assertEqual(r_def_login.status_code, 302)
        with c_cross.session_transaction() as sess:
            self.assertEqual(sess.get("_auth_tenant_slug"), "default")

        r_cross_dash = c_cross.get("/dashboard", headers={"Host": "madrasa1.example.com"}, follow_redirects=False)
        self.assertEqual(r_cross_dash.status_code, 302)
        self.assertIn("/login", r_cross_dash.headers.get("Location", ""))

        # Log into madrasa1 with shared username 'principal' -> sees ONLY madrasa1 student
        c_m1 = self.app.test_client()
        r_m1_login = self._login("principal", password="secret123", host="madrasa1.example.com", client=c_m1)
        self.assertEqual(r_m1_login.status_code, 302)
        r_m1_students = c_m1.get("/students", headers={"Host": "madrasa1.example.com"})
        self.assertEqual(r_m1_students.status_code, 200)
        m1_html = r_m1_students.get_data(as_text=True)
        self.assertIn("Tariq Madrasa1", m1_html)
        self.assertNotIn("Zayd Madrasa2", m1_html)

    def test_mirror_sync_on_update_and_toggle_and_inline_fallback(self):
        self._seed_superadmin()
        self._login("superadmin1", host="localhost")

        self.client.post(
            "/superadmin/tenants",
            data={
                "name": "Sync School",
                "slug": "syncschool",
                "plan": "PRO",
                "admin_username": "sync_admin",
                "admin_password": "secret123",
            },
        )
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="syncschool").first()
            t_id = t.id

        # Update name & plan -> mirror row inside isolated DB updates
        self.client.post(
            f"/superadmin/tenants/{t_id}/update",
            data={"name": "Sync School Updated", "plan": "ENTERPRISE"},
        )
        self.client.post(f"/superadmin/tenants/{t_id}/toggle-status")

        with self.app.app_context():
            eng = get_tenant_engine(self.app, "syncschool")
            with eng.connect() as conn:
                tbl = SchoolTenant.__table__
                row = conn.execute(
                    sa_select(tbl.c.name, tbl.c.plan, tbl.c.status).where(tbl.c.id == t_id)
                ).first()
                self.assertEqual(tuple(row), ("Sync School Updated", "ENTERPRISE", "suspended"))

        # Legacy inline secondary tenant without provisioned DB falls back to primary DB cleanly
        with self.app.app_context():
            inline_t = SchoolTenant(name="Inline School", slug="inlineonly", plan="PRO", status="active")
            db.session.add(inline_t)
            db.session.commit()
            self.assertFalse(tenant_db_exists("inlineonly"))
        r_inline = self.client.get("/", headers={"Host": "inlineonly.example.com"})
        self.assertEqual(r_inline.status_code, 200)

    def test_per_tenant_backup_zip_raw_db_auto_snapshot_and_restore(self):
        self._seed_superadmin()
        self._login("superadmin1", host="localhost")

        self.client.post(
            "/superadmin/tenants",
            data={
                "name": "Backup Madrasa",
                "slug": "bkmadrasa",
                "plan": "PRO",
                "admin_username": "bk_admin",
                "admin_password": "secret123",
            },
        )
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="bkmadrasa").first()
            t_id = t.id
            with tenant_db_context(self.app, t):
                cls = ClassLevel(tenant_id=t.id, branch_id=1, name="One", class_code="30")
                db.session.add(cls)
                db.session.flush()
                db.session.add(
                    Student(
                        tenant_id=t.id,
                        branch_id=1,
                        student_uid="BK-001",
                        session_year="2026",
                        name_en="Backup Student One",
                        roll_number="01",
                        class_id=cls.id,
                    )
                )
                db.session.commit()

        with open(os.path.join(get_tenant_uploads_dir("bkmadrasa"), "crest.txt"), "wb") as f:
            f.write(b"CREST_BYTES")

        # 1. SuperAdmin ZIP backup
        r_zip = self.client.get(f"/superadmin/tenants/{t_id}/backup")
        self.assertEqual(r_zip.status_code, 200)
        zip_bytes = r_zip.data
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("school_data.db", names)
            self.assertIn("backup_manifest.json", names)
            self.assertIn("uploads/crest.txt", names)
            manifest = json_loads(zf.read("backup_manifest.json").decode("utf-8"))
            self.assertEqual(manifest["tenant"], "bkmadrasa")

        # 2. SuperAdmin raw SQLite DB backup
        r_db = self.client.get(f"/superadmin/tenants/{t_id}/backup?format=db")
        self.assertEqual(r_db.status_code, 200)
        self.assertTrue(r_db.data.startswith(b"SQLite format 3\x00"))

        # 3. Tenant admin auto-snapshot saves in tenants/bkmadrasa/backups/
        c_bk = self.app.test_client()
        self._login("bk_admin", password="secret123", host="bkmadrasa.example.com", client=c_bk)
        r_snap = c_bk.post(
            "/admin/backup/auto-snapshot?format=json",
            headers={"Host": "bkmadrasa.example.com"},
        )
        self.assertEqual(r_snap.status_code, 200)
        snap_data = r_snap.get_json()
        self.assertTrue(snap_data["ok"])
        self.assertEqual(snap_data["stats"]["students"], 1)
        expected_bk_dir = os.path.abspath(os.path.join(get_tenant_dir("bkmadrasa"), "backups"))
        self.assertTrue(os.path.abspath(snap_data["path"]).startswith(expected_bk_dir + os.sep))
        self.assertTrue(os.path.isfile(snap_data["path"]))

        # 4. Delete student in tenant DB, enable delegated backup restore, then restore from ZIP
        with self.app.app_context():
            t = db.session.get(SchoolTenant, t_id)
            with tenant_db_context(self.app, t):
                st_cfg = SystemSetting.query.first()
                if st_cfg:
                    st_cfg.allow_admin_backup_restore = True
                Student.query.delete()
                db.session.commit()
                self.assertEqual(Student.query.count(), 0)

        r_restore = c_bk.post(
            "/admin/backup/restore",
            data={"backup_zip": (io.BytesIO(zip_bytes), "bkmadrasa_backup.zip")},
            content_type="multipart/form-data",
            headers={"Host": "bkmadrasa.example.com"},
            follow_redirects=True,
        )
        self.assertEqual(r_restore.status_code, 200)

        with self.app.app_context():
            t = db.session.get(SchoolTenant, t_id)
            with tenant_db_context(self.app, t):
                st = Student.query.filter_by(student_uid="BK-001").first()
                self.assertIsNotNone(st)
                self.assertEqual(st.name_en, "Backup Student One")
                restore_audit = AuditLog.query.filter_by(action="BACKUP_RESTORED").first()
                self.assertIsNotNone(restore_audit, "BACKUP_RESTORED AuditLog must persist in restored tenant DB")
                self.assertEqual(restore_audit.username, "bk_admin")
            # Primary DB remains clean
            self.assertEqual(Student.query.count(), 0)
            self.assertIsNone(AuditLog.query.filter_by(action="BACKUP_RESTORED").first())

        # Verify restore_backup_zip keeps g._tenant_db_engine bound to the live post-restore engine
        with self.app.test_request_context("/", headers={"Host": "bkmadrasa.example.com"}):
            from flask import g
            from app.services.tenant_service import resolve_tenant_and_branch
            from app.services.backup_service import restore_backup_zip
            resolve_tenant_and_branch()
            old_eng = g._tenant_db_engine
            ok_r, _ = restore_backup_zip(self.app, db, io.BytesIO(zip_bytes))
            self.assertTrue(ok_r)
            self.assertIsNotNone(g._tenant_db_engine)
            self.assertIsNot(g._tenant_db_engine, old_eng)
            self.assertEqual(Student.query.filter_by(student_uid="BK-001").count(), 1)

    def test_setup_admin_blocked_on_isolated_tenant_with_custom_admin(self):
        self._seed_superadmin()
        self._login("superadmin1", host="localhost")
        self.client.post(
            "/superadmin/tenants",
            data={
                "name": "Alpha Isolated School",
                "slug": "alphasafe",
                "plan": "PRO",
                "admin_username": "alpha_admin",
                "admin_password": "secret123",
            },
        )

        anon = self.app.test_client()
        r_setup = anon.get("/setup-admin", headers={"Host": "alphasafe.example.com"})
        self.assertEqual(r_setup.status_code, 302)
        self.assertIn("/login", r_setup.headers.get("Location", ""))

        with self.app.app_context():
            t_alpha = SchoolTenant.query.filter_by(slug="alphasafe").first()
            with tenant_db_context(self.app, t_alpha):
                self.assertIsNone(User.query.filter_by(username="admin").first())
                self.assertIsNotNone(User.query.filter_by(username="alpha_admin").first())

    def test_concurrent_wal_requests_and_windows_temp_cleanup(self):
        self._seed_superadmin()
        self._login("superadmin1", host="localhost")

        for slug in ("conc1", "conc2"):
            self.client.post(
                "/superadmin/tenants",
                data={
                    "name": f"Concurrent {slug}",
                    "slug": slug,
                    "plan": "PRO",
                    "admin_username": f"{slug}_admin",
                    "admin_password": "secret123",
                },
            )

        with self.app.app_context():
            t1 = SchoolTenant.query.filter_by(slug="conc1").first()
            t2 = SchoolTenant.query.filter_by(slug="conc2").first()
            for t, s_name in ((t1, "Student Conc1"), (t2, "Student Conc2")):
                with tenant_db_context(self.app, t):
                    cls = ClassLevel(tenant_id=t.id, branch_id=1, name="Play", class_code="10")
                    db.session.add(cls)
                    db.session.flush()
                    db.session.add(
                        Student(
                            tenant_id=t.id,
                            branch_id=1,
                            student_uid=f"{t.slug.upper()}-01",
                            session_year="2026",
                            name_en=s_name,
                            roll_number="01",
                            class_id=cls.id,
                        )
                    )
                    db.session.commit()

        def _hit(host):
            c = self.app.test_client()
            r = c.get("/results", headers={"Host": host})
            return r.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [
                pool.submit(_hit, "conc1.example.com" if i % 2 == 0 else "conc2.example.com")
                for i in range(12)
            ]
            statuses = [f.result() for f in futs]
        self.assertEqual(statuses, [200] * 12)

        # Verify explicit temp dir cleanup with isolated tenant engine succeeds without WinError 32
        with tempfile.TemporaryDirectory(prefix="sb_win_cleanup_") as tmp_dir:
            prev_dir = os.environ.get("SB_DATA_DIR")
            extra_app = None
            try:
                os.environ["SB_DATA_DIR"] = tmp_dir
                extra_app = create_app()
                with extra_app.app_context():
                    ensure_default_tenant_and_branch()
                    t_extra = SchoolTenant(name="WinClean", slug="winclean", plan="PRO", status="active")
                    db.session.add(t_extra)
                    db.session.commit()
                    from app.services.tenant_service import provision_tenant_database
                    provision_tenant_database(extra_app, t_extra, admin_username="wc_admin")
                dispose_tenant_engines(extra_app)
            finally:
                if extra_app is not None:
                    with extra_app.app_context():
                        db.session.remove()
                        db.engine.dispose()
                if prev_dir is None:
                    os.environ.pop("SB_DATA_DIR", None)
                else:
                    os.environ["SB_DATA_DIR"] = prev_dir


def json_loads(raw: str):
    import json
    return json.loads(raw)
