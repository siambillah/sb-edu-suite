import json
import math
import os
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    OnlineAdmission,
    PaymentTransaction,
    Student,
    log_activity,
)
from app.paths import get_uploads_dir
from app.services.auth_service import accountant_or_admin_required
from app.services.i18n import translate as _
from app.services.module_service import module_required
from app.services.qr_generator import generate_qr_data_uri
from app.services.share_service import amount_to_words
from app.services.sslcommerz import (
    SSLCommerzClient,
    finalize_valid_transaction,
    generate_tran_id,
)
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)

payments_bp = Blueprint('payments', __name__)

_MANUAL_GATEWAYS = ('bkash_manual', 'nagad_manual', 'rocket_manual')
_SCREENSHOT_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.pdf'}


def _safe_int(value):
    try:
        val = float(value)
        if not math.isfinite(val):
            return None
        return int(val)
    except (ValueError, TypeError, OverflowError):
        return None


def _safe_float(value, default=0.0):
    try:
        val = float(value)
        if not math.isfinite(val):
            return default
        return val
    except (ValueError, TypeError, OverflowError):
        return default


def _safe_url_for(endpoint, fallback='#', **values):
    try:
        if endpoint in current_app.view_functions:
            return url_for(endpoint, **values)
    except Exception:
        pass
    return fallback


def _media_url(path_value):
    if not path_value:
        return ''
    val = str(path_value).strip()
    if not val or val == 'default.png':
        return ''
    if val.startswith(('http://', 'https://', '/')):
        return val
    if val.startswith(('uploads/', 'img/', 'vendor/', 'css/', 'js/')):
        return url_for('static', filename=val)
    return url_for('static', filename=f"uploads/{val}")


@payments_bp.context_processor
def _inject_payment_helpers():
    return {
        'safe_url_for': _safe_url_for,
        'media_url': _media_url,
        'site_setting': get_tenant_setting(),
    }


def _lookup_target(query_str=None, student_id=None, admission_id=None):
    """Finds a Student or OnlineAdmission scoped strictly to the current tenant."""
    student = None
    admission = None

    if student_id:
        student = scope_model_query(
            Student.query.filter(Student.id == student_id),
            Student,
            include_branch=False,
        ).first()

    if admission_id:
        admission = scope_model_query(
            OnlineAdmission.query.filter(OnlineAdmission.id == admission_id),
            OnlineAdmission,
            include_branch=False,
        ).first()

    q = (query_str or '').strip()
    if q:
        if not student:
            student = scope_model_query(
                Student.query.filter(func.lower(Student.student_uid) == q.lower()),
                Student,
                include_branch=False,
            ).first()
        if not student and not admission:
            admission = scope_model_query(
                OnlineAdmission.query.filter(func.lower(OnlineAdmission.tracking_no) == q.lower()),
                OnlineAdmission,
                include_branch=False,
            ).first()

    return student, admission


def _is_valid_sslc_response(tx: PaymentTransaction, val_resp) -> tuple[bool, str]:
    if not isinstance(val_resp, dict):
        return False, 'Invalid validation response from gateway'

    status = str(val_resp.get('status') or '').strip().upper()
    if status not in ('VALID', 'VALIDATED'):
        return False, f"Gateway status invalid: {status or 'UNKNOWN'}"

    resp_tran_id = str(val_resp.get('tran_id') or '').strip()
    if resp_tran_id != tx.tran_id:
        return False, 'Transaction ID mismatch'

    try:
        resp_amount = float(val_resp.get('amount') or 0)
    except (ValueError, TypeError):
        return False, 'Invalid amount in gateway validation'

    if not math.isfinite(resp_amount):
        return False, 'Invalid amount in gateway validation'

    if resp_amount < float(tx.amount):
        return False, 'Paid amount is less than transaction amount'

    currency = str(val_resp.get('currency_type') or val_resp.get('currency') or 'BDT').strip().upper()
    if currency != 'BDT':
        return False, f"Invalid currency: {currency}"

    return True, 'OK'


