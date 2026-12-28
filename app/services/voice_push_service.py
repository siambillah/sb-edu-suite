"""
Zero-Cost Voice Call & Push Notification Service for SB EduSuite.

Features:
- Pure-Python RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256 JWT) Web Push sender
  using `cryptography` and `requests` (zero new binary dependencies on cPanel).
- Plug-and-play Firebase Cloud Messaging (FCM HTTP v1 API) sender using
  `google-auth` (`google.oauth2.service_account`) and `requests`.
- Multi-tenant & cPanel Passenger safe batch dispatcher:
  * All SQLAlchemy reads/writes stay strictly on the request thread inside TenantAwareSession.
  * Outbound HTTP pushes run in a bounded ThreadPoolExecutor with short timeouts.
  * Deduplication via `event_dedup_key` prevents duplicate ringing on attendance re-save.
  * Promotion continuity: resolves devices by `student_id` OR normalized `guardian_phone`.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import json
import os
import re
import secrets
import struct
import threading
import time
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import g, has_app_context
import requests

from app import db
from app.models import (
    ParentDeviceToken,
    PlatformSetting,
    SchoolTenant,
    Student,
    VoiceAlertLog,
)
from app.paths import get_data_dir
from app.services.i18n import to_bn_digits
from app.services.license_service import get_license_status
from app.services.module_service import is_module_enabled
from app.services.tenant_service import get_tenant_setting, scope_model_query

_BN_TO_EN = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')
_FCM_SCOPE = ['https://www.googleapis.com/auth/firebase.messaging']
_FCM_LOCK = threading.Lock()
_FCM_CACHE = {
    'key': None,
    'credentials': None,
    'project_id': None,
}
_HTTP_SESSION = requests.Session()


# =====================================================================
# 1. NORMALIZATION & HELPERS
# =====================================================================
def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def b64url_decode(val: str) -> bytes:
    s = (val or '').strip()
    pad = '=' * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode('ascii'))


def normalize_bd_phone(raw_phone: str | None) -> str:
    """Normalizes Bangladesh mobile numbers (digits/Bengali/+880/spaces) to canonical 01XXXXXXXXX."""
    if not raw_phone:
        return ''
    s = str(raw_phone).strip().translate(_BN_TO_EN)
    digits = re.sub(r'\D+', '', s)
    if digits.startswith('8801') and len(digits) == 13:
        digits = digits[2:]
    elif digits.startswith('008801') and len(digits) == 15:
        digits = digits[4:]
    elif len(digits) == 10 and digits.startswith('1'):
        digits = '0' + digits
    return digits[:20]


def hash_device_api_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or '').encode('utf-8')).hexdigest()


def generate_device_api_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_device_api_token(raw)


def verify_device_api_token(device: ParentDeviceToken | None, raw_token: str | None) -> bool:
    if not device or not device.api_token_hash or not raw_token:
        return False
    expected = str(device.api_token_hash)
    actual = hash_device_api_token(str(raw_token).strip())
    return secrets.compare_digest(expected, actual)


# =====================================================================
# 2. GLOBAL VAPID KEY MANAGEMENT (Master DB PlatformSetting / ENV)
# =====================================================================
def generate_vapid_keypair() -> tuple[str, str]:
    """Generates an ECDSA P-256 keypair: returns (public_key_b64url, private_key_pem)."""
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode('ascii')
    return b64url_encode(pub_bytes), priv_pem


def ensure_vapid_keys() -> dict[str, str]:
    """
    Returns {'public_key': ..., 'private_key_pem': ..., 'subject': ...}.
    Priority: ENV vars -> Master DB PlatformSetting (auto-generated on first access).
    """
    env_pub = (os.environ.get('VAPID_PUBLIC_KEY') or '').strip()
    env_priv = (os.environ.get('VAPID_PRIVATE_KEY_PEM') or '').strip().replace('\\n', '\n')
    env_sub = (os.environ.get('VAPID_SUBJECT') or '').strip() or 'mailto:admin@sbedusuite.local'
    if env_pub and env_priv:
        return {
            'public_key': env_pub,
            'private_key_pem': env_priv,
            'subject': env_sub,
        }

    ps = PlatformSetting.query.order_by(PlatformSetting.id.asc()).first()
    if ps is None:
        ps = PlatformSetting()
        db.session.add(ps)
        db.session.flush()

    if not ps.vapid_public_key or not ps.vapid_private_key_pem:
        pub_b64, priv_pem = generate_vapid_keypair()
        ps.vapid_public_key = pub_b64
        ps.vapid_private_key_pem = priv_pem
        if not ps.vapid_subject:
            ps.vapid_subject = env_sub
        db.session.commit()

    return {
        'public_key': ps.vapid_public_key.strip(),
        'private_key_pem': ps.vapid_private_key_pem.strip(),
        'subject': (ps.vapid_subject or env_sub).strip(),
    }


# =====================================================================
# 3. RFC 8292 VAPID JWT & RFC 8291 AES128GCM ENCRYPTION (Pure Python)
# =====================================================================
def build_vapid_auth_header(
    endpoint: str,
    vapid_public_key: str,
    vapid_private_key_pem: str,
    subject: str = 'mailto:admin@sbedusuite.local',
    ttl_seconds: int = 12 * 3600,
) -> str:
    """Builds RFC 8292 `vapid t=<ES256-JWT>, k=<pub>` Authorization header."""
    parsed = urlparse(endpoint)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        raise ValueError('Invalid Web Push endpoint URL')
    aud = f"{parsed.scheme}://{parsed.netloc}"

    header = {'typ': 'JWT', 'alg': 'ES256'}
    claims = {
        'aud': aud,
        'exp': int(time.time()) + max(60, min(int(ttl_seconds), 24 * 3600)),
        'sub': subject if (subject.startswith('mailto:') or subject.startswith('https://')) else 'mailto:admin@sbedusuite.local',
    }
    signing_input = (
        f"{b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{b64url_encode(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    ).encode('ascii')

    priv_key = serialization.load_pem_private_key(vapid_private_key_pem.encode('ascii'), password=None)
    der_sig = priv_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_int, s_int = asym_utils.decode_dss_signature(der_sig)
    raw_sig = r_int.to_bytes(32, 'big') + s_int.to_bytes(32, 'big')
    jwt_token = f"{signing_input.decode('ascii')}.{b64url_encode(raw_sig)}"
    return f"vapid t={jwt_token}, k={vapid_public_key}"


def encrypt_web_push_payload(payload_bytes: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """
    Encrypts a Web Push payload per RFC 8291 (aes128gcm) + RFC 8188.
    Returns binary body ready for `Content-Encoding: aes128gcm`.
    """
    ua_public_bytes = b64url_decode(p256dh_b64)
    auth_secret = b64url_decode(auth_b64)
    if len(ua_public_bytes) != 65 or ua_public_bytes[0] != 0x04:
        raise ValueError('Invalid p256dh subscriber public key')
    if len(auth_secret) < 16:
        raise ValueError('Invalid auth secret')

    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public_bytes)
    as_private_key = ec.generate_private_key(ec.SECP256R1())
    as_public_bytes = as_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )

    ecdh_secret = as_private_key.exchange(ec.ECDH(), ua_public_key)

    # RFC 8291 Section 3.3: IKM derivation
    key_info = b'WebPush: info\x00' + ua_public_bytes + as_public_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    # RFC 8188 Section 2.2 & 2.3: CEK & Nonce derivation
    salt = os.urandom(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b'Content-Encoding: aes128gcm\x00',
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b'Content-Encoding: nonce\x00',
    ).derive(ikm)

    # Single final record delimiter 0x02
    padded = payload_bytes + b'\x02'
    ciphertext = AESGCM(cek).encrypt(nonce, padded, associated_data=None)

    # RFC 8188 header: salt(16) || rs(4) || idlen(1) || keyid(65)
    record_size = 4096
    coding_header = salt + struct.pack('!I', record_size) + bytes([len(as_public_bytes)]) + as_public_bytes
    return coding_header + ciphertext


def send_web_push_request(
    endpoint: str,
    p256dh: str,
    auth_key: str,
    payload_dict: dict,
    vapid_keys: dict[str, str],
    ttl: int = 300,
    timeout: float = 4.0,
) -> dict:
    """Sends a single RFC 8291/8292 encrypted Web Push HTTP request (thread-safe, no DB calls)."""
    try:
        parsed = urlparse(endpoint or '')
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            return {'ok': False, 'permanent': True, 'detail': 'Invalid endpoint URL'}

        payload_bytes = json.dumps(payload_dict, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        body = encrypt_web_push_payload(payload_bytes, p256dh, auth_key)
        auth_header = build_vapid_auth_header(
            endpoint=endpoint,
            vapid_public_key=vapid_keys['public_key'],
            vapid_private_key_pem=vapid_keys['private_key_pem'],
            subject=vapid_keys.get('subject') or 'mailto:admin@sbedusuite.local',
        )
        headers = {
            'Authorization': auth_header,
            'Content-Encoding': 'aes128gcm',
            'Content-Type': 'application/octet-stream',
            'TTL': str(max(30, int(ttl))),
            'Urgency': 'high',
        }
        resp = _HTTP_SESSION.post(endpoint, data=body, headers=headers, timeout=timeout)
        code = int(resp.status_code)
        if 200 <= code < 300:
            return {'ok': True, 'permanent': False, 'detail': f'WebPush HTTP {code}'}
        permanent = code in (400, 404, 410)
        snippet = (resp.text or '')[:200]
        return {'ok': False, 'permanent': permanent, 'detail': f'WebPush HTTP {code}: {snippet}'}
    except Exception as exc:
        return {'ok': False, 'permanent': False, 'detail': f'WebPush error: {exc}'[:240]}


# =====================================================================
# 4. FCM HTTP v1 API SENDER (Plug-and-Play via google-auth + requests)
# =====================================================================
def _load_fcm_service_account_info() -> tuple[dict | None, str | None]:
    """Loads Firebase service account JSON dict from ENV or default instance file."""
    raw_json = (os.environ.get('FCM_SERVICE_ACCOUNT_JSON') or '').strip()
    if raw_json:
        try:
            info = json.loads(raw_json)
            if isinstance(info, dict) and info.get('project_id') and info.get('private_key'):
                return info, 'env:json'
        except Exception:
            return None, None

    sa_path = (os.environ.get('FCM_SERVICE_ACCOUNT_PATH') or '').strip()
    if not sa_path:
        default_path = os.path.join(get_data_dir(), 'firebase_service_account.json')
        if os.path.isfile(default_path):
            sa_path = default_path

    if sa_path and os.path.isfile(sa_path):
        try:
            with open(sa_path, 'r', encoding='utf-8') as f:
                info = json.load(f)
            if isinstance(info, dict) and info.get('project_id') and info.get('private_key'):
                return info, f'file:{os.path.abspath(sa_path)}:{os.path.getmtime(sa_path)}'
        except Exception:
            return None, None
    return None, None


def is_fcm_configured() -> tuple[bool, str | None]:
    """Checks whether FCM HTTP v1 credentials are available without making a network call."""
    info, _ = _load_fcm_service_account_info()
    if info and info.get('project_id'):
        return True, str(info['project_id'])
    return False, None


def _get_fcm_access_token_and_project() -> tuple[str | None, str | None, str | None]:
    """Returns (access_token, project_id, error_msg) using cached google-auth OAuth2 credentials."""
    info, cache_key = _load_fcm_service_account_info()
    if not info:
        return None, None, 'FCM service account not configured (set FCM_SERVICE_ACCOUNT_PATH or FCM_SERVICE_ACCOUNT_JSON)'

    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except Exception as exc:
        return None, None, f'google-auth unavailable: {exc}'

    with _FCM_LOCK:
        creds = _FCM_CACHE['credentials'] if _FCM_CACHE['key'] == cache_key else None
        project_id = _FCM_CACHE['project_id'] if _FCM_CACHE['key'] == cache_key else None
        if creds is None:
            creds = service_account.Credentials.from_service_account_info(info, scopes=_FCM_SCOPE)
            project_id = str(info.get('project_id') or '').strip()
            _FCM_CACHE['key'] = cache_key
            _FCM_CACHE['credentials'] = creds
            _FCM_CACHE['project_id'] = project_id

        if not creds.valid or not creds.token:
            creds.refresh(GoogleAuthRequest(session=_HTTP_SESSION))
        return creds.token, project_id, None


def send_fcm_v1_request(
    fcm_token: str,
    data_payload: dict,
    access_token: str,
    project_id: str,
    timeout: float = 4.0,
) -> dict:
    """Sends a high-priority data-only FCM HTTP v1 message for Android lock-screen ringing."""
    if not fcm_token or not access_token or not project_id:
        return {'ok': False, 'permanent': False, 'detail': 'FCM credentials or token missing'}

    # FCM data values MUST all be strings
    str_data = {str(k): '' if v is None else str(v) for k, v in (data_payload or {}).items()}
    url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    body = {
        'message': {
            'token': str(fcm_token).strip(),
            'android': {
                'priority': 'HIGH',
                'ttl': '60s',
            },
            'data': str_data,
        }
    }
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json; charset=UTF-8',
    }
    try:
        resp = _HTTP_SESSION.post(url, json=body, headers=headers, timeout=timeout)
        code = int(resp.status_code)
        if 200 <= code < 300:
            return {'ok': True, 'permanent': False, 'detail': f'FCM HTTP {code}'}
        txt = (resp.text or '')[:260]
        upper_txt = txt.upper()
        permanent = (code == 404) or ('UNREGISTERED' in upper_txt) or ('REGISTRATION_TOKEN_NOT_REGISTERED' in upper_txt)
        return {'ok': False, 'permanent': permanent, 'detail': f'FCM HTTP {code}: {txt}'}
    except Exception as exc:
        return {'ok': False, 'permanent': False, 'detail': f'FCM error: {exc}'[:240]}


# =====================================================================
# 5. BANGLA VOICE SCRIPT GENERATOR
# =====================================================================
EVENT_TITLES_BN = {
    'attendance_present': 'উপস্থিতির নিশ্চয়তা কল',
    'attendance_absent': 'অনুপস্থিতির জরুরি কল',
    'due': 'বকেয়া ফি রিমাইন্ডার কল',
    'holiday': 'ছুটির ঘোষণা কল',
    'notice': 'প্রতিষ্ঠানের জরুরি নোটিশ কল',
    'invitation': 'অভিভাবক সমাবেশের দাওয়াত কল',
    'custom': 'প্রতিষ্ঠানের ভয়েস অ্যালার্ট',
}


def resolve_sender_name_bn(setting) -> str:
    if setting:
        for attr in ('voice_push_sender_name_bn', 'school_name_bn', 'school_name'):
            val = (getattr(setting, attr, None) or '').strip()
            if val:
                return val
    return 'আপনার শিক্ষা প্রতিষ্ঠান'


def build_bangla_voice_script(
    event_type: str,
    school_name: str,
    student_name: str = '',
    *,
    time_str: str = '',
    date_str: str = '',
    amount: float | str = '',
    reason: str = '',
    notice_title: str = '',
    custom_text: str = '',
) -> tuple[str, str]:
    """Returns (title_bn, voice_text_bn) for any supported alert event."""
    et = (event_type or 'custom').strip().lower()
    title_bn = EVENT_TITLES_BN.get(et, EVENT_TITLES_BN['custom'])
    sch = (school_name or 'আপনার শিক্ষা প্রতিষ্ঠান').strip()
    stu = (student_name or 'আপনার সন্তান').strip()

    if custom_text and custom_text.strip():
        txt = (
            custom_text.strip()
            .replace('{school_name}', sch)
            .replace('{student_name}', stu)
            .replace('{amount}', to_bn_digits(str(amount)) if amount != '' else '')
            .replace('{date}', to_bn_digits(str(date_str)) if date_str else '')
            .replace('{time}', to_bn_digits(str(time_str)) if time_str else '')
            .replace('{reason}', str(reason or ''))
            .replace('{notice_title}', str(notice_title or ''))
        )
        return title_bn, txt

    if et == 'attendance_present':
        t_bn = to_bn_digits(time_str or datetime.now().strftime('%I:%M'))
        return (
            title_bn,
            f"আসসালামু আলাইকুম। {sch} থেকে বলছি। আপনার সন্তান {stu} আজ {t_bn} মিনিটে প্রতিষ্ঠানে উপস্থিত হয়েছে। ধন্যবাদ।",
        )
    if et == 'attendance_absent':
        d_bn = to_bn_digits(date_str or datetime.now().strftime('%Y-%m-%d'))
        return (
            title_bn,
            f"আসসালামু আলাইকুম। {sch} থেকে বলছি। আপনার সন্তান {stu} আজ {d_bn} তারিখে ক্লাসে অনুপস্থিত রয়েছে। অনুগ্রহ করে খোঁজ নিন।",
        )
    if et == 'due':
        amt_str = to_bn_digits(f"{float(amount):.0f}") if str(amount).strip() else 'বকেয়া'
        return (
            title_bn,
            f"আসসালামু আলাইকুম। {sch} থেকে জানাচ্ছি, আপনার সন্তান {stu}-এর বর্তমান বকেয়া ফি {amt_str} টাকা। অনুগ্রহ করে দ্রুত পরিশোধ করুন।",
        )
    if et == 'holiday':
        rsn = (reason or 'বিশেষ কারণ').strip()
        d_bn = to_bn_digits(date_str or 'আগামীকাল')
        return (
            title_bn,
            f"আসসালামু আলাইকুম। {sch}-এর পক্ষ থেকে জানানো যাচ্ছে যে, {rsn} উপলক্ষে {d_bn} তারিখে প্রতিষ্ঠান বন্ধ থাকবে।",
        )
    if et == 'invitation':
        nt = (notice_title or 'অভিভাবক সমাবেশ').strip()
        d_bn = to_bn_digits(date_str) if date_str else ''
        when = f"আগামী {d_bn} তারিখে " if d_bn else ''
        return (
            title_bn,
            f"আসসালামু আলাইকুম। {sch}-এর পক্ষ থেকে {when}{nt}-এ আপনার সদয় উপস্থিতি কামনা করছি। বিস্তারিত পোর্টালে দেখুন।",
        )
    nt = (notice_title or 'গুরুত্বপূর্ণ নোটিশ').strip()
    return (
        title_bn,
        f"আসসালামু আলাইকুম। {sch}-এর জরুরি ঘোষণা: {nt}। বিস্তারিত অভিভাবক পোর্টালের নোটিশ বোর্ডে দেখুন।",
    )


# =====================================================================
# 6. MULTI-TENANT & CPANEL PASSENGER SAFE BATCH DISPATCHER
# =====================================================================
def _resolve_tenant_and_setting(tenant_id=None, branch_id=None, setting=None):
    if tenant_id is None and has_app_context():
        tenant_id = getattr(g, 'current_tenant_id', None)
    if branch_id is None and has_app_context():
        branch_id = getattr(g, 'current_branch_id', None)
    if setting is None and has_app_context():
        try:
            setting = get_tenant_setting(tenant_id)
        except Exception:
            setting = None

    tenant_obj = None
    if has_app_context() and tenant_id is not None and getattr(g, 'current_tenant_id', None) == tenant_id:
        tenant_obj = getattr(g, 'current_tenant', None)
    elif tenant_id is not None:
        try:
            tenant_obj = db.session.get(SchoolTenant, int(tenant_id))
        except Exception:
            tenant_obj = None
    elif has_app_context():
        tenant_obj = getattr(g, 'current_tenant', None)
    return tenant_id, branch_id, tenant_obj, setting


def is_voice_push_active_for_tenant(setting=None, tenant_id=None) -> tuple[bool, str]:
    tid, _, tenant_obj, setting = _resolve_tenant_and_setting(tenant_id=tenant_id, setting=setting)
    lic_info = get_license_status(setting=setting, db_ext=db) if setting is not None else None
    if not is_module_enabled('voice_push_alerts', tenant=tenant_obj, license_info=lic_info):
        return False, 'voice_push_alerts module disabled for tenant'
    if setting is not None and getattr(setting, 'enable_voice_push', True) is False:
        return False, 'Voice & Push Alerts disabled in School Settings'
    return True, 'ok'


def dispatch_voice_alerts(
    items: list[dict],
    *,
    base_url: str = '',
    setting=None,
    tenant_id=None,
    branch_id=None,
    bypass_dedup: bool = False,
    max_workers: int = 6,
) -> dict:
    """
    Dispatches voice/push alerts for a list of target dicts:
      {
        'student': Student | None,
        'guardian_phone': str | None,
        'event_type': str,
        'title_bn': str,
        'voice_text_bn': str,
        'audio_clip_path': str | None,
        'dedup_key': str | None,
        'target_device_ids': list[int] | None,   # optional explicit override (e.g. "Test My Browser")
      }
    Returns summary dict: {'sent', 'failed', 'no_device', 'skipped_dup', 'disabled', 'log_ids'}.
    """
    summary = {
        'sent': 0,
        'failed': 0,
        'no_device': 0,
        'skipped_dup': 0,
        'disabled': False,
        'log_ids': [],
    }
    if not items:
        return summary

    tid, bid, _, setting = _resolve_tenant_and_setting(
        tenant_id=tenant_id, branch_id=branch_id, setting=setting
    )
    active, reason = is_voice_push_active_for_tenant(setting=setting, tenant_id=tid)
    if not active:
        summary['disabled'] = True
        summary['reason'] = reason
        return summary

    school_name = resolve_sender_name_bn(setting)
    base_clean = (base_url or '').rstrip('/')

    # 1. Pre-check dedup keys in a single bulk query (zero N+1)
    existing_dedup = set()
    if not bypass_dedup:
        req_keys = [it.get('dedup_key') for it in items if it.get('dedup_key')]
        if req_keys:
            dq = scope_model_query(VoiceAlertLog.query, VoiceAlertLog, include_branch=False).filter(
                VoiceAlertLog.event_dedup_key.in_(req_keys),
                VoiceAlertLog.status.in_(['sent', 'answered', 'queued']),
            )
            existing_dedup = {r[0] for r in dq.with_entities(VoiceAlertLog.event_dedup_key).all() if r[0]}

    # 2. Pre-load ALL active devices for this tenant matching target students/phones/device_ids in 1 query
    st_ids = set()
    phones = set()
    explicit_dev_ids = set()
    for it in items:
        st = it.get('student')
        if st is not None:
            st_ids.add(st.id)
            for raw_p in (st.guardian_phone, st.phone):
                np = normalize_bd_phone(raw_p)
                if np:
                    phones.add(np)
        if it.get('guardian_phone'):
            np = normalize_bd_phone(it['guardian_phone'])
            if np:
                phones.add(np)
        for did in (it.get('target_device_ids') or []):
            explicit_dev_ids.add(int(did))

    dev_q = scope_model_query(ParentDeviceToken.query, ParentDeviceToken, include_branch=False).filter(
        ParentDeviceToken.is_active == True  # noqa: E712
    )
    conds = []
    if st_ids:
        conds.append(ParentDeviceToken.student_id.in_(list(st_ids)))
    if phones:
        conds.append(ParentDeviceToken.guardian_phone.in_(list(phones)))
    if explicit_dev_ids:
        conds.append(ParentDeviceToken.id.in_(list(explicit_dev_ids)))

    devices = dev_q.filter(db.or_(*conds)).all() if conds else []
    dev_by_id = {d.id: d for d in devices}
    devs_by_student: dict[int, list[ParentDeviceToken]] = {}
    devs_by_phone: dict[str, list[ParentDeviceToken]] = {}
    for d in devices:
        if d.student_id:
            devs_by_student.setdefault(d.student_id, []).append(d)
        np = normalize_bd_phone(d.guardian_phone)
        if np:
            devs_by_phone.setdefault(np, []).append(d)

    # 3. Create VoiceAlertLog rows and prepare thread-safe network jobs (NO ORM objects in threads!)
    logs_by_id: dict[int, VoiceAlertLog] = {}
    pending_jobs: list[dict] = []
    need_web_push = False
    need_fcm = False

    for it in items:
        dkey = (it.get('dedup_key') or '').strip()[:120] or None
        if dkey and not bypass_dedup and dkey in existing_dedup:
            summary['skipped_dup'] += 1
            continue

        st = it.get('student')
        g_phone = normalize_bd_phone(
            it.get('guardian_phone')
            or (st.guardian_phone if st else None)
            or (st.phone if st else None)
        )
        title_bn = (it.get('title_bn') or EVENT_TITLES_BN['custom']).strip()[:200]
        voice_text_bn = (it.get('voice_text_bn') or title_bn).strip()
        audio_path = (it.get('audio_clip_path') or '').strip()[:255] or None
        event_type = (it.get('event_type') or 'custom').strip()[:30]

        # Resolve unique target devices for this item (student_id + guardian_phone continuity)
        matched_devs: dict[int, ParentDeviceToken] = {}
        if it.get('target_device_ids'):
            for did in it['target_device_ids']:
                if int(did) in dev_by_id:
                    matched_devs[int(did)] = dev_by_id[int(did)]
        else:
            if st is not None:
                for d in devs_by_student.get(st.id, []):
                    matched_devs[d.id] = d
                for raw_p in (st.guardian_phone, st.phone):
                    np = normalize_bd_phone(raw_p)
                    for d in devs_by_phone.get(np, []):
                        matched_devs[d.id] = d
            elif g_phone:
                for d in devs_by_phone.get(g_phone, []):
                    matched_devs[d.id] = d

        log_row = VoiceAlertLog(
            tenant_id=tid,
            branch_id=(st.branch_id if (st and st.branch_id is not None) else bid),
            student_id=(st.id if st else None),
            guardian_phone=g_phone or None,
            event_type=event_type,
            event_dedup_key=dkey,
            title_bn=title_bn,
            voice_text_bn=voice_text_bn,
            audio_clip_path=audio_path,
            status='queued' if matched_devs else 'no_device',
            provider_response=None if matched_devs else 'No active guardian device registered yet',
        )
        db.session.add(log_row)
        db.session.flush()
        logs_by_id[log_row.id] = log_row
        summary['log_ids'].append(log_row.id)
        if dkey:
            existing_dedup.add(dkey)

        if not matched_devs:
            summary['no_device'] += 1
            continue

        student_disp = (st.name_bn or st.name_en) if st else ''
        audio_url = f"{base_clean}/static/{audio_path}" if (audio_path and base_clean) else (f"/static/{audio_path}" if audio_path else '')
        ack_url = f"{base_clean}/api/push/ack" if base_clean else '/api/push/ack'
        open_url = f"/portal/parent?voice_alert={log_row.id}"

        for dev in matched_devs.values():
            if dev.platform == 'web_push':
                need_web_push = True
                pending_jobs.append({
                    'log_id': log_row.id,
                    'device_id': dev.id,
                    'platform': 'web_push',
                    'endpoint': dev.token_or_endpoint,
                    'p256dh': dev.p256dh or '',
                    'auth_key': dev.auth_key or '',
                    'payload': {
                        'alert_id': log_row.id,
                        'event_type': event_type,
                        'school_name': school_name,
                        'student_name': student_disp,
                        'title': title_bn,
                        'body': voice_text_bn[:220],
                        'voice_text_bn': voice_text_bn,
                        'audio_url': audio_url,
                        'url': open_url,
                    },
                })
            elif dev.platform == 'android_fcm':
                need_fcm = True
                pending_jobs.append({
                    'log_id': log_row.id,
                    'device_id': dev.id,
                    'platform': 'android_fcm',
                    'token': dev.token_or_endpoint,
                    'payload': {
                        'alert_id': str(log_row.id),
                        'event_type': event_type,
                        'school_name': school_name,
                        'student_name': student_disp,
                        'title_bn': title_bn,
                        'voice_text_bn': voice_text_bn,
                        'audio_url': audio_url,
                        'ack_url': ack_url,
                    },
                })

    db.session.commit()

    if not pending_jobs:
        return summary

    # 4. Resolve VAPID keys & FCM OAuth token ONCE on main thread before network dispatch
    vapid_keys = ensure_vapid_keys() if need_web_push else None
    fcm_access_token = None
    fcm_project_id = None
    fcm_err = None
    if need_fcm:
        fcm_access_token, fcm_project_id, fcm_err = _get_fcm_access_token_and_project()

    def _run_job(job: dict) -> tuple[int, int, str, dict]:
        if job['platform'] == 'web_push':
            res = send_web_push_request(
                endpoint=job['endpoint'],
                p256dh=job['p256dh'],
                auth_key=job['auth_key'],
                payload_dict=job['payload'],
                vapid_keys=vapid_keys,
            )
            return job['log_id'], job['device_id'], 'web_push', res
        if fcm_err or not fcm_access_token or not fcm_project_id:
            return job['log_id'], job['device_id'], 'android_fcm', {
                'ok': False,
                'permanent': False,
                'detail': fcm_err or 'FCM not configured',
            }
        res = send_fcm_v1_request(
            fcm_token=job['token'],
            data_payload=job['payload'],
            access_token=fcm_access_token,
            project_id=fcm_project_id,
        )
        return job['log_id'], job['device_id'], 'android_fcm', res

    # 5. Execute outbound HTTP requests in bounded worker pool (Passenger-safe, no DB calls inside)
    results_by_log: dict[int, list[tuple[int, str, dict]]] = {}
    worker_cnt = max(1, min(int(max_workers), len(pending_jobs)))
    if worker_cnt == 1:
        for job in pending_jobs:
            lid, did, plat, res = _run_job(job)
            results_by_log.setdefault(lid, []).append((did, plat, res))
    else:
        with ThreadPoolExecutor(max_workers=worker_cnt) as pool:
            futs = [pool.submit(_run_job, job) for job in pending_jobs]
            for fut in as_completed(futs):
                lid, did, plat, res = fut.result()
                results_by_log.setdefault(lid, []).append((did, plat, res))

    # 6. Apply delivery results back to SQLAlchemy on the main request thread
    now_utc = datetime.utcnow()
    for lid, deliveries in results_by_log.items():
        log_row = logs_by_id.get(lid)
        if not log_row:
            continue
        web_ok = 0
        fcm_ok = 0
        details = []
        for did, plat, res in deliveries:
            dev = dev_by_id.get(did)
            if res.get('ok'):
                if plat == 'web_push':
                    web_ok += 1
                else:
                    fcm_ok += 1
                if dev:
                    dev.fail_count = 0
                    dev.last_seen_at = now_utc
            else:
                if dev:
                    dev.fail_count = int(dev.fail_count or 0) + 1
                    if res.get('permanent') or dev.fail_count >= 5:
                        dev.is_active = False
            details.append(f"{plat}#{did}: {res.get('detail', '')}")

        parts = []
        if fcm_ok:
            parts.append(f"fcm:{fcm_ok}")
        if web_ok:
            parts.append(f"web:{web_ok}")
        log_row.channel_summary = ','.join(parts) if parts else 'none'
        log_row.provider_response = ' | '.join(details)[:500]
        if (web_ok + fcm_ok) > 0:
            log_row.status = 'sent'
            log_row.sent_at = now_utc
            summary['sent'] += 1
        else:
            log_row.status = 'failed'
            summary['failed'] += 1

    db.session.commit()
    return summary


def dispatch_attendance_voice_alerts(
    att_date: str,
    present_student_ids: list[int],
    absent_student_ids: list[int],
    *,
    base_url: str = '',
    setting=None,
) -> dict:
    """Called automatically after attendance save (respects tenant settings & dedup guard)."""
    tid, bid, _, setting = _resolve_tenant_and_setting(setting=setting)
    active, _ = is_voice_push_active_for_tenant(setting=setting, tenant_id=tid)
    if not active or not setting:
        return {'sent': 0, 'failed': 0, 'no_device': 0, 'skipped_dup': 0, 'disabled': True}

    send_absent = bool(getattr(setting, 'auto_push_on_attendance_absent', True))
    send_present = bool(getattr(setting, 'auto_push_on_attendance_present', False))

    target_ids = set()
    if send_absent:
        target_ids.update(absent_student_ids or [])
    if send_present:
        target_ids.update(present_student_ids or [])
    if not target_ids:
        return {'sent': 0, 'failed': 0, 'no_device': 0, 'skipped_dup': 0}

    students = scope_model_query(Student.query, Student, include_branch=False).filter(
        Student.id.in_(list(target_ids))
    ).all()
    st_map = {s.id: s for s in students}
    school_name = resolve_sender_name_bn(setting)
    time_now = datetime.now().strftime('%I:%M')

    items = []
    if send_absent:
        for sid in absent_student_ids:
            st = st_map.get(sid)
            if not st:
                continue
            title_bn, txt_bn = build_bangla_voice_script(
                'attendance_absent',
                school_name,
                st.name_bn or st.name_en,
                date_str=att_date,
            )
            items.append({
                'student': st,
                'event_type': 'attendance_absent',
                'title_bn': title_bn,
                'voice_text_bn': txt_bn,
                'dedup_key': f"att:{att_date}:{st.id}:absent",
            })
    if send_present:
        for sid in present_student_ids:
            st = st_map.get(sid)
            if not st:
                continue
            title_bn, txt_bn = build_bangla_voice_script(
                'attendance_present',
                school_name,
                st.name_bn or st.name_en,
                time_str=time_now,
                date_str=att_date,
            )
            items.append({
                'student': st,
                'event_type': 'attendance_present',
                'title_bn': title_bn,
                'voice_text_bn': txt_bn,
                'dedup_key': f"att:{att_date}:{st.id}:present",
            })

    if not items:
        return {'sent': 0, 'failed': 0, 'no_device': 0, 'skipped_dup': 0}

    return dispatch_voice_alerts(
        items,
        base_url=base_url,
        setting=setting,
        tenant_id=tid,
        branch_id=bid,
    )
