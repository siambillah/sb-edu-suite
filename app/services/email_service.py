"""
Zero-Dependency Outbound SMTP Email Service (Python stdlib smtplib + ssl + email.message).
Used for Teacher Password Reset emails and Admin SMTP connection testing.
"""

from email.message import EmailMessage
import re
import smtplib
import ssl


_EMAIL_RE = re.compile(r'^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$')


def is_valid_email(addr: str | None) -> bool:
    val = (addr or '').strip()
    return bool(val and len(val) <= 120 and _EMAIL_RE.match(val))


def is_smtp_configured(setting) -> bool:
    if setting is None:
        return False
    if not getattr(setting, 'smtp_enabled', False):
        return False
    host = (getattr(setting, 'smtp_host', None) or '').strip()
    from_addr = (getattr(setting, 'smtp_from_email', None) or getattr(setting, 'smtp_username', None) or '').strip()
    return bool(host and is_valid_email(from_addr))


def send_smtp_email(setting, to_email: str, subject: str, body_text: str, body_html: str | None = None, timeout: int = 10) -> tuple[bool, str]:
    """
    Sends an email using tenant SystemSetting SMTP fields.
    Returns (ok: bool, message: str). Never exposes SMTP password in returned strings.
    """
    if not is_smtp_configured(setting):
        return False, "SMTP is not enabled or configured."
    recipient = (to_email or '').strip()
    if not is_valid_email(recipient):
        return False, "Invalid recipient email address."

    host = (getattr(setting, 'smtp_host', None) or '').strip()
    try:
        port = int(getattr(setting, 'smtp_port', 587) or 587)
    except (ValueError, TypeError):
        port = 587
    port = max(1, min(65535, port))

    security = (getattr(setting, 'smtp_security', 'tls') or 'tls').strip().lower()
    username = (getattr(setting, 'smtp_username', None) or '').strip()
    password = (getattr(setting, 'smtp_password', None) or '')
    from_email = (getattr(setting, 'smtp_from_email', None) or username or '').strip()
    from_name = (getattr(setting, 'smtp_from_name', None) or getattr(setting, 'school_name', None) or 'SB EduSuite').strip()

    msg = EmailMessage()
    msg['Subject'] = (subject or '').replace('\r', ' ').replace('\n', ' ').strip()[:200]
    msg['From'] = f"{from_name} <{from_email}>" if from_name else from_email
    msg['To'] = recipient
    msg.set_content(body_text or '')
    if body_html:
        msg.add_alternative(body_html, subtype='html')

    ctx = ssl.create_default_context()
    try:
        if security == 'ssl':
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as server:
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                if security == 'tls':
                    server.starttls(context=ctx)
                    server.ehlo()
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
        return True, f"Email sent to {recipient}"
    except Exception as exc:
        err_name = type(exc).__name__
        return False, f"SMTP delivery failed ({err_name})"


def send_password_reset_email(setting, user, reset_url: str, expires_minutes: int = 30) -> tuple[bool, str]:
    school_name = (getattr(setting, 'school_name', None) or 'SB EduSuite').strip()
    to_email = (getattr(user, 'email', None) or '').strip()
    subject = f"[{school_name}] Password Reset Link (Valid {expires_minutes} min)"
    body_text = (
        f"Assalamu Alaikum / Hello {user.name},\n\n"
        f"We received a request to reset your password for {school_name} (Username: {user.username}).\n"
        f"Click the secure link below within {expires_minutes} minutes to set a new password:\n\n"
        f"{reset_url}\n\n"
        f"If you did not request this change, you can safely ignore this email.\n"
        f"— {school_name}"
    )
    body_html = (
        f"<div style='font-family:sans-serif;max-width:560px;margin:0 auto;padding:20px;border:1px solid #e5e7eb;border-radius:10px;'>"
        f"<h3 style='color:#0f172a;margin-top:0;'>{school_name}</h3>"
        f"<p>Assalamu Alaikum / Hello <strong>{user.name}</strong>,</p>"
        f"<p>We received a request to reset your account password (username: <code>{user.username}</code>).</p>"
        f"<p style='margin:20px 0;'><a href='{reset_url}' style='background:#1d4ed8;color:#fff;padding:10px 20px;border-radius:8px;text-decoration:none;font-weight:bold;'>Reset Password</a></p>"
        f"<p style='font-size:13px;color:#475569;'>This single-use link expires in <strong>{expires_minutes} minutes</strong>. If you didn't request this, please ignore this email.</p>"
        f"</div>"
    )
    return send_smtp_email(setting, to_email, subject, body_text, body_html=body_html)
