"""
Central Role-Based Access Control (RBAC) & Permission Engine (Phase 5):
Roles:
  - superadmin      : Platform owner (all permissions + platform governance + danger zone)
  - admin           : Institution administrator (day-to-day school, academic, users, CMS, finance)
  - editor          : Editorial lead (direct publish/edit/approve/delete for Notices, Pages, Gallery, Committee)
  - content_creator : Content contributor (create & edit own drafts, submit for review; cannot publish/delete)
  - teacher         : Subject/class teacher (marks, attendance, homework, routines, question builder)
  - accountant      : Finance & payroll staff (fees, vouchers, cashbook, ledger, payroll)
  - student/parent  : Portal users
"""

from functools import wraps
import json
from flask import flash, jsonify, redirect, request, url_for
from flask_login import current_user


ALL_ROLES = (
    'superadmin',
    'admin',
    'editor',
    'content_creator',
    'teacher',
    'accountant',
    'student',
    'parent',
)

# Roles an institution Admin may create/manage via /admin/users
MANAGED_INSTITUTION_ROLES = ('teacher', 'accountant', 'editor', 'content_creator')

ROLE_LABELS = {
    'superadmin': ('SuperAdmin', 'সুপার অ্যাডমিন'),
    'admin': ('Institution Admin', 'প্রতিষ্ঠান অ্যাডমিন'),
    'editor': ('Editor', 'এডিটর'),
    'content_creator': ('Content Creator', 'কনটেন্ট ক্রিয়েটর'),
    'teacher': ('Teacher', 'শিক্ষক'),
    'accountant': ('Accountant', 'অ্যাকাউন্ট্যান্ট'),
    'student': ('Student', 'শিক্ষার্থী'),
    'parent': ('Parent', 'অভিভাবক'),
}

# Safe per-user JSON permission overrides assignable by Admin/SuperAdmin
DELEGATABLE_USER_PERMISSIONS = {
    'cms.draft': ('CMS Drafts (Notices, Pages, Gallery, Committee)', 'CMS ড্রাফট তৈরি (নোটিশ, পেজ, গ্যালারি, কমিটি)'),
    'cms.gallery_publish': ('Direct Gallery Photo Upload & Publish', 'সরাসরি গ্যালারি ছবি আপলোড ও পাবলিশ'),
    'cms.publish': ('Direct Publish & Edit CMS Content', 'CMS কনটেন্ট সরাসরি পাবলিশ ও এডিট'),
    'cms.review': ('Editorial Review Queue Access', 'এডিটরিয়াল রিভিউ কিউ অ্যাক্সেস'),
    'marks.manage': ('Marks Entry', 'মার্কস এন্ট্রি'),
    'attendance.manage': ('Student Attendance', 'শিক্ষার্থী হাজিরা'),
    'questions.manage': ('Question Paper Builder', 'প্রশ্নপত্র বিল্ডার'),
    'finance.manage': ('Fees & Accounting', 'ফি ও হিসাবরক্ষণ'),
}

# Granular Permission Matrix matching ROADMAP Phase 5.3
ROLE_PERMISSIONS = {
    'superadmin': {
        'platform.manage',
        'danger_zone.manage',
        'students.manage',
        'academic.manage',
        'results.publish',
        'admissions.manage',
        'users.manage',
        'settings.manage',
        'hr.manage',
        'cms.draft',
        'cms.gallery_publish',
        'cms.publish',
        'cms.review',
        'cms.site_profile',
        'marks.manage',
        'attendance.manage',
        'questions.manage',
        'portal.teacher',
        'finance.manage',
        'account.self',
    },
    'admin': {
        'students.manage',
        'academic.manage',
        'results.publish',
        'admissions.manage',
        'users.manage',
        'settings.manage',
        'hr.manage',
        'cms.draft',
        'cms.gallery_publish',
        'cms.publish',
        'cms.review',
        'cms.site_profile',
        'marks.manage',
        'attendance.manage',
        'questions.manage',
        'portal.teacher',
        'finance.manage',
        'account.self',
    },
    'editor': {
        'cms.draft',
        'cms.gallery_publish',
        'cms.publish',
        'cms.review',
        'cms.site_profile',
        'account.self',
    },
    'content_creator': {
        'cms.draft',
        'account.self',
    },
    'teacher': {
        'marks.manage',
        'attendance.manage',
        'questions.manage',
        'portal.teacher',
        'account.self',
    },
    'accountant': {
        'finance.manage',
        'account.self',
    },
    'student': {'account.self'},
    'parent': {'account.self'},
}


