import base64
import json
import math
import os
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from werkzeug.security import generate_password_hash

from app import db, ensure_database_schema
from app.models import (
    Branch,
    NotificationLog,
    SchoolTenant,
    SystemSetting,
    User,
)
from app.services import license_service
from app.services.module_service import (
    ALL_MODULE_KEYS,
    MODULES,
    PLAN_PRESETS,
    calculate_monthly_rate,
    get_effective_modules,
    invalidate_module_cache,
    is_module_enabled,
    parse_enabled_modules,
    parse_module_rates,
)
from app.services.notification_service import send_sms
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


def _write_temp_rsa_keypair(path: str):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_nums = private_key.private_numbers()
    pub_nums = priv_nums.public_numbers
    data = {
        "n": hex(pub_nums.n),
        "e": pub_nums.e,
        "d": hex(priv_nums.d),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return pub_nums.n, pub_nums.e


class TestModularSaaSFeatures(BaseTestCase):
    def _seed_users_and_tenants(self):
        with self.app.app_context():
            t1, b1 = ensure_default_tenant_and_branch()
            db.session.add(
                SystemSetting(
                    tenant_id=t1.id,
                    branch_id=b1.id,
                    school_name="Default Academy",
                    setup_completed=True,
                    results_published=True,
                )
            )
            super_admin = User(
                tenant_id=None,
                branch_id=b1.id,
                name="Platform SuperAdmin",
                username="superadmin1",
                password_hash=generate_password_hash("pass123"),
                role="superadmin",
            )
            t1_admin = User(
                tenant_id=t1.id,
                branch_id=b1.id,
                name="Default Admin",
                username="admin1",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )

            t2 = SchoolTenant(
                name="Starter Model School",
                slug="starter",
                plan="STARTER",
                status="active",
                enabled_modules=json.dumps(["core", "results_cards"]),
                monthly_rate=1000.0,
            )
            db.session.add_all([super_admin, t1_admin, t2])
            db.session.flush()

            b2 = Branch(
                tenant_id=t2.id,
                name="Starter Campus",
                code="STR",
                is_main=True,
                is_active=True,
            )
            db.session.add(b2)
            db.session.flush()

            db.session.add(
                SystemSetting(
                    tenant_id=t2.id,
                    branch_id=b2.id,
                    school_name="Starter Model School",
                    setup_completed=True,
                    results_published=True,
                )
            )
            t2_admin = User(
                tenant_id=t2.id,
                branch_id=b2.id,
                name="Starter Admin",
                username="starter_admin",
                password_hash=generate_password_hash("pass123"),
                role="admin",
            )
            db.session.add(t2_admin)
            db.session.commit()
            return {"t1_id": t1.id, "t2_id": t2.id, "b1_id": b1.id, "b2_id": b2.id}

    def _login(self, username, password="pass123", host="localhost"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            headers={"Host": host},
            follow_redirects=False,
        )

    def test_backward_compatibility_none_enables_all_9_modules(self):
        with self.app.app_context():
            t1, _ = ensure_default_tenant_and_branch()
            self.assertIsNone(t1.enabled_modules)
            eff = get_effective_modules(tenant=t1)
            self.assertEqual(eff, set(ALL_MODULE_KEYS))
            self.assertEqual(len(eff), len(MODULES))
            for key in MODULES:
                self.assertTrue(is_module_enabled(key, tenant=t1))

            lic_trial = license_service.get_license_status(setting=None, db_ext=db)
            self.assertTrue(lic_trial["is_trial"])
            self.assertIn("modules", lic_trial)
            self.assertIsNone(lic_trial["modules"])

    def test_plan_presets_custom_rates_overrides_and_nan_inf_rejection(self):
        self.assertEqual(calculate_monthly_rate(PLAN_PRESETS["STARTER"]["modules"], plan="STARTER"), 1000.0)
        self.assertEqual(calculate_monthly_rate(PLAN_PRESETS["STANDARD"]["modules"], plan="STANDARD"), 2000.0)
        self.assertEqual(calculate_monthly_rate(PLAN_PRESETS["PRO"]["modules"], plan="PRO"), 3500.0)
        self.assertEqual(calculate_monthly_rate(PLAN_PRESETS["ENTERPRISE"]["modules"], plan="ENTERPRISE"), 5000.0)

        # Custom subset sums default rates (core=500 + results_cards=500 + fees_accounting=500 = 1500)
        self.assertEqual(
            calculate_monthly_rate(["core", "results_cards", "fees_accounting"], plan="CUSTOM"),
            1500.0,
        )
        # Guarantee core is always included
        self.assertEqual(parse_enabled_modules("results_cards,fees_accounting"), ["core", "results_cards", "fees_accounting"])
        self.assertEqual(parse_enabled_modules("[]"), ["core"])

        # Per-module custom rates override defaults
        self.assertEqual(
            calculate_monthly_rate(
                ["core", "results_cards", "fees_accounting"],
                plan="CUSTOM",
                custom_rates={"fees_accounting": 350},
            ),
            1350.0,
        )
        # Manual override wins
        self.assertEqual(
            calculate_monthly_rate(
                ["core", "results_cards"],
                plan="STARTER",
                manual_override=850.5,
            ),
            850.5,
        )

        # Reject NaN / Inf / negative
        for bad in (float("nan"), float("inf"), float("-inf"), -10.0, "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                calculate_monthly_rate(["core"], plan="CUSTOM", manual_override=bad)
            with self.assertRaises(ValueError):
                parse_module_rates({"core": bad})

    def test_module_required_403_html_json_and_login_redirect_order(self):
        self._seed_users_and_tenants()

        # 1. Unauthenticated requests to @login_required routes MUST still redirect to /login (302), not 403
        for auth_path in ("/accounting", "/fees", "/hr/staff", "/portal/teacher", "/admin/payments"):
            resp = self.client.get(auth_path, headers={"Host": "starter.example.com"}, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, f"Expected login redirect for {auth_path}")
            self.assertIn("/login", resp.headers.get("Location", ""))

        # 2. Public disabled module routes return 403 HTML (and 403 JSON when requested)
        for pub_path in ("/notices", "/teachers", "/gallery", "/admission", "/results", "/page/about", "/pay", "/portal/parent"):
            resp_html = self.client.get(pub_path, headers={"Host": "starter.example.com"})
            self.assertEqual(resp_html.status_code, 403, f"Expected 403 HTML for {pub_path}")
            body = resp_html.get_data(as_text=True)
            self.assertIn("Module Not Enabled", body)

            resp_json = self.client.get(f"{pub_path}?format=json", headers={"Host": "starter.example.com"})
            self.assertEqual(resp_json.status_code, 403, f"Expected 403 JSON for {pub_path}")
            data = resp_json.get_json()
            self.assertFalse(data["ok"])
            self.assertIn("module", data)

        # Public ADMS endpoints gated when hr_biometric is disabled
        resp_adms = self.client.get("/iclock/cdata?SN=TEST01", headers={"Host": "starter.example.com"})
        self.assertEqual(resp_adms.status_code, 403)

        # GET / remains accessible (200) even when website_cms is disabled
        home_resp = self.client.get("/", headers={"Host": "starter.example.com"})
        self.assertEqual(home_resp.status_code, 200)

        # 3. Authenticated starter_admin: enabled core + results_cards -> 200; disabled modules -> 403
        login_r = self._login("starter_admin", host="starter.example.com")
        self.assertEqual(login_r.status_code, 302)

        for ok_path in ("/dashboard", "/marks/entry", "/reports/tabulation", "/reports/certificates"):
            r_ok = self.client.get(ok_path, headers={"Host": "starter.example.com"})
            self.assertEqual(r_ok.status_code, 200, f"Expected 200 for enabled module route {ok_path}")

        for blocked_path in (
            "/fees",
            "/accounting",
            "/hr/staff",
            "/admin/payments",
            "/portal/teacher",
            "/academic/routines",
            "/admin/website",
            "/superadmin/branches",
        ):
            r_blk = self.client.get(blocked_path, headers={"Host": "starter.example.com"})
            self.assertEqual(r_blk.status_code, 403, f"Expected 403 for disabled route {blocked_path}")
            r_blk_json = self.client.get(
                blocked_path,
                headers={"Host": "starter.example.com", "Accept": "application/json"},
            )
            self.assertEqual(r_blk_json.status_code, 403)
            self.assertEqual(r_blk_json.get_json()["ok"], False)

    def test_sms_alerts_disabled_skips_gateway_and_logs_disabled(self):
        ids = self._seed_users_and_tenants()
        with self.app.app_context():
            t2_setting = SystemSetting.query.filter_by(tenant_id=ids["t2_id"]).first()
            t2_setting.sms_gateway_url = "https://sms.invalid.local/send?to={to}&msg={message}"
            t2_setting.sms_api_key = "secret"
            db.session.commit()

            with patch("app.services.notification_service.urllib.request.urlopen") as mock_open:
                log_entry = send_sms(
                    "01711223344",
                    "Test message",
                    setting=t2_setting,
                    tenant_id=ids["t2_id"],
                    branch_id=ids["b2_id"],
                )
            mock_open.assert_not_called()
            self.assertEqual(log_entry.status, "disabled")
            self.assertEqual(log_entry.provider_response, "Skipped: sms_alerts module disabled for tenant")
            self.assertEqual(
                NotificationLog.query.filter_by(tenant_id=ids["t2_id"], status="disabled").count(),
                1,
            )

    def test_rsa_license_modules_intersection_and_keygen_cli(self):
        self._seed_users_and_tenants()
        priv_path = os.path.join(self.temp_dir.name, "test_priv_key.json")
        pub_n, pub_e = _write_temp_rsa_keypair(priv_path)

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        keygen_script = os.path.join(repo_root, "tools", "license_keygen.py")

        # 1. Keygen with --modules
        proc_with_mods = subprocess.run(
            [
                sys.executable,
                keygen_script,
                "--cloud-master",
                "--school",
                "Test Licensed School",
                "--days",
                "90",
                "--plan",
                "CUSTOM",
                "--modules",
                "core,results_cards,fees_accounting",
                "--keyfile",
                priv_path,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc_with_mods.returncode, 0, proc_with_mods.stderr)
        key_with_mods = [ln.strip() for ln in proc_with_mods.stdout.splitlines() if ln.strip().startswith("SB1.")][0]

        # 2. Keygen without --modules omits "modules" from JSON payload
        proc_no_mods = subprocess.run(
            [
                sys.executable,
                keygen_script,
                "--cloud-master",
                "--school",
                "Legacy School",
                "--lifetime",
                "--keyfile",
                priv_path,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc_no_mods.returncode, 0, proc_no_mods.stderr)
        key_no_mods = [ln.strip() for ln in proc_no_mods.stdout.splitlines() if ln.strip().startswith("SB1.")][0]
        raw_payload_b64 = key_no_mods.split(".")[1]
        raw_payload_b64 += "=" * ((4 - len(raw_payload_b64) % 4) % 4)
        decoded_no_mods = json.loads(base64.urlsafe_b64decode(raw_payload_b64).decode("utf-8"))
        self.assertNotIn("modules", decoded_no_mods)

        # 3. Keygen with invalid module fails
        proc_bad = subprocess.run(
            [
                sys.executable,
                keygen_script,
                "--cloud-master",
                "--modules",
                "core,nonexistent_mod",
                "--keyfile",
                priv_path,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(proc_bad.returncode, 0)

        # 4. Verify signature + license_service + tenant intersection
        with patch.object(license_service, "PUBLIC_N", pub_n), patch.object(license_service, "PUBLIC_E", pub_e):
            ok, payload, _ = license_service.verify_license_key(key_with_mods)
            self.assertTrue(ok)
            self.assertEqual(payload.get("modules"), ["core", "results_cards", "fees_accounting"])

            with self.app.app_context():
                t1 = SchoolTenant.query.filter_by(slug="default").first()
                s1 = SystemSetting.query.filter_by(tenant_id=t1.id).first()
                s1.license_key = key_with_mods
                db.session.commit()
                invalidate_module_cache()

                lic_status = license_service.get_license_status(setting=s1, db_ext=db)
                self.assertEqual(lic_status["modules"], ["core", "results_cards", "fees_accounting"])

                # Tenant enabled_modules is None -> restricted by license modules
                self.assertEqual(
                    get_effective_modules(tenant=t1, license_info=lic_status),
                    {"core", "results_cards", "fees_accounting"},
                )

                # Tenant enabled_modules is set -> intersection with license modules (plus core)
                t1.enabled_modules = json.dumps(["core", "results_cards", "website_cms"])
                db.session.commit()
                self.assertEqual(
                    get_effective_modules(tenant=t1, license_info=lic_status),
                    {"core", "results_cards"},
                )

                # License without modules + tenant enabled_modules=None -> all 9 modules
                s1.license_key = key_no_mods
                t1.enabled_modules = None
                db.session.commit()
                lic_legacy = license_service.get_license_status(setting=s1, db_ext=db)
                self.assertIsNone(lic_legacy["modules"])
                self.assertEqual(get_effective_modules(tenant=t1, license_info=lic_legacy), set(ALL_MODULE_KEYS))

    def test_superadmin_create_and_update_tenant_modules_and_rates(self):
        self._seed_users_and_tenants()
        self._login("superadmin1")

        # Create CUSTOM tenant with explicit modules & custom module_rates
        r_create = self.client.post(
            "/superadmin/tenants",
            data={
                "name": "Madrasa Nurania",
                "slug": "nurania",
                "plan": "CUSTOM",
                "modules_submitted": "1",
                "enabled_modules": ["results_cards", "fees_accounting", "sms_alerts"],
                "module_rates": json.dumps({"fees_accounting": 350}),
                "admin_username": "nurania_admin",
                "admin_password": "secret123",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_create.status_code, 200)

        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug="nurania").first()
            self.assertIsNotNone(t)
            self.assertEqual(t.plan, "CUSTOM")
            # core(500) + results_cards(500) + fees_accounting(350) + sms_alerts(300) = 1650
            self.assertEqual(t.monthly_rate, 1650.0)
            self.assertFalse(t.rate_override)
            self.assertEqual(
                parse_enabled_modules(t.enabled_modules),
                ["core", "results_cards", "fees_accounting", "sms_alerts"],
            )
            t_id = t.id

        # Update to STANDARD preset
        r_std = self.client.post(
            f"/superadmin/tenants/{t_id}/update",
            data={
                "plan": "STANDARD",
                "module_rates": "",
                "rate_override_present": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_std.status_code, 200)
        with self.app.app_context():
            t = db.session.get(SchoolTenant, t_id)
            self.assertEqual(t.plan, "STANDARD")
            self.assertEqual(t.monthly_rate, 2000.0)
            self.assertEqual(parse_enabled_modules(t.enabled_modules), PLAN_PRESETS["STANDARD"]["modules"])

        # Update with manual rate_override
        r_ovr = self.client.post(
            f"/superadmin/tenants/{t_id}/update",
            data={
                "plan": "STANDARD",
                "rate_override_present": "1",
                "rate_override": "1",
                "monthly_rate": "1750",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_ovr.status_code, 200)
        with self.app.app_context():
            t = db.session.get(SchoolTenant, t_id)
            self.assertTrue(t.rate_override)
            self.assertEqual(t.monthly_rate, 1750.0)

        # Reject NaN monthly_rate
        r_nan = self.client.post(
            f"/superadmin/tenants/{t_id}/update",
            data={
                "plan": "STANDARD",
                "rate_override_present": "1",
                "rate_override": "1",
                "monthly_rate": "NaN",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_nan.status_code, 200)
        with self.app.app_context():
            t = db.session.get(SchoolTenant, t_id)
            self.assertEqual(t.monthly_rate, 1750.0)

    def test_request_module_cache_zero_extra_queries(self):
        self._seed_users_and_tenants()

        with self.app.test_request_context("/dashboard"):
            from flask import g
            t1 = SchoolTenant.query.filter_by(slug="default").first()
            g.current_tenant = t1
            g.current_tenant_id = t1.id

            # First call populates g._effective_modules_cache
            self.assertTrue(is_module_enabled("results_cards"))

            cached_counts = []

            def _before_cached(conn, cursor, statement, parameters, context, executemany):
                cached_counts.append(statement)

            event.listen(Engine, "before_cursor_execute", _before_cached)
            try:
                for key in ALL_MODULE_KEYS:
                    self.assertTrue(is_module_enabled(key))
                get_effective_modules()
            finally:
                event.remove(Engine, "before_cursor_execute", _before_cached)

            self.assertEqual(len(cached_counts), 0, f"Expected 0 extra SQL queries on cached module checks, got {cached_counts}")

    def test_legacy_school_tenant_schema_migration(self):
        import tempfile
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="sb_legacy_mod_") as legacy_dir:
            db_path = os.path.join(legacy_dir, "school_data.db")
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE school_tenant (
                        id INTEGER PRIMARY KEY,
                        name VARCHAR(150) NOT NULL,
                        slug VARCHAR(80) UNIQUE NOT NULL,
                        custom_domain VARCHAR(150),
                        plan VARCHAR(30) DEFAULT 'PRO',
                        status VARCHAR(20) DEFAULT 'active',
                        max_students INTEGER,
                        expires_at VARCHAR(20),
                        contact_phone VARCHAR(30),
                        created_at DATETIME
                    );
                    INSERT INTO school_tenant (id, name, slug, plan, status)
                    VALUES (1, 'Legacy School', 'default', 'PRO', 'active');
                    """
                )
                conn.commit()
            finally:
                conn.close()

            prev_dir = os.environ.get("SB_DATA_DIR")
            extra_app = None
            try:
                os.environ["SB_DATA_DIR"] = legacy_dir
                extra_app = create_app()
                with extra_app.app_context():
                    insp = inspect(db.engine)
                    cols = {c["name"] for c in insp.get_columns("school_tenant")}
                    for expected in ("enabled_modules", "monthly_rate", "rate_override", "module_rates"):
                        self.assertIn(expected, cols)
                    t = SchoolTenant.query.filter_by(slug="default").first()
                    self.assertIsNotNone(t)
                    self.assertEqual(t.name, "Legacy School")
                    self.assertIsNone(t.enabled_modules)
                    # Calling ensure_database_schema again is idempotent
                    ensure_database_schema(extra_app)
            finally:
                if extra_app is not None:
                    with extra_app.app_context():
                        db.session.remove()
                        db.engine.dispose()
                if prev_dir is None:
                    os.environ.pop("SB_DATA_DIR", None)
                else:
                    os.environ["SB_DATA_DIR"] = prev_dir
