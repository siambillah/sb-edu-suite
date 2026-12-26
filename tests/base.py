import os
import tempfile
import unittest

from app import create_app, db
from app.paths import get_db_path

PROD_DB_PATH = os.path.abspath(r"d:\AG_Backup\Projects\sb-result-app\school_data.db")


class BaseTestCase(unittest.TestCase):
    """Base test case enforcing strict isolated temporary SB_DATA_DIR per test."""

    ENV_KEYS = ("SB_DATA_DIR", "DATABASE_URL", "SB_SECRET_KEY", "SB_BASE_DOMAIN", "SB_DEV_ALL_MODULES")
    CREATE_APP = True

    def setUp(self):
        super().setUp()
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        self._extra_apps = []

        self.temp_dir = tempfile.TemporaryDirectory(prefix="sb_test_")
        os.environ["SB_DATA_DIR"] = self.temp_dir.name
        os.environ["SB_DEV_ALL_MODULES"] = "0"
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("SB_BASE_DOMAIN", None)

        self.app = None
        self.client = None
        if self.CREATE_APP:
            self.app = self.make_app()
            self.client = self.app.test_client()

    def make_app(self):
        app = create_app()
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False

        uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
        self.assertTrue(uri.startswith("sqlite:///"), f"Expected sqlite URI, got: {uri}")
        db_file = os.path.abspath(uri[len("sqlite:///"):])
        temp_root = os.path.abspath(self.temp_dir.name)
        self.assertTrue(
            db_file.startswith(temp_root + os.sep) or db_file == temp_root,
            f"Database URI {db_file} escaped temp dir {temp_root}",
        )
        self.assertNotEqual(db_file, PROD_DB_PATH, "Tests must NEVER touch production school_data.db")
        self.assertNotEqual(os.path.abspath(get_db_path()), PROD_DB_PATH)

        if self.app is not None and app is not self.app:
            self._extra_apps.append(app)
        return app

    def _dispose_app_db(self, app):
        if app is None:
            return
        with app.app_context():
            db.session.remove()
            db.engine.dispose()

    def tearDown(self):
        try:
            for extra_app in reversed(self._extra_apps):
                self._dispose_app_db(extra_app)
            self._dispose_app_db(self.app)
        finally:
            for key, prev_val in self._saved_env.items():
                if prev_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev_val
            self.temp_dir.cleanup()
            super().tearDown()
