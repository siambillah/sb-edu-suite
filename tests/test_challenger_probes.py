"""
Gate 2 Challenger Empirical Probes & Regression Tests.
Follows tests/base.py strict temp-DB isolation (never touches production school_data.db).
"""

import math
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import event
from sqlalchemy.engine import Engine
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import (
    Attendance,
    BiometricDevice,
    Branch,
    ClassLevel,
    Exam,
    FeePayment,
    Mark,
    PaymentTransaction,
    SchoolTenant,
    Section,
    StaffAttendance,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    User,
    Voucher,
)
from app.reports import compute_annual_class_results, compute_term_class_results
from app.services.accounting_service import ensure_default_account_heads
from tests.base import BaseTestCase, PROD_DB_PATH


class TestChallengerDeploymentAndPerf(BaseTestCase):
    """Probes 1 & 2: cPanel/WSGI deployment, secret key handling, and O(1) query scaling."""

    def test_whitespace_secret_key_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory(prefix="sb_ws_key_") as tmpdir:
            saved_data = os.environ.get("SB_DATA_DIR")
            saved_key = os.environ.get("SB_SECRET_KEY")
            extra_app = None
            try:
                os.environ["SB_DATA_DIR"] = tmpdir
                os.environ["SB_SECRET_KEY"] = "   "
                extra_app = create_app()
                sk = extra_app.config.get("SECRET_KEY", "")
                self.assertTrue(
                    sk.strip() != "",
                    f"Whitespace-only SB_SECRET_KEY should fall back to default secret, got {sk!r}",
                )
            finally:
                if extra_app is not None:
                    with extra_app.app_context():
                        db.session.remove()
                        db.engine.dispose()
                if saved_data is None:
                    os.environ.pop("SB_DATA_DIR", None)
                else:
                    os.environ["SB_DATA_DIR"] = saved_data
                if saved_key is None:
                    os.environ.pop("SB_SECRET_KEY", None)
                else:
                    os.environ["SB_SECRET_KEY"] = saved_key

    def test_passenger_wsgi_import_from_different_cwd(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        with tempfile.TemporaryDirectory(prefix="sb_other_cwd_") as other_cwd, \
                tempfile.TemporaryDirectory(prefix="sb_wsgi_db_") as db_dir:
            env = os.environ.copy()
            env["SB_DATA_DIR"] = db_dir
            env["SB_SECRET_KEY"] = ""
            env.pop("DATABASE_URL", None)
            env["PYTHONPATH"] = repo_root

            script = "\n".join([
                "import os, passenger_wsgi",
                "app = passenger_wsgi.application",
                "uri = app.config['SQLALCHEMY_DATABASE_URI']",
                "db_file = os.path.abspath(uri[len('sqlite:///'):])",
                "assert db_file.startswith(os.path.abspath(os.environ['SB_DATA_DIR']) + os.sep), db_file",
                f"assert db_file != {PROD_DB_PATH!r}",
                "c = app.test_client()",
                "assert c.get('/').status_code == 200",
                "assert c.get('/login').status_code == 200",
                "from app import db",
                "with app.app_context():",
                "    db.session.remove()",
                "    db.engine.dispose()",
            ])
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=other_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"passenger_wsgi import failed from alternate CWD:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
            )

    def _seed_class_with_n_students(self, n_students):
        with self.app.app_context():
            setting = SystemSetting.query.first()
            if not setting:
                setting = SystemSetting(
                    tenant_id=1, branch_id=1, school_name="Perf School",
                    active_session="2026", setup_completed=True,
                )
                db.session.add(setting)
            else:
                setting.active_session = "2026"
                setting.setup_completed = True

            if not User.query.filter_by(username="perf_admin").first():
                db.session.add(User(
                    name="Perf Admin",
                    username="perf_admin",
                    password_hash=generate_password_hash("123456"),
                    role="admin",
                    tenant_id=1,
                    branch_id=1,
                ))

            cls = ClassLevel(name=f"PerfClass_{n_students}", class_code="70", tenant_id=1, branch_id=1)
            db.session.add(cls)
            db.session.flush()
            sec = Section(name="A", class_id=cls.id)
            db.session.add(sec)
            db.session.flush()

            subjects = [
                Subject(name=f"Sub_{i}", class_id=cls.id, full_marks=100, has_monthly_exam=True)
                for i in range(1, 6)
            ]
            db.session.add_all(subjects)
            db.session.flush()

            exams = [
                Exam(name=nm, year="2026", term_weight=wt, tenant_id=1, branch_id=1)
                for nm, wt in (("1st Term", 25), ("2nd Term", 25), ("Final Term", 50))
            ]
            db.session.add_all(exams)
            db.session.flush()

            students = []
            for i in range(1, n_students + 1):
                st = Student(
                    tenant_id=1,
                    branch_id=1,
                    student_uid=f"202670{n_students}{i:03d}",
                    session_year="2026",
                    name_en=f"Student {i:03d}",
                    roll_number=f"{i:02d}",
                    class_id=cls.id,
                    section_id=sec.id,
                    status="Active",
                )
                db.session.add(st)
                students.append(st)
            db.session.flush()

            marks = [
                Mark(
                    student_id=st.id, subject_id=sub.id, exam_id=ex.id,
                    monthly_mark=20.0, semester_mark=55.0, is_absent=False,
                )
                for st in students
                for sub in subjects
                for ex in exams
            ]
            db.session.bulk_save_objects(marks)

            atts = [
                Attendance(
                    tenant_id=1, branch_id=1, student_id=st.id,
                    class_id=cls.id, section_id=sec.id,
                    date=f"2026-03-0{d}", status="Present",
                )
                for st in students
                for d in range(1, 4)
            ]
            db.session.bulk_save_objects(atts)
            db.session.commit()
            return cls.id, [e.id for e in exams]

    def _count_sql(self, fn):
        cnt = 0

        def _before(conn, cursor, statement, parameters, context, executemany):
            nonlocal cnt
            cnt += 1

        event.listen(Engine, "before_cursor_execute", _before)
        try:
            out = fn()
        finally:
            event.remove(Engine, "before_cursor_execute", _before)
        return cnt, out

    def test_n_plus_one_bounded_queries_for_100_students(self):
        cls_id, exam_ids = self._seed_class_with_n_students(100)
        r_login = self.client.post("/login", data={"username": "perf_admin", "password": "123456"})
        self.assertIn(r_login.status_code, (200, 302))

        with self.app.app_context():
            q_term, (res_t, _, _) = self._count_sql(
                lambda: compute_term_class_results(cls_id, exam_ids[0], session_year="2026")
            )
            self.assertEqual(len(res_t), 100)
            self.assertLessEqual(q_term, 6, f"Expected O(1) queries in compute_term_class_results, got {q_term}")

            q_ann, (res_a, _, _) = self._count_sql(
                lambda: compute_annual_class_results(
                    cls_id, exam_ids[0], exam_ids[1], exam_ids[2], session_year="2026"
                )
            )
            self.assertEqual(len(res_a), 100)
            self.assertLessEqual(q_ann, 6, f"Expected O(1) queries in compute_annual_class_results, got {q_ann}")

        q_dash, r_dash = self._count_sql(lambda: self.client.get("/dashboard"))
        self.assertEqual(r_dash.status_code, 200)
        self.assertLessEqual(q_dash, 40, f"Unexpected query count on /dashboard: {q_dash}")

        q_bulk, r_bulk = self._count_sql(
            lambda: self.client.get(
                f"/reports/bulk-marksheets?class_id={cls_id}&mode=annual&session_year=2026"
            )
        )
        self.assertEqual(r_bulk.status_code, 200)
        self.assertLessEqual(q_bulk, 25, f"Unexpected query count on bulk-marksheets: {q_bulk}")

        q_stud, r_stud = self._count_sql(lambda: self.client.get("/students"))
        self.assertEqual(r_stud.status_code, 200)
        self.assertLessEqual(q_stud, 20, f"Unexpected query count on /students: {q_stud}")


