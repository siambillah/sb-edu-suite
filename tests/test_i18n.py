from flask import render_template_string, session
from flask_login import login_user
from werkzeug.security import generate_password_hash

from app import db
from app.models import SystemSetting, User
from app.services.i18n import (
    _,
    format_currency,
    format_num,
    get_current_lang,
    t,
    to_bn_digits,
    translate,
)
from app.services.tenant_service import ensure_default_tenant_and_branch
from tests.base import BaseTestCase


class TestI18nServiceAndRoutes(BaseTestCase):
    def test_translate_en_and_bn_with_aliases_and_kwargs(self):
        self.assertEqual(translate("Dashboard", lang="en"), "Dashboard")
        self.assertEqual(translate("Dashboard", lang="bn"), "ড্যাশবোর্ড")
        self.assertEqual(_("dashboard", lang="bn"), "ড্যাশবোর্ড")
        self.assertEqual(t("Money Receipt", lang="bn"), "টাকা জমার রসিদ")
        self.assertEqual(translate("unknown_key_xyz", default="Fallback Text", lang="bn"), "Fallback Text")
        self.assertEqual(translate("Hello {name}", lang="en", name="Rahim"), "Hello Rahim")
        self.assertEqual(translate(None, lang="bn"), "")

    def test_bengali_digits_and_currency_formatting(self):
        self.assertEqual(to_bn_digits("2026"), "২০২৬")
        self.assertEqual(to_bn_digits("01711-009988"), "০১৭১১-০০৯৯৮৮")
        self.assertEqual(to_bn_digits(None), "")

        self.assertEqual(format_num(2026, lang="en"), "2026")
        self.assertEqual(format_num(2026, lang="bn"), "২০২৬")
        self.assertEqual(format_num(None, lang="bn"), "")

        self.assertEqual(format_currency(1500, lang="en"), "৳1,500")
        self.assertEqual(format_currency(1500, lang="bn"), "৳১,৫০০")
        self.assertEqual(format_currency(1250.5, lang="bn"), "৳১,২৫০.৫০")
        self.assertEqual(format_currency(None, lang="en"), "৳0")

    def test_get_current_lang_priority_order(self):
        with self.app.app_context():
            tenant, _ = ensure_default_tenant_and_branch()
            setting = SystemSetting(tenant_id=tenant.id, school_name="Lang School", language="bn")
            user = User(
                name="Lang User",
                username="lang_user",
                password_hash=generate_password_hash("123456"),
                role="admin",
                preferred_lang="en",
            )
            db.session.add_all([setting, user])
            db.session.commit()
            user_id = user.id

        # 1. SystemSetting.language fallback ('bn') when no session or user lang
        with self.app.test_request_context("/"):
            self.app.preprocess_request()
            self.assertEqual(get_current_lang(), "bn")

        # 2. Authenticated user.preferred_lang ('en') overrides SystemSetting.language ('bn')
        with self.app.test_request_context("/"):
            self.app.preprocess_request()
            login_user(User.query.get(user_id))
            self.assertEqual(get_current_lang(), "en")

            # 3. session['lang'] ('bn') overrides current_user.preferred_lang ('en')
            session["lang"] = "bn"
            self.assertEqual(get_current_lang(), "bn")

    def test_jinja_globals_and_context_processor(self):
        with self.app.test_request_context("/"):
            self.app.preprocess_request()
            session["lang"] = "bn"
            rendered = render_template_string("{{ _('Dashboard') }}|{{ format_num(2026) }}|{{ current_lang }}")
            self.assertEqual(rendered, "ড্যাশবোর্ড|২০২৬|bn")

            session["lang"] = "en"
            rendered_en = render_template_string("{{ _('Dashboard') }}|{{ format_num(2026) }}|{{ current_lang }}")
            self.assertEqual(rendered_en, "Dashboard|2026|en")

    def test_set_lang_http_routes_if_registered(self):
        if "main.set_lang" not in self.app.view_functions:
            self.skipTest("M3 /set-lang/<lang> route not yet wired in app/routes.py")

        with self.client.get("/set-lang/bn") as resp:
            self.assertIn(resp.status_code, (200, 302))
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("lang"), "bn")

        with self.client.get("/set-lang/en?format=json") as resp_en:
            self.assertEqual(resp_en.status_code, 200)
            payload = resp_en.get_json()
            self.assertIsNotNone(payload)
            self.assertTrue(payload.get("ok"))
            self.assertEqual(payload.get("lang"), "en")