def _save_screenshot(file_storage) -> tuple[str | None, str | None]:
    if not file_storage or not file_storage.filename:
        return None, None
    raw_name = secure_filename(file_storage.filename)
    if not raw_name:
        return None, 'Invalid screenshot filename.'
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in _SCREENSHOT_EXTS:
        return None, f"Unsupported screenshot file type: {ext}"
    ts = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    final_name = secure_filename(f"pay_{ts}_{raw_name}")
    upload_dir = get_uploads_dir()
    os.makedirs(upload_dir, exist_ok=True)
    file_storage.save(os.path.join(upload_dir, final_name))
    return final_name, None


@payments_bp.route('/pay', methods=['GET', 'POST'])
@module_required('online_payment')
def pay_portal():
    lookup_q = (
        request.values.get('q')
        or request.values.get('student_uid')
        or request.values.get('tracking_no')
        or ''
    ).strip()
    student_id = _safe_int(request.values.get('student_id'))
    admission_id = _safe_int(request.values.get('admission_id'))

    student, admission = _lookup_target(
        query_str=lookup_q,
        student_id=student_id,
        admission_id=admission_id,
    )

    if (lookup_q or student_id or admission_id) and not student and not admission:
        flash(_('No student or admission record found for the given ID.'), 'warning')

    purpose = (request.values.get('purpose') or '').strip().lower()
    if purpose not in ('fee', 'admission'):
        purpose = 'admission' if (admission and not student) else 'fee'

    default_fee_type = 'Admission Fee' if purpose == 'admission' else 'Monthly Tuition'
    fee_type = (request.values.get('fee_type') or default_fee_type).strip()
    month_name = (request.values.get('month_name') or datetime.utcnow().strftime('%B')).strip()
    prefill_amount = (request.values.get('amount') or '').strip()

    setting = get_tenant_setting()
    sslc_configured = bool(
        setting
        and (setting.sslc_store_id or '').strip()
        and (setting.sslc_store_pass or '').strip()
    )

    return render_template(
        'payments/pay_portal.html',
        setting=setting,
        sslc_configured=sslc_configured,
        lookup_q=lookup_q,
        student=student,
        admission=admission,
        purpose=purpose,
        fee_type=fee_type,
        month_name=month_name,
        prefill_amount=prefill_amount,
    )


