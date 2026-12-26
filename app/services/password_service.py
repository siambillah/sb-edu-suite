"""
Teacher & Staff Password Security Service:
- Password strength validation & strong random password generator
- Session password-fingerprint (`_pw_fp`) invalidation on password change
- Bidirectional User.email <-> StaffProfile.email synchronization
- Privilege-escalation guard (`can_admin_reset_user`)
- Deduplicated PasswordResetRequest creation
- Single-use 30-minute SHA-256 hashed PasswordResetToken lifecycle
"""

from datetime import datetime, timedelta
import hashlib
import secrets
import string

from flask import g, request, session
from werkzeug.security import generate_password_hash

from app import db
from app.models import PasswordResetRequest, PasswordResetToken, StaffProfile, User
from app.services.email_service import is_valid_email
from app.services.seo_service import get_tenant_canonical_base_url
from app.services.tenant_service import scope_model_query


TOKEN_EXPIRY_MINUTES = 30


def compute_password_fingerprint(password_hash: str | None) -> str:
    return hashlib.sha256((password_hash or '').encode('utf-8')).hexdigest()[:16]


def validate_password_strength(password: str, username: str = '') -> tuple[bool, str]:
    pw = (password or '')
    if len(pw) < 8:
        return False, "পাসওয়ার্ড কমপক্ষে ৮ অক্ষরের হতে হবে (Password must be at least 8 characters)."
    if len(pw) > 128:
        return False, "পাসওয়ার্ড সর্বোচ্চ ১২৮ অক্ষরের হতে পারে (Password must be at most 128 characters)."
    has_letter = any(ch.isalpha() for ch in pw)
    has_digit = any(ch.isdigit() for ch in pw)
    if not (has_letter and has_digit):
        return False, "পাসওয়ার্ডে অন্তত একটি অক্ষর (A-Z) এবং একটি সংখ্যা (0-9) থাকতে হবে (Must include both letters and numbers)."
    if username and pw.strip().lower() == username.strip().lower():
        return False, "পাসওয়ার্ড এবং ইউজারনেম একই হতে পারবে না (Password cannot be the same as username)."
    return True, ""


def generate_strong_temp_password(length: int = 10) -> str:
    """Generates a readable, policy-compliant temporary password (letters + digits)."""
    length = max(8, length)
    letters = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
    digits = "23456789"
    chars = [
        secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ"),
        secrets.choice("abcdefghjkmnpqrstuvwxyz"),
        secrets.choice(digits),
        secrets.choice(digits),
    ]
    pool = letters + digits
    while len(chars) < length:
        chars.append(secrets.choice(pool))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def can_admin_reset_user(actor, target) -> bool:
    """Privilege escalation guard: regular admins may only reset non-admin tenant users."""
    if not actor or not target:
        return False
    actor_role = getattr(actor, 'role', None)
    target_role = getattr(target, 'role', None)
    if actor_role == 'superadmin':
        return True
    if actor_role != 'admin':
        return False
    if target_role in ('admin', 'superadmin'):
        return False
    return True


def sync_user_and_staff_email(user: User | None, raw_email: str | None, staff: StaffProfile | None = None, commit: bool = False) -> tuple[bool, str]:
    """
    Validates & updates User.email and bidirectionally syncs linked StaffProfile.email.
    Enforces tenant-scoped case-insensitive uniqueness on User.email when non-empty.
    """
    clean_email = (raw_email or '').strip().lower() or None
    if clean_email and not is_valid_email(clean_email):
        return False, "অনুগ্রহ করে একটি সঠিক ইমেইল ঠিকানা দিন (Invalid email format)."

    if user is not None and clean_email:
        dup_q = scope_model_query(User.query, User, include_branch=False).filter(
            db.func.lower(User.email) == clean_email,
            User.id != user.id,
        )
        if dup_q.first():
            return False, "এই ইমেইলটি ইতিমধ্যেই অন্য একটি অ্যাকাউন্টে ব্যবহৃত হচ্ছে (Email already in use)."

    if user is not None:
        user.email = clean_email
        linked_staff = staff or scope_model_query(
            StaffProfile.query.filter_by(user_id=user.id), StaffProfile, include_branch=False
        ).first()
        if linked_staff is not None:
            linked_staff.email = clean_email
    elif staff is not None:
        staff.email = clean_email

    if commit:
        db.session.commit()
    return True, ""


