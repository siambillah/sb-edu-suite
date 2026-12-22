import io
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    AccountHead,
    ClassLevel,
    FeePayment,
    OnlineAdmission,
    PaymentTransaction,
    SchoolTenant,
    Student,
    SystemSetting,
    User,
    Voucher,
)
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


class TestDualPaymentGateway(BaseTestCase):
    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def _seed_payment_data(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    school_name="Payment Test School",
                    school_address="Dhaka",
                    bkash_number="01711000001",
                    nagad_number="01811000002",
                    rocket_number="01911000003",
                    sslc_store_id="test_store",
                    sslc_store_pass="test_pass",
                    sslc_is_sandbox=True,
                    setup_completed=True,
                )
            )
            accountant = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Acc User",
                username="acc1",
                password_hash=generate_password_hash("pass123"),
                role="accountant",
            )
            cls = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="One", class_code="30")
            db.session.add_all([accountant, cls])
            db.session.flush()

            student = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid="20263001",
                session_year="2026",
                name_en="Mahmudul Hasan",
                roll_number="01",
                class_id=cls.id,
                phone="01711223344",
                guardian_phone="01711223344",
            )
            adm = OnlineAdmission(
                tenant_id=t1.id,
                branch_id=b1.id,
                tracking_no="ADM-2026-0001",
                session_year="2026",
                class_id=cls.id,
                applicant_name="Sadia Islam",
                phone="01811223344",
                status="Pending",
            )
            db.session.add_all([student, adm])
            db.session.commit()
            return {
                "t1_id": t1.id,
                "b1_id": b1.id,
                "student_id": student.id,
                "adm_id": adm.id,
            }

    def test_pay_portal_student_and_admission_lookup_bilingual(self):
        self._seed_payment_data()

        with self.client.get("/pay?q=20263001") as r_st:
            self.assertEqual(r_st.status_code, 200)
            html = r_st.get_data(as_text=True)
            self.assertIn("Mahmudul Hasan", html)
            self.assertIn("01711000001", html)

        with self.client.get("/pay?q=ADM-2026-0001") as r_adm:
            self.assertEqual(r_adm.status_code, 200)
            self.assertIn("Sadia Islam", r_adm.get_data(as_text=True))

        # Bilingual rendering
        with self.client.session_transaction() as sess:
            sess["lang"] = "bn"
        with self.client.get("/pay?q=20263001") as r_bn:
            self.assertEqual(r_bn.status_code, 200)
            self.assertIn("বিকাশ", r_bn.get_data(as_text=True))

    def test_manual_submit_duplicate_trx_guard_and_idempotent_approve_reject(self):
        ids = self._seed_payment_data()

        # Submit manual bKash payment with optional screenshot
        with self.client.post(
            "/pay/manual/submit",
            data={
                "gateway": "bkash_manual",
                "purpose": "fee",
                "student_id": str(ids["student_id"]),
                "student_uid": "20263001",
                "fee_type": "Monthly Tuition",
                "month_name": "May",
                "amount": "1500",
                "manual_sender_phone": "01711223344",
                "manual_trx_id": "BKX998877",
                "screenshot": (io.BytesIO(b"\x89PNG\r\n\x1a\nfake"), "slip.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        ) as sub_resp:
            self.assertEqual(sub_resp.status_code, 302)

        with self.app.app_context():
            tx = PaymentTransaction.query.filter_by(manual_trx_id="BKX998877").first()
            self.assertIsNotNone(tx)
            self.assertEqual(tx.status, "PENDING")
            self.assertIsNotNone(tx.screenshot_path)
            tx_id = tx.id
            tran_id = tx.tran_id

        # Duplicate manual_trx_id in same gateway & tenant must be rejected
        self.client.post(
            "/pay/manual/submit",
            data={
                "gateway": "bkash_manual",
                "purpose": "fee",
                "student_id": str(ids["student_id"]),
                "student_uid": "20263001",
                "amount": "1500",
                "manual_sender_phone": "01711223344",
                "manual_trx_id": "bkx998877",
            },
        )
        with self.app.app_context():
            self.assertEqual(PaymentTransaction.query.count(), 1)

        # Unauthenticated receipt check requires matching ?tran_id=
        self.assertEqual(self.client.get(f"/pay/receipt/{tx_id}").status_code, 403)
        self.assertEqual(self.client.get(f"/pay/receipt/{tx_id}?tran_id=WRONG").status_code, 403)
        with self.client.get(f"/pay/receipt/{tx_id}?tran_id={tran_id}") as ok_rcp:
            self.assertEqual(ok_rcp.status_code, 200)
            self.assertIn(tran_id, ok_rcp.get_data(as_text=True))

        # Accountant 1-click Approve (twice -> idempotent)
        self._login("acc1")
        with self.client.get("/admin/payments?status=PENDING") as admin_list:
            self.assertEqual(admin_list.status_code, 200)
            self.assertIn("BKX998877", admin_list.get_data(as_text=True))

        self.client.post(f"/admin/payments/{tx_id}/approve")
        self.client.post(f"/admin/payments/{tx_id}/approve")

        with self.app.app_context():
            tx_after = db.session.get(PaymentTransaction, tx_id)
            self.assertEqual(tx_after.status, "VALID")
            self.assertIsNotNone(tx_after.fee_payment_id)
            self.assertIsNotNone(tx_after.voucher_id)
            self.assertEqual(FeePayment.query.count(), 1)
            self.assertEqual(Voucher.query.count(), 1)
            fp = db.session.get(FeePayment, tx_after.fee_payment_id)
            v = db.session.get(Voucher, tx_after.voucher_id)
            self.assertEqual(fp.paid_amount, 1500.0)
            self.assertEqual(v.voucher_type, "credit")
            self.assertTrue(v.voucher_no.startswith("CR-"))

        # Rejecting an already VALID transaction must NOT overwrite VALID
        self.client.post(f"/admin/payments/{tx_id}/reject")
        with self.app.app_context():
            self.assertEqual(db.session.get(PaymentTransaction, tx_id).status, "VALID")

        # Another PENDING transaction can be rejected cleanly
        self.client.get("/logout")
        self.client.post(
            "/pay/manual/submit",
            data={
                "gateway": "nagad_manual",
                "purpose": "fee",
                "student_id": str(ids["student_id"]),
                "student_uid": "20263001",
                "amount": "500",
                "manual_sender_phone": "01811223344",
                "manual_trx_id": "NGD-BAD-01",
            },
        )
        with self.app.app_context():
            tx2_id = PaymentTransaction.query.filter_by(manual_trx_id="NGD-BAD-01").first().id

        self._login("acc1")
        self.client.post(f"/admin/payments/{tx2_id}/reject")
        with self.app.app_context():
            self.assertEqual(db.session.get(PaymentTransaction, tx2_id).status, "REJECTED")

    def test_admission_payment_creates_admission_fee_voucher_without_feepayment(self):
        ids = self._seed_payment_data()

        self.client.post(
            "/pay/manual/submit",
            data={
                "gateway": "rocket_manual",
                "purpose": "admission",
                "admission_id": str(ids["adm_id"]),
                "tracking_no": "ADM-2026-0001",
                "amount": "2500",
                "manual_sender_phone": "01811223344",
                "manual_trx_id": "RKT-ADM-01",
            },
        )
        with self.app.app_context():
            tx_id = PaymentTransaction.query.filter_by(manual_trx_id="RKT-ADM-01").first().id

        self._login("acc1")
        self.client.post(f"/admin/payments/{tx_id}/approve")

        with self.app.app_context():
            tx = db.session.get(PaymentTransaction, tx_id)
            self.assertEqual(tx.status, "VALID")
            self.assertIsNone(tx.fee_payment_id)
            self.assertIsNotNone(tx.voucher_id)
            self.assertEqual(FeePayment.query.count(), 0)
            v = db.session.get(Voucher, tx.voucher_id)
            head = db.session.get(AccountHead, v.head_id)
            self.assertEqual(head.name, "Admission Fee")
            self.assertEqual(v.ref_type, "PaymentTransaction")
            self.assertEqual(v.ref_id, tx.id)
            self.assertEqual(v.amount, 2500.0)

    def test_sslcommerz_initiate_success_ipn_idempotent_and_validation_guards(self):
        ids = self._seed_payment_data()

        # 1. Initiate payment with mocked SSLCommerzClient.init_payment
        with patch(
            "app.payments.SSLCommerzClient.init_payment",
            return_value={"status": "SUCCESS", "GatewayPageURL": "https://sandbox.sslcommerz.com/gw/mock-session"},
        ) as mock_init:
            with self.client.post(
                "/pay/sslcommerz/initiate",
                data={
                    "purpose": "fee",
                    "student_id": str(ids["student_id"]),
                    "student_uid": "20263001",
                    "fee_type": "Exam Fee",
                    "amount": "1200",
                },
                follow_redirects=False,
            ) as init_resp:
                self.assertEqual(init_resp.status_code, 302)
                self.assertEqual(init_resp.headers.get("Location"), "https://sandbox.sslcommerz.com/gw/mock-session")
            mock_init.assert_called_once()

        with self.app.app_context():
            tx = PaymentTransaction.query.filter_by(gateway="sslcommerz").first()
            self.assertIsNotNone(tx)
            self.assertEqual(tx.status, "PENDING")
            tran_id = tx.tran_id
            tx_id = tx.id

        # 2. Tampered validation (amount < tx.amount, non-BDT currency, mismatched tran_id) must FAIL
        for bad_payload in (
            {"status": "VALID", "tran_id": tran_id, "amount": "900.00", "currency_type": "BDT"},
            {"status": "VALID", "tran_id": tran_id, "amount": "1200.00", "currency_type": "USD"},
            {"status": "VALID", "tran_id": "OTHER-TRAN", "amount": "1200.00", "currency_type": "BDT"},
        ):
            with patch("app.payments.SSLCommerzClient.validate_payment", return_value=bad_payload):
                with self.client.post("/pay/sslcommerz/ipn", data={"tran_id": tran_id, "val_id": "VALBAD"}) as bad_ipn:
                    self.assertEqual(bad_ipn.status_code, 400)
            with self.app.app_context():
                tx_chk = db.session.get(PaymentTransaction, tx_id)
                self.assertEqual(tx_chk.status, "FAILED")
                tx_chk.status = "PENDING"
                db.session.commit()

        # 3. Valid server-to-server validation via success callback + duplicate IPN -> idempotent (1 receipt, 1 voucher)
        valid_payload = {
            "status": "VALID",
            "tran_id": tran_id,
            "val_id": "VAL-OK-12345",
            "amount": "1200.00",
            "currency_type": "BDT",
        }
        with patch("app.payments.SSLCommerzClient.validate_payment", return_value=valid_payload):
            with self.client.post(
                "/pay/sslcommerz/success",
                data={"tran_id": tran_id, "val_id": "VAL-OK-12345"},
                follow_redirects=False,
            ) as ok_succ:
                self.assertEqual(ok_succ.status_code, 302)
                self.assertIn(f"/pay/receipt/{tx_id}", ok_succ.headers.get("Location", ""))

            with self.client.post(
                "/pay/sslcommerz/ipn",
                data={"tran_id": tran_id, "val_id": "VAL-OK-12345"},
            ) as ok_ipn:
                self.assertEqual(ok_ipn.status_code, 200)
                self.assertTrue(ok_ipn.get_json()["ok"])

        with self.app.app_context():
            tx_done = db.session.get(PaymentTransaction, tx_id)
            self.assertEqual(tx_done.status, "VALID")
            self.assertEqual(FeePayment.query.count(), 1)
            self.assertEqual(Voucher.query.count(), 1)

        # 4. Fail & Cancel callbacks transition PENDING cleanly
        with self.app.app_context():
            tx_fail = PaymentTransaction(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tran_id="FAIL-TRAN-1", student_id=ids["student_id"],
                gateway="sslcommerz", amount=500.0, status="PENDING",
            )
            tx_cancel = PaymentTransaction(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tran_id="CANCEL-TRAN-1", student_id=ids["student_id"],
                gateway="sslcommerz", amount=500.0, status="PENDING",
            )
            db.session.add_all([tx_fail, tx_cancel])
            db.session.commit()
            fail_id, cancel_id = tx_fail.id, tx_cancel.id

        self.client.post("/pay/sslcommerz/fail", data={"tran_id": "FAIL-TRAN-1"})
        self.client.post("/pay/sslcommerz/cancel", data={"tran_id": "CANCEL-TRAN-1"})
        with self.app.app_context():
            self.assertEqual(db.session.get(PaymentTransaction, fail_id).status, "FAILED")
            self.assertEqual(db.session.get(PaymentTransaction, cancel_id).status, "CANCELLED")

    def test_cross_tenant_payment_idor(self):
        ids = self._seed_payment_data()
        with self.app.app_context():
            tx = PaymentTransaction(
                tenant_id=ids["t1_id"], branch_id=ids["b1_id"],
                tran_id="T1-PAY-999", student_id=ids["student_id"],
                gateway="bkash_manual", amount=1000.0, status="PENDING",
                manual_sender_phone="01711223344", manual_trx_id="TRX999",
            )
            db.session.add(tx)

            t2 = SchoolTenant(name="Tenant Two", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            db.session.add(SystemSetting(tenant_id=t2.id, school_name="Tenant Two", setup_completed=True))
            acc2 = User(
                tenant_id=t2.id, name="Acc Two", username="acc2",
                password_hash=generate_password_hash("pass123"), role="accountant",
            )
            db.session.add(acc2)
            db.session.commit()
            tx_id = tx.id

        # Public receipt & admin actions from Tenant 2 must return 404
        self.assertEqual(
            self.client.get(f"/pay/receipt/{tx_id}?tran_id=T1-PAY-999", headers={"Host": "school2.example.com"}).status_code,
            404,
        )

        self._login("acc2", host="school2.example.com")
        self.assertEqual(
            self.client.post(f"/admin/payments/{tx_id}/approve", headers={"Host": "school2.example.com"}).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/admin/payments/{tx_id}/reject", headers={"Host": "school2.example.com"}).status_code,
            404,
        )
