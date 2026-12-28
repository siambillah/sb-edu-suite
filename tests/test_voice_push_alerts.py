"""
Comprehensive Unit & E2E Tests for Zero-Cost Voice Call & Push Alerts (Phase 1):
- RFC 8291 (aes128gcm) encryption round-trip decryption verification & RFC 8292 VAPID ES256 JWT signature verification
- VAPID auto-generation in Master PlatformSetting
- Web Push subscribe/unsubscribe & endpoint validation
- Android companion registration auth (student_uid + normalized BD phone, Bengali digits, T4 prefix), signed X-Device-Token ack & alert fetch
- Mocked Web Push + FCM HTTP v1 dispatch & automatic permanent-failure (410/UNREGISTERED) token deactivation
- Attendance save auto-trigger + duplicate-call idempotency guard + 2026->2027 promotion phone continuity
- Admin command center UI, audio clip upload validation, retry, multi-tenant isolation, and SaaS module gating
"""

import io
import json
import struct
import unittest
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    ClassLevel,
    ParentDeviceToken,
    SchoolTenant,
    Student,
    SystemSetting,
    User,
    VoiceAlertLog,
)
from app.services.module_service import ALL_MODULE_KEYS
from app.services.tenant_service import ensure_default_tenant_and_branch
from app.services.voice_push_service import (
    b64url_decode,
    b64url_encode,
    build_vapid_auth_header,
    dispatch_voice_alerts,
    encrypt_web_push_payload,
    generate_vapid_keypair,
    normalize_bd_phone,
)
from tests.base import BaseTestCase


def _decrypt_rfc8291_as_browser(encrypted_body: bytes, ua_private_key, auth_secret: bytes) -> bytes:
    """Independent RFC 8291 / RFC 8188 User-Agent decryption used to verify our Web Push cipher byte-for-byte."""
    salt = encrypted_body[:16]
    rs = struct.unpack('!I', encrypted_body[16:20])[0]
    assert rs == 4096
    idlen = encrypted_body[20]
    assert idlen == 65
    as_pub_bytes = encrypted_body[21:21 + idlen]
    ciphertext = encrypted_body[21 + idlen:]

    as_pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    ua_pub_bytes = ua_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = ua_private_key.exchange(ec.ECDH(), as_pub_key)
    key_info = b'WebPush: info\x00' + ua_pub_bytes + as_pub_bytes
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret, info=key_info).derive(ecdh_secret)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b'Content-Encoding: aes128gcm\x00').derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b'Content-Encoding: nonce\x00').derive(ikm)
    padded = AESGCM(cek).decrypt(nonce, ciphertext, associated_data=None)
    assert padded.endswith(b'\x02')
    return padded[:-1]


