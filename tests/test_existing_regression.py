import io
import os
import zipfile

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Attendance,
    AuditLog,
    Branch,
    ClassLevel,
    Exam,
    FeePayment,
    Homework,
    Mark,
    OnlineAdmission,
    PaymentTransaction,
    Section,
    StaffProfile,
    Student,
    Subject,
    SystemSetting,
    TeacherSubject,
    User,
    Voucher,
)
from app.reports import (
    compute_annual_class_results,
    compute_monthly_class_results,
    compute_term_class_results,
)
from app.services.backup_service import (
    create_backup_zip_bytes,
    create_local_auto_backup,
    restore_backup_zip,
)
from app.services.demo_service import factory_reset_database
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


class TestExistingRegression(BaseTestCase):
    def _login(self, username, password="pass123", follow_redirects=False):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=follow_redirects,
        )

    def _seed_academic_and_users(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            setting = SystemSetting(
                tenant_id=t1.id,
                branch_id=b1.id,
                school_name="Regression Ideal School",
                school_address="Mirpur, Dhaka",
                active_session="2026",
                results_published=True,
                setup_completed=True,
            )
            admin = User(
                tenant_id=t1.id, branch_id=b1.id, name="Admin",
                username="admin1", password_hash=generate_password_hash("pass123"), role="admin",
            )
            accountant = User(
                tenant_id=t1.id, branch_id=b1.id, name="Accountant",
                username="acc1", password_hash=generate_password_hash("pass123"), role="accountant",
            )
            teacher = User(
                tenant_id=t1.id, branch_id=b1.id, name="Teacher One",
                username="teach1", password_hash=generate_password_hash("pass123"), role="teacher",
            )
            parent = User(
                tenant_id=t1.id, branch_id=b1.id, name="Parent One",
                username="parent1", password_hash=generate_password_hash("pass123"), role="parent",
            )
            db.session.add_all([setting, admin, accountant, teacher, parent])
            db.session.commit()
            return {"t1_id": t1.id, "b1_id": b1.id, "teacher_id": teacher.id}

    def test_public_home_and_role_based_login_redirects(self):
        self._seed_academic_and_users()

        # Public home renders public_site/home.html without login
        with self.client.get("/") as resp:
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("Regression Ideal School", html)
            self.assertIn("Quick Result Lookup", html)

        expected_redirects = [
            ("admin1", "/dashboard"),
            ("acc1", "/accounting"),
            ("teach1", "/portal/teacher"),
            ("parent1", "/portal/guardian"),
        ]
        for uname, target_suffix in expected_redirects:
            with self._login(uname) as r:
                self.assertEqual(r.status_code, 302)
                loc = r.headers.get("Location", "")
                if uname == "parent1":
                    self.assertTrue(loc.endswith(("/portal/parent", "/portal/guardian")))
                else:
                    self.assertTrue(loc.endswith(target_suffix), f"{uname} redirected to {loc}")
            self.client.get("/logout")

    def test_academic_student_marks_tabulations_public_lookup_and_dashboard(self):
        ids = self._seed_academic_and_users()
        self._login("admin1")

        # Academic Setup: Class 1 (code 30) + Class 2 (code 40), Section, Subject, 3 Exams
        self.client.post("/academic/setup", data={"add_class": "1", "name": "One", "class_code": "30"})
        self.client.post("/academic/setup", data={"add_class": "1", "name": "Two", "class_code": "40"})
        with self.app.app_context():
            c1 = ClassLevel.query.filter_by(name="One").first()
            c2 = ClassLevel.query.filter_by(name="Two").first()
            self.assertIsNotNone(c1)
            self.assertIsNotNone(c2)
            c1_id, c2_id = c1.id, c2.id

        self.client.post("/academic/setup", data={"add_section": "1", "name": "A", "class_id": str(c1_id)})
        self.client.post(
            "/academic/setup",
            data={
                "add_subject": "1",
                "name": "Bangla",
                "class_ids": [str(c1_id)],
                "full_marks": "100",
                "has_monthly_exam": "on",
            },
        )
        for ex_name in ("1st Semester", "2nd Semester", "3rd Semester"):
            self.client.post("/academic/setup", data={"add_exam": "1", "name": ex_name, "year": "2025"})

        with self.app.app_context():
            sec_a = Section.query.filter_by(class_id=c1_id, name="A").first()
            sub_bn = Subject.query.filter_by(class_id=c1_id, name="Bangla").first()
            exams_25 = Exam.query.filter_by(year="2025").order_by(Exam.id.asc()).all()
            self.assertEqual(len(exams_25), 3)
            sec_id, sub_id = sec_a.id, sub_bn.id
            e1_id, e2_id, e3_id = [e.id for e in exams_25]

        # Add Student in session 2025 -> auto-generates student_uid 20253001
        self.client.post(
            "/student/add",
            data={
                "name_en": "Tanvir Ahmed",
                "class_id": str(c1_id),
                "section_id": str(sec_id),
                "session_year": "2025",
                "roll_number": "1",
                "phone": "01711009988",
            },
        )
        with self.app.app_context():
            st = Student.query.filter_by(name_en="Tanvir Ahmed").first()
            self.assertIsNotNone(st)
            self.assertEqual(st.student_uid, "20253001")
            self.assertEqual(st.roll_number, "01")
            st_id = st.id

        # Marks Entry GET & POST for all 3 exams (monthly=24, semester=60 -> term total = 24 + 60*0.70 = 66)
        with self.client.get(
            f"/marks/entry?class_id={c1_id}&subject_id={sub_id}&exam_id={e1_id}&session_year=2025"
        ) as mget:
            self.assertEqual(mget.status_code, 200)
            self.assertIn("Tanvir Ahmed", mget.get_data(as_text=True))

        for eid, m_val, s_val in ((e1_id, "24", "60"), (e2_id, "26", "64"), (e3_id, "28", "70")):
            self.client.post(
                "/marks/entry",
                data={
                    "subject_id": str(sub_id),
                    "exam_id": str(eid),
                    "entry_type": "both",
                    "student_ids": [str(st_id)],
                    f"monthly_{st_id}": m_val,
                    f"semester_{st_id}": s_val,
                    "class_id_hidden": str(c1_id),
                    "session_year_hidden": "2025",
                },
            )

        # Verify Term, Annual, Monthly tabulation math
        with self.app.app_context():
            t_res, _, full_tot = compute_term_class_results(c1_id, e1_id, session_year="2025")
            self.assertEqual(full_tot, 100)
            self.assertEqual(t_res[0]["total_obtained"], 84.0)
            self.assertEqual(t_res[0]["position"], "1st")

            m_res, _, m_full = compute_monthly_class_results(c1_id, e1_id, session_year="2025")
            self.assertEqual(m_full, 30)
            self.assertEqual(m_res[0]["total_monthly_obtained"], 24.0)

            ann_res, _, ann_full = compute_annual_class_results(
                c1_id, e1_id, e2_id, e3_id, session_year="2025"
            )
            self.assertEqual(ann_full, 100)
            # 25% of 84 (21.0) + 25% of 90 (22.5) + 50% of 98 (49.0) = 92.5
            self.assertEqual(ann_res[0]["total_obtained"], 92.5)
            self.assertEqual(ann_res[0]["position"], "1st")

        # Bulk marksheets & Admit cards & Dashboard SQL aggregation
        for rep_url in (
            f"/reports/bulk-marksheets?class_id={c1_id}&exam_id={e1_id}&session_year=2025",
            f"/reports/admit-cards?class_id={c1_id}&exam_id={e1_id}&session_year=2025",
            "/dashboard?session_year=2025",
        ):
            with self.client.get(rep_url) as r:
                self.assertEqual(r.status_code, 200)
                self.assertIn("Tanvir Ahmed", r.get_data(as_text=True))

        # Promote 2025 -> 2026 (twice -> idempotent, no duplicate student in Class 2)
        for _ in range(2):
            self.client.post(
                "/students/promote",
                data={
                    "from_session": "2025",
                    "to_session": "2026",
                    "from_class_id": str(c1_id),
                    "roll_rule": "merit",
                    "create_2026_exams": "on",
                },
            )
        with self.app.app_context():
            promoted = Student.query.filter_by(name_en="Tanvir Ahmed", session_year="2026").all()
            self.assertEqual(len(promoted), 1)
            self.assertEqual(promoted[0].class_id, c2_id)
            self.assertEqual(promoted[0].student_uid, "20264001")

        # Public POST / quick result lookup renders marksheet without login
        self.client.get("/logout")
        with self.client.post(
            "/",
            data={
                "class_id": str(c1_id),
                "exam_id": "annual",
                "roll_number": "20253001",
                "phone": "01711009988",
            },
        ) as pub_res:
            self.assertEqual(pub_res.status_code, 200)
            html = pub_res.get_data(as_text=True)
            self.assertIn("Tanvir Ahmed", html)
            self.assertIn("92.5", html)

    def test_attendance_fees_voucher_and_fk_safe_deletions(self):
        ids = self._seed_academic_and_users()
        self._login("admin1")

        with self.app.app_context():
            cls = ClassLevel(tenant_id=ids["t1_id"], branch_id=ids["b1_id"], name="One", class_code="30")
            db.session.add(cls)
            db.session.flush()
            st = Student(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                student_uid="20263001", session_year="2026",
                name_en="Nabil Hossain", roll_number="01", class_id=cls.id,
            )
            db.session.add(st)
            db.session.flush()
            cls_id, st_id = cls.id, st.id

            # FK links that must be safely detached before delete_teacher & delete_student
            staff = StaffProfile(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                user_id=ids["teacher_id"], staff_code="STF-001", name="Teacher One",
            )
            hw = Homework(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                class_id=cls_id, title="HW 1", teacher_id=ids["teacher_id"],
            )
            adm = OnlineAdmission(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tracking_no="ADM-2026-0001", class_id=cls_id,
                applicant_name="Nabil Hossain", phone="01711111111",
                status="Approved", student_id=st_id,
            )
            db.session.add_all([staff, hw, adm])
            db.session.commit()
            staff_id, hw_id, adm_id = staff.id, hw.id, adm.id

        # Student attendance entry & report tab
        self.client.post(
            "/attendance",
            data={
                "class_id": str(cls_id),
                "session_year": "2026",
                "att_date": "2026-05-05",
                "student_ids": [str(st_id)],
                f"status_{st_id}": "Present",
            },
        )
        with self.client.get(f"/attendance?class_id={cls_id}&tab=report&report_month=2026-05") as rep_att:
            self.assertEqual(rep_att.status_code, 200)
            self.assertIn("Nabil Hossain", rep_att.get_data(as_text=True))

        # Fee collection via /fees auto-creates Credit Voucher + renders bilingual receipt
        with self.client.post(
            "/fees",
            data={
                "student_query": "20263001",
                "class_id": str(cls_id),
                "fee_type": "Monthly Tuition",
                "month_name": "May",
                "amount": "1500",
                "discount": "100",
                "paid_amount": "1400",
                "payment_method": "Cash",
                "payment_date": "2026-05-05",
            },
            follow_redirects=False,
        ) as fee_resp:
            self.assertEqual(fee_resp.status_code, 302)

        with self.app.app_context():
            fp = FeePayment.query.filter_by(student_id=st_id).first()
            self.assertIsNotNone(fp)
            self.assertEqual(fp.paid_amount, 1400.0)
            self.assertIsNotNone(fp.voucher_id)
            v = db.session.get(Voucher, fp.voucher_id)
            self.assertEqual(v.voucher_type, "credit")
            self.assertEqual(v.amount, 1400.0)
            fp_id, v_id = fp.id, v.id

            # Link a PaymentTransaction to both FeePayment and Voucher to test FK-safe delete_fee_payment
            tx = PaymentTransaction(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tran_id="TX-FK-01", student_id=st_id, gateway="bkash_manual",
                amount=1400.0, status="VALID", fee_payment_id=fp_id, voucher_id=v_id,
            )
            db.session.add(tx)
            db.session.commit()
            tx_id = tx.id

        # Bilingual fee receipt
        with self.client.session_transaction() as sess:
            sess["lang"] = "bn"
        with self.client.get(f"/fees/receipt/{fp_id}") as rcp_bn:
            self.assertEqual(rcp_bn.status_code, 200)
            html_bn = rcp_bn.get_data(as_text=True)
            self.assertIn("টাকা জমার রসিদ", html_bn)
            self.assertIn("১৪০০.০০", html_bn)

        # 1. FK-safe delete_fee_payment
        self.client.post(f"/fees/delete/{fp_id}")
        with self.app.app_context():
            self.assertIsNone(db.session.get(FeePayment, fp_id))
            self.assertIsNone(db.session.get(Voucher, v_id))
            tx_after = db.session.get(PaymentTransaction, tx_id)
            self.assertIsNone(tx_after.fee_payment_id)
            self.assertIsNone(tx_after.voucher_id)

        # 2. FK-safe delete_teacher
        self.client.get(f"/teacher/delete/{ids['teacher_id']}")
        with self.app.app_context():
            self.assertIsNone(db.session.get(User, ids["teacher_id"]))
            self.assertIsNone(db.session.get(StaffProfile, staff_id).user_id)
            self.assertIsNone(db.session.get(Homework, hw_id).teacher_id)

        # 3. FK-safe delete_student
        self.client.post(f"/student/delete/{st_id}")
        with self.app.app_context():
            self.assertIsNone(db.session.get(Student, st_id))
            self.assertIsNone(db.session.get(OnlineAdmission, adm_id).student_id)
            self.assertIsNone(db.session.get(PaymentTransaction, tx_id).student_id)

    def test_backup_restore_auto_snapshot_pruning_and_factory_reset(self):
        ids = self._seed_academic_and_users()
        with self.app.app_context():
            cls = ClassLevel(tenant_id=ids["t1_id"], branch_id=ids["b1_id"], name="One", class_code="30")
            db.session.add(cls)
            db.session.flush()
            st = Student(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                student_uid="20263077", session_year="2026",
                name_en="Backup Student", roll_number="77", class_id=cls.id,
            )
            db.session.add(st)
            db.session.commit()

            # 1. Create backup ZIP bytes
            zip_buf = create_backup_zip_bytes(self.app, stats={"students": 1})
            zip_bytes = zip_buf.getvalue()
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                self.assertIn("school_data.db", zf.namelist())
                self.assertIn("backup_manifest.json", zf.namelist())

            # 2. Auto-snapshot pruning (keep_last=2 across 4 runs -> keeps 2 ZIPs)
            for _ in range(4):
                res = create_local_auto_backup(self.app, keep_last=2)
                self.assertTrue(res["ok"])
            backups_dir = os.path.join(self.temp_dir.name, "backups")
            zips_kept = [f for f in os.listdir(backups_dir) if f.endswith(".zip")]
            self.assertEqual(len(zips_kept), 2)

            # 3. Factory reset clears students/classes/staff while keeping admin & skeleton
            factory_reset_database(db, clear_google=False, create_skeleton=True, launch_wizard=False)
            self.assertEqual(Student.query.count(), 0)
            self.assertIsNotNone(User.query.filter_by(username="admin1").first())
            self.assertIsNone(User.query.filter_by(username="teach1").first())
            self.assertGreaterEqual(ClassLevel.query.count(), 7)

            # 4. Restore backup ZIP brings Backup Student back cleanly
            ok, _msg = restore_backup_zip(self.app, db, io.BytesIO(zip_bytes))
            self.assertTrue(ok)
            self.assertIsNotNone(Student.query.filter_by(student_uid="20263077").first())

        # 5. HTTP auto-snapshot endpoint
        self._login("admin1")
        with self.client.post("/admin/backup/auto-snapshot?format=json") as snap_resp:
            self.assertEqual(snap_resp.status_code, 200)
            payload = snap_resp.get_json()
            self.assertTrue(payload["ok"])
            self.assertTrue(os.path.isfile(payload["path"]))
