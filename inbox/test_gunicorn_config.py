import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase


class GunicornConfigTests(SimpleTestCase):
    def test_control_socket_is_disabled_and_logging_is_configured(self):
        code = """
import sys
from gunicorn.app.wsgiapp import WSGIApplication
from config.logging_config import LOGGING

sys.argv = ["gunicorn", "--config", "python:config.gunicorn", "config.wsgi:application"]
app = WSGIApplication()
if not app.cfg.control_socket_disable or app.cfg.logconfig_dict != LOGGING:
    raise SystemExit(1)
"""
        with tempfile.TemporaryDirectory() as data_dir:
            env = {**os.environ, "DATA_DIR": data_dir, "GUNICORN_CMD_ARGS": ""}
            result = subprocess.run(
                [sys.executable, "-c", code],
                cwd=Path(__file__).resolve().parents[1],
                env=env, capture_output=True, timeout=30,
            )

        self.assertEqual(result.returncode, 0)