def is_superadmin_user(user) -> bool:
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    role = (getattr(user, 'role', None) or '').strip().lower()
    tenant_id = getattr(user, 'tenant_id', None)
    return role == 'superadmin' or (role == 'admin' and tenant_id is None)


def get_effective_role(user) -> str:
    if not user or not getattr(user, 'is_authenticated', False):
        return ''
    if is_superadmin_user(user):
        return 'superadmin'
    return (getattr(user, 'role', None) or '').strip().lower()


def parse_permission_overrides(raw_value) -> dict:
    """Safely parses User.permission_overrides JSON into {'grant': [...], 'revoke': [...]}."""
    if not raw_value:
        return {'grant': [], 'revoke': []}
    try:
        data = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
    except (ValueError, TypeError):
        return {'grant': [], 'revoke': []}
    if not isinstance(data, dict):
        return {'grant': [], 'revoke': []}
    allowed = set(DELEGATABLE_USER_PERMISSIONS.keys())
    grants = sorted({str(p).strip() for p in (data.get('grant') or []) if str(p).strip() in allowed})
    revokes = sorted({str(p).strip() for p in (data.get('revoke') or []) if str(p).strip() in allowed})
    return {'grant': grants, 'revoke': revokes}


def serialize_permission_overrides(grants, revokes) -> str | None:
    allowed = set(DELEGATABLE_USER_PERMISSIONS.keys())
    clean_rev = sorted({str(p).strip() for p in (revokes or []) if str(p).strip() in allowed})
    clean_gr = sorted({str(p).strip() for p in (grants or []) if str(p).strip() in allowed and str(p).strip() not in clean_rev})
    if not clean_gr and not clean_rev:
        return None
    return json.dumps({'grant': clean_gr, 'revoke': clean_rev})


def has_permission(user, permission: str) -> bool:
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    eff_role = get_effective_role(user)
    if eff_role == 'superadmin':
        return True
    overrides = parse_permission_overrides(getattr(user, 'permission_overrides', None))
    if permission in overrides['revoke']:
        return False
    if permission in overrides['grant']:
        return True
    perms = ROLE_PERMISSIONS.get(eff_role, set())
    return permission in perms


def has_any_permission(user, *permissions: str) -> bool:
    return any(has_permission(user, p) for p in permissions)


def can_manage_user(actor, target, new_role: str | None = None, *, allow_self: bool = False) -> tuple[bool, str]:
    """
    Strict privilege-escalation guard for User & Role Management (/admin/users).
    - Regular admin can ONLY manage non-admin/non-superadmin roles (teacher, accountant, editor, content_creator).
    - Regular admin can NEVER create, edit, suspend, or reset another admin or superadmin.
    - Nobody can suspend/demote themselves unless allow_self=True.
    """
    if not actor or not getattr(actor, 'is_authenticated', False):
        return False, 'Authentication required.'

    actor_is_super = is_superadmin_user(actor)
    actor_role = get_effective_role(actor)
    if actor_role not in ('superadmin', 'admin'):
        return False, 'আপনার ইউজার ম্যানেজমেন্টের পারমিশন নেই।'

    if target is not None:
        if not allow_self and getattr(actor, 'id', None) == getattr(target, 'id', None):
            return False, 'নিজের অ্যাকাউন্টের রোল বা স্ট্যাটাস এখানে পরিবর্তন করা যাবে না।'
        target_role = (getattr(target, 'role', None) or '').strip().lower()
        target_is_super = target_role == 'superadmin' or (target_role == 'admin' and getattr(target, 'tenant_id', None) is None)
        if not actor_is_super:
            if target_is_super or target_role in ('admin', 'superadmin'):
                return False, 'নিরাপত্তার কারণে Admin অন্য Admin বা SuperAdmin অ্যাকাউন্ট পরিবর্তন করতে পারবেন না।'
        else:
            if target_is_super and getattr(actor, 'id', None) != getattr(target, 'id', None):
                return False, 'অন্য SuperAdmin অ্যাকাউন্ট পরিবর্তন করা যাবে না।'

    if new_role is not None:
        clean_new = (new_role or '').strip().lower()
        if actor_is_super:
            allowed_roles = MANAGED_INSTITUTION_ROLES + ('admin',)
            if clean_new not in allowed_roles:
                return False, f'অবৈধ রোল নির্বাচন করা হয়েছে: {clean_new}'
        else:
            if clean_new not in MANAGED_INSTITUTION_ROLES:
                return False, 'প্রতিষ্ঠানের Admin শুধুমাত্র Teacher, Accountant, Editor বা Content Creator রোল নির্ধারণ করতে পারবেন।'

    return True, ''


