import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from flask import g, has_app_context

from app import db
from app.models import FeePayment, PaymentTransaction, SchoolTenant, Student, Voucher
from app.services.accounting_service import (
    create_credit_voucher_for_fee,
    create_credit_voucher_for_payment_tx,
)


class SSLCommerzClient:
    """Client for SSLCommerz Payment Gateway (Sandbox & Live) using requests or urllib fallback."""

    SANDBOX_BASE = 'https://sandbox.sslcommerz.com'
    LIVE_BASE = 'https://securepay.sslcommerz.com'

    def __init__(self, store_id: str, store_pass: str, is_sandbox: bool = True):
        self.store_id = str(store_id or '').strip()
        self.store_pass = str(store_pass or '').strip()
        self.is_sandbox = bool(is_sandbox)
        self.base_url = self.SANDBOX_BASE if self.is_sandbox else self.LIVE_BASE

    def init_payment(self, payload: dict) -> dict:
        """Initiates a payment session via SSLCommerz v4 API."""
        url = f"{self.base_url}/gwprocess/v4/api.php"
        form_data = dict(payload or {})
        form_data.setdefault('store_id', self.store_id)
        form_data.setdefault('store_passwd', self.store_pass)

        try:
            import requests  # type: ignore

            resp = requests.post(url, data=form_data, timeout=20)
            return resp.json()
        except ImportError:
            pass
        except Exception as exc:
            return {'status': 'FAILED', 'failedreason': str(exc)}

        try:
            encoded = urllib.parse.urlencode(form_data).encode('utf-8')
            req = urllib.request.Request(url, data=encoded, method='POST')
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                return json.loads(raw)
        except Exception as exc:
            return {'status': 'FAILED', 'failedreason': str(exc)}

    def validate_payment(self, val_id: str) -> dict:
        """Validates a completed SSLCommerz payment via validationserverAPI.php."""
        url = f"{self.base_url}/validator/api/validationserverAPI.php"
        params = {
            'val_id': str(val_id or '').strip(),
            'store_id': self.store_id,
            'store_passwd': self.store_pass,
            'format': 'json',
        }

        try:
            import requests  # type: ignore

            resp = requests.get(url, params=params, timeout=20)
            return resp.json()
        except ImportError:
            pass
        except Exception as exc:
            return {'status': 'FAILED', 'failedreason': str(exc)}

        try:
            full_url = f"{url}?{urllib.parse.urlencode(params)}"
            req = urllib.request.Request(full_url, method='GET')
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                return json.loads(raw)
        except Exception as exc:
            return {'status': 'FAILED', 'failedreason': str(exc)}


def _resolve_tenant_id(tenant_id=None) -> int | None:
    if tenant_id is not None:
        try:
            return int(tenant_id)
        except (ValueError, TypeError):
            pass
    if has_app_context():
        tid = getattr(g, 'current_tenant_id', None)
        if tid is not None:
            try:
                return int(tid)
            except (ValueError, TypeError):
                pass
    default_tenant = SchoolTenant.query.filter_by(slug='default').first()
    if default_tenant:
        return default_tenant.id
    return None


def _is_default_tenant(tenant_id: int | None) -> bool:
    if tenant_id is None or tenant_id <= 1:
        return True
    if has_app_context():
        cur = getattr(g, 'current_tenant', None)
        if cur is not None and cur.id == tenant_id and cur.slug == 'default':
            return True
    tenant = SchoolTenant.query.get(tenant_id)
    return bool(tenant and tenant.slug == 'default')


def generate_tran_id(tenant_id=None) -> str:
    """Generates a globally unique transaction ID e.g. SB1-20261221073000-A1B2."""
    tid = _resolve_tenant_id(tenant_id)
    t_label = tid if tid is not None else 1
    while True:
        ts = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        rand_hex = secrets.token_hex(2).upper()
        candidate = f"SB{t_label}-{ts}-{rand_hex}"
        if not PaymentTransaction.query.filter_by(tran_id=candidate).first():
            return candidate


def generate_receipt_no(tenant_id=None, session_year=None) -> str:
    """
    Generates a unique tenant-safe FeePayment.receipt_no:
      - Default tenant (1 or None): RCP-YYYY-NNNN
      - Secondary tenants (> 1):    T{t_id}-RCP-YYYY-NNNN
    """
    tid = _resolve_tenant_id(tenant_id)
    yr_raw = str(session_year or datetime.utcnow().year).strip()
    if '.' in yr_raw:
        yr_raw = yr_raw.split('.')[0]
    yr = yr_raw[:4] if len(yr_raw) >= 4 and yr_raw[:4].isdigit() else str(datetime.utcnow().year)

    if tid is not None and not _is_default_tenant(tid):
        prefix = f"T{tid}-RCP-{yr}-"
    else:
        prefix = f"RCP-{yr}-"

    existing_rows = (
        db.session.query(FeePayment.receipt_no)
        .filter(FeePayment.receipt_no.like(f"{prefix}%"))
        .all()
    )
    max_seq = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for (rno,) in existing_rows:
        m = pattern.match(rno or '')
        if m:
            seq_val = int(m.group(1))
            if seq_val > max_seq:
                max_seq = seq_val

    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:04d}"
        if not FeePayment.query.filter_by(receipt_no=candidate).first():
            return candidate
        seq += 1