@payments_bp.route('/pay/sslcommerz/initiate', methods=['POST'])
@module_required('online_payment')
def sslc_initiate():
    purpose = (request.form.get('purpose') or 'fee').strip().lower()
    if purpose not in ('fee', 'admission'):
        purpose = 'fee'

    student_id = _safe_int(request.form.get('student_id'))
    admission_id = _safe_int(request.form.get('admission_id'))
    student_uid = (request.form.get('student_uid') or '').strip()
    tracking_no = (request.form.get('tracking_no') or '').strip()

    student, admission = _lookup_target(
        query_str=student_uid or tracking_no,
        student_id=student_id,
        admission_id=admission_id,
    )
    if purpose == 'fee' and not student and admission:
        purpose = 'admission'

    amount = round(_safe_float(request.form.get('amount')), 2)
    if amount <= 0:
        flash(_('Amount must be greater than zero.'), 'danger')
        return redirect(url_for('payments.pay_portal', q=student_uid or tracking_no))

    payer_name = (request.form.get('payer_name') or '').strip()
    payer_phone = (request.form.get('payer_phone') or '').strip()

    if purpose == 'fee' and not student:
        flash(_('Please search and select a valid Student ID first.'), 'warning')
        return redirect(url_for('payments.pay_portal', q=student_uid))

    if purpose == 'admission' and not admission and not payer_name:
        flash(_('Please provide an Admission Tracking No or Applicant Name.'), 'warning')
        return redirect(url_for('payments.pay_portal', q=tracking_no))

    setting = get_tenant_setting()
    store_id = (setting.sslc_store_id or '').strip() if setting else ''
    store_pass = (setting.sslc_store_pass or '').strip() if setting else ''
    if not store_id or not store_pass:
        flash(_('Online payment gateway (SSLCommerz) is not configured.'), 'danger')
        return redirect(url_for('payments.pay_portal', q=student_uid or tracking_no))

    tid = getattr(g, 'current_tenant_id', None)
    if student and student.branch_id is not None:
        bid = student.branch_id
    elif admission and admission.branch_id is not None:
        bid = admission.branch_id
    else:
        bid = getattr(g, 'current_branch_id', None)

    resolved_name = payer_name or (
        student.name_en if student else (admission.applicant_name if admission else 'Guardian')
    )
    resolved_phone = payer_phone or (
        (student.guardian_phone or student.phone) if student else (admission.phone if admission else '01700000000')
    ) or '01700000000'

    fee_type = (
        request.form.get('fee_type')
        or ('Admission Fee' if purpose == 'admission' else 'Monthly Tuition')
    ).strip()[:60]
    month_name = (request.form.get('month_name') or '').strip()[:25]

    tran_id = generate_tran_id(tenant_id=tid)
    tx = PaymentTransaction(
        tenant_id=tid,
        branch_id=bid,
        tran_id=tran_id,
        student_id=student.id if student else None,
        admission_id=admission.id if admission else None,
        gateway='sslcommerz',
        purpose=purpose,
        fee_type=fee_type,
        month_name=month_name or None,
        amount=amount,
        status='PENDING',
        payer_name=(resolved_name or 'Guardian')[:100],
        payer_phone=resolved_phone[:30],
    )
    db.session.add(tx)
    db.session.commit()

    cus_addr = (
        (student.address if student and student.address else None)
        or (admission.address if admission and admission.address else None)
        or (setting.school_address if setting and setting.school_address else 'Bangladesh')
    )
    payload = {
        'total_amount': f"{amount:.2f}",
        'currency': 'BDT',
        'tran_id': tran_id,
        'success_url': url_for('payments.sslc_success', _external=True),
        'fail_url': url_for('payments.sslc_fail', _external=True),
        'cancel_url': url_for('payments.sslc_cancel', _external=True),
        'ipn_url': url_for('payments.sslc_ipn', _external=True),
        'cus_name': (resolved_name or 'Guardian')[:100],
        'cus_email': (setting.email if setting and setting.email else 'noreply@school.local'),
        'cus_add1': cus_addr[:150],
        'cus_city': 'Dhaka',
        'cus_country': 'Bangladesh',
        'cus_phone': resolved_phone[:30],
        'shipping_method': 'NO',
        'product_name': fee_type[:100],
        'product_category': 'Education',
        'product_profile': 'general',
    }

    is_sandbox = True if (setting.sslc_is_sandbox is None) else bool(setting.sslc_is_sandbox)
    client = SSLCommerzClient(store_id, store_pass, is_sandbox=is_sandbox)
    resp = client.init_payment(payload)

    if isinstance(resp, dict) and resp.get('status') == 'SUCCESS' and resp.get('GatewayPageURL'):
        tx.raw_response = json.dumps(resp, default=str, ensure_ascii=False)
        db.session.commit()
        return redirect(resp['GatewayPageURL'])

    tx.status = 'FAILED'
    tx.raw_response = (
        json.dumps(resp, default=str, ensure_ascii=False)
        if isinstance(resp, (dict, list))
        else str(resp)
    )
    db.session.commit()
    reason = resp.get('failedreason') if isinstance(resp, dict) else 'Gateway error'
    flash(f"❌ {_('Payment initiation failed')}: {reason}", 'danger')
    return redirect(url_for('payments.pay_portal', q=student_uid or tracking_no))


