"""
Zero-dependency Security & Production Hardening helpers for SB EduSuite:
- Cryptographic CSRF protection (auto-injects token into HTML POST forms & validates headers/form fields)
- Thread-safe sliding-window Rate Limiter for login & public forms
- Defensive HTTP Security Headers
"""

from collections import deque
import re
import secrets
import threading
import time

from flask import abort, g, jsonify, render_template, request, session

# External webhook / biometric push endpoints that cannot carry a browser CSRF token
CSRF_EXEMPT_ENDPOINTS = frozenset({
    'hr.iclock_cdata_handshake',
    'hr.iclock_cdata_push',
    'hr.iclock_getrequest',
    'payments.sslc_success',
    'payments.sslc_fail',
    'payments.sslc_cancel',
    'payments.sslc_ipn',
    'voice_alerts.register_android',
    'voice_alerts.ack_alert',
})

# Per-endpoint rate limits: (max_requests, window_seconds)
RATE_LIMIT_RULES = {
    'main.login': (12, 300),
    'main.forgot_password': (8, 600),
    'main.reset_password': (10, 600),
    'portal.parent_dashboard': (15, 300),
    'website.admission': (10, 600),
    'main.public_home': (40, 60),
    'website.results': (40, 60),
    'voice_alerts.register_android': (15, 300),
    'voice_alerts.ack_alert': (60, 60),
    'voice_alerts.subscribe_web_push': (20, 300),
}

_SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS', 'TRACE'})
_FORM_POST_RE = re.compile(
    r'(<form\b[^>]*\bmethod\s*=\s*["\']?post["\']?[^>]*>)',
    re.IGNORECASE,
)
_BODY_END_RE = re.compile(r'</body>', re.IGNORECASE)


class _SlidingWindowLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._buckets = {}

    def is_allowed(self, key: str, limit: int, window_sec: int) -> bool:
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            # Periodic lightweight cleanup to keep memory bounded
            if len(self._buckets) > 2000:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] < cutoff]
                for k in stale[:500]:
                    self._buckets.pop(k, None)
            return True


_limiter = _SlidingWindowLimiter()


def get_csrf_token() -> str:
    """Returns the current session CSRF token, generating one if absent."""
    token = session.get('_csrf_token')
    if not token or not isinstance(token, str) or len(token) < 32:
        token = secrets.token_hex(32)
        session['_csrf_token'] = token
    return token


def _client_ip() -> str:
    # ProxyFix already normalizes request.remote_addr safely from trusted hops.
    return (request.remote_addr or 'unknown').strip()


def _wants_json() -> bool:
    if request.is_json or (request.path or '').startswith('/api/'):
        return True
    accept = (request.headers.get('Accept') or '').lower()
    return 'application/json' in accept and 'text/html' not in accept


