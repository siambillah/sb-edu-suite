"""
Phase 8 Blueprint — Full Campus Suite (All 7 Pillars):
  8.1 Madrasa Zakat, Sadaqah & Lillah Boarding Fund (/donations + QR Printable Receipt + Auto Voucher)
  8.2 Library / Kitabkhana Management (/library + Book Issue/Return + Overdue & Auto Late Fine)
  8.3 Scholarships, Orphan / Lillah & Sibling Fee Waiver Rules (/fees/waivers — auto-applied in due engine)
  8.4 Transport / School Bus & Van Route Management (/transport + Seat Capacity + Auto-Voucher Fee + Parent Portal)
  8.5 School Store, Uniform & Inventory Stock Register (/inventory + Stock IN/OUT/SALE + Low Stock Alerts + Auto Voucher)
  8.6 Academic Holiday Calendar & Event Planner (/calendar + Printable Yearly Sheet + Parent/Public view)
  8.7 Guardian Feedback & Helpdesk Ticket Desk (/feedback + Parent Portal submission -> Staff Reply & Resolve)
"""

from datetime import datetime, timedelta
import math

from flask import (
    Blueprint,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from app import db
from app.models import (
    AcademicEvent,
    DonationRecord,
    FeePayment,
    GuardianFeedback,
    InventoryItem,
    InventoryTransaction,
    LibraryBook,
    LibraryIssue,
    Student,
    StudentFeeWaiver,
    TransportAllocation,
    TransportRoute,
    Voucher,
    log_activity,
)
from app.services.accounting_service import (
    _get_or_create_head,
    create_credit_voucher_for_fee,
    ensure_madrasa_account_heads,
    generate_voucher_no,
)
from app.services.auth_service import (
    accountant_or_admin_required,
    admin_required,
    staff_required,
)
from app.services.qr_generator import generate_qr_svg
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)

phase8_bp = Blueprint('phase8', __name__)


def _safe_int(value, default=None):
    try:
        if value is None or str(value).strip() == '':
            return default
        parsed = float(value)
        if not math.isfinite(parsed):
            return default
        return int(parsed)
    except (ValueError, TypeError, OverflowError):
        return default


def _safe_float(value, default=0.0):
    try:
        if value is None or str(value).strip() == '':
            return default
        parsed = float(value)
        if not math.isfinite(parsed):
            return default
        return parsed
    except (ValueError, TypeError, OverflowError):
        return default


def _resolve_write_branch_id():
    bid = getattr(g, 'current_branch_id', None)
    if bid is not None:
        return bid
    avail = getattr(g, 'available_branches', None) or []
    return avail[0].id if avail else None


def _create_credit_voucher_generic(
    *,
    head_name: str,
    amount: float,
    date_str: str,
    party_name: str,
    payment_method: str,
    description: str,
    ref_type: str,
    ref_id: int,
    created_by: str,
    use_madrasa_heads: bool = False,
):
    """Creates a Credit Voucher in double-entry accounting for Donations or Store Sales."""
    tid = getattr(g, 'current_tenant_id', None)
    bid = _resolve_write_branch_id()
    if use_madrasa_heads:
        ensure_madrasa_account_heads(tenant_id=tid, branch_id=bid)
    head = _get_or_create_head(head_name, 'income', tenant_id=tid, branch_id=bid)
    vno = generate_voucher_no('credit', year=(date_str or '')[:4], tenant_id=tid)
    v = Voucher(
        tenant_id=tid,
        branch_id=bid,
        voucher_no=vno,
        voucher_type='credit',
        date=date_str or datetime.now().strftime('%Y-%m-%d'),
        head_id=head.id,
        amount=round(float(amount or 0.0), 2),
        payment_method=(payment_method or 'Cash')[:30],
        party_name=(party_name or 'General')[:120],
        description=(description or '')[:250],
        ref_type=ref_type,
        ref_id=ref_id,
        status='Approved',
        created_by=created_by,
        approved_by=created_by,
    )
    db.session.add(v)
    db.session.flush()
    return v


# =========================================================
# 8.1 MADRASA ZAKAT, SADAQAH & LILLAH BOARDING FUND
# =========================================================
FUND_TYPES = [
    'Zakat',
    'Fitrah',
    'Lillah Boarding',
    'Sadaqah',
    'General Donation',
    'Mosque & Construction',
]


