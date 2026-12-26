import gzip
import importlib
import os
import sqlite3
import sys

from flask import g
from sqlalchemy import inspect, text
from werkzeug.exceptions import NotFound
from werkzeug.security import generate_password_hash

from app import db, ensure_database_schema
from app.models import (
    Attendance,
    Branch,
    ClassLevel,
    Exam,
    FeePayment,
    Mark,
    SchoolTenant,
    Section,
    Student,
    Subject,
    SystemSetting,
    User,
    generate_student_uid,
    get_bulk_attendance_summaries,
)
from app.services.tenant_service import (
    ensure_default_tenant_and_branch,
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)
from tests.base import PROD_DB_PATH, BaseTestCase


class TestLegacyMigrationAndSchema(BaseTestCase):
    CREATE_APP = False

    def test_legacy_db_migrates_preserving_rows(self):
        legacy_db_path = os.path.join(self.temp_dir.name, "school_data.db")
        self.assertNotEqual(os.path.abspath(legacy_db_path), PROD_DB_PATH)

        conn = sqlite3.connect(legacy_db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE branch (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(100) NOT NULL
                );
                CREATE TABLE class_level (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(50) NOT NULL,
                    class_code VARCHAR(10),
                    branch_id INTEGER REFERENCES branch(id)
                );
                CREATE TABLE section (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(50) NOT NULL,
                    class_id INTEGER NOT NULL REFERENCES class_level(id)
                );
                CREATE TABLE subject (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(100) NOT NULL,
                    class_id INTEGER NOT NULL REFERENCES class_level(id),
                    has_monthly_exam BOOLEAN DEFAULT 1,
                    full_marks INTEGER DEFAULT 100
                );
                CREATE TABLE student (
                    id INTEGER PRIMARY KEY,
                    student_uid VARCHAR(30) UNIQUE,
                    session_year VARCHAR(10) DEFAULT '2026',
                    name_en VARCHAR(100) NOT NULL,
                    name_bn VARCHAR(100),
                    roll_number VARCHAR(20) NOT NULL,
                    class_id INTEGER REFERENCES class_level(id),
                    section_id INTEGER REFERENCES section(id),
                    photo VARCHAR(255) DEFAULT 'default.png',
                    previous_class VARCHAR(150),
                    dob VARCHAR(20),
                    gender VARCHAR(10),
                    religion VARCHAR(50),
                    blood_group VARCHAR(5),
                    father_name VARCHAR(100),
                    mother_name VARCHAR(100),
                    guardian_name VARCHAR(100),
                    phone VARCHAR(20),
                    guardian_phone VARCHAR(20),
                    address TEXT,
                    status VARCHAR(20) DEFAULT 'Active',
                    created_at DATETIME
                );
                CREATE TABLE exam (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(100) NOT NULL,
                    year VARCHAR(10) NOT NULL,
                    term_weight INTEGER DEFAULT 25
                );
                CREATE TABLE mark (
                    id INTEGER PRIMARY KEY,
                    student_id INTEGER NOT NULL REFERENCES student(id),
                    subject_id INTEGER NOT NULL REFERENCES subject(id),
                    exam_id INTEGER NOT NULL REFERENCES exam(id),
                    monthly_mark FLOAT DEFAULT 0.0,
                    semester_mark FLOAT DEFAULT 0.0,
                    is_absent BOOLEAN DEFAULT 0
                );
                CREATE TABLE system_setting (
                    id INTEGER PRIMARY KEY,
                    school_name VARCHAR(150),
                    school_address VARCHAR(250),
                    pass_marks_percentage FLOAT DEFAULT 33.0,
                    enable_google_sync BOOLEAN DEFAULT 0,
                    school_logo VARCHAR(255),
                    principal_signature VARCHAR(255)
                );
                CREATE TABLE user (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(100) NOT NULL,
                    username VARCHAR(50) UNIQUE NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    role VARCHAR(20) DEFAULT 'admin'
                );
                CREATE TABLE teacher_subject (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES user(id),
                    class_id INTEGER NOT NULL REFERENCES class_level(id),
                    subject_id INTEGER NOT NULL REFERENCES subject(id)
                );
                CREATE TABLE attendance (
                    id INTEGER PRIMARY KEY,
                    student_id INTEGER NOT NULL REFERENCES student(id),
                    class_id INTEGER NOT NULL REFERENCES class_level(id),
                    section_id INTEGER REFERENCES section(id),
                    date VARCHAR(15) NOT NULL,
                    status VARCHAR(15) DEFAULT 'Present',
                    remarks VARCHAR(150),
                    recorded_by INTEGER REFERENCES user(id),
                    created_at DATETIME
                );
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER REFERENCES user(id),
                    username VARCHAR(80),
                    action VARCHAR(100) NOT NULL,
                    entity_type VARCHAR(50),
                    entity_id VARCHAR(50),
                    details TEXT,
                    ip_address VARCHAR(60),
                    created_at DATETIME
                );
                CREATE TABLE fee_payment (
                    id INTEGER PRIMARY KEY,
                    receipt_no VARCHAR(35) UNIQUE NOT NULL,
                    student_id INTEGER NOT NULL REFERENCES student(id),
                    session_year VARCHAR(10) DEFAULT '2026',
                    fee_type VARCHAR(60) NOT NULL,
                    month_name VARCHAR(25),
                    amount FLOAT DEFAULT 0.0,
                    discount FLOAT DEFAULT 0.0,
                    paid_amount FLOAT DEFAULT 0.0,
                    payment_method VARCHAR(30) DEFAULT 'Cash',
                    payment_date VARCHAR(15) NOT NULL,
                    remarks VARCHAR(200),
                    collected_by VARCHAR(80),
                    created_at DATETIME
                );

                INSERT INTO system_setting (id, school_name, school_address)
                VALUES (1, 'Legacy Ideal School', 'Dhaka-1205');
                INSERT INTO branch (id, name) VALUES (1, 'Main Campus');
                INSERT INTO class_level (id, name, class_code, branch_id) VALUES (1, 'One', '30', 1);
                INSERT INTO student (id, student_uid, session_year, name_en, roll_number, class_id, phone)
                VALUES (1, '20263001', '2026', 'Legacy Student', '01', 1, '01700000001');
                INSERT INTO user (id, name, username, password_hash, role)
                VALUES (1, 'Legacy Admin', 'admin', 'hash123', 'admin');
                INSERT INTO fee_payment (id, receipt_no, student_id, fee_type, amount, paid_amount, payment_date)
                VALUES (1, 'RCP-2026-0001', 1, 'Monthly Tuition', 1200.0, 1200.0, '2026-01-10');
                """
            )
            conn.commit()
        finally:
            conn.close()

        self.app = self.make_app()
        # Running ensure_database_schema again must be idempotent
        ensure_database_schema(self.app)

        with self.app.app_context():
            inspector = inspect(db.engine)
            expected_cols = {
                "system_setting": {"tenant_id", "branch_id", "language", "bkash_number", "sslc_store_id"},
                "branch": {"tenant_id", "code", "address", "phone", "is_main", "is_active"},
                "class_level": {"tenant_id", "branch_id"},
                "student": {"tenant_id", "branch_id"},
                "exam": {"tenant_id", "branch_id"},
                "user": {"tenant_id", "branch_id", "preferred_lang", "phone"},
                "teacher_subject": {"tenant_id", "branch_id"},
                "attendance": {"tenant_id", "branch_id"},
                "audit_log": {"tenant_id", "branch_id"},
                "fee_payment": {"tenant_id", "branch_id", "voucher_id"},
            }
            for table_name, req_cols in expected_cols.items():
                actual_cols = {c["name"] for c in inspector.get_columns(table_name)}
                self.assertTrue(
                    req_cols.issubset(actual_cols),
                    f"Missing migrated columns in {table_name}: {req_cols - actual_cols}",
                )

            # Verify legacy rows survived intact
            setting = SystemSetting.query.get(1)
            self.assertIsNotNone(setting)
            self.assertEqual(setting.school_name, "Legacy Ideal School")
            self.assertEqual(setting.language, "en")

            student = Student.query.filter_by(student_uid="20263001").first()
            self.assertIsNotNone(student)
            self.assertEqual(student.name_en, "Legacy Student")

            fee = FeePayment.query.filter_by(receipt_no="RCP-2026-0001").first()
            self.assertIsNotNone(fee)
            self.assertEqual(fee.paid_amount, 1200.0)

            tenant = SchoolTenant.query.filter_by(slug="default").first()
            self.assertIsNotNone(tenant)
            self.assertEqual(tenant.status, "active")


class TestCorePerfAndConfig(BaseTestCase):
    def test_sqlite_pragmas_and_performance_indexes(self):
        with self.app.app_context():
            journal_mode = db.session.execute(text("PRAGMA journal_mode;")).scalar()
            synchronous = db.session.execute(text("PRAGMA synchronous;")).scalar()
            foreign_keys = db.session.execute(text("PRAGMA foreign_keys;")).scalar()
            temp_store = db.session.execute(text("PRAGMA temp_store;")).scalar()
            cache_size = db.session.execute(text("PRAGMA cache_size;")).scalar()
            busy_timeout = db.session.execute(text("PRAGMA busy_timeout;")).scalar()

            self.assertEqual(str(journal_mode).lower(), "wal")
            self.assertEqual(int(synchronous), 1)
            self.assertEqual(int(foreign_keys), 1)
            self.assertEqual(int(temp_store), 2)
            self.assertEqual(int(cache_size), -16000)
            self.assertEqual(int(busy_timeout), 5000)

            rows = db.session.execute(
                text("SELECT name FROM sqlite_master WHERE type='index';")
            ).fetchall()
            index_names = {r[0] for r in rows}

            expected_indexes = {
                "idx_student_uid",
                "idx_student_class_sess",
                "idx_student_branch_sess",
                "idx_mark_student_exam",
                "idx_mark_sub_exam",
                "idx_att_class_date",
                "idx_att_student_date",
                "idx_fee_date",
                "idx_fee_student",
            }
            self.assertTrue(
                expected_indexes.issubset(index_names),
                f"Missing indexes: {expected_indexes - index_names}",
            )

    def test_secret_key_empty_env_fallback_and_custom_value(self):
        os.environ["SB_SECRET_KEY"] = ""
        app_fallback = self.make_app()
        gen_key = app_fallback.config["SECRET_KEY"]
        self.assertTrue(gen_key)
        self.assertGreaterEqual(len(gen_key), 32)
        self.assertNotEqual(gen_key, "your_super_secret_key_123")
        # Persisted in SB_DATA_DIR/.secret_key and reused across restarts
        app_fallback2 = self.make_app()
        self.assertEqual(app_fallback2.config["SECRET_KEY"], gen_key)

        os.environ["SB_SECRET_KEY"] = "my_custom_prod_key_999"
        app_custom = self.make_app()
        self.assertEqual(app_custom.config["SECRET_KEY"], "my_custom_prod_key_999")

    def test_passenger_wsgi_exposes_isolated_application(self):
        mod_name = "passenger_wsgi"
        if mod_name in sys.modules:
            mod = importlib.reload(sys.modules[mod_name])
        else:
            mod = importlib.import_module(mod_name)

        self.assertTrue(hasattr(mod, "application"))
        wsgi_app = mod.application
        self._extra_apps.append(wsgi_app)
        uri = wsgi_app.config.get("SQLALCHEMY_DATABASE_URI", "")
        self.assertTrue(uri.startswith("sqlite:///"))
        db_file = os.path.abspath(uri[len("sqlite:///"):])
        self.assertTrue(db_file.startswith(os.path.abspath(self.temp_dir.name)))
        self.assertNotEqual(db_file, PROD_DB_PATH)

    def test_gzip_compression_and_static_cache_headers(self):
        # Large HTML response (>512 bytes) with Accept-Encoding: gzip should be compressed
        with self.client.get("/", headers={"Accept-Encoding": "gzip"}) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            self.assertIn("Accept-Encoding", resp.headers.get("Vary", ""))
            decompressed = gzip.decompress(resp.data).decode("utf-8")
            self.assertIn("<html", decompressed.lower())

        # Without gzip Accept-Encoding, response must not be gzipped
        with self.client.get("/", headers={"Accept-Encoding": "identity"}) as resp_plain:
            self.assertEqual(resp_plain.status_code, 200)
            self.assertIsNone(resp_plain.headers.get("Content-Encoding"))

        # Static asset Cache-Control: 30 days (2592000s)
        with self.client.get("/static/css/modern_theme.css") as css_resp:
            self.assertEqual(css_resp.status_code, 200)
            self.assertEqual(css_resp.headers.get("Cache-Control"), "public, max-age=2592000")

        # Writable uploads Cache-Control: 1 day (86400s)
        uploads_dir = os.path.join(self.temp_dir.name, "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        sample_upload = os.path.join(uploads_dir, "sample_banner.txt")
        with open(sample_upload, "wb") as f:
            f.write(b"banner-bytes")

        with self.client.get("/static/uploads/sample_banner.txt") as up_resp:
            self.assertEqual(up_resp.status_code, 200)
            self.assertEqual(up_resp.headers.get("Cache-Control"), "public, max-age=86400")

    def test_bulk_attendance_summaries(self):
        with self.app.app_context():
            cls = ClassLevel(name="Two", class_code="40")
            db.session.add(cls)
            db.session.flush()

            s1 = Student(name_en="Student One", roll_number="01", class_id=cls.id, session_year="2026")
            s2 = Student(name_en="Student Two", roll_number="02", class_id=cls.id, session_year="2026")
            s3 = Student(name_en="Student Three", roll_number="03", class_id=cls.id, session_year="2026")
            db.session.add_all([s1, s2, s3])
            db.session.flush()

            db.session.add_all([
                Attendance(student_id=s1.id, class_id=cls.id, date="2026-01-01", status="Present"),
                Attendance(student_id=s1.id, class_id=cls.id, date="2026-01-02", status="Late"),
                Attendance(student_id=s1.id, class_id=cls.id, date="2026-01-03", status="Absent"),
                Attendance(student_id=s1.id, class_id=cls.id, date="2025-12-30", status="Absent"),
                Attendance(student_id=s2.id, class_id=cls.id, date="2026-01-01", status="Present"),
            ])
            db.session.commit()

            summaries = get_bulk_attendance_summaries([s1.id, s2.id, s3.id], session_year="2026")
            self.assertEqual(summaries[s1.id]["total_days"], 3)
            self.assertEqual(summaries[s1.id]["present"], 1)
            self.assertEqual(summaries[s1.id]["late"], 1)
            self.assertEqual(summaries[s1.id]["absent"], 1)
            self.assertEqual(summaries[s1.id]["effective_present"], 2)
            self.assertEqual(summaries[s1.id]["percentage"], 66.7)

            self.assertEqual(summaries[s2.id]["total_days"], 1)
            self.assertEqual(summaries[s2.id]["percentage"], 100.0)

            self.assertEqual(summaries[s3.id]["total_days"], 0)
            self.assertIsNone(summaries[s3.id]["percentage"])
            self.assertEqual(get_bulk_attendance_summaries([]), {})


class TestMultiTenancyAndIsolation(BaseTestCase):
    def _seed_two_tenants(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()

            t2 = SchoolTenant(
                name="Green Valley Academy",
                slug="school2",
                custom_domain="www.school2.edu.bd",
                plan="PRO",
                status="active",
                contact_phone="01811223344",
            )
            db.session.add(t2)
            db.session.flush()

            b1_north = Branch(tenant_id=t1.id, name="North Campus", code="NORTH", is_main=False, is_active=True)
            b2 = Branch(tenant_id=t2.id, name="School2 Main", code="S2M", is_main=True, is_active=True)
            db.session.add_all([b1_north, b2])
            db.session.flush()

            c1 = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="One", class_code="30")
            c2 = ClassLevel(tenant_id=t2.id, branch_id=b2.id, name="One", class_code="30")
            db.session.add_all([c1, c2])
            db.session.flush()

            # Legacy student (NULL tenant_id & branch_id) + main branch + north branch + tenant2 student
            st_legacy = Student(
                tenant_id=None,
                branch_id=None,
                student_uid="20263099",
                session_year="2026",
                name_en="Legacy Default Student",
                roll_number="99",
                class_id=c1.id,
            )
            st_t1_main = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid="20263001",
                session_year="2026",
                name_en="T1 Main Student",
                roll_number="01",
                class_id=c1.id,
            )
            st_t1_north = Student(
                tenant_id=t1.id,
                branch_id=b1_north.id,
                student_uid="20263002",
                session_year="2026",
                name_en="T1 North Student",
                roll_number="02",
                class_id=c1.id,
            )
            st_t2 = Student(
                tenant_id=t2.id,
                branch_id=b2.id,
                student_uid="T2-20263001",
                session_year="2026",
                name_en="T2 Student",
                roll_number="01",
                class_id=c2.id,
            )
            db.session.add_all([st_legacy, st_t1_main, st_t1_north, st_t2])
            db.session.commit()

            return {
                "t1_id": t1.id,
                "t2_id": t2.id,
                "b1_id": b1.id,
                "b1_north_id": b1_north.id,
                "b2_id": b2.id,
                "c1_id": c1.id,
                "c2_id": c2.id,
                "st_legacy_id": st_legacy.id,
                "st_t1_main_id": st_t1_main.id,
                "st_t1_north_id": st_t1_north.id,
                "st_t2_id": st_t2.id,
            }

    def test_host_subdomain_and_custom_domain_resolution(self):
        ids = self._seed_two_tenants()

        # 1. Subdomain matching (e.g. school2.example.com)
        with self.app.test_request_context("/", headers={"Host": "school2.example.com"}):
            self.app.preprocess_request()
            self.assertEqual(g.current_tenant_id, ids["t2_id"])
            self.assertEqual(g.current_tenant.slug, "school2")
            self.assertEqual(g.current_branch_id, ids["b2_id"])

        # 2. Subdomain with SB_BASE_DOMAIN
        os.environ["SB_BASE_DOMAIN"] = "eduhutbd.com"
        with self.app.test_request_context("/", headers={"Host": "school2.eduhutbd.com:8443"}):
            self.app.preprocess_request()
            self.assertEqual(g.current_tenant_id, ids["t2_id"])

        # 3. Custom domain exact & apex matching
        for host in ("www.school2.edu.bd", "school2.edu.bd"):
            with self.app.test_request_context("/", headers={"Host": host}):
                self.app.preprocess_request()
                self.assertEqual(g.current_tenant_id, ids["t2_id"])

        # 4. X-Forwarded-Host header
        with self.app.test_request_context("/", headers={"X-Forwarded-Host": "school2.eduhutbd.com, proxy.local"}):
            self.app.preprocess_request()
            self.assertEqual(g.current_tenant_id, ids["t2_id"])

        # 5. Localhost / unknown host falls back to default tenant
        for host in ("localhost:5000", "127.0.0.1:5000", "unknown.example.org"):
            with self.app.test_request_context("/", headers={"Host": host}):
                self.app.preprocess_request()
                self.assertEqual(g.current_tenant.slug, "default")

    def test_suspended_tenant_returns_503_except_allowlisted(self):
        ids = self._seed_two_tenants()
        with self.app.app_context():
            t2 = SchoolTenant.query.get(ids["t2_id"])
            t2.status = "suspended"
            db.session.commit()

        # Public homepage on suspended tenant must return 503
        with self.client.get("/", headers={"Host": "school2.example.com"}) as resp:
            self.assertEqual(resp.status_code, 503)
            body = resp.get_data(as_text=True)
            self.assertIn("Green Valley Academy", body)

        # Login and static routes remain accessible even when suspended
        with self.client.get("/login", headers={"Host": "school2.example.com"}) as login_resp:
            self.assertEqual(login_resp.status_code, 200)

        with self.client.get("/static/css/modern_theme.css", headers={"Host": "school2.example.com"}) as css_resp:
            self.assertEqual(css_resp.status_code, 200)

    def test_scope_model_query_branch_switching_and_idor_404(self):
        ids = self._seed_two_tenants()

        # Default tenant + main branch: sees legacy (NULL) + t1_main, excludes north & t2
        with self.app.test_request_context("/", headers={"Host": "localhost"}):
            self.app.preprocess_request()
            visible_ids = {s.id for s in scope_model_query(Student.query, Student).all()}
            self.assertEqual(visible_ids, {ids["st_legacy_id"], ids["st_t1_main_id"]})

            # IDOR guard: fetching t2 student or north-branch student raises 404
            with self.assertRaises(NotFound):
                get_scoped_or_404(Student, ids["st_t2_id"])
            with self.assertRaises(NotFound):
                get_scoped_or_404(Student, ids["st_t1_north_id"])

        # Switch to North branch via session: sees only st_t1_north
        with self.app.test_request_context("/", headers={"Host": "localhost"}):
            from flask import session as flask_session
            flask_session["active_branch_id"] = ids["b1_north_id"]
            self.app.preprocess_request()
            visible_ids = {s.id for s in scope_model_query(Student.query, Student).all()}
            self.assertEqual(visible_ids, {ids["st_t1_north_id"]})
            self.assertEqual(get_scoped_or_404(Student, ids["st_t1_north_id"]).id, ids["st_t1_north_id"])

        # Consolidated 'all' branches mode on default tenant: sees all 3 default-tenant students, still excludes t2
        with self.app.test_request_context("/", headers={"Host": "localhost"}):
            from flask import session as flask_session
            flask_session["active_branch_id"] = "all"
            self.app.preprocess_request()
            self.assertIsNone(g.current_branch_id)
            visible_ids = {s.id for s in scope_model_query(Student.query, Student).all()}
            self.assertEqual(visible_ids, {ids["st_legacy_id"], ids["st_t1_main_id"], ids["st_t1_north_id"]})

        # Secondary tenant: sees ONLY st_t2 (strict isolation, no NULL leakage)
        with self.app.test_request_context("/", headers={"Host": "www.school2.edu.bd"}):
            self.app.preprocess_request()
            visible_ids = {s.id for s in scope_model_query(Student.query, Student).all()}
            self.assertEqual(visible_ids, {ids["st_t2_id"]})
            with self.assertRaises(NotFound):
                get_scoped_or_404(Student, ids["st_legacy_id"])
            with self.assertRaises(NotFound):
                get_scoped_or_404(Student, ids["st_t1_main_id"])

    def test_generate_student_uid_tenant_prefix_and_tenant_setting(self):
        ids = self._seed_two_tenants()
        with self.app.app_context():
            default_uid = generate_student_uid("2026", ids["c1_id"], "05", tenant_id=ids["t1_id"])
            self.assertEqual(default_uid, "20263005")

            t2_uid = generate_student_uid("2026", ids["c2_id"], "05", tenant_id=ids["t2_id"])
            self.assertEqual(t2_uid, f"T{ids['t2_id']}-20263005")

            # Legacy setting with tenant_id=None resolves for default tenant, NOT for tenant 2
            legacy_setting = SystemSetting(school_name="Default Legacy Name", tenant_id=None)
            db.session.add(legacy_setting)
            db.session.commit()

            self.assertEqual(get_tenant_setting(ids["t1_id"]).school_name, "Default Legacy Name")
            self.assertIsNone(get_tenant_setting(ids["t2_id"]))

            t2_setting = SystemSetting(school_name="School2 Name", tenant_id=ids["t2_id"])
            db.session.add(t2_setting)
            db.session.commit()
            self.assertEqual(get_tenant_setting(ids["t2_id"]).school_name, "School2 Name")

    def test_branch_locked_non_admin_user(self):
        ids = self._seed_two_tenants()
        with self.app.app_context():
            teacher = User(
                name="North Teacher",
                username="north_teacher",
                password_hash=generate_password_hash("pass123"),
                role="teacher",
                tenant_id=ids["t1_id"],
                branch_id=ids["b1_north_id"],
            )
            db.session.add(teacher)
            db.session.commit()
            teacher_id = teacher.id

        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(teacher_id)
            sess["active_branch_id"] = "all"

        with self.app.test_request_context("/", headers={"Host": "localhost"}):
            from flask import session as flask_session
            from flask_login import login_user
            t_user = User.query.get(teacher_id)
            login_user(t_user)
            flask_session["active_branch_id"] = "all"
            self.app.preprocess_request()
            # Teacher with branch_id must stay locked to b1_north_id even if session says 'all'
            self.assertEqual(g.current_branch_id, ids["b1_north_id"])
            visible_ids = {s.id for s in scope_model_query(Student.query, Student).all()}
            self.assertEqual(visible_ids, {ids["st_t1_north_id"]})
