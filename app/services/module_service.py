"""
Modular Feature & Pricing Service for SB EduSuite SaaS.

Provides:
- Single source of truth `MODULES` catalog and `PLAN_PRESETS`
- Tenant + RSA license module intersection (`get_effective_modules`)
- Per-request caching on `flask.g._effective_modules_cache` (0 extra SQL queries)
- `@module_required(module_key)` route guard (HTML 403 or JSON 403)
- `calculate_monthly_rate` with NaN/Inf rejection
"""

from collections import OrderedDict
from functools import wraps
import json
import math
import os
from flask import g, has_app_context, has_request_context, jsonify, render_template, request

_MISSING = object()

MODULES = OrderedDict([
    (
        'core',
        {
            'key': 'core',
            'name_en': 'Core Academic & Students',
            'name_bn': 'কোর একাডেমিক ও শিক্ষার্থী',
            'description_en': (
                'Dashboard, student directory, academic setup, teachers, settings, '
                'licensing, audit logs, and backups.'
            ),
            'description_bn': (
                'ড্যাশবোর্ড, শিক্ষার্থী তালিকা, একাডেমিক সেটাপ, শিক্ষক, সেটিংস, '
                'লাইসেন্স, অডিট লগ এবং ব্যাকআপ।'
            ),
            'default_rate_bdt': 500,
            'icon': 'fas fa-graduation-cap',
            'always_on': True,
        },
    ),
    (
        'results_cards',
        {
            'key': 'results_cards',
            'name_en': 'Results, Marksheets & Cards',
            'name_bn': 'রেজাল্ট, মার্কশিট ও কার্ড',
            'description_en': (
                'Marks entry, tabulation sheets, individual & bulk marksheets, '
                'admit/seat cards, 300 DPI ID cards, and certificates.'
            ),
            'description_bn': (
                'নম্বর এন্ট্রি, ট্যাবুলেশন শিট, মার্কশিট, প্রবেশপত্র, আসন বিন্যাস, '
                'আইডি কার্ড এবং প্রশংসাপত্র।'
            ),
            'default_rate_bdt': 500,
            'icon': 'fas fa-award',
            'always_on': False,
        },
    ),
    (
        'website_cms',
        {
            'key': 'website_cms',
            'name_en': 'Public Website & Online Admission',
            'name_bn': 'পাবলিক ওয়েবসাইট ও অনলাইন ভর্তি',
            'description_en': (
                'School CMS pages, notice board, photo gallery, teacher directory, '
                'online admission form, and public result lookup.'
            ),
            'description_bn': (
                'প্রতিষ্ঠানের ওয়েবসাইট, নোটিশ বোর্ড, ফটো গ্যালারি, শিক্ষক তালিকা, '
                'অনলাইন ভর্তি ও পাবলিক রেজাল্ট।'
            ),
            'default_rate_bdt': 400,
            'icon': 'fas fa-globe',
            'always_on': False,
        },
    ),
    (
        'fees_accounting',
        {
            'key': 'fees_accounting',
            'name_en': 'Fees, Receipts & Accounting',
            'name_bn': 'ফি কালেকশন ও হিসাবরক্ষণ',
            'description_en': (
                'Fee collection, dual-copy money receipts, vouchers, account heads, '
                'daily cashbook, monthly ledger, and P&L reports.'
            ),
            'description_bn': (
                'বেতন ও ফি আদায়, মানি রিসিপ্ট, ভাউচার, হিসাব খাত, ক্যাশবুক, '
                'লেজার এবং লাভ-ক্ষতি রিপোর্ট।'
            ),
            'default_rate_bdt': 500,
            'icon': 'fas fa-file-invoice-dollar',
            'always_on': False,
        },
    ),
    (
        'online_payment',
        {
            'key': 'online_payment',
            'name_en': 'Online Payment Gateway',
            'name_bn': 'অনলাইন পেমেন্ট গেটওয়ে',
            'description_en': (
                'SSLCommerz, bKash, Nagad, and Rocket online fee & admission '
                'payment portal with automated receipt verification.'
            ),
            'description_bn': (
                'SSLCommerz, বিকাশ, নগদ ও রকেট অনলাইন ফি ও ভর্তি পেমেন্ট '
                'পোর্টাল এবং স্বয়ংক্রিয় রসিদ।'
            ),
            'default_rate_bdt': 400,
            'icon': 'fas fa-credit-card',
            'always_on': False,
        },
    ),
    (
        'hr_biometric',
        {
            'key': 'hr_biometric',
            'name_en': 'HR, Biometric & Payroll',
            'name_bn': 'এইচআর, বায়োমেট্রিক ও বেতন',
            'description_en': (
                'Staff directory, ZKTeco ADMS biometric device sync, QR check-in, '
                'leave management, and automated payroll payslips.'
            ),
            'description_bn': (
                'শিক্ষক-কর্মচারী প্রোফাইল, বায়োমেট্রিক হাজিরা, কিউআর চেক-ইন, '
                'ছুটি ও বেতন-ভাতা ব্যবস্থাপনা।'
            ),
            'default_rate_bdt': 600,
            'icon': 'fas fa-fingerprint',
            'always_on': False,
        },
    ),
    (
        'portals_pwa',
        {
            'key': 'portals_pwa',
            'name_en': 'Teacher & Parent Portals + PWA',
            'name_bn': 'শিক্ষক-অভিভাবক পোর্টাল ও PWA',
            'description_en': (
                'Dedicated Teacher & Parent/Guardian portals, homework board, '
                'class & exam routines, and mobile PWA support.'
            ),
            'description_bn': (
                'শিক্ষক ও অভিভাবক পোর্টাল, হোমওয়ার্ক, ক্লাস ও পরীক্ষার রুটিন '
                'এবং মোবাইল অ্যাপ অভিজ্ঞতা।'
            ),
            'default_rate_bdt': 400,
            'icon': 'fas fa-mobile-alt',
            'always_on': False,
        },
    ),
    (
        'sms_alerts',
        {
            'key': 'sms_alerts',
            'name_en': 'SMS Alerts & Gateway',
            'name_bn': 'এসএমএস নোটিফিকেশন',
            'description_en': (
                'Automated SMS gateway alerts for attendance, fee receipts, '
                'and result publication notifications.'
            ),
            'description_bn': (
                'হাজিরা, ফি রসিদ ও ফলাফল প্রকাশের তাৎক্ষণিক এসএমএস গেটওয়ে অ্যালার্ট।'
            ),
            'default_rate_bdt': 300,
            'icon': 'fas fa-sms',
            'always_on': False,
        },
    ),
    (
        'voice_push_alerts',
        {
            'key': 'voice_push_alerts',
            'name_en': 'Zero-Cost Voice & Push Alerts',
            'name_bn': 'জিরো-কস্ট ভয়েস ও পুশ অ্যালার্ট',
            'description_en': (
                'Zero-cost Web Push & FCM Bangla voice call alerts for attendance, '
                'fee dues, holidays, notices, and parent invitations.'
            ),
            'description_bn': (
                'কোনো SMS/কল চার্জ ছাড়াই হাজিরা, বকেয়া, ছুটি ও দাওয়াতের বাংলা ভয়েস কল ও পুশ অ্যালার্ট।'
            ),
            'default_rate_bdt': 400,
            'icon': 'fas fa-phone-volume',
            'always_on': False,
        },
    ),
    (
        'multi_branch',
        {
            'key': 'multi_branch',
            'name_en': 'Multi-Branch Management',
            'name_bn': 'মাল্টি-ব্রাঞ্চ ব্যবস্থাপনা',
            'description_en': (
                'Manage multiple campuses/branches with consolidated cross-branch '
                'reporting and instant branch switching.'
            ),
            'description_bn': (
                'একাধিক ক্যাম্পাস/শাখা পরিচালনা, শাখা পরিবর্তন এবং সমন্বিত রিপোর্টিং।'
            ),
            'default_rate_bdt': 700,
            'icon': 'fas fa-code-branch',
            'always_on': False,
        },
    ),
])