@payments_bp.route('/pay/sslcommerz/success', methods=['GET', 'POST'])
@module_required('online_payment')
def sslc_success():
    tran_id = (request.values.get('tran_id') or '').strip()
    val_id = (request.values.get('val_id') or '').strip()

    if not tran_id:
        flash(_('Missing transaction reference.'), 'danger')
        return redirect(url_for('payments.pay_portal'))

    tx = scope_model_query(
        PaymentTransaction.query.filter_by(tran_id=tran_id, gateway='sslcommerz'),
        PaymentTransaction,
        include_branch=False,
    ).first()
    if not tx:
        flash(_('Payment transaction not found.'), 'danger')
        return redirect(url_for('payments.pay_portal'))

    if tx.status == 'VALID' and (tx.fee_payment_id or tx.voucher_id):
        return redirect(url_for('payments.payment_receipt', tx_id=tx.id, tran_id=tx.tran_id))

    if not val_id:
        if tx.status == 'PENDING':
            tx.status = 'FAILED'
            db.session.commit()
        flash(_('Missing validation ID from payment gateway.'), 'danger')
        return redirect(url_for('payments.pay_portal'))

    setting = get_tenant_setting(tx.tenant_id)
    store_id = (setting.sslc_store_id or '').strip() if setting else ''
    store_pass = (setting.sslc_store_pass or '').strip() if setting else ''
    is_sandbox = True if (not setting or setting.sslc_is_sandbox is None) else bool(setting.sslc_is_sandbox)

    client = SSLCommerzClient(store_id, store_pass, is_sandbox=is_sandbox)
    val_resp = client.validate_payment(val_id)

    ok, err_msg = _is_valid_sslc_response(tx, val_resp)
    if not ok:
        if tx.status != 'VALID':
            tx.status = 'FAILED'
        tx.raw_response = (
            json.dumps(val_resp, default=str, ensure_ascii=False)
            if isinstance(val_resp, (dict, list))
            else str(val_resp)
        )
        db.session.commit()
        flash(f"❌ {_('Payment verification failed')}: {err_msg}", 'danger')
        return redirect(url_for('payments.pay_portal'))

    tx.val_id = val_id[:80]
    finalize_valid_transaction(tx, verified_by='SSLCommerz', raw_payload=val_resp)
    log_activity(
        'PAYMENT_VERIFIED',
        'PaymentTransaction',
        tx.tran_id,
        f"SSLCommerz payment verified: ৳{tx.amount:.2f}",
    )
    flash(f"✅ {_('Payment verified successfully!')}", 'success')
    return redirect(url_for('payments.payment_receipt', tx_id=tx.id, tran_id=tx.tran_id))


@payments_bp.route('/pay/sslcommerz/fail', methods=['GET', 'POST'])
@module_required('online_payment')
def sslc_fail():
    tran_id = (request.values.get('tran_id') or '').strip()
    if tran_id and request.method == 'POST':
        tx = scope_model_query(
            PaymentTransaction.query.filter_by(tran_id=tran_id, gateway='sslcommerz'),
            PaymentTransaction,
            include_branch=False,
        ).first()
        if tx and tx.status == 'PENDING':
            tx.status = 'FAILED'
            tx.raw_response = json.dumps(request.values.to_dict(), default=str, ensure_ascii=False)
            db.session.commit()
    flash(_('Payment failed. Please try again or use manual mobile banking.'), 'danger')
    return redirect(url_for('payments.pay_portal'))


@payments_bp.route('/pay/sslcommerz/cancel', methods=['GET', 'POST'])
@module_required('online_payment')
def sslc_cancel():
    tran_id = (request.values.get('tran_id') or '').strip()
    if tran_id and request.method == 'POST':
        tx = scope_model_query(
            PaymentTransaction.query.filter_by(tran_id=tran_id, gateway='sslcommerz'),
            PaymentTransaction,
            include_branch=False,
        ).first()
        if tx and tx.status == 'PENDING':
            tx.status = 'CANCELLED'
            tx.raw_response = json.dumps(request.values.to_dict(), default=str, ensure_ascii=False)
            db.session.commit()
    flash(_('Payment was cancelled.'), 'warning')
    return redirect(url_for('payments.pay_portal'))


