import unittest
from datetime import datetime, timedelta

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AcademicEvent,
    Branch,
    ClassFeeStructure,
    ClassLevel,
    DonationRecord,
    FeePayment,
    GuardianFeedback,
    InventoryItem,
    InventoryTransaction,
    LibraryBook,
    LibraryIssue,
    SchoolTenant,
    Student,
    StudentFeeWaiver,
    SystemSetting,
    TransportAllocation,
    TransportRoute,
    User,
    Voucher,
    calculate_student_due_summary,
)
from tests.base import BaseTestCase


class TestPhase8CampusSuite(BaseTestCase):
    def _seed_campus(self):
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="default").first()
            b = Branch.query.filter_by(tenant_id=t.id).first() if t else Branch.query.first()
            s = SystemSetting.query.first()
            if not s:
                s = SystemSetting(
                    tenant_id=t.id,
                    branch_id=b.id if b else 1,
                    school_name="Jamia Phase 8 Campus",
                    active_session="2026",
                    setup_completed=True,
                )
                db.session.add(s)
            else:
                s.school_name = "Jamia Phase 8 Campus"
                s.active_session = "2026"
                s.setup_completed = True

            for uname, role in [("admin1", "admin"), ("accountant1", "accountant"), ("teacher1", "teacher")]:
                if not User.query.filter_by(username=uname).first():
                    db.session.add(User(
                        tenant_id=t.id,
                        branch_id=b.id if b else None,
                        name=uname.title(),
                        username=uname,
                        password_hash=generate_password_hash("Pass1234!"),
                        role=role,
                        is_active=True,
                    ))

            cls = ClassLevel(tenant_id=t.id, branch_id=b.id, name="Class 7")
            db.session.add(cls)
            db.session.flush()

            st1 = Student(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                student_uid="20260701",
                roll_number=1,
                name_en="Zayd Bin Harith",
                father_name="Harith Ahmed",
                guardian_phone="01722000001",
                session_year="2026",
                status="Active",
            )
            st2 = Student(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                student_uid="20260702",
                roll_number=2,
                name_en="Maryam Siddiqa",
                guardian_phone="01722000002",
                session_year="2026",
                status="Active",
            )
            db.session.add_all([st1, st2])
            db.session.flush()

            db.session.add(ClassFeeStructure(
                tenant_id=t.id,
                branch_id=b.id,
                class_id=cls.id,
                session_year="2026",
                monthly_fee=1000.0,
            ))
            db.session.commit()
            return {"tenant_id": t.id, "branch_id": b.id, "class_id": cls.id, "st1_id": st1.id, "st2_id": st2.id}

    def _login(self, client, username, password="Pass1234!"):
        return client.post("/login", data={"username": username, "password": password}, follow_redirects=False)

    # ---------------------------------------------------------
    # 8.1 DONATIONS, ZAKAT & LILLAH FUND + QR RECEIPT + AUTO VOUCHER
    # ---------------------------------------------------------
    def test_8_1_donations_zakat_receipt_and_auto_voucher(self):
        self._seed_campus()
        client = self.app.test_client()
        self._login(client, "accountant1")

        r = client.post(
            "/donations",
            data={
                "donor_name": "Alhaj Mahmudul Hasan",
                "donor_phone": "01711223344",
                "fund_type": "Zakat",
                "amount": "25000",
                "payment_method": "bKash",
                "donation_date": "2026-04-10",
                "remarks": "Ramadan Zakat",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Alhaj Mahmudul Hasan", r.data)

        with self.app.app_context():
            rec = DonationRecord.query.filter_by(donor_name="Alhaj Mahmudul Hasan").first()
            self.assertIsNotNone(rec)
            self.assertEqual(rec.amount, 25000.0)
            self.assertIsNotNone(rec.voucher_id)
            v = db.session.get(Voucher, rec.voucher_id)
            self.assertIsNotNone(v)
            self.assertEqual(v.voucher_type, "credit")
            self.assertEqual(v.amount, 25000.0)
            rec_id = rec.id

        # Printable QR Receipt
        r_rec = client.get(f"/donations/{rec_id}/receipt")
        self.assertEqual(r_rec.status_code, 200)
        self.assertIn(b"<svg", r_rec.data)
        self.assertIn(b"Alhaj Mahmudul Hasan", r_rec.data)

    # ---------------------------------------------------------
    # 8.2 LIBRARY / KITABKHANA ISSUE, RETURN & AUTO LATE FINE
    # ---------------------------------------------------------
    def test_8_2_library_issue_return_and_late_fine(self):
        ctx = self._seed_campus()
        client = self.app.test_client()
        self._login(client, "teacher1")

        # Add book with 1 copy
        r = client.post(
            "/library/books",
            data={
                "title": "Sahih Al-Bukhari Vol 1",
                "author": "Imam Bukhari",
                "isbn_or_code": "KITAB-001",
                "shelf_no": "A-01",
                "language": "Arabic",
                "total_copies": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            bk = LibraryBook.query.filter_by(isbn_or_code="KITAB-001").first()
            self.assertIsNotNone(bk)
            self.assertEqual(bk.available_copies, 1)
            bk_id = bk.id

        # Issue book with due_date 4 days in the past
        past_issue = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        past_due = (datetime.now() - timedelta(days=4)).strftime("%Y-%m-%d")
        r = client.post(
            "/library/issue",
            data={
                "book_id": bk_id,
                "student_id": ctx["st1_id"],
                "issue_date": past_issue,
                "due_date": past_due,
                "daily_fine_rate": "10",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            bk = db.session.get(LibraryBook, bk_id)
            self.assertEqual(bk.available_copies, 0)
            iss = LibraryIssue.query.filter_by(book_id=bk_id).first()
            self.assertIsNotNone(iss)
            iss_id = iss.id

        # Return book today -> must compute 4 days * 10 = 40 BDT fine & restore copy
        r = client.post(f"/library/issues/{iss_id}/return", follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            iss = db.session.get(LibraryIssue, iss_id)
            bk = db.session.get(LibraryBook, bk_id)
            self.assertEqual(iss.status, "Returned")
            self.assertEqual(iss.fine_amount, 40.0)
            self.assertEqual(bk.available_copies, 1)

    # ---------------------------------------------------------
    # 8.3 FEE WAIVERS / SCHOLARSHIPS AUTO-APPLIED IN DUE ENGINE
    # ---------------------------------------------------------
    def test_8_3_fee_waivers_auto_applied_in_due_summary(self):
        ctx = self._seed_campus()
        with self.app.app_context():
            st1 = db.session.get(Student, ctx["st1_id"])
            due_before = calculate_student_due_summary(st1)
            self.assertGreater(due_before["monthly_due"], 0)
            base_due = due_before["monthly_due"]

        client = self.app.test_client()
        self._login(client, "admin1")

        # Assign 50% Merit Scholarship to st1
        r = client.post(
            "/fees/waivers",
            data={
                "student_id": ctx["st1_id"],
                "waiver_type": "Merit Scholarship",
                "discount_mode": "percent",
                "discount_value": "50",
                "session_year": "2026",
                "reason": "1st Position in Class",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)

        with self.app.app_context():
            st1 = db.session.get(Student, ctx["st1_id"])
            due_after = calculate_student_due_summary(st1)
            self.assertEqual(due_after["effective_monthly_fee"], 500.0)
            self.assertEqual(due_after["monthly_due"], round(base_due * 0.5, 2))
            self.assertIn("Merit Scholarship", due_after["waiver_label"])

            # Assign 100% Orphan / Lillah waiver to st2 -> 0 monthly due
            db.session.add(StudentFeeWaiver(
                tenant_id=ctx["tenant_id"],
                branch_id=ctx["branch_id"],
                student_id=ctx["st2_id"],
                waiver_type="Orphan / Lillah",
                discount_mode="percent",
                discount_value=100.0,
                session_year="2026",
                is_active=True,
            ))
            db.session.commit()
            st2 = db.session.get(Student, ctx["st2_id"])
            due_st2 = calculate_student_due_summary(st2)
            self.assertEqual(due_st2["effective_monthly_fee"], 0.0)
            self.assertEqual(due_st2["monthly_due"], 0.0)

    # ---------------------------------------------------------
    # 8.4 TRANSPORT ROUTES, CAPACITY GUARD, FEE VOUCHER & PARENT PORTAL
    # ---------------------------------------------------------
    def test_8_4_transport_routes_capacity_voucher_and_parent_portal(self):
        ctx = self._seed_campus()
        client = self.app.test_client()
        self._login(client, "admin1")

        # Create 1-seat van route
        r = client.post(
            "/transport/routes",
            data={
                "route_name": "Uttara Sector 7 - Campus",
                "vehicle_no": "DM-CHA-1122",
                "driver_name": "Md. Rafiq",
                "driver_phone": "01819998877",
                "stops_text": "House Building, Azampur",
                "monthly_fee": "1500",
                "capacity": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            rt = TransportRoute.query.filter_by(vehicle_no="DM-CHA-1122").first()
            self.assertIsNotNone(rt)
            rt_id = rt.id

        # Allocate st1 -> OK; allocate st2 -> blocked by capacity=1
        client.post("/transport/allocate", data={"student_id": ctx["st1_id"], "route_id": rt_id, "pickup_stop": "Azampur"})
        client.post("/transport/allocate", data={"student_id": ctx["st2_id"], "route_id": rt_id, "pickup_stop": "Azampur"})
        with self.app.app_context():
            allocs = TransportAllocation.query.filter_by(route_id=rt_id, status="Active").all()
            self.assertEqual(len(allocs), 1)
            alloc_id = allocs[0].id

        # Collect transport fee -> creates FeePayment + Voucher
        r = client.post(
            f"/transport/allocations/{alloc_id}/collect-fee",
            data={"month_name": "April", "amount": "1500"},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            fp = FeePayment.query.filter_by(student_id=ctx["st1_id"], fee_type="Transport Fee").first()
            self.assertIsNotNone(fp)
            self.assertEqual(fp.paid_amount, 1500.0)

        # Parent Portal displays driver name & phone!
        p_client = self.app.test_client()
        r_p = p_client.post(
            "/portal/parent",
            data={"student_uid": "20260701", "phone": "01722000001"},
            follow_redirects=True,
        )
        self.assertEqual(r_p.status_code, 200)
        self.assertIn(b"Md. Rafiq", r_p.data)
        self.assertIn(b"01819998877", r_p.data)

    # ---------------------------------------------------------
    # 8.5 INVENTORY STORE STOCK IN/SALE + LOW STOCK ALERT + AUTO VOUCHER
    # ---------------------------------------------------------
    def test_8_5_inventory_stock_sale_low_stock_and_voucher(self):
        ctx = self._seed_campus()
        client = self.app.test_client()
        self._login(client, "accountant1")

        # Add item with stock=6, reorder_level=4
        r = client.post(
            "/inventory/items",
            data={
                "name": "Madrasa White Panjabi",
                "sku_code": "UNI-01",
                "category": "Uniform",
                "unit": "pcs",
                "stock_qty": "6",
                "reorder_level": "4",
                "unit_price": "550",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            it = InventoryItem.query.filter_by(sku_code="UNI-01").first()
            self.assertIsNotNone(it)
            it_id = it.id

        # Sell 3 pcs -> remaining stock=3 (<= reorder 4 -> triggers Low Stock Alert!) + Credit Voucher 1650
        r = client.post(
            "/inventory/transaction",
            data={
                "item_id": it_id,
                "tx_type": "SALE",
                "quantity": "3",
                "student_id": ctx["st1_id"],
                "tx_date": "2026-04-12",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Low Stock Alert", r.data)
        with self.app.app_context():
            it = db.session.get(InventoryItem, it_id)
            self.assertEqual(it.stock_qty, 3)
            tx = InventoryTransaction.query.filter_by(item_id=it_id, tx_type="SALE").first()
            self.assertIsNotNone(tx)
            self.assertEqual(tx.total_amount, 1650.0)
            self.assertIsNotNone(tx.voucher_id)

    # ---------------------------------------------------------
    # 8.6 & 8.7 ACADEMIC CALENDAR PRINT + GUARDIAN FEEDBACK DESK
    # ---------------------------------------------------------
    def test_8_6_and_8_7_calendar_and_guardian_feedback(self):
        ctx = self._seed_campus()
        client = self.app.test_client()
        self._login(client, "admin1")

        # Add public holiday event
        r = client.post(
            "/calendar",
            data={
                "title": "Eid-ul-Adha Vacation",
                "title_bn": "ঈদুল আযহা ছুটি",
                "event_type": "Vacation",
                "start_date": "2026-06-15",
                "end_date": "2026-06-22",
                "is_public": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Eid-ul-Adha Vacation", r.data)

        # Public printable calendar works without login
        pub_client = self.app.test_client()
        r_cal = pub_client.get("/calendar/print?year=2026")
        self.assertEqual(r_cal.status_code, 200)
        self.assertIn(b"Eid-ul-Adha Vacation", r_cal.data)

        # Parent submits Guardian Feedback ticket
        r_fb = pub_client.post(
            "/feedback/submit",
            data={
                "student_uid": "20260701",
                "guardian_name": "Harith Ahmed",
                "guardian_phone": "01722000001",
                "category": "Academic",
                "subject": "Request extra math class",
                "message": "Please arrange extra revision before midterm.",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_fb.status_code, 302)
        with self.app.app_context():
            fb = GuardianFeedback.query.filter_by(subject="Request extra math class").first()
            self.assertIsNotNone(fb)
            self.assertEqual(fb.status, "Open")
            fb_id = fb.id

        # Staff views & replies to ticket -> Resolved
        r_desk = client.get("/feedback")
        self.assertEqual(r_desk.status_code, 200)
        self.assertIn(b"Request extra math class", r_desk.data)

        r_rep = client.post(
            f"/feedback/{fb_id}/reply",
            data={"staff_reply": "Scheduled every Thursday at 3 PM.", "status": "Resolved"},
            follow_redirects=True,
        )
        self.assertEqual(r_rep.status_code, 200)
        with self.app.app_context():
            fb = db.session.get(GuardianFeedback, fb_id)
            self.assertEqual(fb.status, "Resolved")
            self.assertEqual(fb.replied_by, "admin1")

        # Parent Portal shows both the calendar event & staff reply!
        r_p = pub_client.post(
            "/portal/parent",
            data={"student_uid": "20260701", "phone": "01722000001"},
            follow_redirects=True,
        )
        self.assertEqual(r_p.status_code, 200)
        self.assertIn(b"Eid-ul-Adha Vacation", r_p.data)
        self.assertIn(b"Scheduled every Thursday at 3 PM.", r_p.data)


if __name__ == "__main__":
    unittest.main()