ALL_MODULE_KEYS = list(MODULES.keys())

PLAN_PRESETS = OrderedDict([
    (
        'STARTER',
        {
            'key': 'STARTER',
            'name_en': 'Starter',
            'name_bn': 'স্টার্টার',
            'modules': ['core', 'results_cards'],
            'monthly_rate_bdt': 1000,
        },
    ),
    (
        'STANDARD',
        {
            'key': 'STANDARD',
            'name_en': 'Standard',
            'name_bn': 'স্ট্যান্ডার্ড',
            'modules': ['core', 'results_cards', 'website_cms', 'fees_accounting', 'portals_pwa'],
            'monthly_rate_bdt': 2000,
        },
    ),
    (
        'PRO',
        {
            'key': 'PRO',
            'name_en': 'Pro',
            'name_bn': 'প্রো',
            'modules': [
                'core', 'results_cards', 'website_cms', 'fees_accounting',
                'online_payment', 'hr_biometric', 'portals_pwa', 'sms_alerts',
                'voice_push_alerts',
            ],
            'monthly_rate_bdt': 3500,
        },
    ),
    (
        'ENTERPRISE',
        {
            'key': 'ENTERPRISE',
            'name_en': 'Enterprise',
            'name_bn': 'এন্টারপ্রাইজ',
            'modules': list(ALL_MODULE_KEYS),
            'monthly_rate_bdt': 5000,
        },
    ),
    (
        'CUSTOM',
        {
            'key': 'CUSTOM',
            'name_en': 'Custom',
            'name_bn': 'কাস্টম',
            'modules': ['core'],
            'monthly_rate_bdt': None,
        },
    ),
    (
        'TRIAL',
        {
            'key': 'TRIAL',
            'name_en': 'Trial',
            'name_bn': 'ট্রায়াল',
            'modules': None,
            'monthly_rate_bdt': 0,
        },
    ),
    (
        'LIFETIME',
        {
            'key': 'LIFETIME',
            'name_en': 'Lifetime',
            'name_bn': 'লাইফটাইম',
            'modules': None,
            'monthly_rate_bdt': 0,
        },
    ),
])