@payments_bp.route('/pay/sslcommerz/ipn', methods=['POST'])
@module_required('online_payment')
def sslc_ipn():
    payload = request.form.to_dict() if request.form else (request.get_json(silent=True) or {})
    if not payload and request.args:
        payload = request.args.to_dict()

    tran_id = str(payload.get('tran_id') or '').strip()
    val_id = str(payload.get('val_id') or '').strip()

    if not tran_id:
        return jsonify({'ok': False, 'error': 'Missing tran_id'}), 400

    tx = scope_model_query(
        PaymentTransaction.query.filter_by(tran_id=tran_id, gateway='sslcommerz'),
        PaymentTransaction,
        include_branch=False,
    ).first()
    if not tx:
        return jsonify({'ok': False, 'error': 'Transaction not found'}), 404

    if tx.status == 'VALID' and (tx.fee_payment_id or tx.voucher_id):
        return jsonify({'ok': True, 'status': 'VALID', 'tran_id': tx.tran_id}), 200

    if not val_id:
        return jsonify({'ok': False, 'error': 'Missing val_id'}), 400

    setting = get_tenant_setting(tx.tenant_id)
    store_id = (setting.sslc_store_id or '').strip() if setting else ''
    store_pass = (setting.sslc_store_pass or '').strip() if setting else ''
    is_sandbox = True if (not setting or setting.sslc_is_sandbox is None) else bool(setting.sslc_is_sandbox)

    client = SSLCommerzClient(store_id, store_pass, is_sandbox=is_sandbox)
    val_resp = client.validate_payment(val_id)

    ok, err_msg = _is_valid_sslc_response(tx, val_resp)
    if not ok:
        if tx.status == 'PENDING':
            tx.status = 'FAILED'
        tx.raw_response = (
            json.dumps(val_resp, default=str, ensure_ascii=False)
            if isinstance(val_resp, (dict, list))
            else str(val_resp)
        )
        db.session.commit()
        return jsonify({'ok': False, 'error': err_msg}), 400

    tx.val_id = val_id[:80]
    finalize_valid_transaction(tx, verified_by='SSLCommerz-IPN', raw_payload=val_resp)
    log_activity(
        'PAYMENT_IPN_VERIFIED',
        'PaymentTransaction',
        tx.tran_id,
        f"SSLCommerz IPN verified: ৳{tx.amount:.2f}",
    )
    return jsonify({'ok': True, 'status': 'VALID', 'tran_id': tx.tran_id}), 200


