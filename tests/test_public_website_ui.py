import io
import json
import os
import unittest
from datetime import date

from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.security import generate_password_hash

from app import db
from app.models import (
    SchoolTenant, StaffProfile, SystemSetting, User, WebsiteNotice, WebsitePage,
)
from app.services.calendar_service import (
    get_bangla_date, get_header_calendar_dates, get_hijri_date,
)
from app.services.media_service import save_compressed_image
from app.services.module_service import invalidate_module_cache
from app.services.tenant_service import provision_tenant_database
from tests.base import BaseTestCase


class TestPublicWebsiteUI(BaseTestCase):
    def setUp(self):
        super().setUp()
        with self.app.app_context():
            setting = SystemSetting.query.first()
            if not setting:
                setting = SystemSetting(school_name='Test Academy', setup_completed=True)
                db.session.add(setting)
            else:
                setting.setup_completed = True
            if not User.query.filter_by(username='admin').first():
                admin = User(
                    username='admin',
                    name='Super Admin',
                    role='admin',
                    password_hash=generate_password_hash('admin123'),
                )
                db.session.add(admin)
            db.session.commit()

    def _login_admin(self):
        resp = self.client.post(
            '/login',
            data={'username': 'admin', 'password': 'admin123'},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

    def test_calendar_service_bangla_and_hijri(self):
        pohela = get_bangla_date(date(2026, 4, 14))
        self.assertEqual(pohela['year'], 1433)
        self.assertEqual(pohela['month'], 1)
        self.assertEqual(pohela['day'], 1)
        self.assertEqual(pohela['month_en'], 'Boishakh')
        self.assertIn('বৈশাখ', pohela['formatted_bn'])

        # 2024 is a Gregorian leap year -> Falgun has 30 days (March 14 = 30 Falgun 1430)
        leap_falgun = get_bangla_date(date(2024, 3, 14))
        self.assertEqual(leap_falgun['year'], 1430)
        self.assertEqual(leap_falgun['month'], 11)
        self.assertEqual(leap_falgun['day'], 30)
        self.assertEqual(leap_falgun['month_en'], 'Falgun')

        # 2025 is non-leap -> Falgun has 29 days (March 14 = 29 Falgun 1431, March 15 = 1 Chaitra 1431)
        non_leap_end = get_bangla_date(date(2025, 3, 14))
        self.assertEqual(non_leap_end['year'], 1431)
        self.assertEqual(non_leap_end['month'], 11)
        self.assertEqual(non_leap_end['day'], 29)
        self.assertEqual(non_leap_end['month_en'], 'Falgun')

        chaitra_one = get_bangla_date(date(2025, 3, 15))
        self.assertEqual(chaitra_one['year'], 1431)
        self.assertEqual(chaitra_one['month'], 12)
        self.assertEqual(chaitra_one['day'], 1)
        self.assertEqual(chaitra_one['month_en'], 'Chaitra')

        hijri = get_hijri_date(date(2026, 4, 14))
        self.assertGreater(hijri['year'], 1440)
        self.assertTrue(hijri['month_en'])
        self.assertTrue(hijri['month_bn'])
        self.assertTrue(hijri['formatted_en'])
        self.assertTrue(hijri['formatted_bn'])

        header = get_header_calendar_dates(date(2026, 4, 14))
        for key in ('en_gregorian', 'bn_gregorian', 'bn_bangabda', 'en_hijri', 'bn_hijri'):
            self.assertTrue(header.get(key), f"Missing calendar header key: {key}")

    def test_media_service_compression_and_fallback(self):
        # 1. Oversized PNG gets resized down cleanly
        png_buf = io.BytesIO()
        Image.new('RGB', (2400, 1800), color=(30, 100, 200)).save(png_buf, format='PNG')
        png_buf.seek(0)
        png_fs = FileStorage(stream=png_buf, filename='big.png', content_type='image/png')
        png_dest = os.path.join(self.temp_dir.name, 'compressed.png')
        save_compressed_image(png_fs, png_dest, max_size=(1200, 1200), quality=80)
        self.assertTrue(os.path.exists(png_dest))
        with Image.open(png_dest) as out_img:
            self.assertLessEqual(out_img.width, 1200)
            self.assertLessEqual(out_img.height, 1200)

        # 2. Oversized RGBA image saved to JPEG converts to RGB and resizes
        rgba_buf = io.BytesIO()
        Image.new('RGBA', (2000, 1500), color=(10, 50, 90, 180)).save(rgba_buf, format='PNG')
        rgba_buf.seek(0)
        jpg_fs = FileStorage(stream=rgba_buf, filename='photo.jpg', content_type='image/jpeg')
        jpg_dest = os.path.join(self.temp_dir.name, 'photo.jpg')
        save_compressed_image(jpg_fs, jpg_dest, max_size=(800, 800), quality=80)
        with Image.open(jpg_dest) as out_jpg:
            self.assertEqual(out_jpg.mode, 'RGB')
            self.assertLessEqual(out_jpg.width, 800)

        # 3. Mock fake image bytes (as in unit tests) fall back cleanly without crashing
        fake_bytes = b"\x89PNG\r\n\x1a\nfake"
        fake_fs = FileStorage(stream=io.BytesIO(fake_bytes), filename='mock.png', content_type='image/png')
        fake_dest = os.path.join(self.temp_dir.name, 'mock.png')
        save_compressed_image(fake_fs, fake_dest)
        with open(fake_dest, 'rb') as f:
            self.assertEqual(f.read(), fake_bytes)

        # 4. SVG pass-through
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>'
        svg_fs = FileStorage(stream=io.BytesIO(svg_bytes), filename='hero.svg', content_type='image/svg+xml')
        svg_dest = os.path.join(self.temp_dir.name, 'hero.svg')
        save_compressed_image(svg_fs, svg_dest)
        with open(svg_dest, 'rb') as f:
            self.assertEqual(f.read(), svg_bytes)

    def test_public_home_and_teachers_ui(self):
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug='default').first()
            db.session.add(WebsiteNotice(
                tenant_id=t.id,
                title='Urgent Exam Schedule Update',
                content='Annual exam starts soon.',
                category='exam',
                is_pinned=True,
                is_published=True,
            ))
            db.session.add(WebsitePage(
                tenant_id=t.id,
                slug='principal',
                title='Message from the Principal',
                content='Welcome to excellence.',
                image_path='img/demo/principal_portrait.svg',
            ))
            db.session.add(StaffProfile(
                tenant_id=t.id,
                name='Prof. Mahmudul Hasan',
                designation='Senior Teacher',
                department='Science',
                is_active=True,
            ))
            db.session.commit()

        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Calendar dates, dark mode toggle, carousel, ticker, Quick Result Lookup, banners, portraits
        today_hdr = get_header_calendar_dates()
        self.assertIn(today_hdr['en_hijri'], html)
        self.assertIn('id="sbThemeToggle"', html)
        self.assertIn('sb_public_theme', html)
        self.assertIn('Urgent Exam Schedule Update', html)
        self.assertIn('id="sbHeroCarousel"', html)
        self.assertIn('hero_campus.svg', html)
        self.assertIn('hero_classroom.svg', html)
        self.assertIn('hero_madrasa.svg', html)
        self.assertIn('Quick Result Lookup', html)
        self.assertIn('banner_admission.svg', html)
        self.assertIn('principal_portrait.svg', html)
        self.assertIn('Prof. Mahmudul Hasan', html)
        self.assertIn('mobile-bottom-nav', html)
        self.assertIn('/platform', html)
        self.assertIn('/pay', html)

        # Teachers directory renders fallback portrait cleanly
        t_resp = self.client.get('/teachers')
        self.assertEqual(t_resp.status_code, 200)
        t_html = t_resp.get_data(as_text=True)
        self.assertIn('Prof. Mahmudul Hasan', t_html)
        self.assertIn('img/demo/teacher_', t_html)

        # Disable online_payment -> Pay Online links hidden from public nav
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug='default').first()
            t.enabled_modules = json.dumps(['core', 'results_cards', 'website_cms'])
            db.session.commit()
            invalidate_module_cache()

        resp_no_pay = self.client.get('/')
        self.assertEqual(resp_no_pay.status_code, 200)
        self.assertNotIn('href="/pay"', resp_no_pay.get_data(as_text=True))

    def test_admin_sidebar_module_hiding_and_demo_bar(self):
        self._login_admin()

        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug='default').first()
            t.enabled_modules = json.dumps(['core', 'results_cards'])
            setting = SystemSetting.query.first()
            setting.is_demo_mode = True
            db.session.commit()
            invalidate_module_cache()

        resp = self.client.get('/dashboard')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Disabled modules hidden from sidebar
        self.assertNotIn('href="/accounting/heads"', html)
        self.assertNotIn('href="/hr/staff"', html)
        self.assertNotIn('/portal/teacher', html)
        # Demo sandbox quick bar visible when is_demo_mode is True
        self.assertIn('Demo Sandbox', html)
        self.assertIn('/demo/exit', html)

        # Enable portals_pwa -> portal quick links appear in Demo Sandbox bar & sidebar
        with self.app.app_context():
            t = SchoolTenant.query.filter_by(slug='default').first()
            t.enabled_modules = json.dumps(['core', 'results_cards', 'portals_pwa'])
            db.session.commit()
            invalidate_module_cache()

        resp2 = self.client.get('/dashboard')
        self.assertEqual(resp2.status_code, 200)
        html2 = resp2.get_data(as_text=True)
        self.assertIn('/portal/teacher', html2)
        self.assertTrue('/portal/parent' in html2 or '/portal/guardian' in html2)

    def test_superadmin_tenants_modules_and_backup_ui(self):
        with self.app.app_context():
            sec = SchoolTenant(
                name='Hilltop Girls Madrasa',
                slug='hilltop',
                plan='STARTER',
                status='active',
                enabled_modules=json.dumps(['core', 'results_cards']),
                monthly_rate=1000.0,
            )
            db.session.add(sec)
            db.session.commit()
            provision_tenant_database(self.app, sec, admin_username='hilltop_admin')

        self._login_admin()
        resp = self.client.get('/superadmin/tenants')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('name="enabled_modules"', html)
        self.assertIn('name="rate_override"', html)
        self.assertIn('name="monthly_rate"', html)
        self.assertIn('STARTER', html)
        self.assertIn('ENTERPRISE', html)
        self.assertIn('Primary DB', html)
        self.assertIn('Isolated DB', html)
        self.assertIn('Backup (.zip)', html)
        self.assertIn('1000/mo', html.replace(',', ''))


if __name__ == '__main__':
    unittest.main()
