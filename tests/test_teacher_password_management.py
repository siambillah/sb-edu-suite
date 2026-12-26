from datetime import datetime, timedelta
import hashlib
import re
import unittest
from unittest.mock import MagicMock, patch

from werkzeug.security import check_password_hash, generate_password_hash

from app import db
from app.models import (
    AuditLog,
    Branch,
    PasswordResetRequest,
    PasswordResetToken,
    SchoolTenant,
    StaffProfile,
    SystemSetting,
    User,
)
from tests.base import BaseTestCase


class TestTeacherPasswordManagement(BaseTestCase):
    def _seed_users(self):
        with self.app.app_context():
            t = SchoolTenant.query.first()
            tid = t.id if t else None
            b = Branch.query.filter_by(tenant_id=tid).first() if tid else Branch.query.first()
            bid = b.id if b else None

            admin = User(
                tenant_id=tid,
                branch_id=bid,
                name="School Admin",
                username="admin",
                password_hash=generate_password_hash("AdminPass123"),
                role="admin",
            )
            teacher = User(
                tenant_id=tid,
                branch_id=bid,
                name="Md. Hasan",
                username="hasan_math",
                email="hasan@madrasa.edu.bd",
                password_hash=generate_password_hash("OldPass123"),
                role="teacher",
            )
            db.session.add_all([admin, teacher])
            db.session.flush()

            staff = StaffProfile(
                tenant_id=tid,
                branch_id=bid,
                user_id=teacher.id,
                staff_code="STF-001",
                name="Md. Hasan",
                email="hasan@madrasa.edu.bd",
                designation="Senior Teacher",
                department="Teaching",
                is_active=True,
            )
            db.session.add(staff)

            s = SystemSetting.query.filter_by(tenant_id=tid).first()
            if s:
                s.setup_completed = True
            db.session.commit()
            return admin.id, teacher.id, staff.id, tid, bid

    def _login(self, client, username, password):
        resp = client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    # ---------------------------------------------------------
    # WAY 1: Teacher Self-Service Password Change & Email Sync
    # ---------------------------------------------------------
    def test_way1_teacher_self_change_password_email_sync_and_stale_session_invalidation(self):
        _, teacher_id, staff_id, _, _ = self._seed_users()

        # Simulate two separate browser sessions for the same teacher
        client_a = self.app.test_client()
        client_b = self.app.test_client()
        self._login(client_a, "hasan_math", "OldPass123")
        self._login(client_b, "hasan_math", "OldPass123")

        # Confirm both sessions can access /account/password
        self.assertEqual(client_a.get("/account/password").status_code, 200)
        self.assertEqual(client_b.get("/account/password").status_code, 200)

        # Wrong current password rejected
        client_a.post(
            "/portal/teacher/change-password",
            data={
                "current_password": "WrongPassword9",
                "new_password": "NewStrong99",
                "confirm_password": "NewStrong99",
                "redirect_to": "account",
            },
        )
        with self.app.app_context():
            u = User.query.get(teacher_id)
            self.assertTrue(check_password_hash(u.password_hash, "OldPass123"))

        # Weak password (no digit) rejected
        client_a.post(
            "/portal/teacher/change-password",
            data={
                "current_password": "OldPass123",
                "new_password": "onlyletters",
                "confirm_password": "onlyletters",
                "redirect_to": "account",
            },
        )
        with self.app.app_context():
            u = User.query.get(teacher_id)
            self.assertTrue(check_password_hash(u.password_hash, "OldPass123"))

        # Valid password change succeeds on client_a
        resp = client_a.post(
            "/portal/teacher/change-password",
            data={
                "current_password": "OldPass123",
                "new_password": "NewStrong99",
                "confirm_password": "NewStrong99",
                "redirect_to": "account",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            u = User.query.get(teacher_id)
            self.assertTrue(check_password_hash(u.password_hash, "NewStrong99"))
            self.assertIsNotNone(u.password_changed_at)

        # Client A stays logged in (its _pw_fp was updated)
        self.assertEqual(client_a.get("/account/password").status_code, 200)
        # Client B's stale session is invalidated and redirected to /login!
        stale_resp = client_b.get("/account/password", follow_redirects=False)
        self.assertEqual(stale_resp.status_code, 302)
        self.assertIn("/login", stale_resp.location)

        # Update email from profile -> syncs bidirectionally to StaffProfile
        client_a.post(
            "/portal/teacher/update-email",
            data={"email": "hasan.new@madrasa.edu.bd", "redirect_to": "account"},
        )
        with self.app.app_context():
            self.assertEqual(User.query.get(teacher_id).email, "hasan.new@madrasa.edu.bd")
            self.assertEqual(StaffProfile.query.get(staff_id).email, "hasan.new@madrasa.edu.bd")

    # ---------------------------------------------------------
    # WAY 2: Teacher Reset Request -> Admin Approval + Direct Reset
    # ---------------------------------------------------------
    def test_way2_request_dedup_admin_approve_reject_and_privilege_guard(self):
        admin_id, teacher_id, staff_id, tid, bid = self._seed_users()

        # Teacher submits reset request twice -> deduplicated into 1 pending request
        t_client = self.app.test_client()
        self._login(t_client, "hasan_math", "OldPass123")
        t_client.post("/portal/teacher/password-reset-request", data={"reason": "Lost password"})
        t_client.post("/portal/teacher/password-reset-request", data={"reason": "Urgent reset"})

        with self.app.app_context():
            reqs = PasswordResetRequest.query.filter_by(user_id=teacher_id, status="pending").all()
            self.assertEqual(len(reqs), 1)
            self.assertEqual(reqs[0].reason, "Urgent reset")
            req_id = reqs[0].id

        # Admin views queue and approves with auto-generated strong password
        a_client = self.app.test_client()
        self._login(a_client, "admin", "AdminPass123")

        q_resp = a_client.get("/admin/password-reset-requests")
        self.assertEqual(q_resp.status_code, 200)
        self.assertIn("hasan_math", q_resp.get_data(as_text=True))

        app_resp = a_client.post(
            f"/admin/password-reset-requests/{req_id}/approve",
            data={"mode": "auto", "admin_note": "Verified on phone"},
            follow_redirects=True,
        )
        self.assertEqual(app_resp.status_code, 200)
        html = app_resp.get_data(as_text=True)
        m = re.search(r'id="oneTimeResetPwCode"[^>]*>([^<]+)</code>', html)
        self.assertIsNotNone(m, "One-time generated password banner should appear once")
        generated_pw = m.group(1).strip()
        self.assertGreaterEqual(len(generated_pw), 8)

        # Reloading queue must NOT show the one-time password again
        q_resp2 = a_client.get("/admin/password-reset-requests")
        self.assertNotIn(generated_pw, q_resp2.get_data(as_text=True))

        # AuditLog must NEVER contain plaintext generated password
        with self.app.app_context():
            logs = AuditLog.query.all()
            for lg in logs:
                self.assertNotIn(generated_pw, lg.details or "")
            u = User.query.get(teacher_id)
            self.assertTrue(check_password_hash(u.password_hash, generated_pw))
            r_row = PasswordResetRequest.query.get(req_id)
            self.assertEqual(r_row.status, "approved")

        # Direct admin reset from /teacher/<id>/reset-password (custom mode)
        a_client.post(
            f"/teacher/{teacher_id}/reset-password",
            data={"mode": "custom", "new_password": "DirectReset88"},
            follow_redirects=True,
        )
        with self.app.app_context():
            self.assertTrue(check_password_hash(User.query.get(teacher_id).password_hash, "DirectReset88"))

        # Direct admin reset from /hr/staff/<id>/reset-password
        a_client.post(
            f"/hr/staff/{staff_id}/reset-password",
            data={"mode": "custom", "new_password": "HrReset777"},
            follow_redirects=True,
        )
        with self.app.app_context():
            self.assertTrue(check_password_hash(User.query.get(teacher_id).password_hash, "HrReset777"))

        # Privilege escalation guard: regular admin CANNOT reset another admin or superadmin
        with self.app.app_context():
            sa = User(
                tenant_id=None,
                name="Super Admin",
                username="superadmin",
                password_hash=generate_password_hash("SuperPass99"),
                role="superadmin",
            )
            admin2 = User(
                tenant_id=tid,
                branch_id=bid,
                name="Second Admin",
                username="admin2",
                password_hash=generate_password_hash("AdminTwo99"),
                role="admin",
            )
            db.session.add_all([sa, admin2])
            db.session.commit()
            admin2_id = admin2.id

        r_esc = a_client.post(f"/teacher/{admin2_id}/reset-password", data={"mode": "auto"})
        self.assertEqual(r_esc.status_code, 403)

        # Reject flow
        with self.app.app_context():
            req2 = PasswordResetRequest(
                tenant_id=tid,
                branch_id=bid,
                user_id=teacher_id,
                requested_identifier="hasan_math",
                source="portal",
                status="pending",
            )
            db.session.add(req2)
            db.session.commit()
            req2_id = req2.id

        a_client.post(
            f"/admin/password-reset-requests/{req2_id}/reject",
            data={"admin_note": "Not verified"},
        )
        with self.app.app_context():
            self.assertEqual(PasswordResetRequest.query.get(req2_id).status, "rejected")

    # ---------------------------------------------------------
    # WAY 3: SMTP Email Auto-Reset + Automatic Fallback
    # ---------------------------------------------------------
    def test_way3_smtp_settings_auto_email_reset_token_lifecycle_and_fallback(self):
        _, teacher_id, _, _, _ = self._seed_users()

        # 1. When SMTP is disabled -> /forgot-password auto-falls back to Admin Approval Request!
        pub = self.app.test_client()
        resp = pub.post(
            "/forgot-password",
            data={"identifier": "hasan_math", "request_mode": "auto"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            fb = PasswordResetRequest.query.filter_by(user_id=teacher_id, status="pending").first()
            self.assertIsNotNone(fb)
            self.assertEqual(fb.source, "forgot_fallback")

        # 2. Admin configures SMTP in /settings (with SuperAdmin integrations delegation enabled)
        with self.app.app_context():
            st = SystemSetting.query.first()
            if not st:
                t = SchoolTenant.query.first()
                st = SystemSetting(
                    tenant_id=t.id if t else 1,
                    school_name="Test Madrasa",
                    setup_completed=True,
                    allow_admin_integrations=True,
                )
                db.session.add(st)
            else:
                st.allow_admin_integrations = True
            db.session.commit()
        a_client = self.app.test_client()
        self._login(a_client, "admin", "AdminPass123")
        a_client.post(
            "/settings",
            data={
                "school_name": "Test Madrasa",
                "smtp_section_present": "1",
                "smtp_enabled": "on",
                "smtp_host": "smtp.example.com",
                "smtp_port": "587",
                "smtp_security": "tls",
                "smtp_username": "noreply@madrasa.edu.bd",
                "smtp_password": "SuperSecretSmtpPassword!",
                "smtp_from_email": "noreply@madrasa.edu.bd",
                "smtp_from_name": "Test Madrasa",
            },
            follow_redirects=True,
        )
        # Re-submit settings with blank smtp_password -> existing secret must be preserved
        a_client.post(
            "/settings",
            data={
                "school_name": "Test Madrasa",
                "smtp_section_present": "1",
                "smtp_enabled": "on",
                "smtp_host": "smtp.example.com",
                "smtp_port": "587",
                "smtp_security": "tls",
                "smtp_username": "noreply@madrasa.edu.bd",
                "smtp_password": "",
                "smtp_from_email": "noreply@madrasa.edu.bd",
            },
            follow_redirects=True,
        )
        settings_html = a_client.get("/settings").get_data(as_text=True)
        self.assertNotIn("SuperSecretSmtpPassword!", settings_html)
        with self.app.app_context():
            self.assertEqual(SystemSetting.query.first().smtp_password, "SuperSecretSmtpPassword!")

        # 3. Mock smtplib.SMTP -> /forgot-password sends 30-min token email
        sent_messages = []

        class _FakeSMTP:
            def __init__(self, host, port, timeout=10):
                self.host = host
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                sent_messages.append(msg)

        with patch("app.services.email_service.smtplib.SMTP", _FakeSMTP):
            # Test SMTP test button too
            t_resp = a_client.post(
                "/settings/smtp-test",
                data={"test_email": "admin@madrasa.edu.bd"},
                follow_redirects=True,
            )
            self.assertEqual(t_resp.status_code, 200)
            self.assertEqual(len(sent_messages), 1)

            # Now trigger teacher /forgot-password via email!
            f_resp = pub.post(
                "/forgot-password",
                data={"identifier": "hasan@madrasa.edu.bd", "request_mode": "auto"},
                follow_redirects=True,
            )
            self.assertEqual(f_resp.status_code, 200)

        self.assertEqual(len(sent_messages), 2)
        reset_msg = sent_messages[1]
        self.assertEqual(reset_msg["To"], "hasan@madrasa.edu.bd")
        plain_body = reset_msg.get_body(preferencelist=("plain",)).get_content()
        m_tok = re.search(r"/reset-password/([A-Za-z0-9_\-]+)", plain_body)
        self.assertIsNotNone(m_tok, f"Reset URL missing from email body: {plain_body}")
        raw_token = m_tok.group(1)

        # Verify ONLY SHA-256 hash is stored in DB (never raw token)
        with self.app.app_context():
            tok_row = PasswordResetToken.query.filter_by(user_id=teacher_id).order_by(PasswordResetToken.id.desc()).first()
            self.assertIsNotNone(tok_row)
            self.assertNotEqual(tok_row.token_hash, raw_token)
            self.assertEqual(tok_row.token_hash, hashlib.sha256(raw_token.encode("utf-8")).hexdigest())

        # GET /reset-password/<token> must return Referrer-Policy: no-referrer & Cache-Control: no-store
        g_resp = pub.get(f"/reset-password/{raw_token}")
        self.assertEqual(g_resp.status_code, 200)
        self.assertEqual(g_resp.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", g_resp.headers.get("Cache-Control", ""))

        # Complete reset via POST
        p_resp = pub.post(
            f"/reset-password/{raw_token}",
            data={"new_password": "EmailReset2026", "confirm_password": "EmailReset2026"},
            follow_redirects=False,
        )
        self.assertEqual(p_resp.status_code, 302)
        self.assertIn("/login", p_resp.location)

        with self.app.app_context():
            u = User.query.get(teacher_id)
            self.assertTrue(check_password_hash(u.password_hash, "EmailReset2026"))
            # Earlier pending fallback request should be auto-closed as completed
            self.assertEqual(
                PasswordResetRequest.query.filter_by(user_id=teacher_id, status="pending").count(),
                0,
            )

        # Single-use: reusing the same token must show invalid/expired state
        reuse_resp = pub.get(f"/reset-password/{raw_token}")
        self.assertEqual(reuse_resp.status_code, 200)
        self.assertNotIn('name="new_password"', reuse_resp.get_data(as_text=True))

        # 4. SMTP exception -> auto-falls back to creating a pending Admin Approval request!
        with patch("app.services.email_service.smtplib.SMTP", side_effect=OSError("SMTP down")):
            pub.post(
                "/forgot-password",
                data={"identifier": "hasan_math", "request_mode": "auto"},
            )
        with self.app.app_context():
            fb2 = PasswordResetRequest.query.filter_by(user_id=teacher_id, status="pending").first()
            self.assertIsNotNone(fb2)
            self.assertEqual(fb2.source, "forgot_fallback")

        # 5. Delete teacher cleans up PasswordResetToken and PasswordResetRequest FKs safely
        del_resp = a_client.post(f"/teacher/delete/{teacher_id}", follow_redirects=True)
        self.assertEqual(del_resp.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(User.query.get(teacher_id))
            self.assertEqual(PasswordResetRequest.query.filter_by(user_id=teacher_id).count(), 0)
            self.assertEqual(PasswordResetToken.query.filter_by(user_id=teacher_id).count(), 0)


if __name__ == "__main__":
    unittest.main()
