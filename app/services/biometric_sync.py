"""
Biometric Attendance Sync & Log Parsing Service (ZKTeco / eSSL ADMS & Offline Files).

Supports:
- ADMS HTTP push payloads (ZKTeco tab-separated ATTLOG lines and JSON {"logs": [...]})
- Offline machine log files (.dat / .txt, .csv, .xlsx via openpyxl)
- Out-of-order punch normalization with automatic late-minute calculation
"""

import csv
import io
import json
import os
import random
import re
import threading
import time
from datetime import date as dt_date, datetime, time as dt_time

from sqlalchemy.exc import IntegrityError, OperationalError

from app import db
from app.models import Branch, SchoolTenant, StaffAttendance, StaffProfile

_NUM_LOCK_STRIPES = 64
_ATT_STRIPE_LOCKS = [threading.RLock() for _ in range(_NUM_LOCK_STRIPES)]

_PIN_KEYS = ('pin', 'biometric_user_id', 'user_id', 'userid', 'enroll_id', 'enrollid', 'id', 'emp_id', 'staff_pin')
_TS_KEYS = ('timestamp', 'datetime', 'punch_time', 'punchtime', 'att_time', 'checktime', 'time_stamp')
_DATE_KEYS = ('date', 'att_date', 'punch_date')
_TIME_KEYS = ('time', 'att_time', 'punch_time', 'clock_time')

_DATETIME_FORMATS = (
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%dT%H:%M:%S',
    '%Y-%m-%d %H:%M',
    '%Y-%m-%dT%H:%M',
    '%Y/%m/%d %H:%M:%S',
    '%Y/%m/%d %H:%M',
    '%d-%m-%Y %H:%M:%S',
    '%d-%m-%Y %H:%M',
    '%d/%m/%Y %H:%M:%S',
    '%d/%m/%Y %H:%M',
)

_DATE_FORMATS = (
    '%Y-%m-%d',
    '%Y/%m/%d',
    '%d-%m-%Y',
    '%d/%m/%Y',
)

_TIME_FORMATS = (
    '%H:%M:%S',
    '%H:%M',
    '%I:%M:%S %p',
    '%I:%M %p',
)


def _normalize_time_str(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime('%H:%M:%S')
    if isinstance(val, dt_time):
        return val.strftime('%H:%M:%S')
    s = str(val).strip()
    if not s:
        return None
    # Handle fractional seconds if present e.g. 08:15:00.000
    if '.' in s and ':' in s:
        head = s.split('.', 1)[0].strip()
        if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', head):
            s = head
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).strftime('%H:%M:%S')
        except ValueError:
            continue
    m = re.fullmatch(r'(\d{1,2}):(\d{2})(?::(\d{2}))?', s)
    if m:
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return None


