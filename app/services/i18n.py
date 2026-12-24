import json
import os
from flask import session, has_request_context, has_app_context
from flask_login import current_user
from app.paths import get_bundle_root

_BN_DIGITS_MAP = str.maketrans('0123456789', '০১২৩৪৫৬৭৮৯')
_TRANSLATIONS_CACHE = None


def _load_bn_translations() -> dict:
    global _TRANSLATIONS_CACHE
    if _TRANSLATIONS_CACHE is not None:
        return _TRANSLATIONS_CACHE

    path = os.path.join(get_bundle_root(), 'app', 'translations', 'bn.json')
    if not os.path.isfile(path):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'translations', 'bn.json')

    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            if isinstance(data, dict):
                _TRANSLATIONS_CACHE = data
                return _TRANSLATIONS_CACHE
    except Exception:
        pass
    _TRANSLATIONS_CACHE = {}
    return _TRANSLATIONS_CACHE


def get_current_lang() -> str:
    """Returns 'en' or 'bn'. Priority: session['lang'] -> current_user.preferred_lang -> SystemSetting.language -> 'en'."""
    if has_request_context():
        sess_lang = session.get('lang')
        if sess_lang in ('en', 'bn'):
            return sess_lang

        if getattr(current_user, 'is_authenticated', False):
            user_lang = getattr(current_user, 'preferred_lang', None)
            if user_lang in ('en', 'bn'):
                return user_lang

    if has_app_context():
        try:
            from app.services.tenant_service import get_tenant_setting
            setting = get_tenant_setting()
            if setting and getattr(setting, 'language', None) in ('en', 'bn'):
                return setting.language
        except Exception:
            pass

    return 'en'


def translate(key: str, default: str | None = None, lang: str | None = None, **kwargs) -> str:
    """Translates key to current (or explicit) language; supports optional .format(**kwargs)."""
    if key is None:
        return ''
    key_str = str(key)
    active_lang = lang if lang in ('en', 'bn') else get_current_lang()
    fallback = default if default is not None else key_str

    if active_lang == 'bn':
        translations = _load_bn_translations()
        text = translations.get(key_str)
        if text is None and default is not None:
            text = translations.get(default)
        if text is None:
            text = fallback
    else:
        text = fallback

    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


_ = translate
t = translate


def to_bn_digits(value) -> str:
    """Converts ASCII digits 0-9 in value to Bengali digits ০-৯."""
    if value is None:
        return ''
    return str(value).translate(_BN_DIGITS_MAP)


def format_num(value, lang: str | None = None) -> str:
    """Formats numbers/strings with Bengali digits when lang == 'bn'."""
    if value is None:
        return ''
    active_lang = lang if lang in ('en', 'bn') else get_current_lang()
    s = str(value)
    return to_bn_digits(s) if active_lang == 'bn' else s


def format_currency(amount, lang: str | None = None) -> str:
    """Formats currency in BDT (৳) with Bengali digits when lang == 'bn'."""
    try:
        val = float(amount or 0)
    except (ValueError, TypeError):
        val = 0.0

    if val.is_integer():
        num_str = f"{int(val):,}"
    else:
        num_str = f"{val:,.2f}"

    active_lang = lang if lang in ('en', 'bn') else get_current_lang()
    if active_lang == 'bn':
        return f"৳{to_bn_digits(num_str)}"
    return f"৳{num_str}"


def translate_flash(message: str, lang: str | None = None) -> str:
    """Translates Flask flash messages bidirectionally between EN and BN."""
    if message is None:
        return ''
    active_lang = lang if lang in ('en', 'bn') else get_current_lang()
    try:
        from app.services.flash_i18n import translate_flash_message
        bn_dict = _load_bn_translations() if active_lang == 'bn' else None
        return translate_flash_message(str(message), active_lang, fallback_dict=bn_dict)
    except Exception:
        return str(message)


def inject_i18n_context():
    """Context processor exposing i18n helpers and current_lang to templates."""
    return {
        '_': translate,
        't': translate,
        't_flash': translate_flash,
        'to_bn_digits': to_bn_digits,
        'format_num': format_num,
        'format_currency': format_currency,
        'current_lang': get_current_lang(),
    }
