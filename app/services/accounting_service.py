from datetime import datetime
from flask import g, has_app_context
from app import db
from app.models import AccountHead, SchoolTenant, Voucher

DEFAULT_ACCOUNT_HEADS = [
    # Income heads
    {
        'name': 'Tuition & Student Fees',
        'name_bn': 'টিউশন ও ছাত্র ফি',
        'type': 'income',
        'code': 'INC-01',
    },
    {
        'name': 'Admission Fee',
        'name_bn': 'ভর্তি ফি',
        'type': 'income',
        'code': 'INC-02',
    },
    {
        'name': 'Exam Fee',
        'name_bn': 'পরীক্ষা ফি',
        'type': 'income',
        'code': 'INC-03',
    },
    {
        'name': 'Miscellaneous Income',
        'name_bn': 'বিবিধ আয়',
        'type': 'income',
        'code': 'INC-99',
    },
    # Expense heads
    {
        'name': 'Staff Salary',
        'name_bn': 'শিক্ষক ও স্টাফ বেতন',
        'type': 'expense',
        'code': 'EXP-01',
    },
    {
        'name': 'Utility & Bills',
        'name_bn': 'বিদ্যুৎ ও ইউটিলিটি বিল',
        'type': 'expense',
        'code': 'EXP-02',
    },
    {
        'name': 'Stationery & Printing',
        'name_bn': 'স্টেশনারি ও প্রিন্টিং',
        'type': 'expense',
        'code': 'EXP-03',
    },
    {
        'name': 'Maintenance & Repair',
        'name_bn': 'মেরামত ও রক্ষণাবেক্ষণ',
        'type': 'expense',
        'code': 'EXP-04',
    },
]

MADRASA_PRESET_ACCOUNT_HEADS = [
    # Madrasa / Hostel Income heads
    {
        'name': 'Donation & Sadaqah',
        'name_bn': 'দান ও সাদাকাহ',
        'type': 'income',
        'code': 'INC-04',
    },
    {
        'name': 'Zakat & Fitrah Fund',
        'name_bn': 'যাকাত ও ফিতরা ফান্ড',
        'type': 'income',
        'code': 'INC-05',
    },
    {
        'name': 'Lillah Boarding Fee',
        'name_bn': 'লিল্লাহ বোর্ডিং ও খোরাকি আয়',
        'type': 'income',
        'code': 'INC-06',
    },
    # Madrasa / Hostel Expense heads
    {
        'name': 'Boarding & Kitchen (Khoraki)',
        'name_bn': 'বোর্ডিং ও খোরাকি খরচ',
        'type': 'expense',
        'code': 'EXP-05',
    },
    {
        'name': 'Bazar & Mess Expense',
        'name_bn': 'বাজার খরচ',
        'type': 'expense',
        'code': 'EXP-06',
    },
]


def _resolve_tenant_id(tenant_id=None):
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


def _is_default_tenant(tenant_id):
    if tenant_id is None or tenant_id == 1:
        return True
    if has_app_context():
        cur = getattr(g, 'current_tenant', None)
        if cur is not None and cur.id == tenant_id and cur.slug == 'default':
            return True
    tenant = SchoolTenant.query.get(tenant_id)
    return bool(tenant and tenant.slug == 'default')


def _tenant_heads_query(tenant_id=None):
    tid = _resolve_tenant_id(tenant_id)
    q = AccountHead.query
    if tid is None:
        return q.filter(AccountHead.tenant_id.is_(None))
    if _is_default_tenant(tid):
        return q.filter((AccountHead.tenant_id == tid) | (AccountHead.tenant_id.is_(None)))
    return q.filter(AccountHead.tenant_id == tid)


