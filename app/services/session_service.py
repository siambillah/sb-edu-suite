"""
Global Active Session management helpers for SB EduSuite.

Allows admins/teachers to switch the active academic session from the top navbar
(just like Branch switching) while keeping SystemSetting.active_session intact
for public results & online admission unless explicitly updated as school default.
"""

from datetime import datetime
import re

from flask import g, has_app_context, has_request_context, session
from sqlalchemy import select as sa_select, union as sa_union

from app import db
from app.models import ClassFeeStructure, Exam, Student
from app.services.tenant_service import get_tenant_setting, scope_model_query

_YEAR_RE = re.compile(r'^20\d{2}$')


def normalize_session_year(raw_val) -> str | None:
    if raw_val is None:
        return None
    s = str(raw_val).strip().split('.')[0].strip()
    if _YEAR_RE.fullmatch(s):
        return s
    return None


def get_school_default_session(setting=None) -> str:
    """Returns the institution's configured default active session."""
    if setting is None and has_app_context():
        try:
            setting = get_tenant_setting()
        except Exception:
            setting = None
    if setting and getattr(setting, 'active_session', None):
        norm = normalize_session_year(setting.active_session)
        if norm:
            return norm
    return str(datetime.now().year)


def get_active_session_year(setting=None) -> str:
    """Returns the user's selected session (from Flask session), falling back to school default."""
    if has_request_context():
        chosen = normalize_session_year(session.get('active_session_year'))
        if chosen:
            return chosen
    return get_school_default_session(setting=setting)


def get_available_sessions(setting=None, reverse=True) -> list[str]:
    """Dynamically builds the list of academic sessions across DB records, settings, and nearby years.
    Memoized per request on `g` and executed as a single UNION query to keep query counts minimal."""
    if has_request_context():
        cached = getattr(g, '_sb_available_sessions_asc', None)
        if cached is not None:
            return list(reversed(cached)) if reverse else list(cached)

    years = set()
    now_yr = datetime.now().year
    for yr in (2025, 2026, 2027, now_yr - 1, now_yr, now_yr + 1):
        years.add(str(yr))

    def_sess = get_school_default_session(setting=setting)
    if def_sess:
        years.add(def_sess)

    if has_request_context():
        chosen = normalize_session_year(session.get('active_session_year'))
        if chosen:
            years.add(chosen)
        for custom_yr in (session.get('custom_session_years') or []):
            norm = normalize_session_year(custom_yr)
            if norm:
                years.add(norm)

    if has_app_context():
        try:
            q1 = scope_model_query(Student.query, Student).with_entities(Student.session_year.label('yr')).statement
            q2 = scope_model_query(Exam.query, Exam).with_entities(Exam.year.label('yr')).statement
            q3 = scope_model_query(ClassFeeStructure.query, ClassFeeStructure).with_entities(ClassFeeStructure.session_year.label('yr')).statement
            for (raw_y,) in db.session.execute(sa_union(q1, q2, q3)).all():
                norm = normalize_session_year(raw_y)
                if norm:
                    years.add(norm)
        except Exception:
            pass

    asc = sorted(years, key=lambda y: int(y))
    if has_request_context():
        g._sb_available_sessions_asc = asc
    return list(reversed(asc)) if reverse else asc


def get_exams_for_session(session_year=None, fallback_all=True):
    """Returns scoped Exam rows for the requested/active session (optionally falling back to all)."""
    target_yr = normalize_session_year(session_year) or get_active_session_year()
    base_q = scope_model_query(Exam.query, Exam).order_by(Exam.id.asc())
    sess_exams = base_q.filter(Exam.year == str(target_yr)).all()
    if sess_exams or not fallback_all:
        return sess_exams
    return base_q.all()
