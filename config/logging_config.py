"""Use the same safe handlers during server startup and after Django loads."""

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"safe": {"()": "inbox.audit.SafeConsoleFormatter"}},
    "handlers": {
        "audit": {"class": "inbox.audit.AuditHandler", "level": "WARNING"},
        "console": {"class": "logging.StreamHandler", "stream": "ext://sys.__stderr__", "formatter": "safe"},
    },
    "root": {"handlers": ["audit", "console"], "level": "INFO"},
    "loggers": {
        "django": {"handlers": [], "propagate": True, "level": "INFO"},
        "django.server": {"handlers": [], "propagate": True, "level": "INFO"},
        "gunicorn.error": {"handlers": ["audit", "console"], "propagate": False, "level": "INFO"},
        "gunicorn.access": {"handlers": ["console"], "propagate": False, "level": "INFO"},
    },
}
