"""
Phase 7.4: Automated Scheduled Maintenance Jobs Service (Cron / SuperAdmin 1-Click Runner).
Performs:
  1. Automated daily local backup snapshots across all active tenants
  2. Automatic 30-day Recycle Bin (Trash) expired item purge across all tenants
  3. Idempotent monthly SaaS subscription invoice generation
  4. Subscription expiry reminder detection (7-day & 3-day warnings)
"""

from datetime import datetime, timedelta

from app import db
from app.models import (
    CommitteeGroup,
    CommitteeMember,
    SchoolTenant,
    TenantInvoice,
    WebsiteGallery,
    WebsiteNotice,
    WebsitePage,
    log_activity,
)
from app.paths import tenant_db_exists
from app.services.backup_service import create_local_auto_backup
from app.services.tenant_service import tenant_db_context


def _generate_invoice_no(billing_month: str) -> str:
    ym = (billing_month or datetime.utcnow().strftime('%Y-%m')).replace('-', '')
    prefix = f'INV-{ym}-'
    existing = (
        TenantInvoice.query
        .filter(TenantInvoice.invoice_no.like(f'{prefix}%'))
        .order_by(TenantInvoice.id.desc())
        .first()
    )
    seq = 1
    if existing and existing.invoice_no:
        tail = existing.invoice_no.rsplit('-', 1)[-1]
        if tail.isdigit():
            seq = int(tail) + 1
    while TenantInvoice.query.filter_by(invoice_no=f'{prefix}{seq:04d}').first():
        seq += 1
    return f'{prefix}{seq:04d}'


def run_daily_maintenance_jobs(app, *, run_backups: bool = True, run_trash_purge: bool = True, run_invoices: bool = True) -> dict:
    """
    Runs all scheduled SaaS maintenance tasks safely across master + isolated tenant DBs.
    Returns a detailed summary dictionary.
    """
    summary = {
        'ran_at': datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC'),
        'backups_created': 0,
        'trash_purged': 0,
        'invoices_created': 0,
        'expiry_warnings': [],
        'errors': [],
    }

    with app.app_context():
        tenant_ids = [row[0] for row in db.session.query(SchoolTenant.id).order_by(SchoolTenant.id.asc()).all()]
        now = datetime.utcnow()
        today = now.date()
        billing_month = now.strftime('%Y-%m')
        due_date = (now + timedelta(days=10)).strftime('%Y-%m-%d')
        trash_cutoff = now - timedelta(days=30)

        for tid in tenant_ids:
            t = db.session.get(SchoolTenant, tid)
            if not t:
                continue
            t_slug = t.slug
            t_name = t.name
            t_expires = t.expires_at
            status_lo = (t.status or 'active').lower()
            plan_up = (t.plan or 'PRO').upper()
            rate = float(t.monthly_rate or 0)
            is_def = (t_slug == 'default') or (tid == 1)

            # 1. Expiry reminder detection (<= 7 days left)
            if status_lo != 'suspended' and plan_up != 'LIFETIME' and t_expires:
                try:
                    exp_dt = datetime.strptime(str(t_expires).strip()[:10], '%Y-%m-%d').date()
                    days_left = (exp_dt - today).days
                    if days_left <= 7:
                        summary['expiry_warnings'].append({
                            'tenant_id': tid,
                            'slug': t_slug,
                            'name': t_name,
                            'expires_at': t_expires,
                            'days_left': days_left,
                        })
                except ValueError:
                    pass

            # 2. Idempotent monthly SaaS invoice generation
            if run_invoices and status_lo != 'suspended' and plan_up not in ('LIFETIME', 'TRIAL'):
                if rate > 0:
                    exists = TenantInvoice.query.filter_by(tenant_id=tid, billing_month=billing_month).first()
                    if not exists:
                        inv = TenantInvoice(
                            tenant_id=tid,
                            invoice_no=_generate_invoice_no(billing_month),
                            billing_month=billing_month,
                            plan=plan_up,
                            amount=round(rate, 2),
                            status='unpaid',
                            due_date=due_date,
                        )
                        db.session.add(inv)
                        db.session.commit()
                        summary['invoices_created'] += 1

            if status_lo == 'suspended':
                continue
            if (not is_def) and (not tenant_db_exists(t_slug)):
                continue

            # 3 & 4. Per-tenant auto-backup snapshot & 30-day Trash purge
            try:
                t_fresh = db.session.get(SchoolTenant, tid)
                with tenant_db_context(app, t_fresh):
                    if run_backups:
                        res = create_local_auto_backup(app, keep_last=7)
                        if res and res.get('ok'):
                            summary['backups_created'] += 1

                    if run_trash_purge:
                        purged_here = 0
                        for model in (WebsiteNotice, WebsitePage, WebsiteGallery, CommitteeMember, CommitteeGroup):
                            expired_rows = model.query.filter(
                                model.deleted_at.isnot(None),
                                model.deleted_at <= trash_cutoff,
                            ).all()
                            for obj in expired_rows:
                                if model is CommitteeGroup:
                                    CommitteeMember.query.filter_by(group_id=obj.id).delete(synchronize_session=False)
                                db.session.delete(obj)
                                purged_here += 1
                        if purged_here:
                            db.session.commit()
                            summary['trash_purged'] += purged_here
            except Exception as exc:
                summary['errors'].append(f"{t_slug}: {exc}")

        log_activity(
            'SCHEDULED_JOBS_RAN',
            'System',
            billing_month,
            f"backups={summary['backups_created']}, trash_purged={summary['trash_purged']}, invoices={summary['invoices_created']}, expiry_warnings={len(summary['expiry_warnings'])}",
        )

    return summary