def _wants_json_response() -> bool:
    return bool(
        request.is_json
        or (
            request.accept_mimetypes.best == 'application/json'
            and not request.accept_mimetypes.accept_html
        )
    )


def _redirect_for_role(role):
    r = (role or '').strip().lower()
    try:
        if r == 'accountant':
            return redirect(url_for('accounting.vouchers'))
        if r == 'teacher':
            return redirect(url_for('portal.teacher_dashboard'))
        if r == 'editor':
            return redirect(url_for('website.admin_dashboard'))
        if r == 'content_creator':
            return redirect(url_for('website.admin_notices'))
        if r in ('student', 'parent'):
            return redirect(url_for('portal.parent_dashboard'))
    except Exception:
        pass
    if r in ('editor', 'content_creator'):
        try:
            return redirect(url_for('main.account_password'))
        except Exception:
            pass
    return redirect(url_for('main.index'))


def permission_required(*permissions, any_of: bool = False):
    """Central RBAC decorator enforcing one or more named permissions."""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            wants_json = _wants_json_response()
            if not current_user.is_authenticated:
                if wants_json:
                    return jsonify({'ok': False, 'error': 'Authentication required'}), 401
                flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
                return redirect(url_for('main.login'))

            if any_of:
                ok = any(has_permission(current_user, p) for p in permissions)
            else:
                ok = all(has_permission(current_user, p) for p in permissions)

            if not ok:
                if wants_json:
                    return jsonify({'ok': False, 'error': 'Permission denied'}), 403
                flash("❌ আপনার এই পেজ বা অ্যাকশনটির পারমিশন নেই!", "danger")
                return _redirect_for_role(getattr(current_user, 'role', None))
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = _wants_json_response()
        if not current_user.is_authenticated:
            if wants_json:
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        if getattr(current_user, 'role', None) not in ('admin', 'superadmin'):
            if wants_json:
                return jsonify({'ok': False, 'error': 'Permission denied'}), 403
            flash("❌ আপনার এই পেজটি দেখার পারমিশন নেই!", "danger")
            return _redirect_for_role(getattr(current_user, 'role', None))
        return f(*args, **kwargs)
    return decorated_function


def accountant_or_admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = _wants_json_response()
        if not current_user.is_authenticated:
            if wants_json:
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        if not has_permission(current_user, 'finance.manage'):
            if wants_json:
                return jsonify({'ok': False, 'error': 'Permission denied'}), 403
            flash("❌ আপনার এই হিসাব বা পেমেন্ট পেজটি দেখার পারমিশন নেই!", "danger")
            return _redirect_for_role(getattr(current_user, 'role', None))
        return f(*args, **kwargs)
    return decorated_function


def superadmin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = _wants_json_response()
        if not current_user.is_authenticated:
            if wants_json:
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        if not is_superadmin_user(current_user):
            if wants_json:
                return jsonify({'ok': False, 'error': 'SuperAdmin access required'}), 403
            flash("❌ শুধুমাত্র SuperAdmin এই পেজটি অ্যাক্সেস করতে পারবেন!", "danger")
            return _redirect_for_role(getattr(current_user, 'role', None))
        return f(*args, **kwargs)
    return decorated_function


def staff_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = _wants_json_response()
        if not current_user.is_authenticated:
            if wants_json:
                return jsonify({'ok': False, 'error': 'Authentication required'}), 401
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        role = getattr(current_user, 'role', None)
        if role not in ('admin', 'superadmin', 'teacher'):
            if wants_json:
                return jsonify({'ok': False, 'error': 'Permission denied'}), 403
            flash("❌ শুধুমাত্র অ্যাডমিন বা শিক্ষকরা এই পেজটি দেখতে পারবেন!", "warning")
            return _redirect_for_role(role)
        return f(*args, **kwargs)
    return decorated_function
