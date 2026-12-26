"""
Phase 5: Platform Governance, Dynamic Footer/Copyright, Maintenance Mode,
Global Announcement Banner & Technical Delegation Service.
"""

from datetime import datetime
from urllib.parse import urlparse

from sqlalchemy import text
from flask import g, has_app_context, redirect, render_template, request, session, url_for, flash
from flask_login import current_user

from app import db
from app.models import (
    CommitteeGroup,
    CommitteeMember,
    PlatformSetting,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
)
from app.services.auth_service import has_permission, is_superadmin_user
from app.services.i18n import get_current_lang
from app.services.module_service import is_module_enabled
from app.services.tenant_service import get_tenant_setting, scope_model_query


def sanitize_safe_url(raw_url: str | None) -> str | None:
    url = (raw_url or '').strip()
    if not url:
        return None
    if url.startswith('/') and not url.startswith('//'):
        return url[:255]
    parsed = urlparse(url)
    if parsed.scheme in ('http', 'https') and parsed.netloc:
        return url[:255]
    return None


def get_platform_setting() -> PlatformSetting:
    """Returns (and idempotently seeds) the singleton master-DB PlatformSetting row."""
    if has_app_context():
        cached = getattr(g, '_platform_setting', None)
        if cached is not None:
            return cached

    ps = PlatformSetting.query.order_by(PlatformSetting.id.asc()).first()
    if not ps:
        ps = PlatformSetting(
            copyright_year_mode='auto',
            show_powered_by=True,
            powered_by_name='SB EduSuite',
            show_platform_link=True,
            show_developer_credit=True,
            developer_name='Siam Billah',
            developer_url='https://github.com/siambillah',
            maintenance_enabled=False,
            announcement_enabled=False,
            announcement_level='info',
        )
        db.session.add(ps)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            ps = PlatformSetting.query.order_by(PlatformSetting.id.asc()).first() or ps

    if has_app_context():
        g._platform_setting = ps
    return ps


def invalidate_platform_setting_cache():
    if has_app_context() and hasattr(g, '_platform_setting'):
        g._platform_setting = None


def get_effective_footer_config(setting=None, platform=None, lang: str | None = None) -> dict:
    """
    Computes the effective footer, copyright year, white-label, and developer credit
    settings by merging Global PlatformSetting with optional Per-Tenant SystemSetting overrides.
    """
    if platform is None:
        try:
            platform = get_platform_setting()
        except Exception:
            platform = None
    if setting is None:
        try:
            setting = _get_cached_request_setting()
        except Exception:
            setting = None
    lang = (lang or get_current_lang() or 'en').strip().lower()

    current_year_str = str(datetime.now().year)

    # 1. Copyright year resolution (global default -> tenant override if enabled)
    g_year_mode = (getattr(platform, 'copyright_year_mode', None) or 'auto').strip().lower()
    g_year_text = (getattr(platform, 'copyright_year_text', None) or '').strip()

    use_tenant_override = bool(setting and getattr(setting, 'footer_override_enabled', False))
    eff_year_mode = g_year_mode
    eff_year_text = g_year_text
    if use_tenant_override:
        t_mode = (getattr(setting, 'copyright_year_mode', None) or '').strip().lower()
        t_text = (getattr(setting, 'copyright_year_text', None) or '').strip()
        if t_mode in ('auto', 'manual'):
            eff_year_mode = t_mode
            eff_year_text = t_text

    if eff_year_mode == 'manual' and eff_year_text:
        copyright_year = eff_year_text
    else:
        copyright_year = current_year_str

    # 2. Custom copyright text (tenant override > global custom > None -> templates fall back to school_name)
    custom_text = None
    if use_tenant_override:
        t_txt = (getattr(setting, 'footer_custom_text_bn', None) or '').strip() if lang == 'bn' else ''
        if not t_txt:
            t_txt = (getattr(setting, 'footer_custom_text', None) or '').strip()
        if not t_txt and lang != 'bn':
            t_txt = (getattr(setting, 'footer_custom_text_bn', None) or '').strip()
        if t_txt:
            custom_text = t_txt
    if not custom_text and platform is not None:
        g_txt = (getattr(platform, 'footer_copyright_text_bn', None) or '').strip() if lang == 'bn' else ''
        if not g_txt:
            g_txt = (getattr(platform, 'footer_copyright_text', None) or '').strip()
        if not g_txt and lang != 'bn':
            g_txt = (getattr(platform, 'footer_copyright_text_bn', None) or '').strip()
        if g_txt:
            custom_text = g_txt

    # 3. White-label visibility flags
    show_powered_by = True if platform is None or platform.show_powered_by is None else bool(platform.show_powered_by)
    show_platform_link = True if platform is None or platform.show_platform_link is None else bool(platform.show_platform_link)
    show_developer_credit = True if platform is None or platform.show_developer_credit is None else bool(platform.show_developer_credit)

    if setting is not None:
        if bool(getattr(setting, 'hide_powered_by', False)):
            show_powered_by = False
        if bool(getattr(setting, 'hide_platform_link', False)):
            show_platform_link = False
        if bool(getattr(setting, 'hide_developer_credit', False)):
            show_developer_credit = False

    powered_by_name = (getattr(platform, 'powered_by_name', None) or 'SB EduSuite').strip() or 'SB EduSuite'
    powered_by_url = sanitize_safe_url(getattr(platform, 'powered_by_url', None))
    developer_name = (getattr(platform, 'developer_name', None) or 'Siam Billah').strip() or 'Siam Billah'
    developer_url = sanitize_safe_url(getattr(platform, 'developer_url', None)) or 'https://github.com/siambillah'

    return {
        'copyright_year': copyright_year,
        'copyright_year_mode': eff_year_mode,
        'custom_text': custom_text,
        'show_powered_by': show_powered_by,
        'powered_by_name': powered_by_name,
        'powered_by_url': powered_by_url,
        'show_platform_link': show_platform_link,
        'show_developer_credit': show_developer_credit,
        'developer_name': developer_name,
        'developer_url': developer_url,
    }