@phase8_bp.route('/donations', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
def donations():
    if request.method == 'POST':
        donor_name = (request.form.get('donor_name') or '').strip()[:140]
        amount = max(0.0, _safe_float(request.form.get('amount'), 0.0))
        fund_type = (request.form.get('fund_type') or 'General Donation').strip()[:60]
        donation_date = (request.form.get('donation_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
        payment_method = (request.form.get('payment_method') or 'Cash').strip()[:40]

        if not donor_name or amount <= 0:
            flash('⚠️ দাতার নাম এবং টাকার পরিমাণ অবশ্যই দিতে হবে।', 'warning')
            return redirect(url_for('phase8.donations'))

        tid = getattr(g, 'current_tenant_id', None)
        bid = _resolve_write_branch_id()
        ts_part = datetime.now().strftime('%Y%m%d%H%M%S%f')[-12:]
        prefix = f"T{tid}-DON-" if (tid and tid > 1) else "DON-"
        receipt_no = f"{prefix}{ts_part}"

        rec = DonationRecord(
            tenant_id=tid,
            branch_id=bid,
            receipt_no=receipt_no[:40],
            fund_type=fund_type,
            donor_name=donor_name,
            donor_phone=(request.form.get('donor_phone') or '').strip()[:30] or None,
            donor_address=(request.form.get('donor_address') or '').strip()[:220] or None,
            amount=round(amount, 2),
            payment_method=payment_method,
            donation_date=donation_date,
            remarks=(request.form.get('remarks') or '').strip()[:250] or None,
            received_by=current_user.username,
        )
        db.session.add(rec)
        db.session.flush()

        # Auto-link accounting credit voucher
        try:
            ft_lo = fund_type.lower()
            if 'zakat' in ft_lo or 'fitrah' in ft_lo:
                head_name = 'Zakat & Fitrah Fund'
            elif 'lillah' in ft_lo or 'boarding' in ft_lo:
                head_name = 'Lillah Boarding Fee'
            else:
                head_name = 'Donation & Sadaqah'
            v = _create_credit_voucher_generic(
                head_name=head_name,
                amount=rec.amount,
                date_str=donation_date,
                party_name=donor_name,
                payment_method=payment_method,
                description=f"Donation Receipt {rec.receipt_no} ({fund_type})",
                ref_type='DonationRecord',
                ref_id=rec.id,
                created_by=current_user.username,
                use_madrasa_heads=True,
            )
            rec.voucher_id = v.id
        except Exception:
            pass

        db.session.commit()
        log_activity('DONATION_RECEIVED', 'DonationRecord', rec.id, f'{donor_name}: {rec.amount} ({fund_type})')
        flash(f'✅ দান রসিদ #{rec.receipt_no} (৳{rec.amount:.0f} — {fund_type}) সফলভাবে সংরক্ষিত হয়েছে!', 'success')
        return redirect(url_for('phase8.donations'))

    fund_filter = (request.args.get('fund_type') or '').strip()
    month_filter = (request.args.get('month') or '').strip()[:7]

    q = scope_model_query(DonationRecord.query, DonationRecord)
    if fund_filter:
        q = q.filter(DonationRecord.fund_type == fund_filter)
    if month_filter and len(month_filter) == 7:
        q = q.filter(DonationRecord.donation_date.like(f'{month_filter}-%'))
    records = q.order_by(DonationRecord.donation_date.desc(), DonationRecord.id.desc()).limit(200).all()

    total_amount = round(sum(float(r.amount or 0) for r in records), 2)
    zakat_total = round(sum(float(r.amount or 0) for r in records if (r.fund_type or '').lower() in ('zakat', 'fitrah')), 2)
    lillah_total = round(sum(float(r.amount or 0) for r in records if 'lillah' in (r.fund_type or '').lower()), 2)

    return render_template(
        'phase8/donations.html',
        records=records,
        fund_types=FUND_TYPES,
        fund_filter=fund_filter,
        month_filter=month_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        total_amount=total_amount,
        zakat_total=zakat_total,
        lillah_total=lillah_total,
    )


@phase8_bp.route('/donations/<int:rec_id>/receipt', methods=['GET'])
@login_required
@accountant_or_admin_required
def donation_receipt(rec_id):
    rec = get_scoped_or_404(DonationRecord, rec_id)
    qr_payload = f"DONATION|{rec.receipt_no}|{rec.donor_name}|{rec.fund_type}|BDT {rec.amount:.0f}|{rec.donation_date}"
    qr_svg = generate_qr_svg(qr_payload, border=2)
    return render_template('phase8/donation_receipt.html', rec=rec, qr_svg=qr_svg)


@phase8_bp.route('/donations/<int:rec_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_donation(rec_id):
    rec = get_scoped_or_404(DonationRecord, rec_id)
    db.session.delete(rec)
    db.session.commit()
    flash('🗑️ দান রেকর্ড মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase8.donations'))


# =========================================================
# 8.2 LIBRARY / KITABKHANA MANAGEMENT
# =========================================================
@phase8_bp.route('/library', methods=['GET'])
@login_required
@staff_required
def library_dashboard():
    q_search = (request.args.get('q') or '').strip()
    bk_q = scope_model_query(LibraryBook.query, LibraryBook)
    if q_search:
        bk_q = bk_q.filter(
            LibraryBook.title.ilike(f'%{q_search}%')
            | LibraryBook.author.ilike(f'%{q_search}%')
            | LibraryBook.isbn_or_code.ilike(f'%{q_search}%')
        )
    books = bk_q.order_by(LibraryBook.title.asc()).all()

    issues = (
        scope_model_query(LibraryIssue.query, LibraryIssue)
        .order_by(LibraryIssue.status.asc(), LibraryIssue.id.desc())
        .limit(150)
        .all()
    )
    today_str = datetime.now().strftime('%Y-%m-%d')
    active_issues = [i for i in issues if i.status == 'Issued']
    overdue_issues = [i for i in active_issues if (i.due_date or '') < today_str]

    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.name_en.asc())
        .all()
    )
    return render_template(
        'phase8/library.html',
        books=books,
        issues=issues,
        active_count=len(active_issues),
        overdue_count=len(overdue_issues),
        students=students,
        q_search=q_search,
        today_str=today_str,
        default_due=(datetime.now() + timedelta(days=14)).strftime('%Y-%m-%d'),
    )


@phase8_bp.route('/library/books', methods=['POST'])
@login_required
@staff_required
def library_add_book():
    title = (request.form.get('title') or '').strip()[:200]
    if not title:
        flash('⚠️ বই / কিতাবের নাম দিতে হবে।', 'warning')
        return redirect(url_for('phase8.library_dashboard'))
    copies = max(1, _safe_int(request.form.get('total_copies'), 1) or 1)
    book = LibraryBook(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        title=title,
        author=(request.form.get('author') or '').strip()[:140] or None,
        isbn_or_code=(request.form.get('isbn_or_code') or '').strip()[:60] or None,
        category=(request.form.get('category') or 'General').strip()[:80],
        shelf_no=(request.form.get('shelf_no') or '').strip()[:40] or None,
        language=(request.form.get('language') or 'Bangla').strip()[:30],
        total_copies=copies,
        available_copies=copies,
    )
    db.session.add(book)
    db.session.commit()
    log_activity('LIBRARY_BOOK_ADDED', 'LibraryBook', book.id, f'{book.title} ({copies} copies)')
    flash(f'✅ "{book.title}" লাইব্রেরি ক্যাটালগে যুক্ত হয়েছে।', 'success')
    return redirect(url_for('phase8.library_dashboard'))


@phase8_bp.route('/library/issue', methods=['POST'])
@login_required
@staff_required
def library_issue_book():
    book_id = _safe_int(request.form.get('book_id'))
    if not book_id:
        flash('⚠️ বই নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase8.library_dashboard'))
    book = get_scoped_or_404(LibraryBook, book_id)
    if (book.available_copies or 0) <= 0:
        flash(f'❌ "{book.title}"-এর কোনো খালি কপি অবশিষ্ট নেই!', 'danger')
        return redirect(url_for('phase8.library_dashboard'))

    student_id = _safe_int(request.form.get('student_id'))
    borrower_name = (request.form.get('borrower_name') or '').strip()[:140]
    borrower_phone = (request.form.get('borrower_phone') or '').strip()[:30]
    borrower_type = 'student'
    if student_id:
        st = get_scoped_or_404(Student, student_id)
        if not borrower_name:
            borrower_name = st.name_en
        if not borrower_phone:
            borrower_phone = (st.guardian_phone or st.phone or '')[:30]
    else:
        borrower_type = 'staff'

    if not borrower_name:
        flash('⚠️ গ্রহীতার নাম বা শিক্ষার্থী নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase8.library_dashboard'))

    issue_date = (request.form.get('issue_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    due_date = (request.form.get('due_date') or (datetime.now() + timedelta(days=14)).strftime('%Y-%m-%d')).strip()[:15]
    daily_fine = max(0.0, _safe_float(request.form.get('daily_fine_rate'), 5.0))

    iss = LibraryIssue(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        book_id=book.id,
        borrower_type=borrower_type,
        student_id=student_id,
        borrower_name=borrower_name,
        borrower_phone=borrower_phone or None,
        issue_date=issue_date,
        due_date=due_date,
        daily_fine_rate=daily_fine,
        fine_amount=0.0,
        status='Issued',
        issued_by=current_user.username,
    )
    book.available_copies = max(0, (book.available_copies or 0) - 1)
    db.session.add(iss)
    db.session.commit()
    log_activity('LIBRARY_BOOK_ISSUED', 'LibraryIssue', iss.id, f'{book.title} -> {borrower_name} (due {due_date})')
    flash(f'✅ "{book.title}" {borrower_name}-কে ইস্যু করা হয়েছে (ফেরত তারিখ: {due_date})।', 'success')
    return redirect(url_for('phase8.library_dashboard'))


@phase8_bp.route('/library/issues/<int:issue_id>/return', methods=['POST'])
@login_required
@staff_required
def library_return_book(issue_id):
    iss = get_scoped_or_404(LibraryIssue, issue_id)
    if iss.status == 'Returned':
        flash('ℹ️ বইটি ইতিমধ্যেই ফেরত নেওয়া হয়েছে।', 'info')
        return redirect(url_for('phase8.library_dashboard'))

    ret_str = (request.form.get('return_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    fine = 0.0
    try:
        due_dt = datetime.strptime(iss.due_date[:10], '%Y-%m-%d').date()
        ret_dt = datetime.strptime(ret_str[:10], '%Y-%m-%d').date()
        late_days = max(0, (ret_dt - due_dt).days)
        fine = round(late_days * float(iss.daily_fine_rate or 0.0), 2)
    except ValueError:
        fine = 0.0

    iss.return_date = ret_str
    iss.fine_amount = fine
    iss.status = 'Returned'
    if iss.book:
        iss.book.available_copies = min(iss.book.total_copies or 1, (iss.book.available_copies or 0) + 1)
    db.session.commit()
    log_activity('LIBRARY_BOOK_RETURNED', 'LibraryIssue', iss.id, f'Returned with fine {fine}')
    msg = f'✅ বইটি ফেরত নেওয়া হয়েছে! বিলম্ব জরিমানা: ৳{fine:.0f}' if fine > 0 else '✅ বইটি সময়মতো ফেরত নেওয়া হয়েছে!'
    flash(msg, 'success')
    return redirect(url_for('phase8.library_dashboard'))


# =========================================================
# 8.3 SCHOLARSHIPS, ORPHAN / LILLAH & SIBLING FEE WAIVERS
# =========================================================
WAIVER_TYPES = [
    'Orphan / Lillah (এতিম / লিল্লাহ)',
    'Merit Scholarship (মেধাবৃত্তি)',
    'Sibling Discount (ভাই-বোন ছাড়)',
    'Staff Ward (শিক্ষক/কর্মী সন্তান)',
    'Special Concession (বিশেষ মওকুফ)',
]


@phase8_bp.route('/fees/waivers', methods=['GET', 'POST'])
@login_required
@accountant_or_admin_required
def fee_waivers():
    if request.method == 'POST':
        student_id = _safe_int(request.form.get('student_id'))
        if not student_id:
            flash('⚠️ শিক্ষার্থী নির্বাচন করুন।', 'warning')
            return redirect(url_for('phase8.fee_waivers'))
        st = get_scoped_or_404(Student, student_id)
        mode = (request.form.get('discount_mode') or 'percent').strip().lower()
        if mode not in ('percent', 'fixed'):
            mode = 'percent'
        val = max(0.0, _safe_float(request.form.get('discount_value'), 0.0))
        if mode == 'percent':
            val = min(100.0, val)
        if val <= 0:
            flash('⚠️ ডিসকাউন্ট মান শূন্যের চেয়ে বেশি হতে হবে।', 'warning')
            return redirect(url_for('phase8.fee_waivers'))

        w = StudentFeeWaiver(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            student_id=st.id,
            waiver_type=(request.form.get('waiver_type') or 'Merit Scholarship').strip()[:60],
            discount_mode=mode,
            discount_value=round(val, 2),
            session_year=(request.form.get('session_year') or st.session_year or '').strip()[:20] or None,
            reason=(request.form.get('reason') or '').strip()[:250] or None,
            is_active=True,
            approved_by=current_user.username,
        )
        db.session.add(w)
        db.session.commit()
        log_activity('FEE_WAIVER_CREATED', 'StudentFeeWaiver', w.id, f'{st.name_en}: {w.waiver_type} ({val} {mode})')
        flash(f'✅ {st.name_en}-এর জন্য বেতন মওকুফ/বৃত্তি রুল সক্রিয় হয়েছে!', 'success')
        return redirect(url_for('phase8.fee_waivers'))

    from app.services.session_service import get_active_session_year
    active_session = get_active_session_year()
    waivers = scope_model_query(StudentFeeWaiver.query, StudentFeeWaiver).order_by(StudentFeeWaiver.id.desc()).all()
    base_st_q = scope_model_query(Student.query, Student).filter(
        (Student.status == 'Active') | (Student.status.is_(None))
    )
    students = (
        base_st_q.filter(Student.session_year == str(active_session))
        .order_by(Student.class_id.asc(), Student.roll_number.asc())
        .all()
    )
    if not students:
        students = base_st_q.order_by(Student.class_id.asc(), Student.roll_number.asc()).all()
    return render_template(
        'phase8/fee_waivers.html',
        waivers=waivers,
        students=students,
        waiver_types=WAIVER_TYPES,
        active_session=active_session,
    )


@phase8_bp.route('/fees/waivers/<int:waiver_id>/toggle', methods=['POST'])
@login_required
@accountant_or_admin_required
def toggle_fee_waiver(waiver_id):
    w = get_scoped_or_404(StudentFeeWaiver, waiver_id)
    w.is_active = not bool(w.is_active)
    db.session.commit()
    flash('✅ কনসেশন স্ট্যাটাস আপডেট হয়েছে।', 'info')
    return redirect(url_for('phase8.fee_waivers'))


@phase8_bp.route('/fees/waivers/<int:waiver_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_fee_waiver(waiver_id):
    w = get_scoped_or_404(StudentFeeWaiver, waiver_id)
    db.session.delete(w)
    db.session.commit()
    flash('🗑️ বেতন মওকুফ রুল মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase8.fee_waivers'))


# =========================================================
# 8.4 TRANSPORT / SCHOOL BUS & VAN ROUTE MANAGEMENT
# =========================================================
@phase8_bp.route('/transport', methods=['GET'])
@login_required
@admin_required
def transport_dashboard():
    routes = scope_model_query(TransportRoute.query, TransportRoute).order_by(TransportRoute.route_name.asc()).all()
    allocations = (
        scope_model_query(TransportAllocation.query, TransportAllocation)
        .filter(TransportAllocation.status == 'Active')
        .order_by(TransportAllocation.id.desc())
        .all()
    )
    occ_by_route = {}
    for a in allocations:
        occ_by_route[a.route_id] = occ_by_route.get(a.route_id, 0) + 1

    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.name_en.asc())
        .all()
    )
    return render_template(
        'phase8/transport.html',
        routes=routes,
        allocations=allocations,
        occ_by_route=occ_by_route,
        students=students,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        month_name=datetime.now().strftime('%B'),
    )


@phase8_bp.route('/transport/routes', methods=['POST'])
@login_required
@admin_required
def transport_add_route():
    route_name = (request.form.get('route_name') or '').strip()[:120]
    if not route_name:
        flash('⚠️ রুটের নাম দিতে হবে।', 'warning')
        return redirect(url_for('phase8.transport_dashboard'))
    rt = TransportRoute(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        route_name=route_name,
        vehicle_no=(request.form.get('vehicle_no') or '').strip()[:60] or None,
        driver_name=(request.form.get('driver_name') or '').strip()[:100] or None,
        driver_phone=(request.form.get('driver_phone') or '').strip()[:30] or None,
        stops_text=(request.form.get('stops_text') or '').strip()[:300] or None,
        monthly_fee=max(0.0, _safe_float(request.form.get('monthly_fee'), 0.0)),
        capacity=max(1, _safe_int(request.form.get('capacity'), 30) or 30),
        is_active=True,
    )
    db.session.add(rt)
    db.session.commit()
    log_activity('TRANSPORT_ROUTE_ADDED', 'TransportRoute', rt.id, f'Route {rt.route_name}')
    flash(f'✅ পরিবহন রুট "{rt.route_name}" যুক্ত হয়েছে।', 'success')
    return redirect(url_for('phase8.transport_dashboard'))


@phase8_bp.route('/transport/allocate', methods=['POST'])
@login_required
@admin_required
def transport_allocate():
    student_id = _safe_int(request.form.get('student_id'))
    route_id = _safe_int(request.form.get('route_id'))
    if not student_id or not route_id:
        flash('⚠️ শিক্ষার্থী এবং রুট নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase8.transport_dashboard'))
    st = get_scoped_or_404(Student, student_id)
    rt = get_scoped_or_404(TransportRoute, route_id)

    used = TransportAllocation.query.filter_by(route_id=rt.id, status='Active').count()
    if used >= (rt.capacity or 1):
        flash(f'❌ রুট "{rt.route_name}"-এ আর খালি আসন নেই ({used}/{rt.capacity})।', 'danger')
        return redirect(url_for('phase8.transport_dashboard'))

    fee_val = _safe_float(request.form.get('monthly_fee'), rt.monthly_fee or 0.0)
    alloc = TransportAllocation(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        student_id=st.id,
        route_id=rt.id,
        pickup_stop=(request.form.get('pickup_stop') or '').strip()[:120] or None,
        monthly_fee=max(0.0, fee_val),
        join_date=(request.form.get('join_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15],
        status='Active',
    )
    db.session.add(alloc)
    db.session.commit()
    log_activity('TRANSPORT_ALLOCATED', 'TransportAllocation', alloc.id, f'{st.name_en} -> {rt.route_name}')
    flash(f'✅ {st.name_en}-কে "{rt.route_name}" রুটে যুক্ত করা হয়েছে।', 'success')
    return redirect(url_for('phase8.transport_dashboard'))


@phase8_bp.route('/transport/allocations/<int:alloc_id>/stop', methods=['POST'])
@login_required
@admin_required
def transport_stop(alloc_id):
    alloc = get_scoped_or_404(TransportAllocation, alloc_id)
    alloc.status = 'Stopped'
    db.session.commit()
    flash('ℹ️ শিক্ষার্থীর পরিবহন সেবা বন্ধ (Stopped) করা হয়েছে।', 'info')
    return redirect(url_for('phase8.transport_dashboard'))


@phase8_bp.route('/transport/allocations/<int:alloc_id>/collect-fee', methods=['POST'])
@login_required
@accountant_or_admin_required
def transport_collect_fee(alloc_id):
    alloc = get_scoped_or_404(TransportAllocation, alloc_id)
    amount = max(0.0, _safe_float(request.form.get('amount'), alloc.monthly_fee or 0.0))
    month_name = (request.form.get('month_name') or datetime.now().strftime('%B')).strip()[:25]
    if amount <= 0:
        flash('⚠️ পরিবহন ফি শূন্যের চেয়ে বেশি হতে হবে।', 'warning')
        return redirect(url_for('phase8.transport_dashboard'))

    st = alloc.student
    setting = get_tenant_setting()
    sess_yr = (getattr(setting, 'active_session', None) or str(datetime.now().year)).strip()
    tid = getattr(g, 'current_tenant_id', None)
    ts_part = datetime.now().strftime('%Y%m%d%H%M%S')
    r_prefix = f"T{tid}-TRN-" if (tid and tid > 1) else "TRN-"
    receipt_no = f"{r_prefix}{ts_part}-{alloc.id}"

    fp = FeePayment(
        tenant_id=tid,
        branch_id=_resolve_write_branch_id(),
        receipt_no=receipt_no[:35],
        student_id=st.id,
        session_year=sess_yr,
        fee_type='Transport Fee',
        month_name=month_name,
        amount=amount,
        discount=0.0,
        paid_amount=amount,
        payment_method=(request.form.get('payment_method') or 'Cash').strip()[:30],
        payment_date=datetime.now().strftime('%Y-%m-%d'),
        remarks=f"Route: {alloc.route.route_name if alloc.route else ''}",
        collected_by=current_user.username,
    )
    db.session.add(fp)
    db.session.flush()
    try:
        v = create_credit_voucher_for_fee(fp, created_by=current_user.username)
        if v:
            fp.voucher_id = v.id
    except Exception:
        pass
    db.session.commit()
    log_activity('TRANSPORT_FEE_COLLECTED', 'FeePayment', fp.id, f'{st.name_en}: {amount} ({month_name})')
    flash(f'✅ {st.name_en}-এর পরিবহন ফি (৳{amount:.0f}) রসিদ #{fp.receipt_no} ও ভাউচারসহ সংগ্রহ হয়েছে!', 'success')
    return redirect(url_for('phase8.transport_dashboard'))


# =========================================================
# 8.5 SCHOOL STORE, UNIFORM & INVENTORY MANAGEMENT
# =========================================================
INVENTORY_CATEGORIES = ['Uniform', 'Books & Kitab', 'Stationery', 'Furniture', 'Other']


@phase8_bp.route('/inventory', methods=['GET'])
@login_required
@accountant_or_admin_required
def inventory_dashboard():
    items = scope_model_query(InventoryItem.query, InventoryItem).order_by(InventoryItem.name.asc()).all()
    low_stock_items = [it for it in items if (it.stock_qty or 0) <= (it.reorder_level or 0)]
    txs = (
        scope_model_query(InventoryTransaction.query, InventoryTransaction)
        .order_by(InventoryTransaction.id.desc())
        .limit(100)
        .all()
    )
    students = (
        scope_model_query(Student.query, Student)
        .filter((Student.status == 'Active') | (Student.status.is_(None)))
        .order_by(Student.name_en.asc())
        .all()
    )
    total_stock_value = round(sum(float(it.stock_qty or 0) * float(it.unit_price or 0) for it in items), 2)
    return render_template(
        'phase8/inventory.html',
        items=items,
        low_stock_items=low_stock_items,
        txs=txs,
        students=students,
        categories=INVENTORY_CATEGORIES,
        total_stock_value=total_stock_value,
        today_str=datetime.now().strftime('%Y-%m-%d'),
    )


@phase8_bp.route('/inventory/items', methods=['POST'])
@login_required
@accountant_or_admin_required
def inventory_add_item():
    name = (request.form.get('name') or '').strip()[:150]
    if not name:
        flash('⚠️ পণ্যের নাম দিতে হবে।', 'warning')
        return redirect(url_for('phase8.inventory_dashboard'))
    item = InventoryItem(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        name=name,
        sku_code=(request.form.get('sku_code') or '').strip()[:50] or None,
        category=(request.form.get('category') or 'Stationery').strip()[:60],
        unit=(request.form.get('unit') or 'pcs').strip()[:25],
        stock_qty=max(0, _safe_int(request.form.get('stock_qty'), 0) or 0),
        reorder_level=max(0, _safe_int(request.form.get('reorder_level'), 5) or 5),
        unit_price=max(0.0, _safe_float(request.form.get('unit_price'), 0.0)),
    )
    db.session.add(item)
    db.session.commit()
    log_activity('INVENTORY_ITEM_ADDED', 'InventoryItem', item.id, f'{item.name} (qty={item.stock_qty})')
    flash(f'✅ "{item.name}" স্টোরে যুক্ত হয়েছে।', 'success')
    return redirect(url_for('phase8.inventory_dashboard'))


@phase8_bp.route('/inventory/transaction', methods=['POST'])
@login_required
@accountant_or_admin_required
def inventory_record_tx():
    item_id = _safe_int(request.form.get('item_id'))
    tx_type = (request.form.get('tx_type') or 'IN').strip().upper()
    if tx_type not in ('IN', 'OUT', 'SALE'):
        tx_type = 'IN'
    qty = max(1, _safe_int(request.form.get('quantity'), 1) or 1)
    if not item_id:
        flash('⚠️ পণ্য নির্বাচন করুন।', 'warning')
        return redirect(url_for('phase8.inventory_dashboard'))

    item = get_scoped_or_404(InventoryItem, item_id)
    if tx_type in ('OUT', 'SALE') and (item.stock_qty or 0) < qty:
        flash(f'❌ স্টকে পর্যাপ্ত "{item.name}" নেই (বর্তমান স্টক: {item.stock_qty})।', 'danger')
        return redirect(url_for('phase8.inventory_dashboard'))

    unit_price = max(0.0, _safe_float(request.form.get('unit_price'), item.unit_price or 0.0))
    total_amt = round(qty * unit_price, 2)
    student_id = _safe_int(request.form.get('student_id'))
    party_name = (request.form.get('party_name') or '').strip()[:140]
    if student_id:
        st = get_scoped_or_404(Student, student_id)
        if not party_name:
            party_name = st.name_en

    tx_date = (request.form.get('tx_date') or datetime.now().strftime('%Y-%m-%d')).strip()[:15]
    tx = InventoryTransaction(
        tenant_id=getattr(g, 'current_tenant_id', None),
        branch_id=_resolve_write_branch_id(),
        item_id=item.id,
        tx_type=tx_type,
        quantity=qty,
        unit_price=unit_price,
        total_amount=total_amt,
        student_id=student_id,
        party_name=party_name or None,
        tx_date=tx_date,
        remarks=(request.form.get('remarks') or '').strip()[:250] or None,
        recorded_by=current_user.username,
    )
    if tx_type == 'IN':
        item.stock_qty = (item.stock_qty or 0) + qty
    else:
        item.stock_qty = max(0, (item.stock_qty or 0) - qty)

    db.session.add(tx)
    db.session.flush()

    if tx_type == 'SALE' and total_amt > 0:
        try:
            v = _create_credit_voucher_generic(
                head_name='Miscellaneous Income',
                amount=total_amt,
                date_str=tx_date,
                party_name=party_name or 'Store Sale',
                payment_method='Cash',
                description=f"Store Sale: {item.name} x {qty}",
                ref_type='InventoryTransaction',
                ref_id=tx.id,
                created_by=current_user.username,
            )
            tx.voucher_id = v.id
        except Exception:
            pass

    db.session.commit()
    log_activity('INVENTORY_TX', 'InventoryTransaction', tx.id, f'{tx_type} {item.name} x {qty} (amt={total_amt})')
    flash(f'✅ স্টক {tx_type}: "{item.name}" ({qty} {item.unit}) সফলভাবে রেকর্ড হয়েছে!', 'success')
    return redirect(url_for('phase8.inventory_dashboard'))


# =========================================================
# 8.6 ACADEMIC HOLIDAY CALENDAR & EVENT PLANNER
# =========================================================
EVENT_TYPES = ['Holiday', 'Exam', 'Event', 'Vacation']


@phase8_bp.route('/calendar', methods=['GET', 'POST'])
@login_required
@staff_required
def academic_calendar():
    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()[:180]
        start_date = (request.form.get('start_date') or '').strip()[:15]
        if not title or not start_date:
            flash('⚠️ শিরোনাম ও শুরুর তারিখ অবশ্যই দিতে হবে।', 'warning')
            return redirect(url_for('phase8.academic_calendar'))
        ev = AcademicEvent(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            title=title,
            title_bn=(request.form.get('title_bn') or '').strip()[:180] or None,
            event_type=(request.form.get('event_type') or 'Holiday').strip()[:30],
            start_date=start_date,
            end_date=(request.form.get('end_date') or start_date).strip()[:15],
            description=(request.form.get('description') or '').strip() or None,
            is_public=bool(request.form.get('is_public', '1')),
            created_by=current_user.username,
        )
        db.session.add(ev)
        db.session.commit()
        log_activity('CALENDAR_EVENT_ADDED', 'AcademicEvent', ev.id, f'{ev.title} ({ev.start_date})')
        flash('✅ একাডেমিক ক্যালেন্ডার ইভেন্ট যুক্ত হয়েছে!', 'success')
        return redirect(url_for('phase8.academic_calendar'))

    year_filter = (request.args.get('year') or str(datetime.now().year)).strip()[:4]
    type_filter = (request.args.get('event_type') or '').strip()

    q = scope_model_query(AcademicEvent.query, AcademicEvent)
    if year_filter and len(year_filter) == 4:
        q = q.filter(AcademicEvent.start_date.like(f'{year_filter}-%'))
    if type_filter:
        q = q.filter(AcademicEvent.event_type == type_filter)
    events = q.order_by(AcademicEvent.start_date.asc(), AcademicEvent.id.asc()).all()

    return render_template(
        'phase8/calendar.html',
        events=events,
        event_types=EVENT_TYPES,
        year_filter=year_filter,
        type_filter=type_filter,
        today_str=datetime.now().strftime('%Y-%m-%d'),
    )


@phase8_bp.route('/calendar/<int:ev_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_calendar_event(ev_id):
    ev = get_scoped_or_404(AcademicEvent, ev_id)
    db.session.delete(ev)
    db.session.commit()
    flash('🗑️ ক্যালেন্ডার ইভেন্ট মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('phase8.academic_calendar'))


@phase8_bp.route('/calendar/print', methods=['GET'])
def print_academic_calendar():
    """Printable A4 Yearly Academic Calendar (publicly accessible for parents & website)."""
    year_filter = (request.args.get('year') or str(datetime.now().year)).strip()[:4]
    q = scope_model_query(AcademicEvent.query, AcademicEvent, include_branch=False)
    if not (current_user.is_authenticated and getattr(current_user, 'role', None) in ('admin', 'superadmin', 'teacher')):
        q = q.filter(AcademicEvent.is_public == True)  # noqa: E712
    if year_filter and len(year_filter) == 4:
        q = q.filter(AcademicEvent.start_date.like(f'{year_filter}-%'))
    events = q.order_by(AcademicEvent.start_date.asc()).all()
    return render_template('phase8/calendar_print.html', events=events, year_filter=year_filter)


# =========================================================
# 8.7 GUARDIAN FEEDBACK & HELPDESK TICKET DESK
# =========================================================
FEEDBACK_CATEGORIES = ['Academic', 'Fees', 'Transport', 'Hostel', 'Discipline', 'Suggestion']


@phase8_bp.route('/feedback', methods=['GET'])
@login_required
@staff_required
def feedback_desk():
    status_filter = (request.args.get('status') or 'all').strip()
    q = scope_model_query(GuardianFeedback.query, GuardianFeedback)
    if status_filter in ('Open', 'In Progress', 'Resolved'):
        q = q.filter(GuardianFeedback.status == status_filter)
    tickets = q.order_by(GuardianFeedback.id.desc()).limit(150).all()
    open_count = sum(1 for t in tickets if t.status != 'Resolved')
    return render_template(
        'phase8/feedback.html',
        tickets=tickets,
        status_filter=status_filter,
        open_count=open_count,
    )


@phase8_bp.route('/feedback/submit', methods=['POST'])
def submit_guardian_feedback():
    """Public / Parent Portal guardian inquiry & feedback submission."""
    student = None
    sid = _safe_int(request.form.get('student_id'))
    suid = (request.form.get('student_uid') or '').strip()
    if sid:
        student = scope_model_query(Student.query.filter_by(id=sid), Student, include_branch=False).first()
    elif suid:
        student = scope_model_query(Student.query.filter_by(student_uid=suid), Student, include_branch=False).first()

    guardian_name = (request.form.get('guardian_name') or (student.father_name if student and student.father_name else (student.name_en if student else '')) or '').strip()[:120]
    subject = (request.form.get('subject') or '').strip()[:180]
    message = (request.form.get('message') or '').strip()
    if not guardian_name or not subject or not message:
        flash('⚠️ নাম, বিষয় ও বার্তা অবশ্যই লিখুন।', 'warning')
        return redirect(request.referrer or url_for('portal.parent_dashboard'))

    fb = GuardianFeedback(
        tenant_id=student.tenant_id if (student and student.tenant_id is not None) else getattr(g, 'current_tenant_id', None),
        branch_id=student.branch_id if (student and student.branch_id is not None) else _resolve_write_branch_id(),
        student_id=student.id if student else None,
        guardian_name=guardian_name,
        guardian_phone=(request.form.get('guardian_phone') or (student.guardian_phone if student else '') or '')[:30] or None,
        category=(request.form.get('category') or 'Academic').strip()[:40],
        subject=subject,
        message=message,
        status='Open',
    )
    db.session.add(fb)
    db.session.commit()
    log_activity('FEEDBACK_SUBMITTED', 'GuardianFeedback', fb.id, f'{guardian_name}: {subject}')
    flash('✅ আপনার বার্তা / অভিযোগটি সফলভাবে জমা হয়েছে! কর্তৃপক্ষ শীঘ্রই উত্তর দেবেন।', 'success')
    return redirect(request.referrer or url_for('portal.parent_dashboard'))


@phase8_bp.route('/feedback/<int:ticket_id>/reply', methods=['POST'])
@login_required
@staff_required
def reply_guardian_feedback(ticket_id):
    fb = get_scoped_or_404(GuardianFeedback, ticket_id)
    reply_text = (request.form.get('staff_reply') or '').strip()
    new_status = (request.form.get('status') or 'Resolved').strip()
    if new_status not in ('Open', 'In Progress', 'Resolved'):
        new_status = 'Resolved'
    if reply_text:
        fb.staff_reply = reply_text
    fb.status = new_status
    fb.replied_by = current_user.username
    fb.replied_at = datetime.utcnow()
    db.session.commit()
    log_activity('FEEDBACK_REPLIED', 'GuardianFeedback', fb.id, f'{new_status} by {current_user.username}')
    flash(f'✅ টিকিট #{fb.id} আপডেট হয়েছে ({new_status})।', 'success')
    return redirect(url_for('phase8.feedback_desk'))
