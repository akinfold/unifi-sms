"""Configure safe diagnostics before Gunicorn starts the application."""

from config.logging_config import LOGGING
from inbox.audit import install_exception_hook

install_exception_hook()

logconfig_dict = LOGGING

control_socket_disable = True