def get_active_announcement(platform=None, lang: str | None = None) -> dict | None:
    if platform is None:
        try:
            platform = get_platform_setting()
        except Exception:
            return None
    if not platform or not getattr(platform, 'announcement_enabled', False):
        return None
    lang = (lang or get_current_lang() or 'en').strip().lower()
    text_en = (getattr(platform, 'announcement_text', None) or '').strip()
    text_bn = (getattr(platform, 'announcement_text_bn', None) or '').strip()
    message = (text_bn or text_en) if lang == 'bn' else (text_en or text_bn)
    if not message:
        return None
    level = (getattr(platform, 'announcement_level', None) or 'info').strip().lower()
    if level not in ('info', 'warning', 'danger', 'success'):
        level = 'info'
    return {
        'level': level,
        'text': message,
        'link_url': sanitize_safe_url(getattr(platform, 'announcement_link_url', None)),
        'link_label': (getattr(platform, 'announcement_link_label', None) or '').strip() or None,
    }


def is_maintenance_active(setting=None, platform=None, lang: str | None = None) -> tuple[bool, dict]:
    if platform is None:
        try:
            platform = get_platform_setting()
        except Exception:
            platform = None
    if setting is None:
        try:
            setting = _get_cached_request_setting()
        except Exception:
            setting = None
    lang = (lang or get_current_lang() or 'en').strip().lower()

    global_on = bool(platform and getattr(platform, 'maintenance_enabled', False))
    tenant_on = bool(setting and getattr(setting, 'maintenance_enabled', False))
    if not (global_on or tenant_on):
        return False, {}

    if tenant_on and not global_on:
        scope = 'tenant'
        title = 'সাইট রক্ষণাবেক্ষণ চলছে' if lang == 'bn' else 'Scheduled Maintenance'
        msg_en = (getattr(setting, 'maintenance_message', None) or '').strip()
        msg_bn = (getattr(setting, 'maintenance_message_bn', None) or '').strip()
        message = (msg_bn or msg_en) if lang == 'bn' else (msg_en or msg_bn)
        eta = None
    else:
        scope = 'platform'
        t_en = (getattr(platform, 'maintenance_title', None) or '').strip()
        t_bn = (getattr(platform, 'maintenance_title_bn', None) or '').strip()
        title = (t_bn or t_en or 'প্ল্যাটফর্ম রক্ষণাবেক্ষণ চলছে') if lang == 'bn' else (t_en or t_bn or 'Scheduled Platform Maintenance')
        msg_en = (getattr(platform, 'maintenance_message', None) or '').strip()
        msg_bn = (getattr(platform, 'maintenance_message_bn', None) or '').strip()
        message = (msg_bn or msg_en) if lang == 'bn' else (msg_en or msg_bn)
        eta = (getattr(platform, 'maintenance_eta', None) or '').strip() or None

    if not message:
        message = (
            'সিস্টেম আপগ্রেড ও রক্ষণাবেক্ষণের কাজ চলছে। অনুগ্রহ করে কিছুক্ষণ পর আবার চেষ্টা করুন।'
            if lang == 'bn'
            else 'We are currently performing scheduled upgrades and maintenance. Please check back shortly.'
        )
    return True, {'scope': scope, 'title': title, 'message': message, 'eta': eta}