def parse_enabled_modules(raw) -> list[str] | None:
    """
    Parses a JSON array string, comma-separated string, or iterable of module keys.
    Returns None when raw is None or blank (indicating unrestricted/legacy mode).
    Whenever a non-None list is returned, 'core' is always guaranteed to be included.
    """
    if raw is None:
        return None

    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.startswith('['):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, (list, tuple, set)):
                    items = list(parsed)
                else:
                    items = [text]
            except (ValueError, TypeError):
                items = [p.strip() for p in text.strip('[]').split(',') if p.strip()]
        else:
            items = [p.strip() for p in text.split(',') if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return None

    normalized = {'core'}
    for item in items:
        key = str(item or '').strip().lower()
        if key in MODULES:
            normalized.add(key)

    return [k for k in ALL_MODULE_KEYS if k in normalized]


def parse_module_rates(raw) -> dict[str, float]:
    """
    Parses optional per-module BDT rate overrides from a dict or JSON object string.
    Rejects NaN, Inf, or negative rates with ValueError.
    """
    if raw is None:
        return {}

    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ValueError('Invalid module_rates JSON format.') from exc
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError('module_rates must be a dict or JSON object string.')

    if not isinstance(data, dict):
        raise ValueError('module_rates must be a JSON object mapping module_key -> rate.')

    rates = {}
    for k, v in data.items():
        key = str(k or '').strip().lower()
        if key not in MODULES or v is None or str(v).strip() == '':
            continue
        try:
            val = float(v)
        except (ValueError, TypeError) as exc:
            raise ValueError(f'Invalid rate for module {key!r}.') from exc
        if not math.isfinite(val) or val < 0:
            raise ValueError(f'Module rate for {key!r} must be a finite non-negative number.')
        rates[key] = round(val, 2)
    return rates


def calculate_monthly_rate(
    enabled_modules,
    plan: str = 'CUSTOM',
    custom_rates=None,
    manual_override=None,
) -> float:
    """
    Computes effective monthly BDT rate for a tenant's enabled modules and plan.
    Rejects NaN/Inf/negative values cleanly via ValueError.
    """
    if manual_override is not None and str(manual_override).strip() != '':
        try:
            override_val = float(manual_override)
        except (ValueError, TypeError) as exc:
            raise ValueError('Manual monthly rate override must be a valid number.') from exc
        if not math.isfinite(override_val) or override_val < 0:
            raise ValueError('Manual monthly rate override must be a finite non-negative number.')
        return round(override_val, 2)

    parsed_rates = parse_module_rates(custom_rates) if custom_rates else {}
    plan_upper = (plan or 'CUSTOM').strip().upper()
    mods = parse_enabled_modules(enabled_modules)

    if mods is None:
        if plan_upper in ('TRIAL', 'LIFETIME'):
            return 0.0
        preset = PLAN_PRESETS.get(plan_upper)
        if preset and preset.get('modules'):
            mods = list(preset['modules'])
        else:
            mods = list(ALL_MODULE_KEYS)

    if plan_upper in ('STARTER', 'STANDARD', 'PRO', 'ENTERPRISE'):
        preset = PLAN_PRESETS[plan_upper]
        preset_mods = set(preset['modules'])
        has_custom_for_active = any(
            m in parsed_rates and parsed_rates[m] != float(MODULES[m]['default_rate_bdt'])
            for m in mods
        )
        if set(mods) == preset_mods and not has_custom_for_active:
            return round(float(preset['monthly_rate_bdt']), 2)

    total = 0.0
    for m in mods:
        rate = parsed_rates.get(m, MODULES[m]['default_rate_bdt'])
        total += float(rate)
    return round(total, 2)


def invalidate_module_cache():
    """Clears per-request module resolution cache on flask.g if active."""
    if not has_app_context():
        return
    for attr in (
        '_effective_modules_cache',
        '_effective_modules_lic_key',
        '_effective_modules_tenant_raw',
    ):
        if hasattr(g, attr):
            delattr(g, attr)


def is_dev_all_modules_enabled() -> bool:
    """
    Active-development global rollout switch.
    Defaults to True while the project is in active development so all updates and
    modules work across every tenant and branch. Set SB_DEV_ALL_MODULES=0 when
    enforcing per-tenant / per-branch rollout control from Superadmin.
    """
    raw = (os.environ.get('SB_DEV_ALL_MODULES', '1') or '1').strip().lower()
    return raw not in ('0', 'false', 'no', 'off')


def is_branch_feature_enabled(flag_key: str, branch=None, default: bool = False) -> bool:
    """Checks a per-branch JSON feature flag (e.g. 'beta_updates')."""
    clean_flag = (flag_key or '').strip().lower()
    if not clean_flag:
        return default
    resolved_branch = branch if branch is not None else (getattr(g, 'current_branch', None) if has_app_context() else None)
    if resolved_branch is None:
        return default
    raw = getattr(resolved_branch, 'feature_flags', None)
    if not raw:
        return default
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, dict) and clean_flag in data:
            return bool(data[clean_flag])
    except (ValueError, TypeError):
        pass
    return default


