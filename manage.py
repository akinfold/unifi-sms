#!/usr/bin/env python3
import os
import sys
from contextlib import redirect_stderr
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
from django.core.management import execute_from_command_line
from inbox.audit import CLI_FLAGS, digest, event, install_exception_hook, operation

install_exception_hook()



class CommandDiagnostics:
    """Django and argparse write raw arguments to stderr before raising SystemExit."""

    def write(self, text):
        if text.strip():
            event("error", "cli.diagnostic", message_id=digest(text))
        return len(text)

    def isatty(self):
        return False

    def flush(self):
        pass


command = sys.argv[1] if len(sys.argv) > 1 else "help"
known = {"migrate", "makemigrations", "collectstatic", "check", "test", "runserver", "shell", "help", "showmigrations", "createsuperuser", "changepassword", "flush", "dumpdata", "loaddata"}
known.update(path.stem for path in (Path(__file__).parent / "inbox/management/commands").glob("*.py") if not path.stem.startswith("_"))
arguments = []
for argument in sys.argv[2:]:
    flag, separator, value = argument.partition("=")
    arguments.append({"flag": flag if flag in CLI_FLAGS else digest(flag), "value": digest(value) if separator else None})

with redirect_stderr(CommandDiagnostics()):
    with operation("cli.command", command=command if command in known else "unknown",
                   command_id=digest(command), cli_arguments=arguments):
        execute_from_command_line(sys.argv)