def _normalize_date_str(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime('%Y-%m-%d')
    if isinstance(val, dt_date):
        return val.strftime('%Y-%m-%d')
    s = str(val).strip()
    if not s:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    return None


def _normalize_timestamp(ts_val, date_val=None, time_val=None) -> tuple[str, str] | tuple[None, None]:
    """Normalizes timestamp or (date, time) into ('YYYY-MM-DD', 'HH:MM:SS')."""
    if isinstance(ts_val, datetime):
        return ts_val.strftime('%Y-%m-%d'), ts_val.strftime('%H:%M:%S')

    if ts_val is not None:
        raw = str(ts_val).strip()
        if raw:
            # Strip trailing Z or timezone offset like +06:00 if ISO
            cleaned = re.sub(r'(Z|[+-]\d{2}:?\d{2})$', '', raw).strip()
            if '.' in cleaned and ('T' in cleaned or ' ' in cleaned):
                cleaned = cleaned.split('.', 1)[0].strip()
            for fmt in _DATETIME_FORMATS:
                try:
                    dt_obj = datetime.strptime(cleaned, fmt)
                    return dt_obj.strftime('%Y-%m-%d'), dt_obj.strftime('%H:%M:%S')
                except ValueError:
                    continue
            # Fallback: try splitting on space or 'T'
            sep_parts = re.split(r'[T\s]+', cleaned)
            if len(sep_parts) >= 2:
                d_str = _normalize_date_str(sep_parts[0])
                t_str = _normalize_time_str(sep_parts[1])
                if d_str and t_str:
                    return d_str, t_str

    if date_val is not None and time_val is not None:
        d_str = _normalize_date_str(date_val)
        t_str = _normalize_time_str(time_val)
        if d_str and t_str:
            return d_str, t_str

    return None, None


def _parse_time_to_minutes(time_str: str | None, default: int = 0) -> int:
    norm = _normalize_time_str(time_str)
    if not norm:
        return default
    parts = norm.split(':')
    return int(parts[0]) * 60 + int(parts[1])


def _extract_dict_punch(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    lower_map = {str(k).strip().lower(): v for k, v in item.items()}

    pin_val = None
    for k in _PIN_KEYS:
        if k in lower_map and lower_map[k] not in (None, ''):
            pin_val = str(lower_map[k]).strip()
            break
    if not pin_val:
        return None

    # Direct date + time fields
    if 'date' in lower_map and 'time' in lower_map and lower_map['date'] and lower_map['time']:
        d_str, t_str = _normalize_timestamp(None, lower_map['date'], lower_map['time'])
        if d_str and t_str:
            return {'pin': pin_val, 'date': d_str, 'time': t_str}

    ts_val = None
    for k in _TS_KEYS:
        if k in lower_map and lower_map[k] not in (None, ''):
            ts_val = lower_map[k]
            break

    d_val = None
    for k in _DATE_KEYS:
        if k in lower_map and lower_map[k] not in (None, ''):
            d_val = lower_map[k]
            break

    t_val = None
    for k in _TIME_KEYS:
        if k in lower_map and lower_map[k] not in (None, ''):
            t_val = lower_map[k]
            break

    d_str, t_str = _normalize_timestamp(ts_val, d_val, t_val)
    if d_str and t_str:
        return {'pin': pin_val, 'date': d_str, 'time': t_str}
    return None


def _parse_text_lines(text: str) -> list[dict]:
    """Parses ZKTeco/eSSL tab-separated or whitespace-separated ATTLOG/.dat lines."""
    punches = []
    if not text:
        return punches

    for raw_line in text.lstrip('\ufeff').splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith('pin\t') or lower.startswith('pin ') or lower.startswith('user_id'):
            continue

        if '\t' in line:
            parts = [p.strip() for p in line.split('\t') if p.strip() != '']
            if len(parts) < 2:
                continue
            pin = parts[0]
            # Either parts[1] is 'YYYY-MM-DD HH:MM:SS' or parts[1]=date & parts[2]=time
            d_str, t_str = _normalize_timestamp(parts[1])
            if (not d_str or not t_str) and len(parts) >= 3:
                d_str, t_str = _normalize_timestamp(None, parts[1], parts[2])
        else:
            parts = line.split()
            if len(parts) < 2:
                continue
            pin = parts[0].strip()
            d_str, t_str = _normalize_timestamp(parts[1])
            if (not d_str or not t_str) and len(parts) >= 3:
                d_str, t_str = _normalize_timestamp(None, parts[1], parts[2])

        if pin and d_str and t_str:
            punches.append({'pin': str(pin), 'date': d_str, 'time': t_str})

    return punches


def parse_adms_attlog(payload_text: str) -> list[dict]:
    """
    Parses ZKTeco/eSSL tab-separated ADMS lines (<PIN>\t<YYYY-MM-DD HH:MM:SS>\t...)
    OR JSON ({"logs": [{"pin": ..., "timestamp": ...}]}).

    Returns normalized list of dicts:
        [{'pin': str, 'date': 'YYYY-MM-DD', 'time': 'HH:MM:SS'}]
    """
    if not payload_text or not str(payload_text).strip():
        return []

    stripped = str(payload_text).lstrip('\ufeff').strip()
    if stripped.startswith('{') or stripped.startswith('['):
        try:
            data = json.loads(stripped)
            items = []
            if isinstance(data, dict):
                logs = data.get('logs')
                if logs is None:
                    logs = data.get('data') or data.get('records')
                if isinstance(logs, list):
                    items = logs
                elif any(k in data for k in _PIN_KEYS):
                    items = [data]
            elif isinstance(data, list):
                items = data

            punches = []
            for item in items:
                parsed = _extract_dict_punch(item)
                if parsed:
                    punches.append(parsed)
            return punches
        except (ValueError, TypeError):
            pass

    return _parse_text_lines(stripped)


def _read_raw_bytes(file_storage_or_bytes) -> bytes:
    if file_storage_or_bytes is None:
        return b''
    if isinstance(file_storage_or_bytes, (bytes, bytearray)):
        return bytes(file_storage_or_bytes)
    if isinstance(file_storage_or_bytes, str):
        return file_storage_or_bytes.encode('utf-8')
    if hasattr(file_storage_or_bytes, 'stream') and hasattr(file_storage_or_bytes.stream, 'seek'):
        try:
            file_storage_or_bytes.stream.seek(0)
        except Exception:
            pass
    elif hasattr(file_storage_or_bytes, 'seek'):
        try:
            file_storage_or_bytes.seek(0)
        except Exception:
            pass
    data = file_storage_or_bytes.read()
    if isinstance(data, str):
        return data.encode('utf-8')
    return bytes(data or b'')


def _parse_rows_with_optional_headers(rows: list[list]) -> list[dict]:
    """Parses tabular rows (from CSV or XLSX) supporting both headered and headerless formats."""
    cleaned_rows = []
    for r in rows:
        vals = [c.strip() if isinstance(c, str) else c for c in r]
        if any(v not in (None, '') for v in vals):
            cleaned_rows.append(vals)
    if not cleaned_rows:
        return []

    first_row_lower = [str(c or '').strip().lower() for c in cleaned_rows[0]]
    has_header = any(
        cell in (_PIN_KEYS + _TS_KEYS + _DATE_KEYS + _TIME_KEYS)
        for cell in first_row_lower
    )

    punches = []
    if has_header:
        headers = first_row_lower
        for row in cleaned_rows[1:]:
            row_dict = {}
            for idx, h in enumerate(headers):
                if h and idx < len(row):
                    row_dict[h] = row[idx]
            parsed = _extract_dict_punch(row_dict)
            if parsed:
                punches.append(parsed)
        return punches

    # Headerless tabular format: [pin, timestamp] or [pin, date, time]
    for row in cleaned_rows:
        if len(row) < 2:
            continue
        pin = str(row[0]).strip() if row[0] not in (None, '') else ''
        if not pin:
            continue
        d_str, t_str = _normalize_timestamp(row[1])
        if (not d_str or not t_str) and len(row) >= 3:
            d_str, t_str = _normalize_timestamp(None, row[1], row[2])
        if d_str and t_str:
            punches.append({'pin': pin, 'date': d_str, 'time': t_str})
    return punches


def parse_biometric_log_file(file_storage_or_bytes, filename: str) -> list[dict]:
    """
    Parses offline biometric log files:
    - .dat / .txt: ZKTeco tab/space-separated PIN\tYYYY-MM-DD HH:MM:SS
    - .csv: headered or headerless CSV
    - .xlsx: Excel workbook parsed via openpyxl (with native xml fallback)
    """
    raw_bytes = _read_raw_bytes(file_storage_or_bytes)
    if not raw_bytes:
        return []

    ext = os.path.splitext((filename or '').strip().lower())[1]

    if ext in ('.dat', '.txt', ''):
        text = raw_bytes.decode('utf-8', errors='replace')
        return _parse_text_lines(text)

    if ext == '.csv':
        text = raw_bytes.decode('utf-8-sig', errors='replace')
        reader = csv.reader(io.StringIO(text))
        return _parse_rows_with_optional_headers(list(reader))

    if ext == '.xlsx':
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
            try:
                all_rows = []
                for ws in wb.worksheets:
                    sheet_rows = [list(r) for r in ws.iter_rows(values_only=True)]
                    if sheet_rows:
                        all_rows = sheet_rows
                        break
            finally:
                wb.close()
            return _parse_rows_with_optional_headers(all_rows)
        except ImportError:
            from app.services.excel_handler import col_dict_to_list, read_xlsx_sheets
            sheets = read_xlsx_sheets(io.BytesIO(raw_bytes))
            if not sheets:
                return []
            _, rows_dict = sheets[0]
            ordered_rows = [col_dict_to_list(rows_dict[k], max_cols=10) for k in sorted(rows_dict.keys())]
            return _parse_rows_with_optional_headers(ordered_rows)

    raise ValueError(f"Unsupported biometric log file extension: {ext}")


def _is_default_tenant_id(tenant_id) -> bool:
    if tenant_id is None:
        return True
    if int(tenant_id) == 1:
        return True
    t = SchoolTenant.query.get(int(tenant_id))
    return bool(t and t.slug == 'default')


def _is_main_branch_id(branch_id) -> bool:
    if branch_id is None:
        return True
    if int(branch_id) == 1:
        return True
    b = Branch.query.get(int(branch_id))
    return bool(b and b.is_main)


def _get_stripe_lock(staff_id: int, att_date: str) -> threading.RLock:
    idx = (hash((staff_id, att_date)) & 0x7FFFFFFF) % _NUM_LOCK_STRIPES
    return _ATT_STRIPE_LOCKS[idx]


def _upsert_staff_day_atomic(
    staff_id: int,
    staff_tenant_id,
    staff_branch_id,
    shift_start_min: int,
    grace_min: int,
    att_date: str,
    punch_times: list[str],
    tenant_id,
    branch_id,
    device_sn: str | None,
    source: str,
    max_attempts: int = 8,
):
    """
    Atomically upserts StaffAttendance for (staff_id, att_date) with:
    1. Striped intra-process RLock so concurrent threads serialize on the same (staff_id, date).
    2. IntegrityError / OperationalError retry loop with rollback, jitter sleep, and fresh re-SELECT
       so multi-process workers (e.g. Gunicorn) merge min/max timestamps without failing or losing punches.
    """
    lock = _get_stripe_lock(staff_id, att_date)
    dialect_name = ''
    try:
        dialect_name = db.session.get_bind().dialect.name
    except Exception:
        dialect_name = ''

    with lock:
        for attempt in range(1, max_attempts + 1):
            try:
                with db.session.no_autoflush:
                    q = StaffAttendance.query.filter_by(staff_id=staff_id, date=att_date)
                    if dialect_name in ('postgresql', 'mysql'):
                        q = q.with_for_update()
                    att = q.first()

                    if att is None:
                        all_times = sorted({t for t in punch_times if t})
                        att = StaffAttendance(
                            tenant_id=staff_tenant_id if staff_tenant_id is not None else tenant_id,
                            branch_id=staff_branch_id if staff_branch_id is not None else branch_id,
                            staff_id=staff_id,
                            date=att_date,
                            in_time=all_times[0],
                            out_time=all_times[-1] if len(all_times) > 1 else None,
                            source=source,
                            device_sn=device_sn,
                        )
                        db.session.add(att)
                    else:
                        existing_in = _normalize_time_str(att.in_time)
                        existing_out = _normalize_time_str(att.out_time)
                        all_times = sorted({t for t in (existing_in, existing_out, *punch_times) if t})
                        att.in_time = all_times[0]
                        att.out_time = all_times[-1] if len(all_times) > 1 else None
                        if source:
                            att.source = source
                        if device_sn:
                            att.device_sn = device_sn

                    in_min = _parse_time_to_minutes(att.in_time, default=shift_start_min)
                    late_minutes = max(0, in_min - (shift_start_min + grace_min))
                    att.late_minutes = late_minutes
                    att.status = 'Late' if late_minutes > 0 else 'Present'

                db.session.commit()
                return
            except (IntegrityError, OperationalError):
                db.session.rollback()
                if attempt >= max_attempts:
                    raise
                time.sleep(random.uniform(0.01, 0.04) * attempt)


def apply_biometric_punches(
    punches: list[dict],
    tenant_id,
    branch_id,
    device_sn: str | None = None,
    source: str = 'biometric',
) -> dict:
    """
    Applies normalized punches to StaffAttendance scoped by tenant_id (and branch_id if provided).
    Handles out-of-order and concurrent punches cleanly:
    - First punch of the day sets in_time = punch_time, out_time = None
    - Subsequent punches compute sorted unique times -> in_time = earliest, out_time = latest (if >1)
    - Always recomputes late_minutes and status ('Late' if late_minutes > 0 else 'Present')
    """
    if not punches:
        return {
            'processed': 0,
            'records_touched': 0,
            'unmatched': 0,
            'unmatched_pins': [],
            'skipped': 0,
        }

    staff_q = StaffProfile.query.filter(
        (StaffProfile.is_active == True) | (StaffProfile.is_active.is_(None))  # noqa: E712
    )
    if tenant_id is not None:
        if _is_default_tenant_id(tenant_id):
            staff_q = staff_q.filter(
                (StaffProfile.tenant_id == int(tenant_id)) | (StaffProfile.tenant_id.is_(None))
            )
        else:
            staff_q = staff_q.filter(StaffProfile.tenant_id == int(tenant_id))

    if branch_id is not None:
        if _is_main_branch_id(branch_id):
            staff_q = staff_q.filter(
                (StaffProfile.branch_id == int(branch_id)) | (StaffProfile.branch_id.is_(None))
            )
        else:
            staff_q = staff_q.filter(StaffProfile.branch_id == int(branch_id))

    staff_by_pin = {}
    for st in staff_q.all():
        pin_key = str(st.biometric_user_id or '').strip()
        if pin_key:
            staff_by_pin[pin_key] = {
                'id': st.id,
                'tenant_id': st.tenant_id,
                'branch_id': st.branch_id,
                'shift_start_min': _parse_time_to_minutes(st.shift_start or '08:00', default=8 * 60),
                'grace_min': int(st.late_grace_minutes if st.late_grace_minutes is not None else 15),
            }

    grouped_punches = {}
    processed = 0
    unmatched = 0
    skipped = 0
    unmatched_pins = set()

    for punch in punches:
        if not isinstance(punch, dict):
            skipped += 1
            continue
        pin = str(punch.get('pin') or '').strip()
        att_date = _normalize_date_str(punch.get('date'))
        punch_time = _normalize_time_str(punch.get('time'))
        if not pin or not att_date or not punch_time:
            skipped += 1
            continue

        staff_info = staff_by_pin.get(pin)
        if not staff_info:
            unmatched += 1
            unmatched_pins.add(pin)
            continue

        key = (staff_info['id'], att_date)
        entry = grouped_punches.get(key)
        if entry is None:
            grouped_punches[key] = {
                'staff_info': staff_info,
                'times': [punch_time],
            }
        else:
            entry['times'].append(punch_time)
        processed += 1

    # Process keys in deterministic sorted order to prevent multi-key lock ordering issues
    for (staff_id, att_date) in sorted(grouped_punches.keys()):
        entry = grouped_punches[(staff_id, att_date)]
        info = entry['staff_info']
        _upsert_staff_day_atomic(
            staff_id=staff_id,
            staff_tenant_id=info['tenant_id'],
            staff_branch_id=info['branch_id'],
            shift_start_min=info['shift_start_min'],
            grace_min=info['grace_min'],
            att_date=att_date,
            punch_times=entry['times'],
            tenant_id=tenant_id,
            branch_id=branch_id,
            device_sn=device_sn,
            source=source,
        )

    return {
        'processed': processed,
        'records_touched': len(grouped_punches),
        'unmatched': unmatched,
        'unmatched_pins': sorted(unmatched_pins),
        'skipped': skipped,
    }
