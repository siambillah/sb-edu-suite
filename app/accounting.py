import base64
import csv
import io
import math
import re
from datetime import datetime

from flask import (
    Blueprint,
    Response,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required

from app import db
from app.models import (
    AccountHead,
    Branch,
    FeePayment,
    PaymentTransaction,
    SalaryPayment,
    Voucher,
    log_activity,
)
from app.services.accounting_service import (
    ensure_default_account_heads,
    ensure_madrasa_account_heads,
    generate_voucher_no,
)
from app.services.auth_service import accountant_or_admin_required
from app.services.excel_handler import generate_xlsx_bytes
from app.services.i18n import translate as _
from app.services.module_service import module_required
from app.services.qr_generator import generate_qr_data_uri, generate_qr_png
from app.services.share_service import amount_to_words
from app.services.tenant_service import get_scoped_or_404, scope_model_query

accounting_bp = Blueprint('accounting', __name__)


def _safe_int(value):
    try:
        f = float(value)
        if not math.isfinite(f):
            return None
        return int(f)
    except (ValueError, TypeError, OverflowError):
        return None


def _safe_float(value, default=0.0):
    try:
        val = float(value)
        if not math.isfinite(val):
            return default
        return val
    except (ValueError, TypeError):
        return default


def generate_qr_base64(data: str) -> str:
    """Returns a base64 data URI QR code (PNG with offline SVG fallback)."""
    try:
        png_bytes = generate_qr_png(data, pixel_size=180, border=2)
        b64 = base64.b64encode(png_bytes).decode('ascii')
        return f"data:image/png;base64,{b64}"
    except Exception:
        return generate_qr_data_uri(data, border=2)


@accounting_bp.route('/accounting', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def vouchers():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    ensure_default_account_heads(tenant_id=tid, branch_id=bid)

    heads = (
        scope_model_query(AccountHead.query, AccountHead, include_branch=False)
        .order_by(AccountHead.type.asc(), AccountHead.id.asc())
        .all()
    )
    active_heads = [h for h in heads if h.is_active]

    if request.method == 'POST':
        voucher_type = (request.form.get('voucher_type') or '').strip().lower()
        head_id = _safe_int(request.form.get('head_id'))
        amount = round(_safe_float(request.form.get('amount')), 2)
        date_str = (request.form.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()
        payment_method = (request.form.get('payment_method') or 'Cash').strip()[:30] or 'Cash'
        party_name = (request.form.get('party_name') or '').strip()[:120]
        description = (request.form.get('description') or '').strip()

        if voucher_type not in ('credit', 'debit'):
            flash(_('Invalid voucher type.'), 'danger')
            return redirect(url_for('accounting.vouchers'))

        if not head_id:
            flash(_('Please select an account head.'), 'warning')
            return redirect(url_for('accounting.vouchers'))

        head = get_scoped_or_404(AccountHead, head_id, include_branch=False)
        expected_head_type = 'income' if voucher_type == 'credit' else 'expense'
        if (head.type or '').strip().lower() != expected_head_type:
            flash(_('Selected account head does not match voucher type.'), 'danger')
            return redirect(url_for('accounting.vouchers'))

        if not math.isfinite(amount) or amount <= 0:
            flash(_('Amount must be greater than zero.'), 'warning')
            return redirect(url_for('accounting.vouchers'))

        target_branch_id = bid
        if target_branch_id is None:
            form_bid = _safe_int(request.form.get('branch_id'))
            avail = getattr(g, 'available_branches', []) or []
            if form_bid and any(b.id == form_bid for b in avail):
                target_branch_id = form_bid
            elif avail:
                main_b = next((b for b in avail if b.is_main), avail[0])
                target_branch_id = main_b.id

        voucher_no = generate_voucher_no(voucher_type, year=date_str[:4], tenant_id=tid)
        uname = getattr(current_user, 'username', None) or 'Admin'

        voucher = Voucher(
            tenant_id=tid,
            branch_id=target_branch_id,
            voucher_no=voucher_no,
            voucher_type=voucher_type,
            head_id=head.id,
            amount=amount,
            payment_method=payment_method,
            party_name=party_name or None,
            description=description or None,
            date=date_str,
            ref_type='Manual',
            ref_id=None,
            status='Approved',
            created_by=uname,
            approved_by=uname,
        )
        db.session.add(voucher)
        db.session.commit()

        log_activity(
            'VOUCHER_CREATED',
            'Voucher',
            voucher.voucher_no,
            f"Created {voucher_type.upper()} voucher {voucher.voucher_no} ({head.name}) ৳{amount:.2f}",
        )
        flash(f"✅ Voucher {voucher.voucher_no} created successfully.", 'success')
        return redirect(url_for('accounting.vouchers'))

    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    filter_type = (request.args.get('voucher_type') or '').strip().lower()
    filter_head_id = _safe_int(request.args.get('head_id'))
    filter_q = (request.args.get('q') or '').strip()

    q = scope_model_query(Voucher.query, Voucher)
    if date_from:
        q = q.filter(Voucher.date >= date_from)
    if date_to:
        q = q.filter(Voucher.date <= date_to)
    if filter_type in ('credit', 'debit'):
        q = q.filter(Voucher.voucher_type == filter_type)
    if filter_head_id:
        q = q.filter(Voucher.head_id == filter_head_id)
    if filter_q:
        pat = f"%{filter_q}%"
        q = q.filter(
            db.or_(
                Voucher.voucher_no.ilike(pat),
                Voucher.party_name.ilike(pat),
                Voucher.description.ilike(pat),
            )
        )

    voucher_list = q.order_by(Voucher.date.desc(), Voucher.id.desc()).all()
    total_credit = round(sum(float(v.amount or 0) for v in voucher_list if v.voucher_type == 'credit'), 2)
    total_debit = round(sum(float(v.amount or 0) for v in voucher_list if v.voucher_type == 'debit'), 2)
    net_balance = round(total_credit - total_debit, 2)

    return render_template(
        'accounting/vouchers.html',
        vouchers=voucher_list,
        heads=heads,
        active_heads=active_heads,
        total_credit=total_credit,
        total_debit=total_debit,
        net_balance=net_balance,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        date_from=date_from,
        date_to=date_to,
        filter_type=filter_type,
        filter_head_id=filter_head_id or '',
        filter_q=filter_q,
    )


@accounting_bp.route('/accounting/voucher/<int:id>', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def voucher_print(id):
    voucher = get_scoped_or_404(Voucher, id)
    amount_words = amount_to_words(voucher.amount)
    qr_payload = (
        f"VOUCHER:{voucher.voucher_no}|"
        f"TYPE:{(voucher.voucher_type or '').upper()}|"
        f"AMT:{float(voucher.amount or 0):.2f}|"
        f"DATE:{voucher.date}"
    )
    qr_data_uri = generate_qr_base64(qr_payload)
    branch_obj = Branch.query.get(voucher.branch_id) if voucher.branch_id else None

    return render_template(
        'accounting/voucher_print.html',
        voucher=voucher,
        amount_words=amount_words,
        qr_data_uri=qr_data_uri,
        branch_obj=branch_obj,
    )


@accounting_bp.route('/accounting/voucher/<int:id>/delete', methods=['POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def delete_voucher(id):
    voucher = get_scoped_or_404(Voucher, id)
    vno = voucher.voucher_no
    amt = float(voucher.amount or 0.0)

    # Clear FK/reference links before deleting Voucher (PRAGMA foreign_keys=ON safe)
    FeePayment.query.filter(FeePayment.voucher_id == voucher.id).update(
        {FeePayment.voucher_id: None}, synchronize_session=False
    )
    SalaryPayment.query.filter(SalaryPayment.voucher_id == voucher.id).update(
        {SalaryPayment.voucher_id: None}, synchronize_session=False
    )
    PaymentTransaction.query.filter(PaymentTransaction.voucher_id == voucher.id).update(
        {PaymentTransaction.voucher_id: None}, synchronize_session=False
    )

    db.session.delete(voucher)
    db.session.commit()

    log_activity('VOUCHER_DELETED', 'Voucher', vno, f"Deleted voucher {vno} (৳{amt:.2f})")
    flash(f"🗑️ Voucher {vno} deleted.", 'info')
    return redirect(url_for('accounting.vouchers'))


@accounting_bp.route('/accounting/heads', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def heads():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    ensure_default_account_heads(tenant_id=tid, branch_id=bid)

    if request.method == 'POST':
        action = (request.form.get('action') or 'create').strip().lower()
        if action == 'load_madrasa_heads':
            ensure_madrasa_account_heads(tenant_id=tid, branch_id=bid)
            log_activity(
                'MADRASA_HEADS_LOADED',
                'AccountHead',
                tid or '',
                'Loaded Madrasa & Boarding preset account heads',
            )
            flash('✅ মাদ্রাসা ও বোর্ডিং হিসাব খাতসমূহ সফলভাবে লোড হয়েছে! / Madrasa preset account heads loaded.', 'success')
            return redirect(url_for('accounting.heads'))
        if action == 'toggle':
            head_id = _safe_int(request.form.get('head_id'))
            if not head_id:
                flash(_('Invalid account head.'), 'danger')
                return redirect(url_for('accounting.heads'))
            head = get_scoped_or_404(AccountHead, head_id, include_branch=False)
            head.is_active = not bool(head.is_active)
            db.session.commit()
            log_activity(
                'ACCOUNT_HEAD_TOGGLED',
                'AccountHead',
                head.id,
                f"Toggled {head.name} active={head.is_active}",
            )
            flash(f"✅ {head.name} status updated.", 'success')
            return redirect(url_for('accounting.heads'))

        name = (request.form.get('name') or '').strip()[:100]
        name_bn = (request.form.get('name_bn') or '').strip()[:100] or None
        head_type = (request.form.get('type') or '').strip().lower()
        code = (request.form.get('code') or '').strip()[:20] or None

        if not name or head_type not in ('income', 'expense'):
            flash(_('Please provide valid head name and type.'), 'warning')
            return redirect(url_for('accounting.heads'))

        existing = (
            scope_model_query(AccountHead.query, AccountHead, include_branch=False)
            .filter(db.func.lower(AccountHead.name) == name.lower(), AccountHead.type == head_type)
            .first()
        )
        if existing:
            flash(_('An account head with this name and type already exists.'), 'warning')
            return redirect(url_for('accounting.heads'))

        head = AccountHead(
            tenant_id=tid,
            branch_id=None,
            name=name,
            name_bn=name_bn,
            type=head_type,
            code=code,
            is_system=False,
            is_active=True,
        )
        db.session.add(head)
        db.session.commit()
        log_activity('ACCOUNT_HEAD_CREATED', 'AccountHead', head.id, f"Created {name} ({head_type})")
        flash(f"✅ Account head '{name}' added.", 'success')
        return redirect(url_for('accounting.heads'))

    head_list = (
        scope_model_query(AccountHead.query, AccountHead, include_branch=False)
        .order_by(AccountHead.type.asc(), AccountHead.id.asc())
        .all()
    )
    return render_template('accounting/heads.html', heads=head_list)


@accounting_bp.route('/accounting/cashbook', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def cashbook():
    selected_date = (request.args.get('date') or datetime.now().strftime('%Y-%m-%d')).strip()

    base_q = scope_model_query(Voucher.query, Voucher).filter(Voucher.status != 'Cancelled')
    prior_rows = (
        base_q.filter(Voucher.date < selected_date)
        .with_entities(Voucher.voucher_type, Voucher.amount)
        .all()
    )
    prior_credit = sum(float(amt or 0.0) for vt, amt in prior_rows if vt == 'credit')
    prior_debit = sum(float(amt or 0.0) for vt, amt in prior_rows if vt == 'debit')
    opening_balance = round(prior_credit - prior_debit, 2)

    day_vouchers = (
        base_q.filter(Voucher.date == selected_date)
        .order_by(Voucher.id.asc())
        .all()
    )

    running = opening_balance
    entries = []
    today_credit = 0.0
    today_debit = 0.0

    for v in day_vouchers:
        amt = float(v.amount or 0.0)
        if v.voucher_type == 'credit':
            today_credit += amt
            running += amt
        else:
            today_debit += amt
            running -= amt
        entries.append({
            'voucher': v,
            'credit': round(amt, 2) if v.voucher_type == 'credit' else 0.0,
            'debit': round(amt, 2) if v.voucher_type == 'debit' else 0.0,
            'running_balance': round(running, 2),
        })

    today_credit = round(today_credit, 2)
    today_debit = round(today_debit, 2)
    closing_balance = round(opening_balance + today_credit - today_debit, 2)

    return render_template(
        'accounting/cashbook.html',
        selected_date=selected_date,
        opening_balance=opening_balance,
        today_credit=today_credit,
        today_debit=today_debit,
        closing_balance=closing_balance,
        entries=entries,
    )


@accounting_bp.route('/accounting/ledger', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def ledger():
    tid = getattr(g, 'current_tenant_id', None)
    bid = getattr(g, 'current_branch_id', None)
    ensure_default_account_heads(tenant_id=tid, branch_id=bid)

    selected_month = (request.args.get('month') or datetime.now().strftime('%Y-%m')).strip()

    heads = (
        scope_model_query(AccountHead.query, AccountHead, include_branch=False)
        .order_by(AccountHead.type.asc(), AccountHead.id.asc())
        .all()
    )
    vouchers = (
        scope_model_query(Voucher.query, Voucher)
        .filter(Voucher.status != 'Cancelled', Voucher.date.like(f"{selected_month}-%"))
        .all()
    )

    agg = {}
    for v in vouchers:
        rec = agg.setdefault(v.head_id, {'amount': 0.0, 'count': 0})
        rec['amount'] += float(v.amount or 0.0)
        rec['count'] += 1

    income_rows = []
    expense_rows = []
    total_income = 0.0
    total_expense = 0.0

    for h in heads:
        stat = agg.get(h.id, {'amount': 0.0, 'count': 0})
        amt = round(stat['amount'], 2)
        if not h.is_active and stat['count'] == 0:
            continue
        row = {
            'head': h,
            'amount': amt,
            'count': stat['count'],
        }
        if h.type == 'income':
            income_rows.append(row)
            total_income += amt
        else:
            expense_rows.append(row)
            total_expense += amt

    total_income = round(total_income, 2)
    total_expense = round(total_expense, 2)
    net_surplus = round(total_income - total_expense, 2)

    return render_template(
        'accounting/ledger.html',
        selected_month=selected_month,
        income_rows=income_rows,
        expense_rows=expense_rows,
        total_income=total_income,
        total_expense=total_expense,
        net_surplus=net_surplus,
    )


@accounting_bp.route('/accounting/profit-loss', methods=['GET'])
@login_required
@accountant_or_admin_required
@module_required('fees_accounting')
def profit_loss():
    tid = getattr(g, 'current_tenant_id', None)
    ensure_default_account_heads(tenant_id=tid)

    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    selected_month = (request.args.get('month') or '').strip()

    v_q = scope_model_query(Voucher.query, Voucher, include_branch=False).filter(
        Voucher.status != 'Cancelled'
    )
    if selected_month:
        v_q = v_q.filter(Voucher.date.like(f"{selected_month}-%"))
    if date_from:
        v_q = v_q.filter(Voucher.date >= date_from)
    if date_to:
        v_q = v_q.filter(Voucher.date <= date_to)

    vouchers = v_q.all()

    branches = list(getattr(g, 'available_branches', []) or [])
    if not branches and tid is not None:
        branches = Branch.query.filter_by(tenant_id=tid).order_by(Branch.is_main.desc(), Branch.id.asc()).all()

    main_branch = next((b for b in branches if b.is_main), branches[0] if branches else None)

    branch_map = {
        b.id: {
            'branch_id': b.id,
            'branch_name': b.name,
            'branch_code': b.code or '',
            'income': 0.0,
            'expense': 0.0,
            'credit_count': 0,
            'debit_count': 0,
        }
        for b in branches
    }

    for v in vouchers:
        target_bid = v.branch_id
        if target_bid is None or target_bid not in branch_map:
            if target_bid is not None:
                b_extra = Branch.query.get(target_bid)
                if b_extra:
                    branch_map[target_bid] = {
                        'branch_id': b_extra.id,
                        'branch_name': b_extra.name,
                        'branch_code': b_extra.code or '',
                        'income': 0.0,
                        'expense': 0.0,
                        'credit_count': 0,
                        'debit_count': 0,
                    }
            if target_bid not in branch_map:
                if main_branch is not None:
                    target_bid = main_branch.id
                else:
                    target_bid = 0
                    branch_map.setdefault(0, {
                        'branch_id': 0,
                        'branch_name': 'Main Campus',
                        'branch_code': 'MAIN',
                        'income': 0.0,
                        'expense': 0.0,
                        'credit_count': 0,
                        'debit_count': 0,
                    })

        bucket = branch_map[target_bid]
        amt = float(v.amount or 0.0)
        if v.voucher_type == 'credit':
            bucket['income'] += amt
            bucket['credit_count'] += 1
        else:
            bucket['expense'] += amt
            bucket['debit_count'] += 1

    branch_rows = []
    total_income = 0.0
    total_expense = 0.0
    for row in branch_map.values():
        inc = round(row['income'], 2)
        exp = round(row['expense'], 2)
        net = round(inc - exp, 2)
        row['income'] = inc
        row['expense'] = exp
        row['net'] = net
        total_income += inc
        total_expense += exp
        branch_rows.append(row)

    total_income = round(total_income, 2)
    total_expense = round(total_expense, 2)
    total_net = round(total_income - total_expense, 2)

    # Head-wise summary across tenant
    head_totals = {}
    for v in vouchers:
        h = v.head
        key = v.head_id
        if key not in head_totals:
            head_totals[key] = {
                'name': h.name if h else f"Head #{key}",
                'name_bn': h.name_bn if h else None,
                'type': h.type if h else ('income' if v.voucher_type == 'credit' else 'expense'),
                'amount': 0.0,
                'count': 0,
            }
        head_totals[key]['amount'] += float(v.amount or 0.0)
        head_totals[key]['count'] += 1

    head_rows = sorted(
        [
            {**val, 'amount': round(val['amount'], 2)}
            for val in head_totals.values()
        ],
        key=lambda x: (x['type'], -x['amount']),
    )

    period_label = selected_month or (
        f"{date_from}_to_{date_to}" if (date_from or date_to) else 'All'
    )
    safe_period = re.sub(r'[^A-Za-z0-9._-]+', '_', str(period_label or 'All')).strip('_') or 'All'

    export_fmt = (request.args.get('export') or '').strip().lower()
    if export_fmt == 'xlsx':
        xlsx_branch_rows = [
            [f"Branch-wise Profit & Loss Summary ({period_label})"],
            ['Branch', 'Code', 'Credit Vouchers', 'Total Income (BDT)', 'Debit Vouchers', 'Total Expense (BDT)', 'Net Profit / Loss (BDT)'],
        ]
        for r in branch_rows:
            xlsx_branch_rows.append([
                r['branch_name'],
                r['branch_code'],
                r['credit_count'],
                r['income'],
                r['debit_count'],
                r['expense'],
                r['net'],
            ])
        xlsx_branch_rows.append([
            'TOTAL',
            '',
            sum(r['credit_count'] for r in branch_rows),
            total_income,
            sum(r['debit_count'] for r in branch_rows),
            total_expense,
            total_net,
        ])

        xlsx_head_rows = [
            [f"Account Head Breakdown ({period_label})"],
            ['Account Head', 'Type', 'Vouchers', 'Total Amount (BDT)'],
        ]
        for hr in head_rows:
            xlsx_head_rows.append([hr['name'], hr['type'].title(), hr['count'], hr['amount']])

        xlsx_io = generate_xlsx_bytes([
            ('Branch P&L', xlsx_branch_rows),
            ('Head Breakdown', xlsx_head_rows),
        ])
        return send_file(
            xlsx_io,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f"Profit_Loss_{safe_period}.xlsx",
        )

    if export_fmt == 'csv':
        si = io.StringIO()
        writer = csv.writer(si)
        writer.writerow(['Branch', 'Code', 'Credit Vouchers', 'Total Income (BDT)', 'Debit Vouchers', 'Total Expense (BDT)', 'Net Profit / Loss (BDT)'])
        for r in branch_rows:
            writer.writerow([
                r['branch_name'],
                r['branch_code'],
                r['credit_count'],
                f"{r['income']:.2f}",
                r['debit_count'],
                f"{r['expense']:.2f}",
                f"{r['net']:.2f}",
            ])
        writer.writerow([
            'TOTAL',
            '',
            sum(r['credit_count'] for r in branch_rows),
            f"{total_income:.2f}",
            sum(r['debit_count'] for r in branch_rows),
            f"{total_expense:.2f}",
            f"{total_net:.2f}",
        ])
        return Response(
            si.getvalue(),
            mimetype='text/csv; charset=utf-8',
            headers={
                'Content-Disposition': f'attachment; filename="Profit_Loss_{safe_period}.csv"'
            },
        )

    return render_template(
        'accounting/profit_loss.html',
        branch_rows=branch_rows,
        head_rows=head_rows,
        total_income=total_income,
        total_expense=total_expense,
        total_net=total_net,
        date_from=date_from,
        date_to=date_to,
        selected_month=selected_month,
    )
