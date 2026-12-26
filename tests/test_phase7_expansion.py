import io
import json
import unittest
from datetime import datetime, timedelta

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Attendance,
    AuditLog,
    Branch,
    ClassFeeStructure,
    ClassLevel,
    Exam,
    ExamHallDuty,
    FeePayment,
    HifzProgress,
    HostelAllocation,
    HostelMealExpense,
    HostelRoom,
    Mark,
    NotificationLog,
    QuestionBankItem,
    QuestionPaper,
    SchoolTenant,
    Student,
    StudentLeaveRequest,
    Subject,
    SystemSetting,
    TenantInvoice,
    User,
    UserSession,
    WebsiteNotice,
)
from app.services.excel_handler import generate_xlsx_bytes
from app.services.scheduler_service import run_daily_maintenance_jobs
from app.services.totp_service import generate_totp_code, generate_totp_secret, verify_totp_code
from tests.base import BaseTestCase


class TestPhase7Expansion(BaseTestCase):
    def _seed_school(self):
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="default").first()
            b = Branch.query.filter_by(tenant_id=t.id).first() if t else Branch.query.first()
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(
                    tenant_id=t.id,
                    branch_id=b.id if b else 1,
                    school_name="Jamia Phase 7 Academy",
                    active_session="2026",
                    setup_completed=True,
                )
                db.session.add(s)
            else:
                s.school_name = "Jamia Phase 7 Academy"
                s.active_session = "2026"
                s.setup_completed = True

            users = {}
            for uname, role, tid in [
                ("superadmin", "superadmin", None),
                ("admin1", "admin", t.id),
                ("teacher1", "teacher", t.id),
            ]:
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
                users[uname] = u.id

            cls = ClassLevel(tenant_id=t.id, branch_id=b.id, name="Class 8")
            db.session.add(cls)
            db.session.flush()

            sub = Subject(class_id=cls.id, name="Mathematics", full_marks=100)
            db.session.add(sub)
            ex1 = Exam(tenant_id=t.id, branch_id=b.id, name="1st Semester", year="2026")
            ex2 = Exam(tenant_id=t.id, branch_id=b.id, name="2nd Semester", year="2026")
            db.session.add_all([ex1, ex2])
            db.session.flush()

            st1 = Student(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                student_uid="20260001",
                roll_number=1,
                name_en="Abdullah Hasan",
                guardian_phone="01711000001",
                session_year="2026",
                status="Active",
            )
            st2 = Student(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                student_uid="20260002",
                roll_number=2,
                name_en="Fatima Rahman",
                guardian_phone="01711000002",
                session_year="2026",
                status="Active",
            )
            db.session.add_all([st1, st2])
            db.session.flush()

            fee_struct = ClassFeeStructure(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                session_year="2026",
                monthly_fee=1200.0,
            )
            db.session.add(fee_struct)
            db.session.commit()
            return {
                "tenant_id": t.id,
                "branch_id": b.id,
                "class_id": cls.id,
                "subject_id": sub.id,
                "exam1_id": ex1.id,
                "exam2_id": ex2.id,
                "student1_id": st1.id,
                "student2_id": st2.id,
                "users": users,
            }

    def _login(self, client, username, password="Pass1234!"):
        return client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )

    # ---------------------------------------------------------
    # 7.1 GUARDIAN ALERTS HUB (ABSENT, FEE DUE, RESULT BLAST, RETRY)
    # ---------------------------------------------------------
    def test_7_1_guardian_alerts_hub_and_retry(self):
        ctx = self._seed_school()
        today = datetime.now().strftime("%Y-%m-%d")
        with self.app.app_context():
            db.session.add(Attendance(
                tenant_id=ctx["tenant_id"],
                branch_id=ctx["branch_id"],
                student_id=ctx["student1_id"],
                class_id=ctx["class_id"],
                date=today,
                status="Absent",
            ))
            db.session.add(Mark(
                student_id=ctx["student1_id"],
                subject_id=ctx["subject_id"],
                exam_id=ctx["exam1_id"],
                monthly_mark=20,
                semester_mark=65,
            ))
            db.session.commit()

        client = self.app.test_client()
        self._login(client, "admin1")

        # GET /alerts shows absent student & fee due cards
        r = client.get(f"/alerts?date={today}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Abdullah Hasan", r.data)
        self.assertIn(b"wa.me/8801711000001", r.data)

        # Send Absent Blast
        r = client.post("/alerts/send-absent", data={"date": today}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)

        # Send Fee Due Reminders
        r = client.post("/alerts/send-fee-due", data={"class_id": ctx["class_id"]}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)

        # Send Result Blast
        r = client.post(
            "/alerts/send-results",
            data={"class_id": ctx["class_id"], "exam_id": ctx["exam1_id"]},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)

        with self.app.app_context():
            logs = NotificationLog.query.order_by(NotificationLog.id.asc()).all()
            self.assertGreaterEqual(len(logs), 3)
            first_log_id = logs[0].id

        # Retry first notification log
        r = client.post(f"/alerts/{first_log_id}/retry", follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            self.assertGreaterEqual(NotificationLog.query.count(), 4)

    # ---------------------------------------------------------
    # 7.2A HIFZ / NAZERA TRACKER + REPORT CARD + PARENT PORTAL
    # ---------------------------------------------------------
    def test_7_2a_hifz_tracker_report_and_parent_portal(self):
        ctx = self._seed_school()
        client = self.app.test_client()
        self._login(client, "teacher1")

        today = datetime.now().strftime("%Y-%m-%d")
        month_str = today[:7]
        r = client.post(
            "/hifz",
            data={
                "student_id": ctx["student1_id"],
                "date": today,
                "sabaq_para": "Para 5",
                "sabaq_surah": "An-Nisa 1-15",
                "sabaq_pages": "2.5",
                "sabqi_para": "Para 4",
                "manzil_para": "Para 1-3",
                "quality_rating": "Excellent",
                "remarks": "MashaAllah fluent",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Para 5", r.data)

        # Printable Monthly Hifz Report Card
        r_rep = client.get(f"/hifz/report/{ctx['student1_id']}?month={month_str}")
        self.assertEqual(r_rep.status_code, 200)
        self.assertIn(b"Abdullah Hasan", r_rep.data)
        self.assertIn(b"An-Nisa 1-15", r_rep.data)

        # Verify visible inside Parent Portal
        p_client = self.app.test_client()
        r_p = p_client.post(
            "/portal/parent",
            data={"student_uid": "20260001", "phone": "01711000001"},
            follow_redirects=True,
        )
        self.assertEqual(r_p.status_code, 200)
        self.assertIn(b"Para 5", r_p.data)

    # ---------------------------------------------------------
    # 7.2B HOSTEL / BOARDING CAPACITY GUARD, FEE VOUCHER & MEAL LEDGER
    # ---------------------------------------------------------
    def test_7_2b_hostel_boarding_capacity_voucher_and_meals(self):
        ctx = self._seed_school()
        client = self.app.test_client()
        self._login(client, "admin1")

        # Create a 1-seat room
        r = client.post(
            "/hostel/rooms",
            data={
                "room_no": "B-101",
                "building_name": "North Dorm",
                "capacity": "1",
                "monthly_fee": "4000",
                "warden_name": "Hafez Karim",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)

        with self.app.app_context():
            room = HostelRoom.query.filter_by(room_no="B-101").first()
            self.assertIsNotNone(room)
            room_id = room.id

        # Allocate student 1 -> succeeds
        r = client.post(
            "/hostel/allocate",
            data={"student_id": ctx["student1_id"], "room_id": room_id, "seat_no": "S1"},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)

        # Allocate student 2 to same 1-seat room -> blocked by capacity guard!
        r = client.post(
            "/hostel/allocate",
            data={"student_id": ctx["student2_id"], "room_id": room_id, "seat_no": "S2"},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            active_allocs = HostelAllocation.query.filter_by(room_id=room_id, status="Active").all()
            self.assertEqual(len(active_allocs), 1)
            alloc_id = active_allocs[0].id

        # Collect monthly boarding fee -> creates FeePayment
        r = client.post(
            f"/hostel/allocations/{alloc_id}/collect-fee",
            data={"month_name": "March", "amount": "4000", "payment_method": "Cash"},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            fp = FeePayment.query.filter_by(student_id=ctx["student1_id"], fee_type="Hostel / Boarding Fee").first()
            self.assertIsNotNone(fp)
            self.assertEqual(fp.paid_amount, 4000.0)

        # Add daily meal bazar expense -> checks per-meal cost math
        today = datetime.now().strftime("%Y-%m-%d")
        r = client.post(
            "/hostel/meals",
            data={"date": today, "item_description": "Rice & Chicken", "meal_count": "20", "amount": "1500"},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"75", r.data)  # 1500 / 20 = 75.00 per meal

    # ---------------------------------------------------------
    # 7.3 QUESTION BANK SET A/B GENERATOR & EXAM HALL DUTY ROSTER
    # ---------------------------------------------------------
    def test_7_3_question_bank_sets_and_hall_roster(self):
        ctx = self._seed_school()
        client = self.app.test_client()
        self._login(client, "admin1")

        # Add 3 MCQ items to bank
        for i in range(1, 4):
            r = client.post(
                "/questions/bank",
                data={
                    "class_name": "Class 8",
                    "subject_name": "Mathematics",
                    "chapter": "Algebra",
                    "q_type": "mcq",
                    "language_mode": "bn",
                    "marks": "1",
                    "question_text": f"Sample MCQ Question #{i}",
                    "options_text": "Opt A\nOpt B\nOpt C\nOpt D",
                    "answer_key": "Opt A",
                },
                follow_redirects=True,
            )
            self.assertEqual(r.status_code, 200)

        # Generate Set A & Set B
        r = client.post(
            "/questions/bank/generate-sets",
            data={
                "title": "Math Midterm",
                "class_name": "Class 8",
                "subject_name": "Mathematics",
                "exam_name": "1st Semester",
                "count": "3",
                "create_set_b": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            papers = QuestionPaper.query.filter(QuestionPaper.title.like("Math Midterm%")).all()
            self.assertEqual(len(papers), 2)
            titles = {p.title for p in papers}
            self.assertTrue(any("Set A" in t for t in titles))
            self.assertTrue(any("Set B" in t for t in titles))
            sec_a = json.loads(papers[0].sections_json)
            sec_b = json.loads(papers[1].sections_json)
            qs_a = [q["text"] for q in sec_a[0]["questions"]]
            qs_b = [q["text"] for q in sec_b[0]["questions"]]
            self.assertNotEqual(qs_a, qs_b)

        # Exam Hall Invigilator Duty Roster + Printable Sheet
        r = client.post(
            "/exams/hall-roster",
            data={
                "exam_id": ctx["exam1_id"],
                "class_id": ctx["class_id"],
                "exam_date": "2026-05-10",
                "time_slot": "10:00 AM - 01:00 PM",
                "room_no": "Hall-1",
                "roll_range": "1-30",
                "invigilator_name": "Ustad Salman",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Ustad Salman", r.data)

        r_print = client.get(f"/exams/hall-roster/print?exam_id={ctx['exam1_id']}&class_id={ctx['class_id']}")
        self.assertEqual(r_print.status_code, 200)
        self.assertIn(b"Ustad Salman", r_print.data)
        self.assertIn(b"Abdullah Hasan", r_print.data)

    # ---------------------------------------------------------
    # 7.4 TENANT BILLING SELF-SERVICE & AUTOMATED SCHEDULER JOBS
    # ---------------------------------------------------------
    def test_7_4_tenant_billing_portal_and_scheduler(self):
        ctx = self._seed_school()
        with self.app.app_context():
            t = db.session.get(SchoolTenant, ctx["tenant_id"])
            t.monthly_rate = 2500.0
            t.expires_at = (datetime.now() + timedelta(days=4)).strftime("%Y-%m-%d")
            # Also add an expired soft-deleted notice (>30 days ago)
            old_notice = WebsiteNotice(
                tenant_id=t.id,
                title="Old Expired Notice",
                deleted_at=datetime.utcnow() - timedelta(days=35),
            )
            db.session.add(old_notice)
            db.session.commit()

        # Run scheduled jobs once (idempotent check)
        summary1 = run_daily_maintenance_jobs(self.app)
        self.assertGreaterEqual(summary1["backups_created"], 1)
        self.assertGreaterEqual(summary1["trash_purged"], 1)
        self.assertEqual(summary1["invoices_created"], 1)
        self.assertEqual(len(summary1["expiry_warnings"]), 1)

        # Running again same month must NOT create duplicate invoice
        summary2 = run_daily_maintenance_jobs(self.app)
        self.assertEqual(summary2["invoices_created"], 0)

        with self.app.app_context():
            inv = TenantInvoice.query.filter_by(tenant_id=ctx["tenant_id"]).first()
            self.assertIsNotNone(inv)
            inv_id = inv.id

        # Tenant Admin visits /admin/billing and submits bKash TrxID
        client = self.app.test_client()
        self._login(client, "admin1")
        r = client.get("/admin/billing")
        self.assertEqual(r.status_code, 200)
        self.assertIn(inv.invoice_no.encode(), r.data)

        r_sub = client.post(
            f"/admin/billing/invoice/{inv_id}/submit-payment",
            data={"payment_method": "bKash", "sender_phone": "01712345678", "trx_id": "TRX998877"},
            follow_redirects=True,
        )
        self.assertEqual(r_sub.status_code, 200)
        self.assertIn(b"TRX998877", r_sub.data)

        # Tenant prints own invoice
        r_inv = client.get(f"/admin/billing/invoice/{inv_id}/print")
        self.assertEqual(r_inv.status_code, 200)

        # SuperAdmin sees submitted TrxID in /superadmin/billing & can trigger /superadmin/run-jobs
        sa_client = self.app.test_client()
        self._login(sa_client, "superadmin")
        r_sb = sa_client.get("/superadmin/billing?month=all")
        self.assertEqual(r_sb.status_code, 200)
        self.assertIn(b"TRX998877", r_sb.data)

        r_jobs = sa_client.post("/superadmin/run-jobs", follow_redirects=True)
        self.assertEqual(r_jobs.status_code, 200)

    # ---------------------------------------------------------
    # 7.5 OFFLINE TOTP 2FA, SESSION REVOCATION, ANALYTICS & AUDIT EXPORT
    # ---------------------------------------------------------
    def test_7_5_totp_2fa_sessions_analytics_and_audit_export(self):
        ctx = self._seed_school()
        # Pure-Python RFC 6238 sanity check
        sec = generate_totp_secret()
        code_now = generate_totp_code(sec)
        self.assertEqual(len(code_now), 6)
        self.assertTrue(verify_totp_code(sec, code_now))
        self.assertFalse(verify_totp_code(sec, "000000" if code_now != "000000" else "999999"))

        client = self.app.test_client()
        self._login(client, "admin1")

        # Open /account/security -> gets pending secret + QR SVG
        r_sec = client.get("/account/security")
        self.assertEqual(r_sec.status_code, 200)
        self.assertIn(b"<svg", r_sec.data)

        with client.session_transaction() as sess:
            pending_sec = sess.get("_pending_totp_secret")
        self.assertTrue(pending_sec)

        # Enable 2FA with valid TOTP code
        valid_code = generate_totp_code(pending_sec)
        r_en = client.post("/account/security/2fa/enable", data={"totp_code": valid_code}, follow_redirects=True)
        self.assertEqual(r_en.status_code, 200)

        # Logout and login again -> must redirect to /login/2fa
        client.get("/logout")
        r_login = self._login(client, "admin1")
        self.assertEqual(r_login.status_code, 302)
        self.assertIn("/login/2fa", r_login.location)

        # Reject invalid code
        r_bad = client.post("/login/2fa", data={"totp_code": "111111" if valid_code != "111111" else "222222"})
        self.assertEqual(r_bad.status_code, 200)

        # Accept valid code -> completes login & creates UserSession
        fresh_code = generate_totp_code(pending_sec)
        r_ok = client.post("/login/2fa", data={"totp_code": fresh_code}, follow_redirects=False)
        self.assertEqual(r_ok.status_code, 302)
        self.assertNotIn("/login/2fa", r_ok.location)

        # Revoking current UserSession must immediately invalidate authenticated requests
        with client.session_transaction() as sess:
            tok = sess.get("_sess_tok")
        self.assertTrue(tok)
        with self.app.app_context():
            us = UserSession.query.filter_by(session_token=tok).first()
            self.assertIsNotNone(us)
            us_id = us.id
        client.post(f"/account/security/sessions/{us_id}/revoke")
        r_after_revoke = client.get("/account/security", follow_redirects=False)
        self.assertEqual(r_after_revoke.status_code, 302)
        self.assertIn("/login", r_after_revoke.location)

        # Seed marks for Comparative Analytics (student1 improves 50 -> 85, student2 weak 25 -> 30)
        with self.app.app_context():
            db.session.add_all([
                Mark(student_id=ctx["student1_id"], subject_id=ctx["subject_id"], exam_id=ctx["exam1_id"], monthly_mark=10, semester_mark=40),
                Mark(student_id=ctx["student1_id"], subject_id=ctx["subject_id"], exam_id=ctx["exam2_id"], monthly_mark=20, semester_mark=65),
                Mark(student_id=ctx["student2_id"], subject_id=ctx["subject_id"], exam_id=ctx["exam1_id"], monthly_mark=5, semester_mark=20),
                Mark(student_id=ctx["student2_id"], subject_id=ctx["subject_id"], exam_id=ctx["exam2_id"], monthly_mark=10, semester_mark=20),
            ])
            db.session.commit()

        # Login as superadmin (no 2FA) to check analytics & audit export
        sa_client = self.app.test_client()
        self._login(sa_client, "superadmin")
        r_an = sa_client.get(f"/analytics?class_id={ctx['class_id']}")
        self.assertEqual(r_an.status_code, 200)
        self.assertIn(b"Fatima Rahman", r_an.data)
        self.assertIn(b"Abdullah Hasan", r_an.data)

        # Audit Logs Export (.xlsx & .csv)
        r_xlsx = sa_client.get("/admin/audit-logs/export?format=xlsx")
        self.assertEqual(r_xlsx.status_code, 200)
        self.assertIn("spreadsheetml", r_xlsx.content_type)
        self.assertTrue(r_xlsx.data.startswith(b"PK"))

        r_csv = sa_client.get("/admin/audit-logs/export?format=csv")
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn(b"Timestamp,Username,Action", r_csv.data)

    # ---------------------------------------------------------
    # 7.6 STUDENT LEAVE APPLICATIONS & BULK EXCEL SMART VALIDATOR
    # ---------------------------------------------------------
    def test_7_6_student_leaves_and_excel_dry_run_validator(self):
        ctx = self._seed_school()

        # Parent submits online student leave application without staff login
        p_client = self.app.test_client()
        r_apply = p_client.post(
            "/leaves/students/apply",
            data={
                "student_uid": "20260001",
                "start_date": "2026-06-01",
                "end_date": "2026-06-03",
                "reason": "High fever",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_apply.status_code, 302)

        with self.app.app_context():
            lv = StudentLeaveRequest.query.filter_by(student_id=ctx["student1_id"]).first()
            self.assertIsNotNone(lv)
            self.assertEqual(lv.total_days, 3)
            self.assertEqual(lv.status, "Pending")
            lv_id = lv.id

        # Teacher reviews & approves leave
        t_client = self.app.test_client()
        self._login(t_client, "teacher1")
        r_list = t_client.get("/leaves/students")
        self.assertEqual(r_list.status_code, 200)
        self.assertIn(b"High fever", r_list.data)

        r_rev = t_client.post(
            f"/leaves/students/{lv_id}/review",
            data={"decision": "Approved", "admin_note": "Get well soon"},
            follow_redirects=True,
        )
        self.assertEqual(r_rev.status_code, 200)
        with self.app.app_context():
            lv = db.session.get(StudentLeaveRequest, lv_id)
            self.assertEqual(lv.status, "Approved")
            self.assertEqual(lv.reviewed_by, "teacher1")

        # Bulk Excel Smart Dry-Run Validator (students & marks) — MUST perform 0 DB writes
        with self.app.app_context():
            st_count_before = Student.query.count()

        bad_students_xlsx = generate_xlsx_bytes("Students", [
            ["Roll", "Name EN", "Phone"],
            [1, "Valid Student", "01711111111"],
            [1, "Duplicate Roll Student", "01722222222"],
            ["", "", "01733333333"],
        ])
        r_val_s = t_client.post(
            "/import/validate",
            data={
                "kind": "students",
                "excel_file": (bad_students_xlsx, "students_test.xlsx"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(r_val_s.status_code, 200)
        self.assertIn(b"Duplicate Roll", r_val_s.data)
        self.assertIn(b"Missing Roll Number", r_val_s.data)

        bad_marks_xlsx = generate_xlsx_bytes("Math", [
            ["Roll", "Name", "Monthly", "Semester"],
            [1, "Abdullah", 20, 75],
            [2, "Fatima", 30, 85],  # total 115 > 100
        ])
        r_val_m = t_client.post(
            "/import/validate",
            data={
                "kind": "marks",
                "excel_file": (bad_marks_xlsx, "marks_test.xlsx"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(r_val_m.status_code, 200)
        self.assertIn(b"Total marks exceed 100", r_val_m.data)

        # Confirm zero DB writes happened
        with self.app.app_context():
            self.assertEqual(Student.query.count(), st_count_before)


if __name__ == "__main__":
    unittest.main()