def ensure_default_account_heads(tenant_id=None, branch_id=None):
    """Idempotently creates default system income & expense account heads for the tenant."""
    tid = _resolve_tenant_id(tenant_id)
    existing = _tenant_heads_query(tid).all()
    existing_keys = {
        ((h.name or '').strip().lower(), (h.type or '').strip().lower()): h
        for h in existing
    }

    created = []
    for spec in DEFAULT_ACCOUNT_HEADS:
        key = (spec['name'].strip().lower(), spec['type'].strip().lower())
        if key not in existing_keys:
            head = AccountHead(
                tenant_id=tid,
                branch_id=branch_id,
                name=spec['name'],
                name_bn=spec['name_bn'],
                type=spec['type'],
                code=spec['code'],
                is_system=True,
                is_active=True,
            )
            db.session.add(head)
            created.append(head)
            existing_keys[key] = head

    if created:
        db.session.commit()

    return _tenant_heads_query(tid).order_by(AccountHead.type.asc(), AccountHead.id.asc()).all()


def ensure_madrasa_account_heads(tenant_id=None, branch_id=None):
    """Idempotently ensures default 8 heads plus 5 Madrasa/Boarding/Zakat/Sadaqah heads."""
    tid = _resolve_tenant_id(tenant_id)
    ensure_default_account_heads(tenant_id=tid, branch_id=branch_id)
    existing = _tenant_heads_query(tid).all()
    existing_keys = {
        ((h.name or '').strip().lower(), (h.type or '').strip().lower()): h
        for h in existing
    }

    created = []
    for spec in MADRASA_PRESET_ACCOUNT_HEADS:
        key = (spec['name'].strip().lower(), spec['type'].strip().lower())
        if key not in existing_keys:
            head = AccountHead(
                tenant_id=tid,
                branch_id=branch_id,
                name=spec['name'],
                name_bn=spec['name_bn'],
                type=spec['type'],
                code=spec['code'],
                is_system=True,
                is_active=True,
            )
            db.session.add(head)
            created.append(head)
            existing_keys[key] = head

    if created:
        db.session.commit()

    return _tenant_heads_query(tid).order_by(AccountHead.type.asc(), AccountHead.id.asc()).all()


def generate_voucher_no(voucher_type: str, year: str | None = None, tenant_id: int | None = None) -> str:
    """
    Generates a globally unique voucher number:
      - Default tenant (1 or None): CR-YYYY-NNNN / DR-YYYY-NNNN
      - Secondary tenants (> 1):    T{tenant_id}-CR-YYYY-NNNN / T{tenant_id}-DR-YYYY-NNNN
    """
    vtype = (voucher_type or 'credit').strip().lower()
    code = 'CR' if vtype == 'credit' else 'DR'
    yr_raw = str(year or datetime.utcnow().year).strip()
    yr = yr_raw[:4] if len(yr_raw) >= 4 and yr_raw[:4].isdigit() else str(datetime.utcnow().year)

    tid = _resolve_tenant_id(tenant_id)
    if tid is not None and tid > 1:
        prefix = f"T{tid}-{code}-{yr}-"
    else:
        prefix = f"{code}-{yr}-"

    existing_rows = (
        db.session.query(Voucher.voucher_no)
        .filter(Voucher.voucher_no.like(f"{prefix}%"))
        .all()
    )
    max_seq = 0
    plen = len(prefix)
    for (vno,) in existing_rows:
        if not vno or not vno.startswith(prefix):
            continue
        tail = vno[plen:]
        if tail.isdigit():
            val = int(tail)
            if val > max_seq:
                max_seq = val

    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:04d}"
        if not Voucher.query.filter_by(voucher_no=candidate).first():
            return candidate
        seq += 1


def _get_or_create_head(head_name: str, head_type: str, tenant_id=None, branch_id=None) -> AccountHead:
    tid = _resolve_tenant_id(tenant_id)
    heads = ensure_default_account_heads(tenant_id=tid, branch_id=branch_id)
    target_name = (head_name or '').strip().lower()
    target_type = (head_type or 'income').strip().lower()

    for h in heads:
        if (h.name or '').strip().lower() == target_name and (h.type or '').strip().lower() == target_type:
            return h

    for h in heads:
        if (h.type or '').strip().lower() == target_type and h.is_active:
            return h

    head = AccountHead(
        tenant_id=tid,
        branch_id=branch_id,
        name=head_name or ('Income' if target_type == 'income' else 'Expense'),
        type=target_type,
        is_system=False,
        is_active=True,
    )
    db.session.add(head)
    db.session.flush()
    return head