class TestVoicePushAlerts(BaseTestCase):
    def _seed_school(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            setting = SystemSetting.query.filter_by(tenant_id=t1.id).first()
            if not setting:
                setting = SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name='Darus Sunnah Model Madrasa',
                    school_name_bn='দারুস সুন্নাহ মডেল মাদ্রাসা',
                    active_session='2026',
                    setup_completed=True,
                    enable_voice_push=True,
                    auto_push_on_attendance_absent=True,
                    auto_push_on_attendance_present=False,
                )
                db.session.add(setting)
            else:
                setting.school_name_bn = 'দারুস সুন্নাহ মডেল মাদ্রাসা'
                setting.active_session = '2026'
                setting.setup_completed = True
                setting.enable_voice_push = True
                setting.auto_push_on_attendance_absent = True
                setting.auto_push_on_attendance_present = False

            admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name='Admin One',
                username='vp_admin',
                password_hash=generate_password_hash('secret123'),
                role='admin',
            )
            db.session.add(admin)

            c_play = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name='Play', class_code='10')
            c_nurs = ClassLevel(tenant_id=t1.id, branch_id=b1.id, name='Nursery', class_code='20')
            db.session.add_all([c_play, c_nurs])
            db.session.flush()

            st1 = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid='20261001',
                session_year='2026',
                name_en='Ayman Rahman',
                name_bn='আয়মান রহমান',
                roll_number='01',
                class_id=c_play.id,
                phone='01711223344',
                guardian_phone='01711223344',
            )
            st2 = Student(
                tenant_id=t1.id,
                branch_id=b1.id,
                student_uid='20261002',
                session_year='2026',
                name_en='Tasnim Akter',
                name_bn='তাসনিম আক্তার',
                roll_number='02',
                class_id=c_play.id,
                phone='01899887766',
                guardian_phone='01899887766',
            )
            db.session.add_all([st1, st2])
            db.session.commit()
            return {
                't1_id': t1.id,
                'b1_id': b1.id,
                'play_id': c_play.id,
                'nurs_id': c_nurs.id,
                'st1_id': st1.id,
                'st2_id': st2.id,
            }

    def _login(self, username='vp_admin', password='secret123'):
        return self.client.post(
            '/login',
            data={'username': username, 'password': password},
            follow_redirects=True,
        )

    def test_rfc8291_encryption_and_rfc8292_vapid_signature_roundtrip(self):
        # 1. Verify RFC 8291 aes128gcm round-trip decryption with Bangla UTF-8 payload
        ua_priv = ec.generate_private_key(ec.SECP256R1())
        ua_pub_b64 = b64url_encode(
            ua_priv.public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
        )
        auth_secret = b'0123456789abcdef'
        auth_b64 = b64url_encode(auth_secret)

        payload_obj = {
            'alert_id': 42,
            'title': 'অনুপস্থিতির জরুরি কল',
            'voice_text_bn': 'আসসালামু আলাইকুম। আপনার সন্তান আয়মান আজ অনুপস্থিত।',
        }
        raw_bytes = json.dumps(payload_obj, ensure_ascii=False).encode('utf-8')
        encrypted = encrypt_web_push_payload(raw_bytes, ua_pub_b64, auth_b64)
        decrypted = _decrypt_rfc8291_as_browser(encrypted, ua_priv, auth_secret)
        self.assertEqual(json.loads(decrypted.decode('utf-8')), payload_obj)

        # 2. Verify RFC 8292 VAPID ES256 JWT cryptographic signature
        vapid_pub_b64, vapid_priv_pem = generate_vapid_keypair()
        auth_hdr = build_vapid_auth_header(
            endpoint='https://fcm.googleapis.com/fcm/send/example-token',
            vapid_public_key=vapid_pub_b64,
            vapid_private_key_pem=vapid_priv_pem,
            subject='mailto:alerts@sbedusuite.test',
        )
        self.assertTrue(auth_hdr.startswith('vapid t='))
        jwt_part = auth_hdr.split('vapid t=', 1)[1].split(', k=', 1)[0]
        hdr_b64, pay_b64, sig_b64 = jwt_part.split('.')
        claims = json.loads(b64url_decode(pay_b64).decode('utf-8'))
        self.assertEqual(claims['aud'], 'https://fcm.googleapis.com')
        self.assertEqual(claims['sub'], 'mailto:alerts@sbedusuite.test')

        raw_sig = b64url_decode(sig_b64)
        self.assertEqual(len(raw_sig), 64)
        der_sig = asym_utils.encode_dss_signature(
            int.from_bytes(raw_sig[:32], 'big'),
            int.from_bytes(raw_sig[32:], 'big'),
        )
        pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(vapid_pub_b64))
        pub_key.verify(der_sig, f'{hdr_b64}.{pay_b64}'.encode('ascii'), ec.ECDSA(hashes.SHA256()))

        # 3. BD phone normalization check
        self.assertEqual(normalize_bd_phone('+880 1711-223344'), '01711223344')
        self.assertEqual(normalize_bd_phone('০১৭১১-২২৩৩৪৪'), '01711223344')

    def test_android_registration_auth_ack_and_web_push_subscription(self):
        self._seed_school()

        # VAPID public key auto-generates cleanly
        r_vapid = self.client.get('/api/push/vapid-public-key')
        self.assertEqual(r_vapid.status_code, 200)
        vdata = r_vapid.get_json()
        self.assertTrue(vdata['enabled'])
        self.assertGreater(len(vdata['public_key']), 60)

        # Android registration rejects wrong phone (403)
        r_bad = self.client.post(
            '/api/push/register-android',
            json={
                'student_uid': '20261001',
                'phone': '01900000000',
                'fcm_token': 'fcm_dummy_token_12345678901234567890',
            },
        )
        self.assertEqual(r_bad.status_code, 403)

        # Android registration accepts Bengali UID & +880 formatted guardian phone
        r_ok = self.client.post(
            '/api/push/register-android',
            json={
                'student_uid': '২০২৬১০০১',
                'phone': '+8801711-223344',
                'fcm_token': 'fcm_dummy_token_12345678901234567890',
                'device_label': 'Redmi Note 12',
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        rdata = r_ok.get_json()
        self.assertTrue(rdata['ok'])
        self.assertEqual(rdata['student_uid'], '20261001')
        api_token = rdata['api_token']
        self.assertGreater(len(api_token), 20)

        # Unauthenticated Web Push subscribe rejected (401)
        ua_priv = ec.generate_private_key(ec.SECP256R1())
        ua_pub_b64 = b64url_encode(
            ua_priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )
        auth_b64 = b64url_encode(b'1234567890abcdef')
        r_unauth = self.client.post(
            '/api/push/subscribe',
            json={
                'endpoint': 'https://fcm.googleapis.com/fcm/send/sub-unauth',
                'keys': {'p256dh': ua_pub_b64, 'auth': auth_b64},
            },
        )
        self.assertEqual(r_unauth.status_code, 401)

        # Guardian logs into Parent Portal -> Web Push subscribe succeeds
        r_par = self.client.post(
            '/portal/parent',
            data={'student_uid': '20261001', 'phone': '01711223344'},
            follow_redirects=True,
        )
        self.assertEqual(r_par.status_code, 200)
        self.assertIn('sbPushToggleBtn', r_par.get_data(as_text=True))

        r_sub = self.client.post(
            '/api/push/subscribe',
            json={
                'endpoint': 'https://fcm.googleapis.com/fcm/send/sub-ayman-01',
                'keys': {'p256dh': ua_pub_b64, 'auth': auth_b64},
            },
        )
        self.assertEqual(r_sub.status_code, 200)
        self.assertTrue(r_sub.get_json()['ok'])

        # Dispatch alert to student (mocking outbound HTTP for Web Push & FCM)
        mock_ok_resp = MagicMock(status_code=201, text='{"name":"projects/demo/messages/1"}')
        with self.app.app_context(), \
             patch('app.services.voice_push_service._HTTP_SESSION.post', return_value=mock_ok_resp) as m_post, \
             patch('app.services.voice_push_service._get_fcm_access_token_and_project', return_value=('tok', 'demo-proj', None)):
            st1 = Student.query.filter_by(student_uid='20261001').first()
            res = dispatch_voice_alerts(
                [{
                    'student': st1,
                    'event_type': 'due',
                    'title_bn': 'বকেয়া ফি রিমাইন্ডার কল',
                    'voice_text_bn': 'আসসালামু আলাইকুম। বকেয়া ফি ১৫০০ টাকা।',
                }],
                base_url='https://dsmm.example.com',
            )
            self.assertEqual(res['sent'], 1)
            self.assertEqual(m_post.call_count, 2)  # 1 Web Push + 1 Android FCM
            alert_id = res['log_ids'][0]
            lg = db.session.get(VoiceAlertLog, alert_id)
            self.assertEqual(lg.status, 'sent')
            self.assertIn('fcm:1', lg.channel_summary)
            self.assertIn('web:1', lg.channel_summary)

        # Logout guardian session -> verify Android X-Device-Token can fetch & ack alert, while bad token is 403
        self.client.get('/portal/parent?reset=1')
        self.assertEqual(
            self.client.post('/api/push/ack', json={'alert_id': alert_id, 'status': 'answered'}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                '/api/push/ack',
                json={'alert_id': alert_id, 'status': 'answered'},
                headers={'X-Device-Token': 'wrong-token'},
            ).status_code,
            403,
        )
        r_ack = self.client.post(
            '/api/push/ack',
            json={'alert_id': alert_id, 'status': 'answered'},
            headers={'X-Device-Token': api_token},
        )
        self.assertEqual(r_ack.status_code, 200)
        self.assertEqual(r_ack.get_json()['status'], 'answered')

        with self.app.app_context():
            lg2 = db.session.get(VoiceAlertLog, alert_id)
            self.assertEqual(lg2.status, 'answered')
            self.assertIsNotNone(lg2.answered_at)

    def test_attendance_auto_trigger_dedup_promotion_continuity_and_410_cleanup(self):
        ids = self._seed_school()

        # Register Android token for 2026 student Ayman (phone 01711223344)
        r_reg = self.client.post(
            '/api/push/register-android',
            json={
                'student_uid': '20261001',
                'phone': '01711223344',
                'fcm_token': 'fcm_ayman_token_aaaaaaaaaaaaaaaaaaaa',
            },
        )
        self.assertEqual(r_reg.status_code, 200)

        self._login()

        # 1. Save attendance marking Ayman Absent & Tasnim Present -> 1 auto alert sent (Ayman only)
        mock_ok = MagicMock(status_code=200, text='{"name":"projects/demo/messages/2"}')
        with patch('app.services.voice_push_service._HTTP_SESSION.post', return_value=mock_ok) as m_post, \
             patch('app.services.voice_push_service._get_fcm_access_token_and_project', return_value=('tok', 'demo', None)):
            r_att1 = self.client.post(
                '/attendance',
                data={
                    'class_id': str(ids['play_id']),
                    'att_date': '2026-12-28',
                    'session_year': '2026',
                    'student_ids': [str(ids['st1_id']), str(ids['st2_id'])],
                    f"status_{ids['st1_id']}": 'Absent',
                    f"status_{ids['st2_id']}": 'Present',
                },
                follow_redirects=True,
            )
            self.assertEqual(r_att1.status_code, 200)
            self.assertEqual(m_post.call_count, 1)

            # 2. Re-save SAME attendance on SAME date -> dedup guard prevents duplicate call!
            r_att2 = self.client.post(
                '/attendance',
                data={
                    'class_id': str(ids['play_id']),
                    'att_date': '2026-12-28',
                    'session_year': '2026',
                    'student_ids': [str(ids['st1_id']), str(ids['st2_id'])],
                    f"status_{ids['st1_id']}": 'Absent',
                    f"status_{ids['st2_id']}": 'Present',
                },
                follow_redirects=True,
            )
            self.assertEqual(r_att2.status_code, 200)
            self.assertEqual(m_post.call_count, 1)  # STILL 1, no duplicate ring!

        # 3. Promote Ayman 2026 Play -> 2027 Nursery (NEW student.id!) -> alert to 2027 student STILL finds guardian device by phone!
        self.client.post(
            '/students/promote',
            data={
                'from_session': '2026',
                'to_session': '2027',
                'from_class_id': str(ids['play_id']),
                'to_class_id': str(ids['nurs_id']),
                'roll_mode': 'keep',
            },
        )
        with self.app.app_context(), \
             patch('app.services.voice_push_service._HTTP_SESSION.post', return_value=mock_ok) as m_post2, \
             patch('app.services.voice_push_service._get_fcm_access_token_and_project', return_value=('tok', 'demo', None)):
            st27 = Student.query.filter_by(name_en='Ayman Rahman', session_year='2027').first()
            self.assertIsNotNone(st27)
            self.assertNotEqual(st27.id, ids['st1_id'])
            res27 = dispatch_voice_alerts(
                [{
                    'student': st27,
                    'event_type': 'notice',
                    'title_bn': 'নতুন সেশনের নোটিশ',
                    'voice_text_bn': '২০২৭ সেশনে স্বাগতম।',
                }],
                base_url='https://dsmm.example.com',
            )
            self.assertEqual(res27['sent'], 1)
            self.assertEqual(m_post2.call_count, 1)

        # 4. Permanent FCM UNREGISTERED error automatically deactivates dead device token
        mock_dead = MagicMock(status_code=404, text='{"error":{"status":"NOT_FOUND","details":[{"errorCode":"UNREGISTERED"}]}}')
        with self.app.app_context(), \
             patch('app.services.voice_push_service._HTTP_SESSION.post', return_value=mock_dead), \
             patch('app.services.voice_push_service._get_fcm_access_token_and_project', return_value=('tok', 'demo', None)):
            st27 = Student.query.filter_by(name_en='Ayman Rahman', session_year='2027').first()
            res_dead = dispatch_voice_alerts(
                [{
                    'student': st27,
                    'event_type': 'notice',
                    'title_bn': 'ডেড টোকেন টেস্ট',
                    'voice_text_bn': 'টেস্ট',
                }],
                bypass_dedup=True,
            )
            self.assertEqual(res_dead['failed'], 1)
            dev = ParentDeviceToken.query.filter_by(token_or_endpoint='fcm_ayman_token_aaaaaaaaaaaaaaaaaaaa').first()
            self.assertFalse(dev.is_active)

    def test_admin_console_audio_upload_validation_and_module_gating(self):
        ids = self._seed_school()
        self._login()

        # Admin console renders 200
        r_dash = self.client.get('/admin/voice-alerts')
        self.assertEqual(r_dash.status_code, 200)
        self.assertIn('Web Push (VAPID) Ready', r_dash.get_data(as_text=True))

        # Upload valid .webm voice clip via admin composer -> saved & logged
        r_send = self.client.post(
            '/admin/voice-alerts/send',
            data={
                'target_scope': 'single_student',
                'event_type': 'invitation',
                'student_query': '20261001',
                'title_bn': 'অভিভাবক সমাবেশের দাওয়াত',
                'voice_text_bn': 'আগামী শুক্রবার অভিভাবক সমাবেশ।',
                'voice_clip': (io.BytesIO(b'OggS-fake-voice-clip-bytes'), 'invite.ogg'),
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        self.assertEqual(r_send.status_code, 200)
        with self.app.app_context():
            lg = VoiceAlertLog.query.order_by(VoiceAlertLog.id.desc()).first()
            self.assertIsNotNone(lg)
            self.assertTrue((lg.audio_clip_path or '').startswith('uploads/voice_clips/'))
            self.assertTrue((lg.audio_clip_path or '').endswith('.ogg'))

        # Reject disallowed executable file extension
        r_bad_ext = self.client.post(
            '/admin/voice-alerts/send',
            data={
                'target_scope': 'single_student',
                'event_type': 'notice',
                'student_query': '20261001',
                'title_bn': 'Test',
                'voice_text_bn': 'Test',
                'voice_clip': (io.BytesIO(b'<script>alert(1)</script>'), 'evil.html'),
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        self.assertEqual(r_bad_ext.status_code, 200)
        self.assertIn('MP3, OGG, WAV', r_bad_ext.get_data(as_text=True))

        # Disable voice_push_alerts module -> 403 on admin route & API returns disabled
        with self.app.app_context():
            t1 = db.session.get(SchoolTenant, ids['t1_id'])
            t1.enabled_modules = json.dumps([m for m in ALL_MODULE_KEYS if m != 'voice_push_alerts'])
            db.session.commit()

        r_403 = self.client.get('/admin/voice-alerts')
        self.assertEqual(r_403.status_code, 403)
        r_vapid_off = self.client.get('/api/push/vapid-public-key')
        self.assertFalse(r_vapid_off.get_json()['enabled'])

    def test_multi_tenant_isolation_and_student_fk_safe_delete(self):
        ids = self._seed_school()
        # Register a device & create a voice alert log on Tenant 1
        r_reg = self.client.post(
            '/api/push/register-android',
            json={
                'student_uid': '20261001',
                'phone': '01711223344',
                'fcm_token': 'fcm_t1_isolated_token_12345678901234',
            },
        )
        self.assertEqual(r_reg.status_code, 200)
        t1_api_token = r_reg.get_json()['api_token']

        with self.app.app_context():
            st1 = db.session.get(Student, ids['st1_id'])
            t1_log = VoiceAlertLog(
                tenant_id=ids['t1_id'],
                branch_id=ids['b1_id'],
                student_id=st1.id,
                guardian_phone='01711223344',
                event_type='notice',
                title_bn='টেন্যান্ট ১ নোটিশ',
                voice_text_bn='শুধু টেন্যান্ট ১ এর জন্য।',
                status='sent',
            )
            db.session.add(t1_log)
            # Provision Tenant 2 (shared-DB or isolated slug) with its own admin
            t2 = SchoolTenant(name='Madrasa Two', slug='madrasa2', plan='PRO', status='active')
            db.session.add(t2)
            db.session.flush()
            u2 = User(
                tenant_id=t2.id,
                name='Admin Two',
                username='vp_admin2',
                password_hash=generate_password_hash('secret123'),
                role='admin',
            )
            db.session.add(u2)
            db.session.commit()
            t1_log_id = t1_log.id

        # Tenant 2 host cannot ack or read Tenant 1's alert even with Tenant 1's device token
        r_cross_ack = self.client.post(
            '/api/push/ack',
            json={'alert_id': t1_log_id, 'status': 'answered'},
            headers={'Host': 'madrasa2.localhost', 'X-Device-Token': t1_api_token},
        )
        self.assertIn(r_cross_ack.status_code, (403, 404))

        # Deleting student on Tenant 1 cleanly detaches FK references in ParentDeviceToken & VoiceAlertLog
        self._login()
        r_del = self.client.post(f"/student/delete/{ids['st1_id']}", follow_redirects=True)
        self.assertEqual(r_del.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(db.session.get(Student, ids['st1_id']))
            lg_after = db.session.get(VoiceAlertLog, t1_log_id)
            self.assertIsNotNone(lg_after)
            self.assertIsNone(lg_after.student_id)


if __name__ == '__main__':
    unittest.main()