def get_effective_modules(tenant=None, license_info=None, branch=None) -> set[str]:
    """
    Resolves the effective set of enabled module keys for the active/specified tenant,
    branch, and RSA license payload.
    - During active development (SB_DEV_ALL_MODULES=1, default) when no explicit
      tenant/license/branch override is passed: all 9 modules are enabled globally.
    - When SB_DEV_ALL_MODULES=0: intersects tenant modules, license modules, and
      (if set) active branch.enabled_modules, always keeping 'core'.
    Caches result per request on g._effective_modules_cache so repeated template/route
    checks incur zero extra SQL queries.
    """
    if tenant is None and license_info is None and branch is None and is_dev_all_modules_enabled():
        return set(ALL_MODULE_KEYS)

    use_cache = (tenant is None and license_info is None and branch is None and has_app_context())
    req_bid = getattr(g, 'current_branch_id', None) if has_app_context() else None
    if use_cache and has_request_context():
        cache = getattr(g, '_effective_modules_cache', None)
        cached_lic_key = getattr(g, '_effective_modules_lic_key', _MISSING)
        req_tid = getattr(g, 'current_tenant_id', None)
        if isinstance(cache, dict) and cached_lic_key is not _MISSING:
            cache_key = (req_tid, req_bid, cached_lic_key)
            if cache_key in cache:
                return set(cache[cache_key])

    resolved_tenant = (
        tenant
        if tenant is not None
        else (getattr(g, 'current_tenant', None) if has_app_context() else None)
    )
    resolved_branch = (
        branch
        if branch is not None
        else (getattr(g, 'current_branch', None) if has_app_context() else None)
    )
    branch_id = getattr(resolved_branch, 'id', None) if resolved_branch is not None else req_bid
    tenant_id = (
        getattr(g, 'current_tenant_id', None)
        if (tenant is None and has_app_context() and getattr(g, 'current_tenant_id', None) is not None)
        else (getattr(resolved_tenant, 'id', None) if resolved_tenant is not None else None)
    )
    tenant_raw_mods = getattr(resolved_tenant, 'enabled_modules', None) if resolved_tenant is not None else None

    if license_info is None:
        env_key = os.environ.get('SB_LICENSE_KEY', '').strip()
        from app import db
        from app.services.license_service import get_license_status
        from app.services.tenant_service import get_tenant_setting

        setting = get_tenant_setting(tenant_id) if has_app_context() else None
        lic_key_val = (
            env_key
            or ((getattr(setting, 'license_key', None) or '').strip() if setting else '')
            or None
        )
        if use_cache:
            cache = getattr(g, '_effective_modules_cache', None)
            cached_tenant_raw = getattr(g, '_effective_modules_tenant_raw', _MISSING)
            if (
                isinstance(cache, dict)
                and cached_tenant_raw == tenant_raw_mods
                and (tenant_id, branch_id, lic_key_val) in cache
            ):
                return set(cache[(tenant_id, branch_id, lic_key_val)])

        resolved_license = get_license_status(setting=setting, db_ext=db)
    else:
        resolved_license = license_info
        lic_key_val = None

    tenant_mods = parse_enabled_modules(tenant_raw_mods)
    lic_mods_raw = resolved_license.get('modules') if isinstance(resolved_license, dict) else None
    lic_mods = parse_enabled_modules(lic_mods_raw)

    if tenant_mods is None and lic_mods is None:
        effective = set(ALL_MODULE_KEYS)
    elif tenant_mods is not None and lic_mods is not None:
        effective = (set(tenant_mods) & set(lic_mods)) | {'core'}
    elif tenant_mods is not None:
        effective = set(tenant_mods) | {'core'}
    else:
        effective = set(lic_mods) | {'core'}

    # Apply per-branch module restriction when configured
    branch_raw_mods = getattr(resolved_branch, 'enabled_modules', None) if resolved_branch is not None else None
    branch_mods = parse_enabled_modules(branch_raw_mods)
    if branch_mods is not None:
        effective = (effective & set(branch_mods)) | {'core'}

    if use_cache:
        cache = getattr(g, '_effective_modules_cache', None)
        if not isinstance(cache, dict):
            cache = {}
            g._effective_modules_cache = cache
        g._effective_modules_lic_key = lic_key_val
        g._effective_modules_tenant_raw = tenant_raw_mods
        cache[(tenant_id, branch_id, lic_key_val)] = set(effective)

    return effective


