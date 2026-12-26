import json
import urllib.error
import urllib.parse
import urllib.request
from flask import g, has_app_context
from app import db
from app.models import NotificationLog, SchoolTenant
from app.services.license_service import get_license_status
from app.services.module_service import is_module_enabled
from app.services.tenant_service import get_tenant_setting


def send_sms(recipient, message, setting=None, tenant_id=None, branch_id=None) -> NotificationLog:
    """
    Logs an SMS notification in NotificationLog and, if setting.sms_gateway_url is configured
    and the `sms_alerts` module is enabled for the tenant, dispatches an HTTP GET/POST request
    safely with timeout=3 without ever raising on gateway failure.
    """
    rec_str = str(recipient or '').strip()[:40]
    msg_str = str(message or '').strip()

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

    lic_info = get_license_status(setting=setting, db_ext=db) if setting is not None else None
    if not is_module_enabled('sms_alerts', tenant=tenant_obj, license_info=lic_info):
        log_entry = NotificationLog(
            tenant_id=tenant_id,
            branch_id=branch_id,
            channel='sms',
            recipient=rec_str or 'unknown',
            message=msg_str,
            status='disabled',
            provider_response='Skipped: sms_alerts module disabled for tenant',
        )
        db.session.add(log_entry)
        db.session.commit()
        return log_entry

    gateway_url = str(getattr(setting, 'sms_gateway_url', '') or '').strip() if setting else ''
    api_key = str(getattr(setting, 'sms_api_key', '') or '').strip() if setting else ''

    status = 'logged'
    provider_response = 'Logged locally (no SMS gateway URL configured)'

    if gateway_url and rec_str and msg_str:
        parsed_gw = urllib.parse.urlparse(gateway_url)
        if parsed_gw.scheme.lower() not in ('http', 'https') or not parsed_gw.netloc:
            status = 'failed'
            provider_response = 'Invalid SMS gateway URL scheme (must be http or https)'
        else:
            try:
                # Support placeholder URL templates (e.g. https://sms.example/api?to={recipient}&msg={message}&key={api_key})
                has_placeholders = any(
                    ph in gateway_url for ph in ('{recipient}', '{phone}', '{to}', '{message}', '{text}', '{api_key}')
                )
                if has_placeholders:
                    formatted_url = (
                        gateway_url
                        .replace('{recipient}', urllib.parse.quote_plus(rec_str))
                        .replace('{phone}', urllib.parse.quote_plus(rec_str))
                        .replace('{to}', urllib.parse.quote_plus(rec_str))
                        .replace('{message}', urllib.parse.quote_plus(msg_str))
                        .replace('{text}', urllib.parse.quote_plus(msg_str))
                        .replace('{api_key}', urllib.parse.quote_plus(api_key))
                    )
                    req = urllib.request.Request(formatted_url, method='GET')
                else:
                    payload = {
                        'to': rec_str,
                        'recipient': rec_str,
                        'message': msg_str,
                    }
                    if api_key:
                        payload['api_key'] = api_key
                    encoded = json.dumps(payload).encode('utf-8')
                    req = urllib.request.Request(
                        gateway_url,
                        data=encoded,
                        headers={'Content-Type': 'application/json'},
                        method='POST',
                    )

                with urllib.request.urlopen(req, timeout=3) as resp:
                    code = getattr(resp, 'status', 200)
                    body = resp.read(500).decode('utf-8', errors='replace')
                    status = 'sent' if 200 <= code < 400 else 'failed'
                    provider_response = f"HTTP {code}: {body}"[:500]
            except urllib.error.HTTPError as exc:
                status = 'failed'
                try:
                    err_body = exc.read(300).decode('utf-8', errors='replace')
                except Exception:
                    err_body = str(exc)
                provider_response = f"HTTP {exc.code}: {err_body}"[:500]
            except Exception as exc:
                status = 'failed'
                provider_response = f"Gateway error: {exc}"[:500]

    log_entry = NotificationLog(
        tenant_id=tenant_id,
        branch_id=branch_id,
        channel='sms',
        recipient=rec_str or 'unknown',
        message=msg_str,
        status=status,
        provider_response=provider_response,
    )
    db.session.add(log_entry)
    db.session.commit()
    return log_entry
