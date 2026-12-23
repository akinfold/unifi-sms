import signal
import threading
import time
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections
from inbox import audit, balance, recovery
from inbox.connection import queued_import_at
from inbox.models import SyncStatus
from inbox.outbound import tick, waiting_for_setup_sms
from inbox.sync import recovery_once, refresh_phone_once, sync_once
from inbox.forwarding import forward_pending
from inbox.webhooks import deliver_webhooks


class Command(BaseCommand):
    help = "Import, forward, and send SMS and check SIM balance."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    @staticmethod
    def _deliver(stop):
        try:
            recovery.deliver_reports(stop=stop)
        except Exception as exc:
            audit.event("error", "recovery.delivery_worker_failed", exception=exc)
        finally:
            connections.close_all()

    def handle(self, *args, **options):
        with audit.independent_jobs():
            self._run(options)

    def _run(self, options):
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        next_import = next_setup_import = next_sweep = 0
        delivery_due = False
        mailer = None
        while not stop.is_set():
            close_old_connections()
            if time.monotonic() >= next_sweep:
                with audit.operation("audit.retention"):
                    audit.sweep()
                    recovery.purge_reports()
                next_sweep = time.monotonic() + 60
            recovery_once()
            if (mailer is None or not mailer.is_alive()) and recovery.reports_due():
                if options["once"]:
                    recovery.deliver_reports()
                else:
                    # A slow SMTP server must not postpone the next device check.
                    mailer = threading.Thread(target=self._deliver, args=(stop,), name="recovery-mail")
                    mailer.start()
            tick()
            balance.tick()
            waiting = waiting_for_setup_sms()
            fast_import = waiting or balance.waiting_for_reply()
            now = time.monotonic()
            import_due = now >= next_import
            if not import_due:
                attempted_at = SyncStatus.objects.filter(pk=1).values_list("attempted_at", flat=True).first()
                import_due = queued_import_at(attempted_at) is not None
            if import_due or (fast_import and now >= next_setup_import):
                sync_once()
                next_import = time.monotonic() + settings.POLL_INTERVAL
                next_setup_import = time.monotonic() + 3
                delivery_due = True
            if not fast_import:
                next_setup_import = 0
                refresh_phone_once()
            if not waiting:
                if delivery_due:
                    forward_pending(stop=stop)
                    deliver_webhooks(stop=stop)
                    delivery_due = False
            if options["once"]:
                return
            stop.wait(1)