@payments_bp.route('/pay/manual/submit', methods=['POST'])
@module_required('online_payment')
def manual_submit():
    gateway = (request.form.get('gateway') or '').strip().lower()
    if gateway not in _MANUAL_GATEWAYS:
        flash(_('Invalid manual payment gateway selected.'), 'danger')
        return redirect(url_for('payments.pay_portal'))

    manual_sender_phone = (request.form.get('manual_sender_phone') or '').strip()[:30]
    manual_trx_id = (request.form.get('manual_trx_id') or '').strip()[:80]
    amount = round(_safe_float(request.form.get('amount')), 2)

    purpose = (request.form.get('purpose') or 'fee').strip().lower()
    if purpose not in ('fee', 'admission'):
        purpose = 'fee'

    student_id = _safe_int(request.form.get('student_id'))
    admission_id = _safe_int(request.form.get('admission_id'))
    student_uid = (request.form.get('student_uid') or '').strip()
    tracking_no = (request.form.get('tracking_no') or '').strip()

    student, admission = _lookup_target(
        query_str=student_uid or tracking_no,
        student_id=student_id,
        admission_id=admission_id,
    )
    if purpose == 'fee' and not student and admission:
        purpose = 'admission'

    back_q = student_uid or tracking_no

    if amount <= 0:
        flash(_('Amount must be greater than zero.'), 'danger')
        return redirect(url_for('payments.pay_portal', q=back_q))

    if not manual_sender_phone or not manual_trx_id:
        flash(_('Sender Phone and Transaction ID (TrxID) are required.'), 'warning')
        return redirect(url_for('payments.pay_portal', q=back_q))

    # Duplicate TrxID Guard (same gateway + tenant, status PENDING or VALID)
    duplicate = (
        scope_model_query(PaymentTransaction.query, PaymentTransaction, include_branch=False)
        .filter(
            PaymentTransaction.gateway == gateway,
            func.lower(PaymentTransaction.manual_trx_id) == manual_trx_id.lower(),
            PaymentTransaction.status.in_(['PENDING', 'VALID']),
        )
        .first()
    )
    if duplicate:
        flash(
            _('Duplicate TrxID! This Transaction ID has already been submitted or verified.'),
            'danger',
        )
        return redirect(url_for('payments.pay_portal', q=back_q))

    screenshot_file = request.files.get('screenshot')
    screenshot_path, upload_err = _save_screenshot(screenshot_file)
    if upload_err:
        flash(upload_err, 'danger')
        return redirect(url_for('payments.pay_portal', q=back_q))

    tid = getattr(g, 'current_tenant_id', None)
    if student and student.branch_id is not None:
        bid = student.branch_id
    elif admission and admission.branch_id is not None:
        bid = admission.branch_id
    else:
        bid = getattr(g, 'current_branch_id', None)

    payer_name = (request.form.get('payer_name') or '').strip() or (
        student.name_en if student else (admission.applicant_name if admission else 'Guardian')
    )
    payer_phone = (request.form.get('payer_phone') or '').strip() or manual_sender_phone
    fee_type = (
        request.form.get('fee_type')
        or ('Admission Fee' if purpose == 'admission' else 'Monthly Tuition')
    ).strip()[:60]
    month_name = (request.form.get('month_name') or '').strip()[:25]

    tran_id = generate_tran_id(tenant_id=tid)
    tx = PaymentTransaction(
        tenant_id=tid,
        branch_id=bid,
        tran_id=tran_id,
        student_id=student.id if student else None,
        admission_id=admission.id if admission else None,
        gateway=gateway,
        purpose=purpose,
        fee_type=fee_type,
        month_name=month_name or None,
        amount=amount,
        status='PENDING',
        manual_sender_phone=manual_sender_phone,
        manual_trx_id=manual_trx_id,
        screenshot_path=screenshot_path,
        payer_name=(payer_name or 'Guardian')[:100],
        payer_phone=payer_phone[:30],
    )
    db.session.add(tx)
    db.session.commit()

    log_activity(
        'MANUAL_PAYMENT_SUBMITTED',
        'PaymentTransaction',
        tx.tran_id,
        f"Submitted {gateway} payment ৳{amount:.2f} (TrxID: {manual_trx_id})",
    )
    flash(
        f"✅ Payment submitted for verification! Reference: {tx.tran_id} (TrxID: {manual_trx_id}).",
        'success',
    )
    return redirect(url_for('payments.pay_portal', q=back_q, submitted_tran=tx.tran_id))


@payments_bp.route('/pay/receipt/<int:tx_id>')
@module_required('online_payment')
def payment_receipt(tx_id):
    tx = get_scoped_or_404(PaymentTransaction, tx_id, include_branch=False)

    is_staff = bool(
        getattr(current_user, 'is_authenticated', False)
        and getattr(current_user, 'role', None) in ('admin', 'accountant', 'superadmin')
    )
    if not is_staff:
        req_tran_id = (request.args.get('tran_id') or '').strip()
        if not req_tran_id or req_tran_id != tx.tran_id:
            abort(403)

    setting = get_tenant_setting(tx.tenant_id)
    amount_words = amount_to_words(tx.amount)
    qr_payload = f"TX:{tx.tran_id}|STATUS:{tx.status}|AMT:{tx.amount:.2f}"
    if tx.fee_payment:
        qr_payload = f"RCP:{tx.fee_payment.receipt_no}|{qr_payload}"
    qr_data_uri = generate_qr_data_uri(qr_payload, border=2)

    return render_template(
        'payments/receipt.html',
        tx=tx,
        setting=setting,
        amount_words=amount_words,
        qr_data_uri=qr_data_uri,
    )