def register_security_hooks(app):
    """Registers CSRF, Rate Limiting, Security Headers, and Bilingual Error Pages."""
    app.jinja_env.globals['csrf_token'] = get_csrf_token

    @app.before_request
    def _security_before_request():
        if app.config.get('TESTING'):
            return None

        endpoint = request.endpoint or ''

        # 1. Rate limiting for POST on login & public forms
        if request.method == 'POST' and endpoint in RATE_LIMIT_RULES:
            max_req, window_sec = RATE_LIMIT_RULES[endpoint]
            key = f"{endpoint}:{_client_ip()}"
            if not _limiter.is_allowed(key, max_req, window_sec):
                abort(429)

        # 2. CSRF protection on all non-safe browser requests
        if (
            app.config.get('SB_CSRF_ENABLED', True)
            and request.method not in _SAFE_METHODS
            and endpoint not in CSRF_EXEMPT_ENDPOINTS
            and not endpoint.startswith('static')
        ):
            expected = session.get('_csrf_token')
            if not expected:
                abort(403)
            provided = (
                request.form.get('_csrf_token')
                or request.headers.get('X-CSRF-Token')
                or request.headers.get('X-CSRFToken')
                or ''
            )
            if not provided or not secrets.compare_digest(str(expected), str(provided)):
                abort(403)
        return None

    @app.after_request
    def _security_after_request(response):
        # Defensive security headers
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')

        if app.config.get('TESTING'):
            return response

        # Seamlessly inject CSRF token into HTML POST forms and fetch() wrapper
        mimetype = (response.mimetype or '').lower()
        if (
            app.config.get('SB_CSRF_ENABLED', True)
            and mimetype == 'text/html'
            and response.status_code in (200, 400, 401, 403, 404, 422, 429, 500)
            and not response.direct_passthrough
        ):
            try:
                token = get_csrf_token()
                body = response.get_data(as_text=True)
                if '<form' in body.lower():
                    hidden_input = f'<input type="hidden" name="_csrf_token" value="{token}">'

                    def _inject_token(match):
                        tag = match.group(1)
                        return f"{tag}{hidden_input}"

                    body = _FORM_POST_RE.sub(_inject_token, body)

                if '</body>' in body.lower() and 'data-sb-csrf-js' not in body:
                    csrf_js = (
                        f'<meta name="csrf-token" content="{token}">'
                        '<script data-sb-csrf-js="1">(function(){'
                        f'var t="{token}";'
                        'if(window.fetch){var _f=window.fetch;window.fetch=function(u,o){'
                        'o=o||{};var m=(o.method||"GET").toUpperCase();'
                        'if(m!=="GET"&&m!=="HEAD"&&m!=="OPTIONS"){'
                        'var h=new Headers(o.headers||{});'
                        'if(!h.has("X-CSRF-Token"))h.set("X-CSRF-Token",t);'
                        'o.headers=h;}return _f.call(this,u,o);};}'
                        '})();</script>'
                    )
                    body = _BODY_END_RE.sub(csrf_js + '</body>', body, count=1)

                response.set_data(body)
                if 'Content-Length' in response.headers:
                    response.headers['Content-Length'] = str(len(body.encode('utf-8')))
            except Exception:
                pass

        return response

    def _render_error(code: int, title_en: str, title_bn: str, msg_en: str, msg_bn: str):
        if _wants_json():
            return jsonify({'ok': False, 'error': title_en, 'message': msg_en, 'status': code}), code
        try:
            lang = session.get('lang', 'en')
        except Exception:
            lang = 'en'
        is_bn = (lang == 'bn')
        return render_template(
            'errors/error.html',
            error_code=code,
            error_title=title_bn if is_bn else title_en,
            error_message=msg_bn if is_bn else msg_en,
            is_bn=is_bn,
        ), code

    @app.errorhandler(403)
    def _handle_403(e):
        return _render_error(
            403,
            'Access Forbidden',
            'প্রবেশাধিকার সংরক্ষিত (403)',
            'Your session token expired or you do not have permission to perform this action. Please refresh the page and try again.',
            'আপনার সেশন টোকেনের মেয়াদ শেষ হয়েছে অথবা এই কাজের অনুমতি নেই। অনুগ্রহ করে পেজটি রিফ্রেশ করে আবার চেষ্টা করুন।',
        )

    @app.errorhandler(404)
    def _handle_404(e):
        return _render_error(
            404,
            'Page Not Found',
            'পেজটি পাওয়া যায়নি (404)',
            'The page you are looking for does not exist or may have been moved.',
            'আপনি যে পেজটি খুঁজছেন তা পাওয়া যায়নি বা সরিয়ে নেওয়া হয়েছে।',
        )

    @app.errorhandler(429)
    def _handle_429(e):
        return _render_error(
            429,
            'Too Many Requests',
            'অতিরিক্ত অনুরোধ (429)',
            'Too many attempts in a short time. Please wait a few minutes and try again.',
            'অল্প সময়ে অতিরিক্ত চেষ্টা করা হয়েছে। অনুগ্রহ করে কয়েক মিনিট অপেক্ষা করে আবার চেষ্টা করুন।',
        )

    @app.errorhandler(500)
    def _handle_500(e):
        try:
            from app import db
            db.session.rollback()
        except Exception:
            pass
        return _render_error(
            500,
            'Internal Server Error',
            'সার্ভার ত্রুটি (500)',
            'Something went wrong on our side. Please try again in a moment.',
            'সার্ভারে সাময়িক সমস্যা হয়েছে। অনুগ্রহ করে একটু পর আবার চেষ্টা করুন।',
        )