class TestChallengerConcurrencyAndSecurity(BaseTestCase):
    """Probes 3 & 4: WAL concurrency on ADMS, role authorization, NaN/Inf, and tenancy."""

    def test_concurrent_adms_attlog_same_staff_date_atomic_upsert(self):
        with self.app.app_context():
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(tenant_id=1, branch_id=1, school_name="WAL School", setup_completed=True)
                db.session.add(s)
            else:
                s.setup_completed = True
            db.session.add(BiometricDevice(
                tenant_id=1, branch_id=1, name="Gate", serial_number="ZK-CONC-1", is_active=True
            ))
            db.session.add(StaffProfile(
                tenant_id=1, branch_id=1, staff_code="STF-001", name="Teacher One",
                biometric_user_id="101", shift_start="08:00", shift_end="14:00",
                late_grace_minutes=15, is_active=True,
            ))
            db.session.commit()

        punch_times = ["16:00:00", "08:30:00", "12:15:00", "08:10:00", "17:45:00", "09:00:00"]
        results = []

        def send_punch(t_val):
            c = self.app.test_client()
            resp = c.post(
                "/iclock/cdata?SN=ZK-CONC-1&table=ATTLOG",
                data=f"101\t2026-04-25 {t_val}\t0\t1\n",
                content_type="text/plain",
            )
            return resp.status_code, resp.get_data(as_text=True)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(send_punch, t) for t in punch_times]
            for fut in as_completed(futs):
                results.append(fut.result())

        for code, body in results:
            self.assertEqual(code, 200, f"Concurrent ADMS push failed: status={code}, body={body}")
            self.assertTrue(body.startswith("OK:"), f"Unexpected ADMS body: {body}")

        with self.app.app_context():
            rec = StaffAttendance.query.filter_by(date="2026-04-25").first()
            self.assertIsNotNone(rec)
            self.assertEqual(rec.in_time, "08:10:00", f"Lost earliest punch under concurrency: {rec.in_time}")
            self.assertEqual(rec.out_time, "17:45:00", f"Lost latest punch under concurrency: {rec.out_time}")
            self.assertEqual(rec.late_minutes, 0)
            self.assertEqual(rec.status, "Present")

    def test_role_authorization_blocks_student_and_parent_on_staff_routes(self):
        with self.app.app_context():
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(tenant_id=1, branch_id=1, school_name="AuthZ School", setup_completed=True)
                db.session.add(s)
            else:
                s.setup_completed = True

            cls = ClassLevel(name="Play", class_code="10", tenant_id=1, branch_id=1)
            db.session.add(cls)
            db.session.flush()
            sub = Subject(name="Bangla", class_id=cls.id, full_marks=100, has_monthly_exam=True)
            ex = Exam(name="1st Term", year="2026", term_weight=25, tenant_id=1, branch_id=1)
            db.session.add_all([sub, ex])
            db.session.flush()

            st = Student(
                tenant_id=1, branch_id=1, student_uid="20261001", session_year="2026",
                name_en="Alice", roll_number="01", class_id=cls.id, status="Active",
            )
            db.session.add(st)

            for uname, role in (("20261001", "student"), ("parent1", "parent"), ("acc1", "accountant"), ("teacher1", "teacher")):
                db.session.add(User(
                    name=role.title(), username=uname,
                    password_hash=generate_password_hash("pw"), role=role,
                    tenant_id=1, branch_id=1,
                ))
            db.session.commit()
            cls_id, sub_id, ex_id, st_id = cls.id, sub.id, ex.id, st.id

        # Student must NOT be able to view/add/edit/delete students, enter marks, take attendance, or export student Excel
        sc = self.app.test_client()
        sc.post("/login", data={"username": "20261001", "password": "pw"})

        for get_path in ("/students", "/student/add", "/students/promote", "/marks/entry", "/attendance", "/reports/export-excel?type=students"):
            r = sc.get(get_path, follow_redirects=False)
            self.assertNotEqual(r.status_code, 200, f"role='student' unexpectedly got 200 on GET {get_path}")

        sc.post("/student/add", data={"name_en": "Rogue Student", "class_id": str(cls_id), "session_year": "2026", "roll_number": "99"})
        sc.post("/marks/entry", data={
            "subject_id": str(sub_id), "exam_id": str(ex_id), "entry_type": "both",
            "student_ids": [str(st_id)], f"monthly_{st_id}": "30", f"semester_{st_id}": "70",
        })
        sc.post("/attendance", data={
            "class_id": str(cls_id), "att_date": "2026-04-01",
            "student_ids": [str(st_id)], f"status_{st_id}": "Present",
        })
        sc.post(f"/student/delete/{st_id}")

        with self.app.app_context():
            self.assertIsNone(Student.query.filter_by(name_en="Rogue Student").first(), "Student role created a student!")
            self.assertIsNone(Mark.query.filter_by(student_id=st_id).first(), "Student role modified marks!")
            self.assertIsNone(Attendance.query.filter_by(student_id=st_id).first(), "Student role wrote attendance!")
            self.assertIsNotNone(Student.query.get(st_id), "Student role deleted a student!")

        # Teacher must NOT access admin-only student promotion
        tc = self.app.test_client()
        tc.post("/login", data={"username": "teacher1", "password": "pw"})
        self.assertNotEqual(
            tc.get("/students/promote", follow_redirects=False).status_code,
            200,
            "role='teacher' unexpectedly got 200 on GET /students/promote",
        )

    def test_non_finite_amounts_rejected_across_payments_fees_and_vouchers(self):
        with self.app.app_context():
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(
                    tenant_id=1, branch_id=1, school_name="Pay School",
                    setup_completed=True, sslc_store_id="s1", sslc_store_pass="p1",
                )
                db.session.add(s)
            else:
                s.setup_completed = True
                s.sslc_store_id = "s1"
                s.sslc_store_pass = "p1"

            db.session.add(User(
                name="Admin", username="admin",
                password_hash=generate_password_hash("pw"), role="admin",
                tenant_id=1, branch_id=1,
            ))
            cls = ClassLevel(name="Play", class_code="10", tenant_id=1, branch_id=1)
            db.session.add(cls)
            db.session.flush()
            db.session.add(Student(
                tenant_id=1, branch_id=1, student_uid="20261001", session_year="2026",
                name_en="Alice", roll_number="01", class_id=cls.id, status="Active",
            ))
            db.session.commit()
            ensure_default_account_heads(tenant_id=1, branch_id=1)
            from app.models import AccountHead
            inc_head_id = AccountHead.query.filter_by(type="income").first().id

        self.client.post("/login", data={"username": "admin", "password": "pw"})

        for bad_amt in ("nan", "inf", "-inf"):
            r_man = self.client.post("/pay/manual/submit", data={
                "gateway": "bkash_manual",
                "student_uid": "20261001",
                "manual_sender_phone": "01711111111",
                "manual_trx_id": f"TRX_{bad_amt}",
                "amount": bad_amt,
            }, follow_redirects=False)
            self.assertLess(r_man.status_code, 500)

            r_ssl = self.client.post("/pay/sslcommerz/initiate", data={
                "purpose": "fee",
                "student_uid": "20261001",
                "amount": bad_amt,
            }, follow_redirects=False)
            self.assertLess(r_ssl.status_code, 500)

            r_fee = self.client.post("/fees", data={
                "student_query": "20261001",
                "fee_type": "Monthly Tuition",
                "amount": bad_amt,
                "paid_amount": bad_amt,
            }, follow_redirects=False)
            self.assertLess(r_fee.status_code, 500)

            r_vou = self.client.post("/accounting", data={
                "voucher_type": "credit",
                "head_id": str(inc_head_id),
                "amount": bad_amt,
                "date": "2026-04-01",
            }, follow_redirects=False)
            self.assertLess(r_vou.status_code, 500)

        with self.app.app_context():
            self.assertEqual(PaymentTransaction.query.count(), 0, "Non-finite amount persisted PaymentTransaction!")
            self.assertEqual(FeePayment.query.count(), 0, "Non-finite amount persisted FeePayment!")
            self.assertEqual(Voucher.query.count(), 0, "Non-finite amount persisted Voucher!")

    def test_google_callback_without_client_secret_does_not_500(self):
        with self.app.app_context():
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(tenant_id=1, branch_id=1, school_name="G School", setup_completed=True)
                db.session.add(s)
            else:
                s.setup_completed = True
            db.session.add(User(
                name="Admin", username="admin",
                password_hash=generate_password_hash("pw"), role="admin",
                tenant_id=1, branch_id=1,
            ))
            db.session.commit()

        self.client.post("/login", data={"username": "admin", "password": "pw"})
        resp = self.client.get("/google-callback", follow_redirects=False)
        self.assertLess(resp.status_code, 500, f"/google-callback returned {resp.status_code} without client_secret.json")

    def test_domain_sld_www_suspended_and_duplicate_trx_id_resilience(self):
        with self.app.app_context():
            s1 = SystemSetting.query.first()
            if not s1:
                s1 = SystemSetting(tenant_id=1, branch_id=1, school_name="Default School", setup_completed=True)
                db.session.add(s1)
            else:
                s1.school_name = "Default School"
                s1.setup_completed = True

            t2 = SchoolTenant(name="Alpha Academy", slug="alpha", custom_domain="alpha.edu.bd", status="active")
            t3 = SchoolTenant(name="Beta College", slug="beta", custom_domain="www.beta.edu.bd", status="suspended")
            db.session.add_all([t2, t3])
            db.session.flush()
            db.session.add_all([
                Branch(tenant_id=t2.id, name="Alpha Main", code="MAIN", is_main=True, is_active=True),
                Branch(tenant_id=t3.id, name="Beta Main", code="MAIN", is_main=True, is_active=True),
                SystemSetting(tenant_id=t2.id, school_name="Alpha Academy", setup_completed=True),
                SystemSetting(tenant_id=t3.id, school_name="Beta College", setup_completed=True),
            ])
            cls = ClassLevel(name="Play", class_code="10", tenant_id=1, branch_id=1)
            db.session.add(cls)
            db.session.flush()
            db.session.add(Student(
                tenant_id=1, branch_id=1, student_uid="20261001", session_year="2026",
                name_en="Alice", roll_number="01", class_id=cls.id, status="Active",
            ))
            db.session.commit()

        self.assertIn("Alpha Academy", self.client.get("/", headers={"Host": "www.alpha.edu.bd"}).get_data(as_text=True))
        self.assertIn("Alpha Academy", self.client.get("/", headers={"Host": "alpha.edu.bd"}).get_data(as_text=True))
        self.assertEqual(self.client.get("/", headers={"Host": "beta.edu.bd"}).status_code, 503)
        self.assertEqual(self.client.get("/", headers={"Host": "beta.school.edu.bd"}).status_code, 503)
        self.assertIn("Default School", self.client.get("/", headers={"Host": "unknown-school.edu.bd"}).get_data(as_text=True))

        # Duplicate manual_trx_id with whitespace & case variation
        self.client.post("/pay/manual/submit", data={
            "gateway": "bkash_manual", "student_uid": "20261001",
            "manual_sender_phone": "01711111111", "manual_trx_id": "  TrxDup999  ", "amount": "500",
        })
        self.client.post("/pay/manual/submit", data={
            "gateway": "bkash_manual", "student_uid": "20261001",
            "manual_sender_phone": "01711111111", "manual_trx_id": "trxdup999", "amount": "500",
        })
        with self.app.app_context():
            cnt = PaymentTransaction.query.filter(
                db.func.lower(PaymentTransaction.manual_trx_id) == "trxdup999"
            ).count()
            self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()