def _resolve_fee_head_name(fee_type: str | None) -> str:
    ft = (fee_type or '').strip().lower()
    if 'admission' in ft or 'ভর্তি' in ft:
        return 'Admission Fee'
    if 'exam' in ft or 'পরীক্ষা' in ft:
        return 'Exam Fee'
    return 'Tuition & Student Fees'


def create_credit_voucher_for_fee(fee_payment, created_by: str = 'System') -> Voucher:
    """Idempotently creates or returns a Credit Voucher for a FeePayment."""
    if fee_payment.id is None:
        db.session.flush()

    existing = Voucher.query.filter_by(ref_type='FeePayment', ref_id=fee_payment.id).first()
    if existing:
        if fee_payment.voucher_id != existing.id:
            fee_payment.voucher_id = existing.id
            db.session.commit()
        return existing

    tid = _resolve_tenant_id(getattr(fee_payment, 'tenant_id', None))
    bid = getattr(fee_payment, 'branch_id', None)
    if bid is None and has_app_context():
        bid = getattr(g, 'current_branch_id', None)

    head_name = _resolve_fee_head_name(getattr(fee_payment, 'fee_type', None))
    head = _get_or_create_head(head_name, 'income', tenant_id=tid, branch_id=bid)

    date_str = (getattr(fee_payment, 'payment_date', None) or datetime.utcnow().strftime('%Y-%m-%d')).strip()
    voucher_no = generate_voucher_no('credit', year=date_str[:4], tenant_id=tid)

    student = getattr(fee_payment, 'student', None)
    if student is not None:
        party_name = student.name_en or 'Student'
        if getattr(student, 'student_uid', None):
            party_name = f"{party_name} ({student.student_uid})"
    else:
        party_name = 'Student'

    amount_val = getattr(fee_payment, 'paid_amount', None)
    if amount_val is None:
        amount_val = getattr(fee_payment, 'amount', 0.0)
    amount = round(float(amount_val or 0.0), 2)

    desc_parts = [f"Fee Receipt {fee_payment.receipt_no}", fee_payment.fee_type or 'Fee']
    if getattr(fee_payment, 'month_name', None):
        desc_parts.append(f"{fee_payment.month_name} {fee_payment.session_year or ''}".strip())
    if getattr(fee_payment, 'remarks', None):
        desc_parts.append(fee_payment.remarks)

    voucher = Voucher(
        tenant_id=tid,
        branch_id=bid,
        voucher_no=voucher_no,
        voucher_type='credit',
        head_id=head.id,
        amount=amount,
        payment_method=fee_payment.payment_method or 'Cash',
        party_name=party_name[:120],
        description=' - '.join(p for p in desc_parts if p),
        date=date_str,
        ref_type='FeePayment',
        ref_id=fee_payment.id,
        status='Approved',
        created_by=created_by or getattr(fee_payment, 'collected_by', None) or 'System',
        approved_by=created_by or getattr(fee_payment, 'collected_by', None) or 'System',
    )
    db.session.add(voucher)
    db.session.flush()

    fee_payment.voucher_id = voucher.id
    db.session.commit()
    return voucher


