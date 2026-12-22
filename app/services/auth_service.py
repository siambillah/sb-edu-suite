from functools import wraps
from flask import flash, jsonify, redirect, request, url_for
from flask_login import current_user


def _redirect_for_role(role):
    try:
        if role == 'accountant':
            return redirect(url_for('accounting.vouchers'))
        if role in ('student', 'parent'):
            return redirect(url_for('portal.parent_dashboard'))
    except Exception:
        pass
    return redirect(url_for('main.index'))


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        if getattr(current_user, 'role', None) not in ('admin', 'superadmin'):
            flash("❌ আপনার এই পেজটি দেখার পারমিশন নেই!", "danger")
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def accountant_or_admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        if getattr(current_user, 'role', None) not in ('admin', 'superadmin', 'accountant'):
            flash("❌ আপনার এই হিসাব বা পেমেন্ট পেজটি দেখার পারমিশন নেই!", "danger")
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def superadmin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("অনুগ্রহ করে প্রথমে লগইন করুন।", "warning")
            return redirect(url_for('main.login'))
        role = getattr(current_user, 'role', None)
        tenant_id = getattr(current_user, 'tenant_id', None)
        if not (role == 'superadmin' or (role == 'admin' and tenant_id is None)):
            flash("❌ শুধুমাত্র SuperAdmin এই পেজটি অ্যাক্সেস করতে পারবেন!", "danger")
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def staff_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        wants_json = request.is_json or (
            request.accept_mimetypes.best == 'application/json'
            and not request.accept_mimetypes.accept_html
        )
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

