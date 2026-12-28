from contextvars import ContextVar
import gzip
import os
import sqlite3
from datetime import timedelta

from flask import Flask, g, has_app_context, request, send_from_directory
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_sqlalchemy.session import Session as FSASession
from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Engine
from werkzeug.exceptions import NotFound
from werkzeug.middleware.proxy_fix import ProxyFix

from app.paths import get_bundle_root, get_db_path, get_uploads_dir, ensure_default_uploads

_tenant_engine_ctxvar: ContextVar = ContextVar('tenant_engine_ctxvar', default=None)


def _get_active_tenant_engine():
    try:
        if has_app_context():
            eng = getattr(g, '_tenant_db_engine', None)
            if eng is not None:
                return eng
    except Exception:
        pass
    return _tenant_engine_ctxvar.get()


_MASTER_ONLY_TABLES = {'school_tenant', 'tenant_invoice', 'platform_setting'}


def _targets_master_only(mapper=None, clause=None) -> bool:
    if mapper is not None:
        tbl = getattr(mapper, 'local_table', None)
        if tbl is None:
            tbl = getattr(mapper, 'persist_selectable', None)
        if tbl is not None and getattr(tbl, 'name', None) in _MASTER_ONLY_TABLES:
            return True
        cls = getattr(mapper, 'class_', None)
        if cls is not None and getattr(cls, '__tablename__', None) in _MASTER_ONLY_TABLES:
            return True

    if clause is not None:
        tbl = getattr(clause, 'table', None)
        if tbl is not None and getattr(tbl, 'name', None) in _MASTER_ONLY_TABLES:
            return True

        col_descs = getattr(clause, 'column_descriptions', None)
        if col_descs:
            entities = [d.get('entity') for d in col_descs if d.get('entity') is not None]
            if entities and all(getattr(e, '__tablename__', None) in _MASTER_ONLY_TABLES for e in entities):
                if hasattr(clause, 'get_final_froms'):
                    from_names = {
                        getattr(f, 'name', None)
                        for f in clause.get_final_froms()
                        if getattr(f, 'name', None)
                    }
                    if not from_names or from_names.issubset(_MASTER_ONLY_TABLES):
                        return True
                else:
                    return True

        if hasattr(clause, 'get_final_froms'):
            froms = clause.get_final_froms()
            names = {getattr(f, 'name', None) for f in froms if getattr(f, 'name', None)}
            if names and names.issubset(_MASTER_ONLY_TABLES):
                return True

    return False


class TenantAwareSession(FSASession):
    def get_bind(self, mapper=None, clause=None, bind=None, **kwargs):
        if bind is not None:
            return bind
        if _targets_master_only(mapper, clause):
            return super().get_bind(mapper=mapper, clause=clause, bind=bind, **kwargs)
        active_engine = _get_active_tenant_engine()
        if active_engine is not None:
            return active_engine
        return super().get_bind(mapper=mapper, clause=clause, bind=bind, **kwargs)


db = SQLAlchemy(session_options={"class_": TenantAwareSession})
migrate = Migrate()
login_manager = LoginManager()

# লগইন ছাড়া কেউ অ্যাডমিন পেজে যেতে চাইলে তাকে এই 'login' পেজে পাঠিয়ে দেবে
login_manager.login_view = 'main.login'
login_manager.login_message_category = 'warning'


@event.listens_for(Engine, 'connect')
def _configure_sqlite_pragmas(dbapi_connection, connection_record):
    """Enables SQLite WAL mode and performance PRAGMAs on every connection."""
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        try:
            # busy_timeout MUST run before journal_mode=WAL
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
            cursor.execute("PRAGMA cache_size=-16000;")
        finally:
            cursor.close()


