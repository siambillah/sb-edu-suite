import csv
import io

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AccountHead,
    Branch,
    ClassLevel,
    FeePayment,
    PaymentTransaction,
    SalaryPayment,
    SchoolTenant,
    StaffProfile,
    Student,
    SystemSetting,
    User,
    Voucher,
)
from app.services.accounting_service import (
    create_credit_voucher_for_fee,
    create_debit_voucher_for_salary,
    ensure_default_account_heads,
    generate_voucher_no,
)
from app.services.excel_handler import read_xlsx_sheets
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


class TestAccountingAndVouchers(BaseTestCase):
    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def _seed_users_and_tenant(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            if not SystemSetting.query.filter_by(tenant_id=t1.id).first():
                db.session.add(
                    SystemSetting(
                        tenant_id=t1.id,
                        school_name="Ideal Accounting School",
                        school_address="Dhaka",
                        setup_completed=True,
                    )
                )
            accountant = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Chief Accountant",
                username="acc1",
                password_hash=generate_password_hash("pass123"),
                role="accountant",
            )
            teacher = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Class Teacher",
                username="teach1",
                password_hash=generate_password_hash("pass123"),
                role="teacher",
            )
            admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="School Admin",
                username="admin1",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            db.session.add_all([accountant, teacher, admin])
            db.session.commit()
            return {"t1_id": t1.id, "b1_id": b1.id}

    def test_account_heads_seeding_create_and_toggle(self):
        ids = self._seed_users_and_tenant()
        self._login("acc1")

        # Initial GET seeds the 8 default account heads idempotently
        with self.client.get("/accounting/heads") as resp:
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("Tuition &amp; Student Fees", html)
            self.assertIn("Staff Salary", html)

        with self.app.app_context():
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"])
            self.assertEqual(len(heads), 8)

        # Create custom income head
        with self.client.post(
            "/accounting/heads",
            data={
                "action": "create",
                "name": "Library Grant",
                "name_bn": "গ্রন্থাগার অনুদান",
                "type": "income",
                "code": "INC-50",
            },
            follow_redirects=True,
        ) as create_resp:
            self.assertEqual(create_resp.status_code, 200)
            self.assertIn("Library Grant", create_resp.get_data(as_text=True))

        # Duplicate name + type must not create a second row
        with self.client.post(
            "/accounting/heads",
            data={"action": "create", "name": "library grant", "type": "income"},
            follow_redirects=True,
        ) as dup_resp:
            self.assertEqual(dup_resp.status_code, 200)

        with self.app.app_context():
            matches = AccountHead.query.filter_by(tenant_id=ids["t1_id"], name="Library Grant").all()
            self.assertEqual(len(matches), 1)
            self.assertTrue(matches[0].is_active)
            custom_id = matches[0].id

        # Toggle active status off then back on
        with self.client.post(
            "/accounting/heads",
            data={"action": "toggle", "head_id": str(custom_id)},
            follow_redirects=False,
        ) as tog1:
            self.assertEqual(tog1.status_code, 302)
        with self.app.app_context():
            self.assertFalse(db.session.get(AccountHead, custom_id).is_active)

        with self.client.post(
            "/accounting/heads",
            data={"action": "toggle", "head_id": str(custom_id)},
            follow_redirects=False,
        ) as tog2:
            self.assertEqual(tog2.status_code, 302)
        with self.app.app_context():
            self.assertTrue(db.session.get(AccountHead, custom_id).is_active)

    def test_manual_vouchers_numbering_and_bilingual_print(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc_head = next(h for h in heads if h.type == "income")
            exp_head = next(h for h in heads if h.type == "expense")
            inc_id, exp_id = inc_head.id, exp_head.id

            # Secondary tenant numbering must carry T{id}- prefix
            t2 = SchoolTenant(name="Tenant Two", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            self.assertEqual(generate_voucher_no("credit", year="2026", tenant_id=t2.id), f"T{t2.id}-CR-2026-0001")
            self.assertEqual(generate_voucher_no("debit", year="2026", tenant_id=t2.id), f"T{t2.id}-DR-2026-0001")
            db.session.rollback()

        self._login("acc1")

        # Reject mismatched voucher_type vs head.type (credit with expense head)
        with self.client.post(
            "/accounting",
            data={"voucher_type": "credit", "head_id": str(exp_id), "amount": "500", "date": "2026-03-15"},
            follow_redirects=False,
        ) as bad_resp:
            self.assertEqual(bad_resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(Voucher.query.count(), 0)

        # Create Credit and Debit vouchers
        self.client.post(
            "/accounting",
            data={
                "voucher_type": "credit",
                "head_id": str(inc_id),
                "amount": "5000",
                "date": "2026-03-15",
                "payment_method": "bKash",
                "party_name": "Guardian Karim",
                "description": "Tuition collection",
            },
            follow_redirects=True,
        )
        self.client.post(
            "/accounting",
            data={
                "voucher_type": "debit",
                "head_id": str(exp_id),
                "amount": "1200",
                "date": "2026-03-16",
                "payment_method": "Cash",
                "party_name": "DESCO Bill",
                "description": "Electricity bill",
            },
            follow_redirects=True,
        )

        with self.app.app_context():
            cr = Voucher.query.filter_by(voucher_type="credit").first()
            dr = Voucher.query.filter_by(voucher_type="debit").first()
            self.assertIsNotNone(cr)
            self.assertIsNotNone(dr)
            self.assertEqual(cr.voucher_no, "CR-2026-0001")
            self.assertEqual(dr.voucher_no, "DR-2026-0001")
            cr_id = cr.id

        # Filter listing by voucher_type and search query
        with self.client.get("/accounting?voucher_type=credit&q=Karim") as list_resp:
            self.assertEqual(list_resp.status_code, 200)
            body = list_resp.get_data(as_text=True)
            self.assertIn("CR-2026-0001", body)
            self.assertNotIn("DR-2026-0001", body)

        # English bilingual voucher print with QR and 4 signature blocks
        with self.client.get(f"/accounting/voucher/{cr_id}") as print_en:
            self.assertEqual(print_en.status_code, 200)
            html_en = print_en.get_data(as_text=True)
            self.assertIn("data:image/", html_en)
            self.assertIn("CR-2026-0001", html_en)
            for sig_label in ("Prepared By", "Checked By", "Approved By", "Receiver Signature"):
                self.assertIn(sig_label, html_en)

        # Bengali voucher print
        with self.client.session_transaction() as sess:
            sess["lang"] = "bn"
        with self.client.get(f"/accounting/voucher/{cr_id}") as print_bn:
            self.assertEqual(print_bn.status_code, 200)
            html_bn = print_bn.get_data(as_text=True)
            self.assertIn("৳৫,০০০", html_bn)
            for sig_bn in ("প্রস্তুতকারক", "যাচাইকারী", "অনুমোদনকারী", "গ্রহীতার স্বাক্ষর"):
                self.assertIn(sig_bn, html_bn)

    def test_daily_cashbook_opening_closing_math(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc_id = next(h for h in heads if h.type == "income").id
            exp_id = next(h for h in heads if h.type == "expense").id

            db.session.add_all([
                # Prior day: +10,000 - 2,500 = +7,500 opening balance
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0001", voucher_type="credit", head_id=inc_id,
                    amount=10000.0, date="2026-03-09", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0001", voucher_type="debit", head_id=exp_id,
                    amount=2500.0, date="2026-03-09", status="Approved",
                ),
                # Cancelled voucher must be excluded
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0002", voucher_type="debit", head_id=exp_id,
                    amount=9999.0, date="2026-03-09", status="Cancelled",
                ),
                # Target day (2026-03-10): +4,000 - 1,500 -> closing = 10,000
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0002", voucher_type="credit", head_id=inc_id,
                    amount=4000.0, date="2026-03-10", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0003", voucher_type="debit", head_id=exp_id,
                    amount=1500.0, date="2026-03-10", status="Approved",
                ),
            ])
            db.session.commit()

        self._login("acc1")
        with self.client.get("/accounting/cashbook?date=2026-03-10") as resp:
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("৳7,500", html)   # opening balance
            self.assertIn("৳4,000", html)   # today credit
            self.assertIn("৳1,500", html)   # today debit
            self.assertIn("৳11,500", html)  # running balance after credit
            self.assertIn("৳10,000", html)  # closing balance

    def test_monthly_ledger_math(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc1 = next(h for h in heads if h.name == "Tuition & Student Fees").id
            inc2 = next(h for h in heads if h.name == "Admission Fee").id
            exp1 = next(h for h in heads if h.name == "Utility & Bills").id

            db.session.add_all([
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0010", voucher_type="credit", head_id=inc1,
                    amount=5000.0, date="2026-04-05", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0011", voucher_type="credit", head_id=inc2,
                    amount=2000.0, date="2026-04-12", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0010", voucher_type="debit", head_id=exp1,
                    amount=3200.0, date="2026-04-20", status="Approved",
                ),
                # Out-of-month and cancelled vouchers must be excluded
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0009", voucher_type="credit", head_id=inc1,
                    amount=9000.0, date="2026-03-28", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0011", voucher_type="debit", head_id=exp1,
                    amount=8888.0, date="2026-04-21", status="Cancelled",
                ),
            ])
            db.session.commit()

        self._login("acc1")
        with self.client.get("/accounting/ledger?month=2026-04") as resp:
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("৳7,000", html)  # total income
            self.assertIn("৳3,200", html)  # total expense
            self.assertIn("৳3,800", html)  # net surplus
            self.assertNotIn("৳9,000", html)

    def test_branch_profit_loss_and_exports(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            b2 = Branch(tenant_id=ids["t1_id"], name="North Campus", code="NORTH", is_main=False, is_active=True)
            db.session.add(b2)
            db.session.flush()
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc_id = next(h for h in heads if h.type == "income").id
            exp_id = next(h for h in heads if h.type == "expense").id

            db.session.add_all([
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="CR-2026-0101", voucher_type="credit", head_id=inc_id,
                    amount=8000.0, date="2026-05-03", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                    voucher_no="DR-2026-0101", voucher_type="debit", head_id=exp_id,
                    amount=3000.0, date="2026-05-04", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=b2.id,
                    voucher_no="CR-2026-0102", voucher_type="credit", head_id=inc_id,
                    amount=4500.0, date="2026-05-05", status="Approved",
                ),
                Voucher(
                    tenant_id=ids["t1_id"], branch_id=b2.id,
                    voucher_no="DR-2026-0102", voucher_type="debit", head_id=exp_id,
                    amount=1500.0, date="2026-05-06", status="Approved",
                ),
            ])
            db.session.commit()

        self._login("acc1")

        # HTML summary
        with self.client.get("/accounting/profit-loss?month=2026-05") as html_resp:
            self.assertEqual(html_resp.status_code, 200)
            html = html_resp.get_data(as_text=True)
            self.assertIn("Main Campus", html)
            self.assertIn("North Campus", html)
            self.assertIn("৳12,500", html)
            self.assertIn("৳4,500", html)
            self.assertIn("৳8,000", html)

        # CSV export
        with self.client.get("/accounting/profit-loss?month=2026-05&export=csv") as csv_resp:
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("text/csv", csv_resp.content_type)
            rows = list(csv.reader(io.StringIO(csv_resp.get_data(as_text=True))))
            self.assertEqual(rows[0][0], "Branch")
            by_branch = {r[0]: r for r in rows[1:]}
            self.assertEqual(by_branch["Main Campus"][3], "8000.00")
            self.assertEqual(by_branch["Main Campus"][5], "3000.00")
            self.assertEqual(by_branch["Main Campus"][6], "5000.00")
            self.assertEqual(by_branch["North Campus"][3], "4500.00")
            self.assertEqual(by_branch["North Campus"][6], "3000.00")
            self.assertEqual(by_branch["TOTAL"][3], "12500.00")
            self.assertEqual(by_branch["TOTAL"][5], "4500.00")
            self.assertEqual(by_branch["TOTAL"][6], "8000.00")

        # XLSX export
        with self.client.get("/accounting/profit-loss?month=2026-05&export=xlsx") as xlsx_resp:
            self.assertEqual(xlsx_resp.status_code, 200)
            self.assertIn("spreadsheetml.sheet", xlsx_resp.content_type)
            sheets = read_xlsx_sheets(io.BytesIO(xlsx_resp.data))
            sheet_names = [name for name, _ in sheets]
            self.assertEqual(sheet_names, ["Branch P&L", "Head Breakdown"])
            pnl_rows = sheets[0][1]
            total_row = next(r for r in pnl_rows.values() if r.get("A") == "TOTAL")
            self.assertEqual(float(total_row["D"]), 12500.0)
            self.assertEqual(float(total_row["F"]), 4500.0)
            self.assertEqual(float(total_row["G"]), 8000.0)

    def test_idempotent_fee_and_salary_vouchers(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            cls = ClassLevel(tenant_id=ids["t1_id"], branch_id=ids["b1_id"], name="One", class_code="30")
            db.session.add(cls)
            db.session.flush()
            st = Student(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                student_uid="20263001", name_en="Rahim", roll_number="01", class_id=cls.id,
            )
            db.session.add(st)
            db.session.flush()

            fp = FeePayment(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                receipt_no="RCP-2026-0001", student_id=st.id, session_year="2026",
                fee_type="Monthly Tuition", amount=1500.0, discount=0.0, paid_amount=1500.0,
                payment_method="Cash", payment_date="2026-05-10", collected_by="acc1",
            )
            db.session.add(fp)
            db.session.flush()

            v1 = create_credit_voucher_for_fee(fp, created_by="acc1")
            v2 = create_credit_voucher_for_fee(fp, created_by="acc1")
            self.assertEqual(v1.id, v2.id)
            self.assertEqual(v1.voucher_type, "credit")
            self.assertTrue(v1.voucher_no.startswith("CR-2026-"))
            self.assertEqual(fp.voucher_id, v1.id)
            self.assertEqual(Voucher.query.filter_by(ref_type="FeePayment", ref_id=fp.id).count(), 1)

            staff = StaffProfile(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                staff_code="STF-001", name="Karim Sir", basic_salary=15000.0,
            )
            db.session.add(staff)
            db.session.flush()

            sp = SalaryPayment(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                staff_id=staff.id, salary_month="2026-05", basic_salary=15000.0,
                net_paid=14500.0, payment_method="Cash", payment_date="2026-05-31", paid_by="acc1",
            )
            db.session.add(sp)
            db.session.flush()

            sv1 = create_debit_voucher_for_salary(sp, staff_name=staff.name, created_by="acc1")
            sv2 = create_debit_voucher_for_salary(sp, staff_name=staff.name, created_by="acc1")
            self.assertEqual(sv1.id, sv2.id)
            self.assertEqual(sv1.voucher_type, "debit")
            self.assertTrue(sv1.voucher_no.startswith("DR-2026-"))
            self.assertEqual(sp.voucher_id, sv1.id)
            self.assertEqual(Voucher.query.filter_by(ref_type="SalaryPayment", ref_id=sp.id).count(), 1)

    def test_delete_voucher_detaches_fk_references(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            cls = ClassLevel(tenant_id=ids["t1_id"], branch_id=ids["b1_id"], name="One", class_code="30")
            db.session.add(cls)
            db.session.flush()
            st = Student(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                student_uid="20263002", name_en="Karim", roll_number="02", class_id=cls.id,
            )
            staff = StaffProfile(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                staff_code="STF-002", name="Nadia Madam", basic_salary=12000.0,
            )
            db.session.add_all([st, staff])
            db.session.flush()

            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc_id = next(h for h in heads if h.type == "income").id

            voucher = Voucher(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                voucher_no="CR-2026-0777", voucher_type="credit", head_id=inc_id,
                amount=2000.0, date="2026-05-12", status="Approved",
            )
            db.session.add(voucher)
            db.session.flush()

            fp = FeePayment(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                receipt_no="RCP-2026-0777", student_id=st.id, fee_type="Admission Fee",
                amount=2000.0, paid_amount=2000.0, payment_date="2026-05-12", voucher_id=voucher.id,
            )
            sp = SalaryPayment(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                staff_id=staff.id, salary_month="2026-05", net_paid=12000.0,
                payment_date="2026-05-31", voucher_id=voucher.id,
            )
            tx = PaymentTransaction(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tran_id="TRX-DEL-0777", student_id=st.id, gateway="bkash_manual",
                amount=2000.0, status="VALID", voucher_id=voucher.id,
            )
            db.session.add_all([fp, sp, tx])
            db.session.commit()
            v_id, fp_id, sp_id, tx_id = voucher.id, fp.id, sp.id, tx.id

        self._login("acc1")
        with self.client.post(f"/accounting/voucher/{v_id}/delete", follow_redirects=False) as del_resp:
            self.assertEqual(del_resp.status_code, 302)

        with self.app.app_context():
            self.assertIsNone(db.session.get(Voucher, v_id))
            self.assertIsNone(db.session.get(FeePayment, fp_id).voucher_id)
            self.assertIsNone(db.session.get(SalaryPayment, sp_id).voucher_id)
            self.assertIsNone(db.session.get(PaymentTransaction, tx_id).voucher_id)

    def test_cross_tenant_idor_and_role_gating(self):
        ids = self._seed_users_and_tenant()
        with self.app.app_context():
            heads = ensure_default_account_heads(tenant_id=ids["t1_id"], branch_id=ids["b1_id"])
            inc_id = next(h for h in heads if h.type == "income").id
            v1 = Voucher(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                voucher_no="CR-2026-0901", voucher_type="credit", head_id=inc_id,
                amount=3000.0, date="2026-05-15", status="Approved",
            )
            db.session.add(v1)

            t2 = SchoolTenant(name="Other School", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            b2 = Branch(tenant_id=t2.id, name="Other Main", code="MAIN", is_main=True, is_active=True)
            db.session.add(b2)
            db.session.flush()
            db.session.add(
                SystemSetting(tenant_id=t2.id, school_name="Other School", setup_completed=True)
            )
            acc2 = User(
                tenant_id=t2.id, branch_id=b2.id,
                name="Acc Two", username="acc2",
                password_hash=generate_password_hash("pass123"), role="accountant",
            )
            db.session.add(acc2)
            db.session.commit()
            v1_id = v1.id

        # Teacher is blocked from accounting endpoints
        self._login("teach1")
        for path in (
            "/accounting",
            "/accounting/heads",
            "/accounting/cashbook",
            "/accounting/ledger",
            "/accounting/profit-loss",
        ):
            with self.client.get(path, follow_redirects=False) as resp:
                self.assertEqual(resp.status_code, 302, f"Expected redirect for teacher on {path}")
                self.assertNotIn("/accounting", resp.headers.get("Location", ""))

        # Logout and login as Tenant 2 accountant
        self.client.get("/logout")
        self._login("acc2", host="school2.example.com")

        with self.client.get(f"/accounting/voucher/{v1_id}", headers={"Host": "school2.example.com"}) as idor_get:
            self.assertEqual(idor_get.status_code, 404)

        with self.client.post(
            f"/accounting/voucher/{v1_id}/delete",
            headers={"Host": "school2.example.com"},
        ) as idor_del:
            self.assertEqual(idor_del.status_code, 404)

        with self.app.app_context():
            self.assertIsNotNone(db.session.get(Voucher, v1_id))