def _gateway_payment_method_label(gateway: str | None) -> str:
    gw = (gateway or '').strip().lower()
    mapping = {
        'sslcommerz': 'SSLCommerz',
        'bkash': 'bKash',
        'bkash_manual': 'bKash',
        'manual_bkash': 'bKash',
        'nagad': 'Nagad',
        'nagad_manual': 'Nagad',
        'manual_nagad': 'Nagad',
        'rocket': 'Rocket',
        'rocket_manual': 'Rocket',
        'manual_rocket': 'Rocket',
    }
    return mapping.get(gw, gateway or 'Online')


def finalize_valid_transaction(
    tx: PaymentTransaction,
    verified_by: str = 'SSLCommerz',
    raw_payload=None,
) -> tuple[PaymentTransaction, FeePayment | None, Voucher | None]:
    """
    Idempotently finalizes a verified PaymentTransaction:
      - If already VALID with linked FeePayment or Voucher, returns existing records without duplication.
      - For purpose == 'fee' with student_id: creates FeePayment + Credit Voucher.
      - For purpose == 'admission' or student_id is None: skips FeePayment, creates Credit Voucher directly.
    """
    if tx is None:
        raise ValueError("PaymentTransaction must not be None")

    if tx.status == 'VALID' and (tx.fee_payment_id or tx.voucher_id):
        existing_fp = FeePayment.query.get(tx.fee_payment_id) if tx.fee_payment_id else None
        existing_voucher = Voucher.query.get(tx.voucher_id) if tx.voucher_id else None
        return (tx, existing_fp, existing_voucher)

    now = datetime.utcnow()
    tx.status = 'VALID'
    tx.verified_by = (verified_by or tx.verified_by or 'SSLCommerz')[:80]
    if tx.verified_at is None:
        tx.verified_at = now

    if raw_payload is not None:
        if isinstance(raw_payload, (dict, list)):
            tx.raw_response = json.dumps(raw_payload, default=str, ensure_ascii=False)
            if isinstance(raw_payload, dict) and raw_payload.get('val_id') and not tx.val_id:
                tx.val_id = str(raw_payload.get('val_id'))[:80]
        else:
            tx.raw_response = str(raw_payload)

    if tx.id is None:
        db.session.flush()

    if tx.purpose == 'fee' and tx.student_id is not None:
        student = Student.query.get(tx.student_id)
        if student is not None:
            fee_payment = FeePayment.query.get(tx.fee_payment_id) if tx.fee_payment_id else None
            if fee_payment is None:
                sess_yr = student.session_year or str(now.year)
                tid = tx.tenant_id if tx.tenant_id is not None else student.tenant_id
                bid = tx.branch_id if tx.branch_id is not None else student.branch_id
                method_label = _gateway_payment_method_label(tx.gateway)
                receipt_no = generate_receipt_no(tenant_id=tid, session_year=sess_yr)
                pay_date = (tx.verified_at or now).strftime('%Y-%m-%d')

                remarks_parts = [f"Gateway: {method_label}", f"Tran: {tx.tran_id}"]
                if tx.manual_trx_id:
                    remarks_parts.append(f"TrxID: {tx.manual_trx_id}")

                amount_val = round(float(tx.amount or 0.0), 2)
                fee_payment = FeePayment(
                    tenant_id=tid,
                    branch_id=bid,
                    receipt_no=receipt_no,
                    student_id=student.id,
                    session_year=sess_yr,
                    fee_type=(tx.fee_type or 'Monthly Tuition')[:60],
                    month_name=tx.month_name or None,
                    amount=amount_val,
                    discount=0.0,
                    paid_amount=amount_val,
                    payment_method=method_label[:30],
                    payment_date=pay_date,
                    remarks=' | '.join(remarks_parts)[:200],
                    collected_by=(tx.verified_by or 'System')[:80],
                )
                db.session.add(fee_payment)
                db.session.flush()
                tx.fee_payment_id = fee_payment.id

            voucher = create_credit_voucher_for_fee(
                fee_payment,
                created_by=tx.verified_by or 'System',
            )
            tx.voucher_id = voucher.id
            db.session.commit()
            return (tx, fee_payment, voucher)

    head_name = 'Admission Fee' if tx.purpose == 'admission' else 'Miscellaneous Income'
    voucher = create_credit_voucher_for_payment_tx(
        tx,
        head_name=head_name,
        created_by=tx.verified_by or 'System',
    )
    tx.voucher_id = voucher.id
    db.session.commit()
    return (tx, None, voucher)