def create_debit_voucher_for_salary(salary_payment, staff_name: str, created_by: str = 'System') -> Voucher:
    """Idempotently creates or returns a Debit Voucher for a SalaryPayment."""
    if salary_payment.id is None:
        db.session.flush()

    existing = Voucher.query.filter_by(ref_type='SalaryPayment', ref_id=salary_payment.id).first()
    if existing:
        if salary_payment.voucher_id != existing.id:
            salary_payment.voucher_id = existing.id
            db.session.commit()
        return existing

    tid = _resolve_tenant_id(getattr(salary_payment, 'tenant_id', None))
    bid = getattr(salary_payment, 'branch_id', None)
    if bid is None and has_app_context():
        bid = getattr(g, 'current_branch_id', None)

    head = _get_or_create_head('Staff Salary', 'expense', tenant_id=tid, branch_id=bid)

    date_str = (getattr(salary_payment, 'payment_date', None) or datetime.utcnow().strftime('%Y-%m-%d')).strip()
    voucher_no = generate_voucher_no('debit', year=date_str[:4], tenant_id=tid)

    party = (staff_name or '').strip()
    if not party and getattr(salary_payment, 'staff', None) is not None:
        party = salary_payment.staff.name or 'Staff'
    if not party:
        party = 'Staff'

    amount = round(float(getattr(salary_payment, 'net_paid', 0.0) or 0.0), 2)
    desc = f"Staff Salary for {salary_payment.salary_month} - {party}"

    voucher = Voucher(
        tenant_id=tid,
        branch_id=bid,
        voucher_no=voucher_no,
        voucher_type='debit',
        head_id=head.id,
        amount=amount,
        payment_method=salary_payment.payment_method or 'Cash',
        party_name=party[:120],
        description=desc,
        date=date_str,
        ref_type='SalaryPayment',
        ref_id=salary_payment.id,
        status='Approved',
        created_by=created_by or getattr(salary_payment, 'paid_by', None) or 'System',
        approved_by=created_by or getattr(salary_payment, 'paid_by', None) or 'System',
    )
    db.session.add(voucher)
    db.session.flush()

    salary_payment.voucher_id = voucher.id
    db.session.commit()
    return voucher


def create_credit_voucher_for_payment_tx(tx, head_name: str = 'Admission Fee', created_by: str = 'System') -> Voucher:
    """Idempotently creates or returns a Credit Voucher for a non-FeePayment PaymentTransaction."""
    if tx.id is None:
        db.session.flush()

    existing = Voucher.query.filter_by(ref_type='PaymentTransaction', ref_id=tx.id).first()
    if existing:
        if tx.voucher_id != existing.id:
            tx.voucher_id = existing.id
            db.session.commit()
        return existing

    tid = _resolve_tenant_id(getattr(tx, 'tenant_id', None))
    bid = getattr(tx, 'branch_id', None)
    if bid is None and has_app_context():
        bid = getattr(g, 'current_branch_id', None)

    head = _get_or_create_head(head_name or 'Admission Fee', 'income', tenant_id=tid, branch_id=bid)

    ref_dt = getattr(tx, 'verified_at', None) or getattr(tx, 'created_at', None) or datetime.utcnow()
    date_str = ref_dt.strftime('%Y-%m-%d')
    voucher_no = generate_voucher_no('credit', year=date_str[:4], tenant_id=tid)

    party = (getattr(tx, 'payer_name', None) or getattr(tx, 'payer_phone', None) or 'Online Payer').strip()
    amount = round(float(getattr(tx, 'amount', 0.0) or 0.0), 2)
    desc = f"Online Payment ({tx.gateway}) Trx: {tx.tran_id} - {tx.fee_type or tx.purpose}"

    voucher = Voucher(
        tenant_id=tid,
        branch_id=bid,
        voucher_no=voucher_no,
        voucher_type='credit',
        head_id=head.id,
        amount=amount,
        payment_method=tx.gateway or 'Online',
        party_name=party[:120],
        description=desc,
        date=date_str,
        ref_type='PaymentTransaction',
        ref_id=tx.id,
        status='Approved',
        created_by=created_by or getattr(tx, 'verified_by', None) or 'System',
        approved_by=created_by or getattr(tx, 'verified_by', None) or 'System',
    )
    db.session.add(voucher)
    db.session.flush()

    tx.voucher_id = voucher.id
    db.session.commit()
    return voucher