@payments_bp.route('/admin/payments', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('online_payment')
def admin_payments():
    status_filter = (request.args.get('status') or '').strip().upper()
    gateway_filter = (request.args.get('gateway') or '').strip().lower()
    q_text = (request.args.get('q') or '').strip()

    base_q = scope_model_query(PaymentTransaction.query, PaymentTransaction)

    all_rows = base_q.all()
    pending_count = sum(1 for r in all_rows if r.status == 'PENDING')
    valid_count = sum(1 for r in all_rows if r.status == 'VALID')
    valid_total = round(sum(float(r.amount or 0) for r in all_rows if r.status == 'VALID'), 2)

    q = base_q
    if status_filter:
        q = q.filter(PaymentTransaction.status == status_filter)
    if gateway_filter:
        q = q.filter(PaymentTransaction.gateway == gateway_filter)
    if q_text:
        pat = f"%{q_text}%"
        q = q.filter(
            db.or_(
                PaymentTransaction.tran_id.ilike(pat),
                PaymentTransaction.manual_trx_id.ilike(pat),
                PaymentTransaction.manual_sender_phone.ilike(pat),
                PaymentTransaction.payer_name.ilike(pat),
                PaymentTransaction.payer_phone.ilike(pat),
            )
        )

    transactions = q.order_by(PaymentTransaction.id.desc()).limit(250).all()

    return render_template(
        'payments/admin_payments.html',
        transactions=transactions,
        status_filter=status_filter,
        gateway_filter=gateway_filter,
        q_text=q_text,
        pending_count=pending_count,
        valid_count=valid_count,
        valid_total=valid_total,
    )


@payments_bp.route('/admin/payments/<int:id>/approve', methods=['POST'])
@login_required
@accountant_or_admin_required
@module_required('online_payment')
def approve_payment(id):
    tx = get_scoped_or_404(PaymentTransaction, id)
    if tx.status not in ('PENDING', 'VALID'):
        flash(_('Only pending payments can be approved.'), 'warning')
        return redirect(url_for('payments.admin_payments'))

    verifier = getattr(current_user, 'name', None) or getattr(current_user, 'username', 'Admin')
    tx, _fp, _voucher = finalize_valid_transaction(tx, verified_by=verifier)
    v_note = f" | Auto-Voucher: {_voucher.voucher_no}" if _voucher else ""
    log_activity(
        'PAYMENT_APPROVED',
        'PaymentTransaction',
        tx.tran_id,
        f"Approved {tx.gateway} payment of ৳{tx.amount:.2f}{v_note}",
    )
    flash(f"✅ {_('Payment approved')}: {tx.tran_id}{v_note}", 'success')
    return redirect(url_for('payments.admin_payments'))


@payments_bp.route('/admin/payments/<int:id>/reject', methods=['POST'])
@login_required
@accountant_or_admin_required
@module_required('online_payment')
def reject_payment(id):
    tx = get_scoped_or_404(PaymentTransaction, id)
    if tx.status == 'VALID':
        flash(_('Cannot reject an already verified/valid payment.'), 'danger')
        return redirect(url_for('payments.admin_payments'))

    if tx.status != 'PENDING':
        flash(_('Only pending payments can be rejected.'), 'warning')
        return redirect(url_for('payments.admin_payments'))

    verifier = getattr(current_user, 'name', None) or getattr(current_user, 'username', 'Admin')
    tx.status = 'REJECTED'
    tx.verified_by = verifier[:80]
    tx.verified_at = datetime.utcnow()
    db.session.commit()

    log_activity(
        'PAYMENT_REJECTED',
        'PaymentTransaction',
        tx.tran_id,
        f"Rejected {tx.gateway} payment (TrxID: {tx.manual_trx_id or '-'})",
    )
    flash(f"ℹ️ {_('Payment rejected')}: {tx.tran_id}", 'info')
    return redirect(url_for('payments.admin_payments'))
