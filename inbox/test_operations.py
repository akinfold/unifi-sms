import io
import json
import threading
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import audit, balance, outbound, recovery
from .api_keys import make_api_key_hash
from .management.commands import runworker
from .models import DeviceRecovery, DeviceSettings, IntegrationSettings, OutboundProfile, SMTPSettings
from .sync import refresh_phone_once, sync_once
from .test_helpers import seed_connection


class OperationsTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=directory))
        self.admin = get_user_model().objects.create_user("operator", is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)

    def test_mcp_errors_on_http_success_match_the_request_id(self):
        key = "synthetic-private-api-key"
        IntegrationSettings.objects.create(pk=1, mcp_enabled=True, mcp_key_hash=make_api_key_hash(key))
        for method, params, action in (
            ("unknown", {}, "mcp.rpc_error"),
            ("tools/call", {"name": "get_sms", "arguments": {"id": -1}}, "mcp.tool_error"),
        ):
            response = self.client.post(
                "/mcp/", {"jsonrpc": "2.0", "id": 9, "method": method, "params": params},
                content_type="application/json", HTTP_AUTHORIZATION="Bearer " + key,
            )
            self.assertEqual(response.status_code, 200)
            for stream, expected in (("error", action), ("access", "http.request")):
                rows = audit.read_entries(stream)["entries"]
                self.assertNotIn(key, json.dumps(rows))
                self.assertTrue(any(row["request_id"] == response["X-Request-ID"] and row["action"] == expected
                                    for row in rows))

    @override_settings(POLL_INTERVAL=0)
    def test_slow_mail_does_not_block_independent_worker_checks(self):
        stop, sending, release = threading.Event(), threading.Event(), threading.Event()
        cycles = []
        threads = []

        def send(**kwargs):
            threads.append(threading.current_thread())
            sending.set()
            release.wait(5)

        def check():
            with audit.operation("test.check") as request_id:
                cycles.append(request_id)
            if len(cycles) == 2:
                stop.set()
                self.assertTrue(sending.wait(2))
                self.assertTrue(threads[0].is_alive())
                self.assertIsNot(threads[0], threading.current_thread())

        self.enterContext(patch.object(stop, "wait", return_value=False))
        self.enterContext(patch.object(runworker, "threading", SimpleNamespace(
            Event=lambda: stop, Thread=threading.Thread,
        )))
        for name in ("tick", "balance.tick", "waiting_for_setup_sms", "balance.waiting_for_reply",
                     "sync_once", "refresh_phone_once", "forward_pending", "deliver_webhooks",
                     "close_old_connections", "signal.signal"):
            self.enterContext(patch("inbox.management.commands.runworker." + name, return_value=False))
        self.enterContext(patch.object(runworker, "recovery_once", side_effect=check))
        self.enterContext(patch.object(recovery, "reports_due", return_value=True))
        self.enterContext(patch.object(recovery, "deliver_reports", side_effect=send))
        try:
            with audit.operation("test.cli") as root:
                runworker.Command().handle(once=False)
                self.assertEqual(root, audit.current_id())
        finally:
            release.set()
            for thread in threads:
                if thread is not threading.current_thread():
                    thread.join(2)
        self.assertEqual(len(set([root, *cycles])), 3)
        self.assertEqual(len(threads), 1)

    def test_staff_only_and_private_responses(self):
        guest = Client()
        regular = Client()
        regular.force_login(get_user_model().objects.create_user("reader"))
        for path in ("/logs/", "/logs/entries/", "/logs/download/", "/settings/recovery/"):
            with self.subTest(path=path):
                for client in (guest, regular):
                    self.assertEqual(client.get(path).status_code, 403)
                    self.assertEqual(client.post(path).status_code, 403)
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response["Cache-Control"])
                response.close()
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        self.assertEqual(csrf.post("/settings/recovery/", {"enabled": "on"}).status_code, 403)
        self.assertFalse(DeviceRecovery.objects.exists())

    def test_live_reader_only_accepts_known_streams_and_cursors(self):
        for query in ("stream=../../secret-key", "after=1", "stream=error&stream=access",
                      "before=bad", "after=" + "a" * 32 + "&before=" + "b" * 32, "file=key"):
            self.assertEqual(self.client.get("/logs/entries/?" + query).status_code, 400)
        url = "/logs/entries/?stream=requests"
        audit.event("requests", "example.first")
        first = self.client.get(url).json()
        self.assertEqual(first["entries"][0]["action"], "example.first")
        audit.event("requests", "example.second")
        live = self.client.get(url + "&after=" + first["next_after"]).json()
        self.assertEqual([item["action"] for item in live["entries"]], ["example.second"])
        old = self.client.get(url + "&before=" + live["next_before"]).json()
        self.assertEqual(old["entries"], first["entries"])

    def test_archive_contains_only_the_three_streams_including_rotated_entries(self):
        with patch.object(audit, "SEGMENT_BYTES", 1100):
            for i in range(12):
                audit.event("requests", "test.command", slot=i, password="synthetic-canary")
            audit.event("error", "test.failure", exception=ValueError("synthetic-canary"))
            response = self.client.get("/logs/download/")
            self.assertIn("attachment", response["Content-Disposition"])
            archive = b"".join(response.streaming_content)
            response.close()
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            self.assertCountEqual(bundle.namelist(), ["access.log", "requests.log", "error.log"])
            for name in bundle.namelist():
                self.assertNotIn(b"synthetic-canary", bundle.read(name))
                for line in bundle.read(name).splitlines():
                    record = json.loads(line)
                    self.assertRegex(record["request_id"], "^[a-f0-9]{32}$")
                    self.assertTrue(timezone.is_aware(timezone.datetime.fromisoformat(record["timestamp"])))
            self.assertEqual([json.loads(line)["fields"]["slot"] for line in
                              bundle.read("requests.log").splitlines()], list(range(12)))

    def test_recovery_requires_current_device_and_smtp_but_can_always_be_disabled(self):
        path = "/settings/recovery/"
        self.assertContains(self.client.get(path), "Automatic recovery is off")
        seed_connection()
        token = self.client.get(path).context["form"]["device"].value()
        data = {"enabled": "on", "recipient": "admin@example.invalid", "device": token}
        self.assertContains(self.client.post(path, data), "Settings were not saved")
        SMTPSettings.objects.create(host="smtp.example.invalid", security="starttls",
                                    port=587, from_email="sender@example.invalid")
        self.assertContains(self.client.post(path, data | {"device": "stale"}), "trusted device changed")
        self.assertContains(self.client.post(path, data | {"recipient": "bad"}), "Settings were not saved")
        self.assertFalse(DeviceRecovery.objects.filter(enabled=True).exists())
        self.assertRedirects(self.client.post(path, data), path)
        self.assertTrue(DeviceRecovery.objects.get().enabled)
        self.assertContains(self.client.get(path), "Automatic recovery is on")
        with patch("inbox.recovery_views.get_connection", side_effect=ValueError):
            self.assertRedirects(self.client.post(path, {}), path)
        self.assertFalse(DeviceRecovery.objects.get().enabled)

    def test_worker_jobs_reuse_the_http_request_id_after_the_response(self):
        seed_connection()
        observed = []
        factory = MagicMock()
        modem = factory.return_value.__enter__.return_value

        def record(value):
            def command(*args, **kwargs):
                observed.append(audit.current_id())
                return value
            return command

        phone = self.client.post("/api/phone/refresh/")
        modem.phone_numbers.side_effect = record(["+12025550129"])
        modem.device_model.return_value = "U-LTE-Pro-EU"
        refresh_phone_once(factory)
        initial = self.client.post("/balance/action/", {"action": "prepare"}, content_type="application/json")
        modem.balance_subscriber_number.side_effect = record("+12025550129")
        modem.balance_identity.return_value = ("a" * 64, "26201")
        balance.tick(factory)
        OutboundProfile.objects.create(connection_id=outbound.connection_id(), sim="a" * 64, profile="at_pdu")
        send = self.client.post("/send/action/", {
            "action": "send", "idempotency_key": "one", "to": "+12025550123", "text": "test",
        }, content_type="application/json")
        self.assertEqual(send.status_code, 202)
        modem.send_sms.side_effect = record("8")
        outbound.tick(factory)
        DeviceSettings.objects.update(request_id="b" * 32)
        modem.list_pdus.side_effect = record({})
        sync_once(factory)
        ids = [response["X-Request-ID"] for response in (phone, initial, send)]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(observed, [*ids, "b" * 32])