def ensure_database_schema_for_engine(engine):
    """নতুন টেবিল, কলাম এবং ইনডেক্স নিরাপদে নির্দিষ্ট SQLAlchemy engine-এ যুক্ত করে।"""
    import app.models  # noqa: F401
    db.metadata.create_all(bind=engine)

    dialect = engine.dialect.name
    preparer = engine.dialect.identifier_preparer
    inspector = inspect(engine)

    bool_true = "BOOLEAN DEFAULT TRUE" if dialect == "postgresql" else "BOOLEAN DEFAULT 1"
    bool_false = "BOOLEAN DEFAULT FALSE" if dialect == "postgresql" else "BOOLEAN DEFAULT 0"

    table_columns = {
        "school_tenant": [
            ("enabled_modules", "TEXT"),
            ("monthly_rate", "FLOAT"),
            ("rate_override", bool_false),
            ("module_rates", "TEXT"),
            ("storage_quota_mb", "FLOAT DEFAULT 500.0"),
        ],
        "tenant_invoice": [
            ("submitted_method", "VARCHAR(40)"),
            ("submitted_sender_phone", "VARCHAR(30)"),
            ("submitted_trx_id", "VARCHAR(100)"),
            ("payment_submitted_at", "DATETIME"),
        ],
        "platform_setting": [
            ("storage_warn_pct", "INTEGER DEFAULT 80"),
            ("backup_alert_days", "INTEGER DEFAULT 7"),
            ("vapid_public_key", "TEXT"),
            ("vapid_private_key_pem", "TEXT"),
            ("vapid_subject", "VARCHAR(160) DEFAULT 'mailto:admin@sbedusuite.local'"),
            ("fcm_project_id", "VARCHAR(120)"),
            ("android_apk_url", "VARCHAR(300)"),
        ],
        "system_setting": [
            ("active_session", "VARCHAR(10) DEFAULT '2026'"),
            ("id_card_color", "VARCHAR(20) DEFAULT '#0d3b66'"),
            ("id_card_orientation", "VARCHAR(20) DEFAULT 'portrait'"),
            ("id_card_language", "VARCHAR(10) DEFAULT 'en'"),
            ("id_card_template", "VARCHAR(30) DEFAULT 'classic'"),
            ("id_card_custom_label_1", "VARCHAR(40)"),
            ("id_card_custom_value_1", "VARCHAR(80)"),
            ("id_card_custom_label_2", "VARCHAR(40)"),
            ("id_card_custom_value_2", "VARCHAR(80)"),
            ("admit_rules", "TEXT"),
            ("show_watermark", bool_true),
            ("results_published", bool_true),
            ("setup_completed", bool_true),
            ("license_key", "TEXT"),
            ("trial_started_at", "VARCHAR(30)"),
            ("is_demo_mode", bool_false),
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
            ("language", "VARCHAR(10) DEFAULT 'en'"),
            ("phone", "VARCHAR(30)"),
            ("email", "VARCHAR(120)"),
            ("website_tagline", "VARCHAR(200)"),
            ("principal_name", "VARCHAR(100)"),
            ("principal_message", "TEXT"),
            ("bkash_number", "VARCHAR(30)"),
            ("nagad_number", "VARCHAR(30)"),
            ("rocket_number", "VARCHAR(30)"),
            ("payment_instructions", "TEXT"),
            ("sslc_store_id", "VARCHAR(100)"),
            ("sslc_store_pass", "VARCHAR(150)"),
            ("sslc_is_sandbox", bool_true),
            ("sms_gateway_url", "VARCHAR(300)"),
            ("sms_api_key", "VARCHAR(150)"),
            ("institution_type", "VARCHAR(30) DEFAULT 'school'"),
            ("ui_theme_preset", "VARCHAR(30) DEFAULT 'slate_blue'"),
            ("bangla_font_choice", "VARCHAR(120) DEFAULT 'custom:Bornomala-Regular.ttf'"),
            ("letterhead_image", "VARCHAR(255)"),
            ("letterhead_mode", "VARCHAR(20) DEFAULT 'header_only'"),
            ("letterhead_top_margin_mm", "INTEGER DEFAULT 38"),
            ("class_teacher_signature", "VARCHAR(255)"),
            ("marksheet_department", "VARCHAR(120)"),
            ("marksheet_publish_date", "VARCHAR(40)"),
            ("marksheet_template", "VARCHAR(30) DEFAULT 'classic'"),
            ("marksheet_accent_color", "VARCHAR(20) DEFAULT '#1e3a8a'"),
            ("marksheet_language", "VARCHAR(10) DEFAULT 'auto'"),
            ("enable_voice_push", bool_true),
            ("auto_push_on_attendance_present", bool_false),
            ("auto_push_on_attendance_absent", bool_true),
            ("voice_push_sender_name_bn", "VARCHAR(150)"),
            ("school_name_bn", "VARCHAR(180)"),
            ("school_address_bn", "VARCHAR(300)"),
            ("principal_photo", "VARCHAR(255)"),
            ("public_header_menu", "TEXT"),
            ("public_footer_menu", "TEXT"),
            ("hero_slides_json", "TEXT"),
            ("academic_programs_json", "TEXT"),
            ("office_hours_en", "VARCHAR(180)"),
            ("office_hours_bn", "VARCHAR(180)"),
            ("id_card_font_choice", "VARCHAR(120)"),
            ("eiin_number", "VARCHAR(40)"),
            ("established_year", "VARCHAR(20)"),
            ("board_affiliation", "VARCHAR(150)"),
            ("institution_history_bn", "TEXT"),
            ("institution_history_en", "TEXT"),
            ("seo_meta_title", "VARCHAR(160)"),
            ("seo_meta_description", "VARCHAR(320)"),
            ("seo_meta_keywords", "VARCHAR(500)"),
            ("seo_og_image", "VARCHAR(255)"),
            ("seo_google_verification", "VARCHAR(150)"),
            ("seo_allow_indexing", bool_true),
            ("smtp_enabled", bool_false),
            ("smtp_host", "VARCHAR(150)"),
            ("smtp_port", "INTEGER DEFAULT 587"),
            ("smtp_security", "VARCHAR(15) DEFAULT 'tls'"),
            ("smtp_username", "VARCHAR(150)"),
            ("smtp_password", "VARCHAR(255)"),
            ("smtp_from_email", "VARCHAR(150)"),
            ("smtp_from_name", "VARCHAR(120)"),
            ("footer_override_enabled", bool_false),
            ("copyright_year_mode", "VARCHAR(20)"),
            ("copyright_year_text", "VARCHAR(30)"),
            ("footer_custom_text", "VARCHAR(250)"),
            ("footer_custom_text_bn", "VARCHAR(250)"),
            ("hide_powered_by", bool_false),
            ("hide_platform_link", bool_false),
            ("hide_developer_credit", bool_false),
            ("maintenance_enabled", bool_false),
            ("maintenance_message", "TEXT"),
            ("maintenance_message_bn", "TEXT"),
            ("allow_admin_technical_seo", bool_false),
            ("allow_admin_integrations", bool_false),
            ("allow_admin_nav_json", bool_false),
            ("allow_admin_backup_restore", bool_false),
            ("admission_banner_enabled", bool_false),
            ("admission_banner_title", "VARCHAR(160)"),
            ("admission_banner_title_bn", "VARCHAR(160)"),
            ("admission_banner_publish_at", "VARCHAR(20)"),
            ("admission_banner_expires_at", "VARCHAR(20)"),
        ],
        "branch": [
            ("tenant_id", "INTEGER"),
            ("code", "VARCHAR(20)"),
            ("address", "VARCHAR(250)"),
            ("phone", "VARCHAR(30)"),
            ("is_main", bool_true),
            ("is_active", bool_true),
            ("enabled_modules", "TEXT"),
            ("feature_flags", "TEXT"),
        ],
        "class_level": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "student": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "exam": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "user": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
            ("preferred_lang", "VARCHAR(10) DEFAULT 'en'"),
            ("phone", "VARCHAR(30)"),
            ("email", "VARCHAR(120)"),
            ("password_changed_at", "DATETIME"),
            ("is_active", bool_true),
            ("must_change_password", bool_false),
            ("permission_overrides", "TEXT"),
            ("totp_secret", "VARCHAR(64)"),
            ("totp_enabled", bool_false),
        ],
        "teacher_subject": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "attendance": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "audit_log": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
        ],
        "fee_payment": [
            ("tenant_id", "INTEGER"),
            ("branch_id", "INTEGER"),
            ("voucher_id", "INTEGER"),
        ],
        "staff_profile": [
            ("photo_path", "VARCHAR(255)"),
            ("email", "VARCHAR(120)"),
        ],
        "website_notice": [
            ("show_as_popup", bool_false),
            ("popup_expires_at", "VARCHAR(20)"),
            ("publish_at", "VARCHAR(20)"),
            ("expires_at", "VARCHAR(20)"),
            ("meta_title", "VARCHAR(160)"),
            ("meta_description", "VARCHAR(320)"),
            ("created_by_id", "INTEGER"),
            ("review_status", "VARCHAR(20) DEFAULT 'published'"),
            ("reviewed_by_id", "INTEGER"),
            ("review_note", "VARCHAR(300)"),
            ("reviewed_at", "DATETIME"),
            ("deleted_at", "DATETIME"),
            ("deleted_by_id", "INTEGER"),
        ],
        "website_page": [
            ("meta_title", "VARCHAR(160)"),
            ("meta_description", "VARCHAR(320)"),
            ("is_active", bool_true),
            ("created_by_id", "INTEGER"),
            ("review_status", "VARCHAR(20) DEFAULT 'published'"),
            ("reviewed_by_id", "INTEGER"),
            ("review_note", "VARCHAR(300)"),
            ("reviewed_at", "DATETIME"),
            ("deleted_at", "DATETIME"),
            ("deleted_by_id", "INTEGER"),
        ],
        "website_gallery": [
            ("created_by_id", "INTEGER"),
            ("review_status", "VARCHAR(20) DEFAULT 'published'"),
            ("reviewed_by_id", "INTEGER"),
            ("review_note", "VARCHAR(300)"),
            ("reviewed_at", "DATETIME"),
            ("deleted_at", "DATETIME"),
            ("deleted_by_id", "INTEGER"),
        ],
        "committee_group": [
            ("created_by_id", "INTEGER"),
            ("review_status", "VARCHAR(20) DEFAULT 'published'"),
            ("reviewed_by_id", "INTEGER"),
            ("review_note", "VARCHAR(300)"),
            ("reviewed_at", "DATETIME"),
            ("deleted_at", "DATETIME"),
            ("deleted_by_id", "INTEGER"),
        ],
        "committee_member": [
            ("created_by_id", "INTEGER"),
            ("review_status", "VARCHAR(20) DEFAULT 'published'"),
            ("reviewed_by_id", "INTEGER"),
            ("review_note", "VARCHAR(300)"),
            ("reviewed_at", "DATETIME"),
            ("deleted_at", "DATETIME"),
            ("deleted_by_id", "INTEGER"),
        ],
        "subject": [
            ("monthly_full_marks", "INTEGER DEFAULT 30"),
        ],
    }

    index_specs = [
        ("idx_student_uid", "student", ["student_uid"]),
        ("idx_student_class_sess", "student", ["class_id", "session_year"]),
        ("idx_student_branch_sess", "student", ["branch_id", "session_year"]),
        ("idx_mark_student_exam", "mark", ["student_id", "exam_id"]),
        ("idx_mark_sub_exam", "mark", ["subject_id", "exam_id"]),
        ("idx_att_class_date", "attendance", ["class_id", "date"]),
        ("idx_att_student_date", "attendance", ["student_id", "date"]),
        ("idx_fee_date", "fee_payment", ["payment_date"]),
        ("idx_fee_student", "fee_payment", ["student_id"]),
        ("idx_user_email", "user", ["email"]),
        ("idx_committee_group_tenant_order", "committee_group", ["tenant_id", "sort_order"]),
        ("idx_committee_member_group_order", "committee_member", ["group_id", "sort_order"]),
        ("idx_pw_reset_req_tenant_status", "password_reset_request", ["tenant_id", "status"]),
        ("idx_pw_reset_tok_user_exp", "password_reset_token", ["user_id", "expires_at"]),
        ("idx_notice_review_status", "website_notice", ["review_status"]),
        ("idx_page_review_status", "website_page", ["review_status"]),
        ("idx_gallery_review_status", "website_gallery", ["review_status"]),
        ("idx_pdt_tenant_student", "parent_device_token", ["tenant_id", "student_id", "is_active"]),
        ("idx_pdt_tenant_phone", "parent_device_token", ["tenant_id", "guardian_phone", "is_active"]),
        ("idx_val_tenant_dedup", "voice_alert_log", ["tenant_id", "event_dedup_key"]),
        ("idx_val_tenant_created", "voice_alert_log", ["tenant_id", "created_at"]),
    ]

    with engine.begin() as conn:
        for table_name, columns in table_columns.items():
            if not inspector.has_table(table_name):
                continue
            existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
            quoted_table = preparer.quote(table_name)
            for col_name, col_def in columns:
                if col_name not in existing_cols:
                    quoted_col = preparer.quote(col_name)
                    conn.execute(text(f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_col} {col_def}"))

        # Backfill NULL defaults for legacy rows
        if inspector.has_table("user"):
            conn.execute(text("UPDATE \"user\" SET is_active = 1 WHERE is_active IS NULL") if dialect != "mysql" else text("UPDATE `user` SET is_active = 1 WHERE is_active IS NULL"))
            conn.execute(text("UPDATE \"user\" SET must_change_password = 0 WHERE must_change_password IS NULL") if dialect != "mysql" else text("UPDATE `user` SET must_change_password = 0 WHERE must_change_password IS NULL"))
        for rev_tbl in ("website_notice", "website_page", "website_gallery", "committee_group", "committee_member"):
            if inspector.has_table(rev_tbl):
                qt = preparer.quote(rev_tbl)
                conn.execute(text(f"UPDATE {qt} SET review_status = 'published' WHERE review_status IS NULL"))

        existing_indexes_cache = {}
        for idx_name, table_name, cols in index_specs:
            if not inspector.has_table(table_name):
                continue
            quoted_table = preparer.quote(table_name)
            quoted_idx = preparer.quote(idx_name)
            cols_sql = ", ".join(preparer.quote(c) for c in cols)
            if dialect == "mysql":
                if table_name not in existing_indexes_cache:
                    existing_indexes_cache[table_name] = {
                        ix["name"] for ix in inspector.get_indexes(table_name)
                    }
                if idx_name not in existing_indexes_cache[table_name]:
                    conn.execute(text(f"CREATE INDEX {quoted_idx} ON {quoted_table} ({cols_sql})"))
                    existing_indexes_cache[table_name].add(idx_name)
            else:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {quoted_idx} ON {quoted_table} ({cols_sql})"))


def ensure_database_schema(app):
    """নতুন টেবিল, কলাম এবং ইনডেক্স নিরাপদে প্রাইমারি এবং সব বিদ্যমান টেন্যান্ট ডাটাবেজে যুক্ত করে।"""
    with app.app_context():
        ensure_database_schema_for_engine(db.engine)
        from app.services.tenant_service import ensure_default_tenant_and_branch, get_tenant_engine
        from app.models import SchoolTenant
        from app.paths import get_data_dir, tenant_db_exists

        ensure_default_tenant_and_branch()

        # Sync schema across all existing isolated tenant databases immediately on startup
        synced_slugs = set()
        try:
            tenants = SchoolTenant.query.filter(SchoolTenant.slug != 'default').all()
            for t in tenants:
                if t.slug and tenant_db_exists(t.slug):
                    get_tenant_engine(app, t.slug)
                    synced_slugs.add(t.slug)
        except Exception:
            pass

        # Also scan tenants/ directory on disk in case any tenant DB exists outside current query
        try:
            tenants_root = os.path.join(get_data_dir(), 'tenants')
            if os.path.isdir(tenants_root):
                for entry in os.listdir(tenants_root):
                    if entry in synced_slugs or entry == 'default':
                        continue
                    db_file = os.path.join(tenants_root, entry, 'school_data.db')
                    if os.path.isfile(db_file):
                        try:
                            get_tenant_engine(app, entry)
                        except Exception:
                            pass
        except Exception:
            pass


def _load_root_dotenv(bundle_root: str):
    try:
        from dotenv import load_dotenv
    except ImportError:
        return

    candidates = [
        os.path.join(bundle_root, '.env'),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env'),
    ]
    seen = set()
    for path in candidates:
        norm = os.path.abspath(path)
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(norm):
            load_dotenv(norm, override=False)


def create_app():
    bundle_root = get_bundle_root()
    _load_root_dotenv(bundle_root)

    template_folder = os.path.join(bundle_root, 'app', 'templates')
    static_folder = os.path.join(bundle_root, 'app', 'static')
    app = Flask(__name__, template_folder=template_folder, static_folder=static_folder)

    ensure_default_uploads()

    # Configuration
    env_secret = (os.environ.get('SB_SECRET_KEY') or os.environ.get('SECRET_KEY') or '').strip()
    if not env_secret:
        import secrets as _secrets
        from app.paths import get_data_dir
        secret_file = os.path.join(get_data_dir(), '.secret_key')
        try:
            if os.path.isfile(secret_file):
                with open(secret_file, 'r', encoding='utf-8') as sf:
                    env_secret = sf.read().strip()
            if not env_secret:
                env_secret = _secrets.token_hex(32)
                os.makedirs(os.path.dirname(secret_file), exist_ok=True)
                with open(secret_file, 'w', encoding='utf-8') as sf:
                    sf.write(env_secret)
        except OSError:
            env_secret = _secrets.token_hex(32)
    app.config['SECRET_KEY'] = env_secret

    raw_db_url = os.environ.get('DATABASE_URL', '').strip()
    if raw_db_url:
        if raw_db_url.startswith('postgres://'):
            raw_db_url = 'postgresql://' + raw_db_url[len('postgres://'):]
        app.config['SQLALCHEMY_DATABASE_URI'] = raw_db_url
        is_sqlite_uri = raw_db_url.startswith('sqlite:')
    else:
        db_path = get_db_path()
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + db_path
        is_sqlite_uri = True

    if is_sqlite_uri:
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 15}}
    else:
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True, 'pool_recycle': 280}

    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=60)
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 2592000

    # Always serve uploads from active tenant/writable uploads dir, falling back to bundled static uploads
    @app.route('/static/uploads/<path:filename>')
    def serve_writable_uploads(filename):
        active_uploads = get_uploads_dir()
        try:
            return send_from_directory(active_uploads, filename)
        except NotFound:
            bundled_uploads = os.path.join(bundle_root, 'app', 'static', 'uploads')
            if os.path.abspath(active_uploads) != os.path.abspath(bundled_uploads):
                return send_from_directory(bundled_uploads, filename)
            raise

    # Initialize extensions
    app.extensions['tenant_engines'] = {}
    app.extensions['tenant_schema_ready'] = set()
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)

    @app.teardown_appcontext
    def _cleanup_tenant_db_context(exception=None):
        try:
            db.session.remove()
        except Exception:
            pass
        if has_app_context():
            g._tenant_db_engine = None
            g._tenant_uploads_dir = None

    # --- Tenant & i18n Middleware / Jinja Registration ---
    from app.services.tenant_service import resolve_tenant_and_branch, inject_tenant_context
    from app.services.module_service import inject_module_context
    from app.services.i18n import (
        translate, to_bn_digits, format_num, format_currency, inject_i18n_context
    )

    def _list_custom_fonts():
        fonts_dir = os.path.join(app.root_path, 'static', 'fonts', 'custom')
        items = []
        if os.path.isdir(fonts_dir):
            for fname in sorted(os.listdir(fonts_dir)):
                low = fname.lower()
                if low.endswith(('.woff2', '.ttf', '.otf')):
                    label = os.path.splitext(fname)[0].replace('_', ' ').replace('-', ' ')
                    fmt = 'woff2' if low.endswith('.woff2') else ('opentype' if low.endswith('.otf') else 'truetype')
                    items.append({'filename': fname, 'label': label, 'format': fmt})
        return items

    def _resolve_custom_font_pair(custom_fonts, target_fname):
        reg_item = None
        bold_item = None
        by_lower = {cf['filename'].lower(): cf for cf in custom_fonts}
        reg_item = by_lower.get((target_fname or '').lower())
        if not reg_item:
            return None, None
        base, ext = os.path.splitext(reg_item['filename'])
        low_base = base.lower()
        # Pair Regular <-> Bold sibling automatically (e.g., Bornomala-Regular.ttf <-> Bornomala-Bold.ttf)
        if low_base.endswith('-regular') or low_base.endswith('_regular') or low_base.endswith(' regular'):
            prefix = base[:-8]
            for sep in ('-', '_', ' '):
                cand = by_lower.get(f"{prefix}{sep}bold{ext}".lower())
                if cand:
                    bold_item = cand
                    break
        elif low_base.endswith('-bold') or low_base.endswith('_bold') or low_base.endswith(' bold'):
            bold_item = reg_item
            prefix = base[:-5]
            for sep in ('-', '_', ' '):
                cand = by_lower.get(f"{prefix}{sep}regular{ext}".lower())
                if cand:
                    reg_item = cand
                    break
        else:
            for sep in ('-', '_', ' '):
                cand = by_lower.get(f"{base}{sep}bold{ext}".lower())
                if cand:
                    bold_item = cand
                    break
        return reg_item, bold_item

    @app.context_processor
    def _inject_ui_theme_and_fonts():
        from app.services.tenant_service import get_tenant_setting
        from app.models import SystemSetting
        try:
            st = get_tenant_setting()
        except Exception:
            st = None
        accent = (getattr(st, 'ui_theme_preset', None) or 'slate_blue').strip()
        if accent not in ('slate_blue', 'madrasa_emerald', 'warm_indigo', 'minimal_charcoal'):
            accent = 'slate_blue'
        custom_fonts = _list_custom_fonts()
        default_font_choice = (
            'custom:Bornomala-Regular.ttf'
            if any(cf['filename'] == 'Bornomala-Regular.ttf' for cf in custom_fonts)
            else 'hind_siliguri'
        )
        font_choice = (getattr(st, 'bangla_font_choice', None) or '').strip()
        # Global fallback: if this tenant/page has no custom font selected, inherit from main/any configured custom font
        if not font_choice or font_choice == 'hind_siliguri':
            try:
                global_st = (
                    SystemSetting.query
                    .filter(SystemSetting.bangla_font_choice.isnot(None))
                    .filter(SystemSetting.bangla_font_choice != '')
                    .filter(SystemSetting.bangla_font_choice != 'hind_siliguri')
                    .order_by(SystemSetting.id.asc())
                    .first()
                )
                if global_st and getattr(global_st, 'bangla_font_choice', None):
                    font_choice = global_st.bangla_font_choice.strip()
            except Exception:
                pass
        if not font_choice or (font_choice == 'hind_siliguri' and default_font_choice.startswith('custom:')):
            font_choice = default_font_choice
        custom_font_item = None
        custom_font_bold_item = None
        if font_choice.startswith('custom:'):
            target_fname = font_choice.split(':', 1)[1]
            custom_font_item, custom_font_bold_item = _resolve_custom_font_pair(custom_fonts, target_fname)
        import hashlib
        from app.services.i18n import get_current_lang
        _lang = get_current_lang()
        _s_en = (getattr(st, 'school_name', None) or '').strip() if st else ''
        _s_bn = (getattr(st, 'school_name_bn', None) or '').strip() if st else ''
        _a_en = (getattr(st, 'school_address', None) or '').strip() if st else ''
        _a_bn = (getattr(st, 'school_address_bn', None) or '').strip() if st else ''
        _logo = (getattr(st, 'school_logo', None) or '').strip() if st else ''
        _tenant_obj = getattr(g, 'current_tenant', None)
        _slug = (getattr(_tenant_obj, 'slug', None) or 'default').strip() if _tenant_obj else 'default'
        _disp_name = (_s_bn if (_lang == 'bn' and _s_bn) else (_s_en or _s_bn or 'SB EduSuite'))
        _pwa_ver = hashlib.md5(f"{_slug}:{_logo}:{_disp_name}:{_lang}".encode('utf-8')).hexdigest()[:10]
        return {
            'available_custom_fonts': custom_fonts,
            'active_ui_accent': accent,
            'active_bangla_font': font_choice,
            'active_custom_font_item': custom_font_item,
            'active_custom_font_bold_item': custom_font_bold_item,
            'display_school_name': _disp_name,
            'display_school_address': (_a_bn if (_lang == 'bn' and _a_bn) else (_a_en or _a_bn)),
            'pwa_ver': _pwa_ver,
        }

    app.before_request(resolve_tenant_and_branch)
    from app.services.governance_service import (
        enforce_maintenance_and_security_guards,
        inject_governance_context,
    )
    app.before_request(enforce_maintenance_and_security_guards)
    app.context_processor(inject_tenant_context)
    app.context_processor(inject_module_context)
    app.context_processor(inject_i18n_context)
    app.context_processor(inject_governance_context)
    from app.services.result_engine import format_ordinal_bn
    app.jinja_env.globals.update(
        _=translate,
        t=translate,
        to_bn_digits=to_bn_digits,
        format_num=format_num,
        format_currency=format_currency,
        format_ordinal_bn=format_ordinal_bn,
    )

    # --- Static Caching & Built-in Pure-Python Gzip Compression ---
    @app.after_request
    def _apply_caching_and_gzip(response):
        path = request.path or ''
        if path == '/sw.js':
            response.headers['Cache-Control'] = 'no-cache'
        elif path.startswith('/static/uploads/'):
            response.headers['Cache-Control'] = 'public, max-age=86400'
        elif path.startswith('/static/'):
            response.headers['Cache-Control'] = 'public, max-age=2592000'

        if (
            'Content-Encoding' not in response.headers
            and response.status_code == 200
            and not response.direct_passthrough
            and 'gzip' in request.headers.get('Accept-Encoding', '').lower()
        ):
            mimetype = (response.mimetype or '').lower()
            if mimetype.startswith('text/') or mimetype in (
                'application/json',
                'application/javascript',
                'application/xml',
                'image/svg+xml',
            ):
                data = response.get_data()
                if len(data) >= 512:
                    compressed = gzip.compress(data, compresslevel=6)
                    response.set_data(compressed)
                    response.headers['Content-Encoding'] = 'gzip'
                    response.headers['Content-Length'] = str(len(compressed))
                    response.vary.add('Accept-Encoding')

        return response

    # --- Blueprint Registration ---
    from app.routes import main
    from app.academic import academic_bp
    from app.students import students_bp
    from app.marks import marks_bp
    from app.reports import reports_bp

    app.register_blueprint(main)
    app.register_blueprint(academic_bp)
    app.register_blueprint(students_bp)
    app.register_blueprint(marks_bp)
    app.register_blueprint(reports_bp)

    # Operations Blueprint (Attendance, Certificates, Fees, Backup, Audit Logs)
    try:
        from app.operations import operations_bp
        app.register_blueprint(operations_bp)
    except ImportError:
        pass

    # New Modular Blueprints (M2A - M2E), Question Builder & SaaS Showcase
    for mod_path, bp_attr in (
        ('app.website', 'website_bp'),
        ('app.hr_attendance', 'hr_bp'),
        ('app.accounting', 'accounting_bp'),
        ('app.payments', 'payments_bp'),
        ('app.portal', 'portal_bp'),
        ('app.superadmin', 'superadmin_bp'),
        ('app.saas', 'saas_bp'),
        ('app.questions', 'questions_bp'),
        ('app.phase7', 'phase7_bp'),
        ('app.phase8', 'phase8_bp'),
        ('app.voice_alerts', 'voice_alerts_bp'),
    ):
        try:
            mod = __import__(mod_path, fromlist=[bp_attr])
            bp = getattr(mod, bp_attr)
            app.register_blueprint(bp)
        except ImportError:
            pass

    # Zero-dependency CSRF protection, Rate Limiting, Security Headers & Bilingual Error Pages
    # Registered AFTER _apply_caching_and_gzip so CSRF HTML injection runs BEFORE gzip (LIFO order)
    from app.services.security import register_security_hooks
    register_security_hooks(app)

    ensure_database_schema(app)

    # Support reverse proxies / Cloudflare Tunnel (https X-Forwarded-Proto & Host)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    return app


# User Loader for Flask-Login
@login_manager.user_loader
def load_user(user_id):
    from flask import session as flask_session
    from app.models import User
    from app.services.password_service import compute_password_fingerprint
    try:
        uid = int(user_id)
    except (ValueError, TypeError):
        return None
    user = User.query.get(uid)
    if not user:
        return None
    if getattr(user, 'is_active', True) is False:
        return None
    sess_fp = flask_session.get('_pw_fp')
    if sess_fp:
        expected_fp = compute_password_fingerprint(user.password_hash)
        if sess_fp != expected_fp:
            flask_session.pop('_pw_fp', None)
            return None
    sess_tok = flask_session.get('_sess_tok')
    if sess_tok:
        try:
            from app.models import UserSession
            u_sess = UserSession.query.filter_by(session_token=sess_tok, user_id=user.id).first()
            if u_sess is not None and u_sess.revoked_at is not None:
                flask_session.pop('_sess_tok', None)
                return None
        except Exception:
            pass
    return user