def is_module_enabled(module_key: str, tenant=None, license_info=None, branch=None) -> bool:
    """Returns True if module_key is 'core' or present in the effective module set."""
    clean_key = (module_key or '').strip().lower()
    if clean_key == 'core':
        return True
    return clean_key in get_effective_modules(tenant=tenant, license_info=license_info, branch=branch)


def _wants_json_response() -> bool:
    if request.is_json or request.args.get('format') == 'json':
        return True
    best = request.accept_mimetypes.best
    return best == 'application/json' and not request.accept_mimetypes.accept_html


def module_required(module_key: str):
    """
    Decorator enforcing that `module_key` is active for the current tenant/license.
    Apply AFTER `@login_required` on authenticated routes so unauthenticated requests
    still redirect to login instead of returning 403.
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not is_module_enabled(module_key):
                if _wants_json_response():
                    return jsonify({
                        'ok': False,
                        'error': 'Module not enabled for this institution',
                        'module': module_key,
                    }), 403
                return render_template(
                    'module_disabled.html',
                    module_key=module_key,
                    module_info=MODULES.get(module_key),
                    tenant=getattr(g, 'current_tenant', None),
                ), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def inject_module_context():
    """Template context processor exposing module helpers and metadata."""
    return {
        'enabled_modules': get_effective_modules(),
        'module_enabled': is_module_enabled,
        'branch_feature_enabled': is_branch_feature_enabled,
        'all_modules_meta': MODULES,
        'plan_presets': PLAN_PRESETS,
        'dev_all_modules_mode': is_dev_all_modules_enabled(),
    }