# =========================================================
# TECHNICAL & DANGER-ZONE GOVERNANCE CAPABILITY HELPERS
# =========================================================
def can_manage_technical_seo(user, setting=None) -> bool:
    if is_superadmin_user(user):
        return True
    if not user or getattr(user, 'role', None) != 'admin':
        return False
    st = setting if setting is not None else get_tenant_setting()
    return bool(st and getattr(st, 'allow_admin_technical_seo', False))


def can_manage_integrations(user, setting=None) -> bool:
    if is_superadmin_user(user):
        return True
    if not user or getattr(user, 'role', None) != 'admin':
        return False
    st = setting if setting is not None else get_tenant_setting()
    return bool(st and getattr(st, 'allow_admin_integrations', False))


def can_manage_nav_json(user, setting=None) -> bool:
    if is_superadmin_user(user):
        return True
    if not user or getattr(user, 'role', None) != 'admin':
        return False
    st = setting if setting is not None else get_tenant_setting()
    return bool(st and getattr(st, 'allow_admin_nav_json', False))


def can_restore_backup(user, setting=None) -> bool:
    if is_superadmin_user(user):
        return True
    if not user or getattr(user, 'role', None) != 'admin':
        return False
    st = setting if setting is not None else get_tenant_setting()
    return bool(st and getattr(st, 'allow_admin_backup_restore', False))


def can_access_danger_zone(user) -> bool:
    """Factory Reset & Load Demo Data are ALWAYS SuperAdmin-only."""
    return is_superadmin_user(user)


def get_governance_capabilities(user, setting=None) -> dict:
    st = setting if setting is not None else get_tenant_setting()
    return {
        'is_superadmin': is_superadmin_user(user),
        'technical_seo': can_manage_technical_seo(user, st),
        'integrations': can_manage_integrations(user, st),
        'nav_json': can_manage_nav_json(user, st),
        'backup_restore': can_restore_backup(user, st),
        'danger_zone': can_access_danger_zone(user),
    }


def count_pending_editorial_reviews() -> int:
    """Counts pending_review CMS items for the current tenant in a SINGLE SQL query (zero N+1 overhead)."""
    if has_app_context():
        cached = getattr(g, '_pending_review_count', None)
        if cached is not None:
            return cached
        if not is_module_enabled('website_cms'):
            g._pending_review_count = 0
            return 0

    tid = getattr(g, 'current_tenant_id', None) if has_app_context() else None
    tenant = getattr(g, 'current_tenant', None) if has_app_context() else None
    is_default_t = (tenant is not None and tenant.slug == 'default') or (tid == 1)

    if tid is None:
        t_cond = "1=1"
        params = {}
    elif is_default_t:
        t_cond = "(tenant_id = :tid OR tenant_id IS NULL)"
        params = {'tid': int(tid)}
    else:
        t_cond = "tenant_id = :tid"
        params = {'tid': int(tid)}

    sql = text(
        f"SELECT "
        f"(SELECT COUNT(*) FROM website_notice WHERE review_status = 'pending_review' AND deleted_at IS NULL AND {t_cond}) + "
        f"(SELECT COUNT(*) FROM website_page WHERE review_status = 'pending_review' AND deleted_at IS NULL AND {t_cond}) + "
        f"(SELECT COUNT(*) FROM website_gallery WHERE review_status = 'pending_review' AND deleted_at IS NULL AND {t_cond}) + "
        f"(SELECT COUNT(*) FROM committee_group WHERE review_status = 'pending_review' AND deleted_at IS NULL AND {t_cond}) + "
        f"(SELECT COUNT(*) FROM committee_member WHERE review_status = 'pending_review' AND deleted_at IS NULL AND {t_cond})"
    )
    try:
        total = int(db.session.execute(sql, params).scalar() or 0)
    except Exception:
        total = 0

    if has_app_context():
        g._pending_review_count = total
    return total