def apply_user_password(user: User, new_password: str, *, update_current_session: bool = False, mark_pending_requests_status: str | None = None, reviewer=None, admin_note: str | None = None, must_change_password: bool | None = None):
    """
    Updates user's password hash & timestamp, invalidates all open reset tokens,
    and optionally updates current session `_pw_fp`, `must_change_password`, and closes pending reset requests.
    """
    now = datetime.utcnow()
    user.password_hash = generate_password_hash(new_password)
    user.password_changed_at = now
    if must_change_password is not None:
        user.must_change_password = bool(must_change_password)
    elif update_current_session:
        user.must_change_password = False

    # Invalidate all open tokens for this user
    PasswordResetToken.query.filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.invalidated_at.is_(None),
    ).update({PasswordResetToken.invalidated_at: now}, synchronize_session=False)

    if mark_pending_requests_status in ('approved', 'completed'):
        pending_reqs = PasswordResetRequest.query.filter_by(user_id=user.id, status='pending').all()
        for r in pending_reqs:
            r.status = mark_pending_requests_status
            if reviewer is not None:
                r.reviewed_by_id = getattr(reviewer, 'id', None)
                r.reviewed_by = getattr(reviewer, 'username', None) or getattr(reviewer, 'name', None)
            if admin_note:
                r.admin_note = admin_note[:300]
            r.reviewed_at = now

    if update_current_session:
        session['_pw_fp'] = compute_password_fingerprint(user.password_hash)
        # Rotate CSRF token on credential change
        session['_csrf_token'] = secrets.token_urlsafe(32)


def create_or_reuse_reset_request(
    user: User,
    *,
    source: str = 'portal',
    reason: str | None = None,
    identifier: str | None = None,
    ip_addr: str | None = None,
) -> tuple[PasswordResetRequest, bool]:
    """
    Creates a PasswordResetRequest or reuses an existing pending request for the same user
    (deduplication). Returns (req_obj, created_new: bool).
    """
    existing = (
        PasswordResetRequest.query.filter_by(user_id=user.id, status='pending')
        .order_by(PasswordResetRequest.id.desc())
        .first()
    )
    clean_reason = (reason or '').strip()[:300] or None
    if existing:
        if clean_reason:
            existing.reason = clean_reason
        if ip_addr:
            existing.request_ip = ip_addr[:60]
        db.session.commit()
        return existing, False

    req_obj = PasswordResetRequest(
        tenant_id=user.tenant_id if user.tenant_id is not None else getattr(g, 'current_tenant_id', None),
        branch_id=user.branch_id if user.branch_id is not None else getattr(g, 'current_branch_id', None),
        user_id=user.id,
        requested_identifier=(identifier or user.username or '')[:150],
        source=source[:30],
        reason=clean_reason,
        status='pending',
        request_ip=(ip_addr or '')[:60] or None,
    )
    db.session.add(req_obj)
    db.session.commit()
    return req_obj, True


def issue_password_reset_token(user: User, ip_addr: str | None = None) -> tuple[str, PasswordResetToken]:
    """
    Invalidates any previous unused tokens for `user` and issues a new 30-min token.
    Stores ONLY the SHA-256 hex digest in DB and returns (raw_token, token_row).
    """
    now = datetime.utcnow()
    PasswordResetToken.query.filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.invalidated_at.is_(None),
    ).update({PasswordResetToken.invalidated_at: now}, synchronize_session=False)

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()
    tok = PasswordResetToken(
        tenant_id=user.tenant_id if user.tenant_id is not None else getattr(g, 'current_tenant_id', None),
        branch_id=user.branch_id if user.branch_id is not None else getattr(g, 'current_branch_id', None),
        user_id=user.id,
        token_hash=token_hash,
        sent_to_email=(user.email or '')[:150] or None,
        expires_at=now + timedelta(minutes=TOKEN_EXPIRY_MINUTES),
        request_ip=(ip_addr or '')[:60] or None,
    )
    db.session.add(tok)
    db.session.commit()
    return raw_token, tok


def lookup_valid_reset_token(raw_token: str) -> PasswordResetToken | None:
    raw = (raw_token or '').strip()
    if not raw or len(raw) > 200:
        return None
    token_hash = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    tok = scope_model_query(
        PasswordResetToken.query.filter_by(token_hash=token_hash),
        PasswordResetToken,
        include_branch=False,
    ).first()
    if not tok:
        return None
    if tok.used_at is not None or tok.invalidated_at is not None:
        return None
    if tok.expires_at < datetime.utcnow():
        return None
    return tok


def build_safe_reset_url(raw_token: str, tenant=None) -> str:
    base = get_tenant_canonical_base_url(tenant=tenant)
    return f"{base}/reset-password/{raw_token}"


def find_tenant_user_by_identifier(identifier: str) -> User | None:
    ident = (identifier or '').strip()
    if not ident:
        return None
    q = scope_model_query(User.query, User, include_branch=False)
    user = q.filter(db.func.lower(User.username) == ident.lower()).first()
    if not user and '@' in ident:
        user = q.filter(db.func.lower(User.email) == ident.lower()).first()
    return user
