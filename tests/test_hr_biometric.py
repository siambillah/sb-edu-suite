import io

from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    BiometricDevice,
    SalaryPayment,
    SchoolTenant,
    StaffAttendance,
    StaffLeave,
    StaffProfile,
    SystemSetting,
    User,
    Voucher,
)
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


class TestHRAndBiometric(BaseTestCase):
    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def _seed_hr_base(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    school_name="HR Test School",
                    school_address="Dhaka",
                    setup_completed=True,
                )
            )
            admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="HR Admin",
                username="admin1",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            teacher_user = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Kamal Teacher",
                username="teach1",
                password_hash=generate_password_hash("pass123"),
                role="teacher",
            )
            db.session.add_all([admin, teacher_user])
            db.session.flush()

            staff = StaffProfile(
                tenant_id=t1.id,
                branch_id=b1.id,
                user_id=teacher_user.id,
                staff_code="STF-001",
                name="Kamal Uddin",
                designation="Assistant Teacher",
                department="Teaching",
                phone="01711112222",
                biometric_user_id="101",
                basic_salary=20000.0,
                house_allowance=8000.0,
                medical_allowance=2000.0,
                shift_start="08:00",
                shift_end="14:00",
                late_grace_minutes=15,
                is_active=True,
            )
            device = BiometricDevice(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Main Gate ZKTeco",
                serial_number="ZK001",
                device_type="ZKTeco",
                is_active=True,
            )
            db.session.add_all([staff, device])
            db.session.commit()
            return {
                "t1_id": t1.id,
                "b1_id": b1.id,
                "staff_id": staff.id,
                "device_id": device.id,
                "teacher_user_id": teacher_user.id,
            }

    def test_adms_handshake_getrequest_and_operlog(self):
        self._seed_hr_base()

        # Unknown and missing SN -> 403
        self.assertEqual(self.client.get("/iclock/cdata").status_code, 403)
        self.assertEqual(self.client.get("/iclock/cdata?SN=UNKNOWN999").status_code, 403)

        # Active device handshake -> 200
        with self.client.get("/iclock/cdata?SN=ZK001") as resp:
            self.assertEqual(resp.status_code, 200)
            body = resp.get_data(as_text=True)
            self.assertIn("GET OPTION FROM: ZK001", body)
            self.assertIn("Realtime=1", body)

        with self.app.app_context():
            dev = BiometricDevice.query.filter_by(serial_number="ZK001").first()
            self.assertIsNotNone(dev.last_sync_at)
            dev.is_active = False
            db.session.commit()

        # Inactive device -> 403
        self.assertEqual(self.client.get("/iclock/cdata?SN=ZK001").status_code, 403)

        # getrequest & non-ATTLOG table heartbeat
        with self.app.app_context():
            BiometricDevice.query.filter_by(serial_number="ZK001").first().is_active = True
            db.session.commit()

        with self.client.get("/iclock/getrequest?SN=ZK001") as gr:
            self.assertEqual(gr.status_code, 200)
            self.assertEqual(gr.get_data(as_text=True), "OK")

        with self.client.post("/iclock/cdata?SN=ZK001&table=OPERLOG", data="OPLOG 1") as op_resp:
            self.assertEqual(op_resp.status_code, 200)
            self.assertEqual(op_resp.get_data(as_text=True), "OK: 0")

    def test_adms_attlog_tsv_json_and_out_of_order_punches(self):
        ids = self._seed_hr_base()

        # 1. Single late punch via TSV -> out_time=None, late_minutes=15, status='Late'
        tsv_late = "101\t2026-04-05 08:30:00\t0\t1\t\n"
        with self.client.post("/iclock/cdata?SN=ZK001&table=ATTLOG", data=tsv_late) as r1:
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.get_data(as_text=True), "OK: 1")

        with self.app.app_context():
            att = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-05").first()
            self.assertIsNotNone(att)
            self.assertEqual(att.in_time, "08:30:00")
            self.assertIsNone(att.out_time)
            self.assertEqual(att.late_minutes, 15)
            self.assertEqual(att.status, "Late")
            self.assertEqual(att.source, "biometric")

        # 2. Out-of-order earlier punch (08:05:00) + checkout punch (14:10:00) via JSON
        with self.client.post(
            "/iclock/cdata?SN=ZK001&table=ATTLOG",
            json={
                "logs": [
                    {"pin": "101", "timestamp": "2026-04-05 08:05:00"},
                    {"pin": "101", "timestamp": "2026-04-05 14:10:00"},
                ]
            },
        ) as r2:
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_data(as_text=True), "OK: 2")

        with self.app.app_context():
            att = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-05").first()
            self.assertEqual(att.in_time, "08:05:00")
            self.assertEqual(att.out_time, "14:10:00")
            self.assertEqual(att.late_minutes, 0)
            self.assertEqual(att.status, "Present")

    def test_adms_api_key_and_cross_tenant_device_isolation(self):
        ids = self._seed_hr_base()
        with self.app.app_context():
            t2 = SchoolTenant(name="Tenant Two", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            dev2 = BiometricDevice(
                tenant_id=t2.id,
                name="T2 Gate",
                serial_number="ZK-T2",
                api_key="secret-t2-key",
                is_active=True,
            )
            db.session.add(dev2)
            db.session.commit()

        # Missing/wrong API key -> 403
        self.assertEqual(
            self.client.post(
                "/iclock/cdata?SN=ZK-T2&table=ATTLOG",
                headers={"Host": "school2.localhost"},
                data="101\t2026-04-06 08:00:00",
            ).status_code,
            403,
        )
        # Cross-tenant host access (T1 host using T2 device SN + key) -> 403
        self.assertEqual(
            self.client.post(
                "/iclock/cdata?SN=ZK-T2&table=ATTLOG",
                headers={"X-API-Key": "secret-t2-key"},
                data="101\t2026-04-06 08:00:00",
            ).status_code,
            403,
        )
        # Valid API key on T2 host & T2 device must NOT match T1 staff PIN 101
        with self.client.post(
            "/iclock/cdata?SN=ZK-T2&table=ATTLOG",
            headers={"Host": "school2.localhost", "X-API-Key": "secret-t2-key"},
            data="101\t2026-04-06 08:00:00",
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_data(as_text=True), "OK: 0")

        with self.app.app_context():
            self.assertIsNone(
                StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-06").first()
            )

    def test_offline_dat_and_csv_biometric_import(self):
        ids = self._seed_hr_base()
        self._login("admin1")

        dat_bytes = b"101\t2026-04-07 08:10:00\t0\t1\n101\t2026-04-07 14:05:00\t1\t1\n"
        with self.client.post(
            "/hr/biometric/import",
            data={"log_file": (io.BytesIO(dat_bytes), "attlog.dat")},
            content_type="multipart/form-data",
            follow_redirects=False,
        ) as r_dat:
            self.assertEqual(r_dat.status_code, 302)

        csv_bytes = b"pin,timestamp\n101,2026-04-08 08:45:00\n"
        with self.client.post(
            "/hr/biometric/import",
            data={"log_file": (io.BytesIO(csv_bytes), "logs.csv")},
            content_type="multipart/form-data",
            follow_redirects=False,
        ) as r_csv:
            self.assertEqual(r_csv.status_code, 302)

        with self.app.app_context():
            att_7 = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-07").first()
            att_8 = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-08").first()
            self.assertIsNotNone(att_7)
            self.assertEqual(att_7.status, "Present")
            self.assertEqual(att_7.in_time, "08:10:00")
            self.assertEqual(att_7.out_time, "14:05:00")

            self.assertIsNotNone(att_8)
            self.assertEqual(att_8.status, "Late")
            self.assertEqual(att_8.late_minutes, 30)

    def test_staff_crud_and_qr_self_checkin_checkout(self):
        ids = self._seed_hr_base()
        self._login("admin1")

        # Create staff without explicit staff_code -> auto-generates STF-002
        with self.client.post(
            "/hr/staff",
            data={
                "action": "create",
                "name": "Farhana Yasmin",
                "designation": "Lecturer",
                "department": "Teaching",
                "biometric_user_id": "102",
                "basic_salary": "18000",
            },
            follow_redirects=False,
        ) as create_resp:
            self.assertEqual(create_resp.status_code, 302)

        with self.app.app_context():
            st2 = StaffProfile.query.filter_by(name="Farhana Yasmin").first()
            self.assertIsNotNone(st2)
            self.assertEqual(st2.staff_code, "STF-002")

        # Teacher QR self check-in and check-out
        self.client.get("/logout")
        self._login("teach1")

        with self.client.post(
            "/hr/qr-checkin?format=json",
            json={"latitude": "23.8103", "longitude": "90.4125"},
        ) as chk_in:
            self.assertEqual(chk_in.status_code, 200)
            p1 = chk_in.get_json()
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["action"], "checkin")
            self.assertIsNotNone(p1["in_time"])
            self.assertIsNone(p1["out_time"])

        with self.client.post(
            "/hr/qr-checkin?format=json",
            json={"latitude": "23.8103", "longitude": "90.4125"},
        ) as chk_out:
            self.assertEqual(chk_out.status_code, 200)
            p2 = chk_out.get_json()
            self.assertTrue(p2["ok"])
            self.assertEqual(p2["action"], "checkout")
            self.assertIsNotNone(p2["out_time"])

    def test_leave_apply_approve_creates_attendance_and_payroll_idempotent(self):
        ids = self._seed_hr_base()

        # Teacher applies for 2-day leave
        self._login("teach1")
        self.client.post(
            "/hr/leaves",
            data={
                "leave_type": "Sick",
                "start_date": "2026-04-10",
                "end_date": "2026-04-11",
                "reason": "Fever",
            },
        )
        with self.app.app_context():
            leave = StaffLeave.query.filter_by(staff_id=ids["staff_id"]).first()
            self.assertIsNotNone(leave)
            self.assertEqual(leave.total_days, 2)
            self.assertEqual(leave.status, "Pending")
            leave_id = leave.id

        # Admin approves leave -> auto-creates 2 StaffAttendance(status='Leave') rows
        self.client.get("/logout")
        self._login("admin1")
        self.client.post(f"/hr/leaves/{leave_id}/approve")

        with self.app.app_context():
            self.assertEqual(db.session.get(StaffLeave, leave_id).status, "Approved")
            att10 = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-10").first()
            att11 = StaffAttendance.query.filter_by(staff_id=ids["staff_id"], date="2026-04-11").first()
            self.assertIsNotNone(att10)
            self.assertIsNotNone(att11)
            self.assertEqual(att10.status, "Leave")
            self.assertEqual(att11.status, "Leave")

            # Add 1 Absent day in 2026-04 (30 days): gross = 30,000 -> deduction = 1,000 -> net = 29,000
            db.session.add(
                StaffAttendance(
                    tenant_id=ids["t1_id"],
                    branch_id=ids["b1_id"],
                    staff_id=ids["staff_id"],
                    date="2026-04-15",
                    status="Absent",
                    source="manual",
                )
            )
            db.session.commit()

        # Generate payroll twice -> idempotent, creates 1 SalaryPayment + 1 Debit Voucher
        for _ in range(2):
            with self.client.post(
                "/hr/payroll",
                data={
                    "action": "pay_one",
                    "staff_id": str(ids["staff_id"]),
                    "salary_month": "2026-04",
                    "payment_method": "Cash",
                    "payment_date": "2026-04-30",
                },
                follow_redirects=False,
            ) as pay_resp:
                self.assertEqual(pay_resp.status_code, 302)

        with self.app.app_context():
            payments = SalaryPayment.query.filter_by(staff_id=ids["staff_id"], salary_month="2026-04").all()
            self.assertEqual(len(payments), 1)
            sp = payments[0]
            self.assertEqual(sp.leave_days, 2)
            self.assertEqual(sp.absent_days, 1)
            self.assertEqual(sp.deductions, 1000.0)
            self.assertEqual(sp.net_paid, 29000.0)
            self.assertIsNotNone(sp.voucher_id)

            vouchers = Voucher.query.filter_by(ref_type="SalaryPayment", ref_id=sp.id).all()
            self.assertEqual(len(vouchers), 1)
            self.assertEqual(vouchers[0].voucher_type, "debit")
            self.assertEqual(vouchers[0].amount, 29000.0)
            sp_id = sp.id

        # Payslip renders 200 for Tenant 1 admin, 404 for Tenant 2 admin
        with self.client.get(f"/hr/payslip/{sp_id}") as slip_resp:
            self.assertEqual(slip_resp.status_code, 200)
            self.assertIn("Kamal Uddin", slip_resp.get_data(as_text=True))

        with self.app.app_context():
            t2 = SchoolTenant(name="Tenant Two", slug="school2", status="active")
            db.session.add(t2)
            db.session.flush()
            db.session.add(SystemSetting(tenant_id=t2.id, school_name="Tenant Two", setup_completed=True))
            admin2 = User(
                tenant_id=t2.id,
                name="Admin Two",
                username="admin2",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            db.session.add(admin2)
            db.session.commit()

        self.client.get("/logout")
        self._login("admin2", host="school2.example.com")
        with self.client.get(f"/hr/payslip/{sp_id}", headers={"Host": "school2.example.com"}) as idor_resp:
            self.assertEqual(idor_resp.status_code, 404)