# =========================================================
# REQUEST MIDDLEWARE & CONTEXT PROCESSOR
# =========================================================
def enforce_maintenance_and_security_guards():
    """
    Before-request hook running AFTER resolve_tenant_and_branch:
    1. Enforces Global & Per-Tenant Maintenance Mode (allowing SuperAdmin bypass & login).
    2. Enforces `must_change_password` on authenticated users until they update their password.
    """
    ep = request.endpoint or ''
    path = request.path or ''

    # Always allow static assets & uploads
    if ep == 'static' or ep == 'serve_writable_uploads' or path.startswith('/static/'):
        return None

    # 1. Maintenance Mode Guard
    is_impersonating = bool(session.get('_impersonator'))
    maint_allowed_eps = {
        'main.login',
        'main.logout',
        'main.set_lang',
        'main.forgot_password',
        'main.reset_password',
        'main.pwa_manifest',
        'main.pwa_icon',
        'main.pwa_sw',
        'superadmin.exit_impersonation',
        'phase7.verify_2fa',
    }
    if not (ep in maint_allowed_eps or ep.startswith('superadmin.') or is_superadmin_user(current_user) or is_impersonating):
        try:
            active, info = is_maintenance_active()
        except Exception:
            active, info = False, {}
        if active:
            resp = render_template(
                'maintenance.html',
                maintenance=info,
                tenant=getattr(g, 'current_tenant', None),
            )
            return resp, 503, {'Retry-After': '3600'}

    # 2. Force Password Change Guard (skip when SuperAdmin is impersonating for support)
    if (not is_impersonating) and getattr(current_user, 'is_authenticated', False) and getattr(current_user, 'must_change_password', False):
        pw_allowed_eps = {
            'main.account_password',
            'portal.teacher_change_password',
            'main.logout',
            'main.set_lang',
            'main.pwa_manifest',
            'main.pwa_icon',
            'main.pwa_sw',
            'superadmin.exit_impersonation',
        }
        if ep not in pw_allowed_eps:
            flash(
                '🔐 নিরাপত্তার জন্য অনুগ্রহ করে প্রথমে আপনার নিজের নতুন পাসওয়ার্ড সেট করুন।',
                'warning',
            )
            return redirect(url_for('main.account_password'))

    return None


def _get_cached_request_setting():
    if has_app_context():
        if hasattr(g, '_gov_tenant_setting_loaded'):
            return getattr(g, '_gov_tenant_setting', None)
        st = get_tenant_setting()
        g._gov_tenant_setting = st
        g._gov_tenant_setting_loaded = True
        return st
    return get_tenant_setting()


def inject_governance_context():
    """Template context processor exposing footer_cfg, platform_announcement, gov_caps, RBAC helpers & review counts."""
    try:
        ps = get_platform_setting()
    except Exception:
        ps = None
    try:
        st = _get_cached_request_setting()
    except Exception:
        st = None
    lang = get_current_lang()
    footer_cfg = get_effective_footer_config(setting=st, platform=ps, lang=lang)
    announcement = get_active_announcement(platform=ps, lang=lang)
    gov_caps = get_governance_capabilities(current_user, setting=st)

    pending_review_count = 0
    if getattr(current_user, 'is_authenticated', False) and has_permission(current_user, 'cms.review'):
        pending_review_count = count_pending_editorial_reviews()

    return {
        'platform_settings': ps,
        'footer_cfg': footer_cfg,
        'platform_announcement': announcement,
        'gov_caps': gov_caps,
        'has_perm': lambda perm: has_permission(current_user, perm),
        'pending_review_count': pending_review_count,
        'impersonator_info': session.get('_impersonator'),
    }
