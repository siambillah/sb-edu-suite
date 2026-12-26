import io
import os
import zipfile
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    Branch,
    ClassFeeStructure,
    ClassLevel,
    Exam,
    FeePayment,
    Mark,
    PaymentTransaction,
    SchoolTenant,
    Section,
    Student,
    Subject,
    SystemSetting,
    User,
    calculate_student_due_summary,
    get_student_attendance_summary,
)
from app.services.backup_service import create_backup_zip_bytes, restore_backup_zip
from app.services.demo_service import factory_reset_database
from app.services.excel_handler import generate_xlsx_bytes, read_xlsx_sheets
from app.services.id_card_exporter import build_id_cards_png_zip
from app.services.qr_generator import _build_matrix
from app.services.share_service import amount_to_words
from app.services.tenant_service import ensure_default_tenant_and_branch
from app.website import build_public_site_home_context
from tests.base import BaseTestCase


class TestSecurityAndDebugFixes(BaseTestCase):
    def _seed_basic(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            setting = SystemSetting(
                tenant_id=t1.id,
                branch_id=b1.id,
                school_name="Debug Fix Academy",
                school_address="Dhaka",
                active_session="2026",
                sslc_store_id="demo_store",
                sslc_store_pass="demo_pass",
                sslc_is_sandbox=True,
                setup_completed=True,
            )
            admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Admin User",
                username="admin_dbg",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            parent = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Parent User",
                username="parent_dbg",
                password_hash=generate_password_hash("pass123"),
                role="parent",
            )
            cls1 = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="One", class_code="10")
            cls2 = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name="Two", class_code="20")
            db.session.add_all([setting, admin, parent, cls1, cls2])
            db.session.flush()
            sec1 = Section(class_id=cls1.id, name="A")
            sub1 = Subject(
                class_id=cls1.id,
                name="Bangla",
                full_marks=100,
                has_monthly_exam=True,
                monthly_full_marks=30,
            )
            exam1 = Exam(tenant_id=t1.id, branch_id=b1.id, name="1st Term", year="2026")
            db.session.add_all([sec1, sub1, exam1])
            db.session.flush()
            st1 = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid="20261001",
                session_year="2026",
                name_en="Ayman Rahman",
                roll_number="01",
                class_id=cls1.id,
                section_id=sec1.id,
                address="House 12\nRoad 4\nMirpur, Dhaka",
            )
            db.session.add(st1)
            db.session.commit()
            return {
                "t1_id": t1.id,
                "b1_id": b1.id,
                "cls1_id": cls1.id,
                "cls2_id": cls2.id,
                "sec1_id": sec1.id,
                "sub1_id": sub1.id,
                "exam1_id": exam1.id,
                "st1_id": st1.id,
            }

    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def test_sslcommerz_csrf_exempt_and_manual_tx_protected(self):
        ids = self._seed_basic()
        with self.app.app_context():
            ssl_tx = PaymentTransaction(
                tenant_id=ids["t1_id"],
                branch_id=ids["b1_id"],
                tran_id="SSL-CSRF-001",
                student_id=ids["st1_id"],
                gateway="sslcommerz",
                purpose="fee",
                amount=1000.0,
                status="PENDING",
            )
            manual_tx = PaymentTransaction(
                tenant_id=ids["t1_id"],
                branch_id=ids["b1_id"],
                tran_id="MAN-PROTECT-001",
                student_id=ids["st1_id"],
                gateway="bkash_manual",
                purpose="fee",
                amount=1000.0,
                status="PENDING",
                manual_trx_id="BKASH-SAFE-1",
            )
            db.session.add_all([ssl_tx, manual_tx])
            db.session.commit()
            manual_id = manual_tx.id

        # Enable live CSRF enforcement (TESTING=False)
        self.app.config["TESTING"] = False
        try:
            # 1. SSLCommerz IPN POST without CSRF token must NOT fail with 403
            valid_resp = {
                "status": "VALID",
                "tran_id": "SSL-CSRF-001",
                "val_id": "VAL-999",
                "amount": "1000.00",
                "currency_type": "BDT",
            }
            with patch("app.payments.SSLCommerzClient.validate_payment", return_value=valid_resp):
                resp = self.client.post(
                    "/pay/sslcommerz/ipn",
                    data={"tran_id": "SSL-CSRF-001", "val_id": "VAL-999"},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.get_json()["ok"])

            # 2. SSLCommerz cancel/fail endpoints must NOT mutate manual bKash transactions
            self.client.post("/pay/sslcommerz/cancel", data={"tran_id": "MAN-PROTECT-001"})
            self.client.post("/pay/sslcommerz/fail", data={"tran_id": "MAN-PROTECT-001"})
            with self.app.app_context():
                self.assertEqual(db.session.get(PaymentTransaction, manual_id).status, "PENDING")
        finally:
            self.app.config["TESTING"] = True

    def test_factory_reset_with_class_fee_structure(self):
        ids = self._seed_basic()
        with self.app.app_context():
            db.session.add(
                ClassFeeStructure(
                    tenant_id=ids["t1_id"],
                    branch_id=ids["b1_id"],
                    class_id=ids["cls1_id"],
                    session_year="2026",
                    monthly_fee=1200.0,
                )
            )
            db.session.commit()
            # Previously raised IntegrityError on ClassLevel delete
            factory_reset_database(db, create_skeleton=True, launch_wizard=False, session_year="2026")
            self.assertEqual(ClassFeeStructure.query.count(), 0)
            self.assertGreater(ClassLevel.query.count(), 0)

    def test_subject_effective_marks_clamped_and_due_payment_deduction(self):
        ids = self._seed_basic()
        with self.app.app_context():
            sub_bad = Subject(
                class_id=ids["cls1_id"],
                name="Art",
                full_marks=50,
                has_monthly_exam=True,
                monthly_full_marks=60,
            )
            self.assertEqual(sub_bad.effective_monthly_marks, 49)
            self.assertEqual(sub_bad.effective_semester_marks, 1)
            self.assertEqual(sub_bad.effective_monthly_marks + sub_bad.effective_semester_marks, 50)

            # Zero-day attendance summary includes effective_present
            att = get_student_attendance_summary(ids["st1_id"], session_year="2026")
            self.assertIn("effective_present", att)
            self.assertEqual(att["effective_present"], 0)

            # Partial tuition payment + subsequent Due Payment reduces partial_due
            db.session.add(
                ClassFeeStructure(
                    tenant_id=ids["t1_id"],
                    branch_id=ids["b1_id"],
                    class_id=ids["cls1_id"],
                    session_year="2026",
                    monthly_fee=1000.0,
                )
            )
            db.session.add(
                FeePayment(
                    tenant_id=ids["t1_id"],
                    branch_id=ids["b1_id"],
                    receipt_no="RCP-2026-9001",
                    student_id=ids["st1_id"],
                    session_year="2026",
                    fee_type="Monthly Tuition",
                    month_name="January",
                    amount=1000.0,
                    discount=0.0,
                    paid_amount=600.0,
                    payment_method="Cash",
                    payment_date="2026-01-10",
                )
            )
            db.session.commit()
            st_obj = db.session.get(Student, ids["st1_id"])
            before = calculate_student_due_summary(st_obj)
            self.assertEqual(before["partial_due"], 400.0)

            db.session.add(
                FeePayment(
                    tenant_id=ids["t1_id"],
                    branch_id=ids["b1_id"],
                    receipt_no="RCP-2026-9002",
                    student_id=ids["st1_id"],
                    session_year="2026",
                    fee_type="Due Payment",
                    month_name="January",
                    amount=400.0,
                    discount=0.0,
                    paid_amount=400.0,
                    payment_method="Cash",
                    payment_date="2026-01-20",
                )
            )
            db.session.commit()
            after = calculate_student_due_summary(st_obj)
            self.assertEqual(after["partial_due"], 0.0)

    def test_questions_routes_require_staff_role(self):
        self._seed_basic()
        self._login("parent_dbg")
        resp = self.client.get("/questions/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/portal/guardian", resp.headers.get("Location", ""))

    def test_id_card_exporter_multiline_address_and_qr_format_bits(self):
        ids = self._seed_basic()
        with self.app.app_context():
            st = db.session.get(Student, ids["st1_id"])
            setting = SystemSetting.query.first()
            zip_buf = build_id_cards_png_zip(
                [st],
                setting,
                {
                    "orientation": "portrait",
                    "side_mode": "both",
                    "show_address": True,
                    "show_qr": True,
                },
                lambda s: f"https://example.com/verify/{s.student_uid}",
            )
            with zipfile.ZipFile(zip_buf, "r") as zf:
                self.assertGreaterEqual(len(zf.namelist()), 2)

        # Verify ISO/IEC 18004 bottom-left secondary format strip matches primary strip
        mat = _build_matrix("https://example.com/verify/20261001")
        n = len(mat)
        primary_low = [mat[8][0], mat[8][1], mat[8][2], mat[8][3], mat[8][4], mat[8][5], mat[8][7]]
        secondary_low = [mat[n - 1 - i][8] for i in range(7)]
        self.assertEqual(primary_low, secondary_low)

        # Large & non-finite amounts in amount_to_words
        self.assertEqual(amount_to_words(float("nan")), "Zero Taka Only")
        self.assertIn("Crore", amount_to_words(12345000000))

    def test_excel_handler_edge_cases(self):
        # 1. Quotes in sheet title must produce valid XML readable back
        xlsx_buf = generate_xlsx_bytes('Class "One" \'A\'', [["Roll", "Name"], ["01", "Ayman"]])
        sheets = read_xlsx_sheets(xlsx_buf)
        self.assertEqual(len(sheets), 1)
        self.assertEqual(sheets[0][1][2]["B"], "Ayman")

        # 2. Leading slash in rel target (/xl/worksheets/sheet1.xml) and empty <v/> cells
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                'Target="/xl/worksheets/sheet1.xml"/></Relationships>',
            )
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>Hello</t></si></sst>',
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v/></c></row>'
                '</sheetData></worksheet>',
            )
        buf.seek(0)
        parsed = read_xlsx_sheets(buf)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][1][1]["A"], "Hello")
        self.assertEqual(parsed[0][1][1]["B"], "")

    def test_backup_restore_preserves_subdirectories_and_rejects_corrupt_db(self):
        self._seed_basic()
        with self.app.app_context():
            from app.paths import get_uploads_dir

            staff_dir = os.path.join(get_uploads_dir(), "staff")
            os.makedirs(staff_dir, exist_ok=True)
            staff_file = os.path.join(staff_dir, "staff_test.jpg")
            with open(staff_file, "wb") as f:
                f.write(b"FAKEJPEGDATA")

            b_zip = create_backup_zip_bytes(self.app)
            os.remove(staff_file)
            self.assertFalse(os.path.exists(staff_file))

            ok, msg = restore_backup_zip(self.app, db, io.BytesIO(b_zip.getvalue()))
            self.assertTrue(ok, msg)
            self.assertTrue(os.path.exists(staff_file))

            # Corrupted SQLite bytes must be rejected before overwriting live DB
            bad_zip = io.BytesIO()
            with zipfile.ZipFile(bad_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("school_data.db", b"SQLite format 3\x00CORRUPTED_GARBAGE_BYTES")
            bad_zip.seek(0)
            ok_bad, _ = restore_backup_zip(self.app, db, bad_zip)
            self.assertFalse(ok_bad)
            self.assertGreater(Student.query.count(), 0)

    def test_promote_students_explicit_target_and_public_top_performers(self):
        ids = self._seed_basic()
        with self.app.app_context():
            # Add a 2025 student and a mark for Top Performers check
            st_2025 = Student(
                tenant_id=ids["t1_id"],
                branch_id=ids["b1_id"],
                student_uid="20251005",
                session_year="2025",
                name_en="Promo Candidate",
                roll_number="05",
                class_id=ids["cls1_id"],
            )
            db.session.add(st_2025)
            db.session.add(
                Mark(
                    student_id=ids["st1_id"],
                    subject_id=ids["sub1_id"],
                    exam_id=ids["exam1_id"],
                    monthly_mark=28.0,
                    semester_mark=65.0,
                    is_absent=False,
                )
            )
            db.session.commit()

        self._login("admin_dbg")
        # GET /students/promote renders summary cleanly
        r_get = self.client.get("/students/promote")
        self.assertEqual(r_get.status_code, 200)

        # POST promote with explicit to_class_id and roll_mode=keep
        r_post = self.client.post(
            "/students/promote",
            data={
                "from_session": "2025",
                "to_session": "2026",
                "from_class_id": str(ids["cls1_id"]),
                "to_class_id": str(ids["cls2_id"]),
                "roll_mode": "keep",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_post.status_code, 302)
        with self.app.app_context():
            promoted = Student.query.filter_by(
                name_en="Promo Candidate", session_year="2026", class_id=ids["cls2_id"]
            ).first()
            self.assertIsNotNone(promoted)
            self.assertEqual(promoted.roll_number, "05")

        # Settings route loads without NameError on recent_backups
        r_set = self.client.get("/settings")
        self.assertEqual(r_set.status_code, 200)

        # Public home Top Performers populates accurately from Mark.monthly_mark + semester_mark
        with self.app.test_request_context("/"):
            ctx = build_public_site_home_context()
            self.assertGreaterEqual(len(ctx["top_performers"]), 1)
            self.assertEqual(ctx["top_performers"][0]["name"], "Ayman Rahman")
            self.assertEqual(ctx["top_performers"][0]["roll"], "01")
            self.assertEqual(ctx["top_performers"][0]["total_marks"], 93.0)
