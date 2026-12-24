import io
import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from modem.audit import at_fields, digest, failure_fields, trace
from modem.client import ATRejected, ModemClient
from modem.outbound import OutboundError
from modem.qmi import ProtocolError, ResponseTimeout, WMS, open_wms
from modem.tests.test_qmi import OPEN, Proxy, READY, response

from .audit import current_id, operation
from .discovery import discover_devices
from .smtp_views import _send_test_email
from .webhooks import _WebhookHTTPError, _post


class OutgoingAuditTests(SimpleTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        settings = override_settings(DATA_DIR=self.data)
        settings.enable()
        self.addCleanup(settings.disable)

    def entries(self, stream):
        path = self.data / "logs" / (stream + ".log")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_at_failure_records_code_duration_and_keyed_command_without_response(self):
        modem = ModemClient.__new__(ModemClient)
        modem._channel = Mock()
        modem.timeout = 1
        modem._read_line = Mock(side_effect=["__UNIFI_SMS_BEGIN__", "+CMS ERROR: 321"])
        with operation("test.at") as request_id:
            with self.assertRaises(ATRejected):
                modem._request("+CMGR=42")
        request = self.entries("requests")[-1]
        error = self.entries("error")[-1]
        self.assertEqual(request["request_id"], request_id)
        self.assertEqual(error["request_id"], request_id)
        self.assertEqual(error["fields"]["status_code"], 321)
        self.assertEqual(error["fields"]["slot"], 42)
        self.assertEqual(error["fields"]["command_type"], "+CMGR")
        self.assertEqual(error["fields"]["reason"], "command_rejected")
        self.assertGreaterEqual(error["fields"]["duration_ms"], 0)
        self.assertEqual(error["fields"]["command_id"], digest("+CMGR=42"))
        self.assertNotIn("+CMS ERROR", json.dumps(error))
        self.assertEqual(at_fields('+CPMS="ME"')["storage"], "ME")

    def test_qmi_rejection_retains_numeric_protocol_parameters_without_payload(self):
        channel = Proxy(OPEN + [response(5, 7, 4, 0x20, "02040001003800")])
        wms = WMS(channel, 1)
        with operation("test.qmi") as request_id:
            wms.open()
            with self.assertRaises(OutboundError):
                wms.send(b"private-message-content", True)
        rejected = [item for item in self.entries("error") if item["action"] == "qmi.request"][-1]
        self.assertEqual(rejected["request_id"], request_id)
        self.assertEqual(rejected["fields"]["status_code"], 56)
        self.assertEqual(rejected["fields"]["message_code"], 32)
        self.assertEqual(rejected["fields"]["transaction"], 4)
        self.assertNotIn("private-message-content", json.dumps(self.entries("requests")))

    def test_bridge_records_only_known_phases_and_numbers_across_stderr_reads(self):
        ssh = Mock()
        channel = ssh.get_transport().open_session.return_value
        proxy = Proxy(OPEN[:1])
        proxy.pending.extend(READY)
        channel.sendall.side_effect = lambda data: None if data == b"bridge" else proxy.sendall(data)
        channel.recv.side_effect = proxy.recv
        channel.recv_stderr_ready.side_effect = [True, True, False, True, False]
        channel.recv_stderr.side_effect = [
            b"shell private-text\nQMI1 start 4 0\nQMI1 connec",
            b"ted 1234 0\nQMI1 forged 1 1\nQMI1 connected 4 0\nQMI1 stdin_failed 5 999999\n"
            b"QMI1 request_forwarded 2000 28\nQMI1 response_received 5000 19\n",
            b"QMI1 proxy_read_failed 8000 0\nQMI1 stdout_failed 999 0 private-text\n",
        ]
        with (
            patch("modem.qmi._BRIDGE") as bridge,
            patch("sys.__stderr__", new_callable=io.StringIO) as stderr,
            operation("test.qmi") as request_id,
        ):
            bridge.read_bytes.return_value = b"bridge"
            with open_wms(ssh, 15, "/dev/ttyUSB2", messaging=False, attempt=2):
                pass
        requests = self.entries("requests")
        errors = self.entries("error")
        phases = [e["fields"] for e in requests if e["action"] == "qmi.bridge"]
        self.assertEqual([p["phase"] for p in phases], [
            "start", "connected", "request_forwarded", "response_received", "proxy_read_failed",
        ])
        self.assertTrue(all(p["attempt"] == 2 for p in phases))
        readiness = [e["fields"] for e in requests if e["action"] == "qmi.ready"]
        self.assertEqual([(e["attempt"], e["status"]) for e in readiness], [(2, "started"), (2, "succeeded")])
        self.assertEqual(phases[1]["elapsed_ms"], 1.234)
        self.assertEqual(phases[2]["bytes"], 28)
        self.assertEqual([e["fields"] for e in errors if e["action"] == "qmi.bridge"], [phases[-1]])
        self.assertTrue(all(e["request_id"] == request_id for e in requests + errors))
        self.assertIn("proxy_read_failed", stderr.getvalue())
        output = json.dumps(requests + errors) + stderr.getvalue()
        for raw in ["private-text", "QMI1 ", proxy.sent[0]]:
            self.assertNotIn(raw, output)

    def test_invalid_marker_is_logged_without_its_contents(self):
        ssh = Mock()
        channel = ssh.get_transport().open_session.return_value
        channel.recv.return_value = b"private-raw"
        channel.recv_stderr_ready.return_value = False
        with (
            patch("modem.qmi._BRIDGE") as bridge,
            patch("sys.__stderr__", new_callable=io.StringIO) as stderr,
            operation("test.qmi") as request_id,
        ):
            bridge.read_bytes.return_value = b"bridge"
            with self.assertRaises(ProtocolError), open_wms(ssh, 15, "/dev/ttyUSB2"):
                self.fail("Invalid marker accepted")
        requests = self.entries("requests")
        errors = self.entries("error")
        failures = [e for e in errors if e["action"] == "qmi.ready"]
        self.assertEqual([(e["request_id"], e["fields"]["status"]) for e in failures], [(request_id, "failed")])
        self.assertFalse(any(e["action"] == "qmi.request" for e in requests))
        self.assertNotIn("private-raw", json.dumps(requests + errors) + stderr.getvalue())

    def test_noisy_stderr_is_bounded_and_preserves_a_silent_open_timeout(self):
        ssh = Mock()
        channel = ssh.get_transport().open_session.return_value
        channel.recv.side_effect = [READY, TimeoutError()]
        channel.recv_stderr_ready.return_value = True
        channel.recv_stderr.side_effect = lambda size: b"x" * size
        with patch("modem.qmi._BRIDGE") as bridge, operation("test.qmi"):
            bridge.read_bytes.return_value = b"bridge"
            with self.assertRaises(ResponseTimeout):
                with open_wms(ssh, 15, "/dev/ttyUSB2", messaging=False):
                    self.fail("Silent open unexpectedly succeeded")
        channel.recv_stderr.assert_called_once_with(2048)
        phases = [e["fields"]["phase"] for e in self.entries("requests") if e["action"] == "qmi.bridge"]
        self.assertEqual(phases, ["unobserved"])

    def test_webhook_http_failure_records_status_and_no_url_secrets_or_body(self):
        process = Mock(returncode=0)
        process.communicate.return_value = (b'{"status":429}', b"")
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=None)
        url = "https://private.example.test/path?token=private-query"
        with operation("test.webhook") as request_id, patch("inbox.webhooks.subprocess.Popen", return_value=process):
            with self.assertRaises(_WebhookHTTPError):
                _post(url, {"text": "private-sms-text \u2603"}, "private-secret", "X-Secret", "private-token")
        error = self.entries("error")[-1]
        self.assertEqual(error["request_id"], request_id)
        self.assertEqual(error["fields"]["status_code"], 429)
        self.assertEqual(error["fields"]["endpoint_id"], digest(url))
        sent = json.loads(process.communicate.call_args.args[0])["body"].encode("utf-8")
        self.assertEqual(sent, '{"text":"private-sms-text \u2603"}'.encode("utf-8"))
        self.assertEqual(error["fields"]["payload_id"], digest(sent))
        self.assertEqual(error["fields"]["payload_bytes"], len(sent))
        serialized = json.dumps(self.entries("requests") + self.entries("error"))
        for private in ("private.example", "private-query", "private-sms-text", "private-secret", "private-token"):
            self.assertNotIn(private, serialized)

    def test_webhook_preparation_uses_the_request_deadline(self):
        with (
            operation("test.webhook") as request_id,
            patch("inbox.webhooks.time") as clock,
            patch("modem.audit.time") as audit_clock,
            patch("inbox.webhooks.subprocess.Popen") as spawn,
            patch("inbox.webhooks._POST_TIMEOUT", 1),
        ):
            clock.monotonic.side_effect = [10.0, 11.1]
            audit_clock.monotonic.return_value = 11.1
            with self.assertRaises(TimeoutError):
                _post("https://example.test/", {}, "private-key", "X-Secret", "private-token")
            spawn.assert_not_called()
        entries = self.entries("requests")
        self.assertEqual([item["fields"]["status"] for item in entries], ["started", "failed"])
        error = self.entries("error")[-1]
        self.assertEqual(error["request_id"], request_id)
        self.assertEqual(error["fields"]["reason"], "timeout")
        self.assertEqual(error["fields"]["duration_ms"], 1100.0)
        self.assertNotIn("private-", json.dumps(entries + [error]))

    def test_smtp_test_failure_records_code_and_keyed_recipient(self):
        import smtplib
        config = {"host": "private.smtp.test", "port": 587, "username": "private-user",
                  "password": "private-password", "security": "starttls",
                  "from_email": "private-sender@example.test", "recipients": "private-recipient@example.test"}
        backend = Mock()
        backend.return_value.__enter__ = Mock(return_value=Mock())
        backend.return_value.__exit__ = Mock(return_value=False)
        email = Mock()
        email.return_value.send.side_effect = smtplib.SMTPRecipientsRefused({config["recipients"]: (550, b"private-diagnostic")})
        with operation("test.smtp") as request_id, patch("inbox.smtp_views.EmailBackend", backend), patch("inbox.smtp_views.EmailMessage", email):
            self.assertEqual(_send_test_email(config).status_code, 502)
        errors = self.entries("error")
        recipient = next(item for item in errors if item["action"] == "smtp.message.send")
        self.assertEqual(recipient["request_id"], request_id)
        self.assertEqual(recipient["fields"]["reason"], "recipient_rejected")
        self.assertEqual(recipient["fields"]["recipient_id"], digest(config["recipients"]))
        self.assertNotIn("private-", json.dumps(errors))

    def test_discovery_workers_and_ptr_threads_keep_parent_request_id(self):
        observed = []
        def udp(*args):
            observed.append((threading.get_ident(), current_id()))
            return [{"address": "192.0.2.9", "mac": "02:00:00:00:00:09", "model": "U-LTE", "name": "example-modem"}]
        def ptr(*args):
            observed.append((threading.get_ident(), current_id()))
            return "example-modem.example.test"
        with (
            operation("test.discovery") as request_id,
            patch("inbox.discovery.search_networks", return_value=[]),
            patch("inbox.discovery._udp_devices", side_effect=udp),
            patch("inbox.discovery._ssh_candidates", return_value=[]),
            patch("inbox.discovery._reverse_hostname", side_effect=ptr),
        ):
            discover_devices()
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(identifier == request_id for _, identifier in observed))
        self.assertTrue(all(thread != threading.get_ident() for thread, _ in observed))

    def test_generic_exception_diagnostic_is_never_serialized(self):
        with self.assertRaises(OSError), operation("test.failure"), trace("test.network", endpoint_id=digest("private-host")):
            raise OSError(13, "private-server-diagnostic")
        self.assertNotIn("private-server-diagnostic", json.dumps(self.entries("error")))
        self.assertEqual(failure_fields(TimeoutError("private"))["reason"], "timeout")

    def test_modem_audit_can_be_imported_without_django(self):
        code = '''import sys
class BlockDjango:
    def find_spec(self, fullname, *args):
        if fullname == "django" or fullname.startswith("django."):
            raise ImportError("Django unavailable")
sys.meta_path.insert(0, BlockDjango())
from modem.audit import trace
with trace("test.standalone", protocol="at"):
    pass
'''
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


class QueuedOutgoingAuditTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        settings = override_settings(DATA_DIR=self.data)
        settings.enable()
        self.addCleanup(settings.disable)

    def message(self):
        from django.utils import timezone
        from .models import Message
        return Message.objects.create(source="synthetic", sender="private-number", text="private-text",
                                      received_at=timezone.now(), total_parts=1, saved_parts=1)

    def test_smtp_queue_resumes_originating_request_inside_worker_operation(self):
        from .forwarding import forward_pending, queue_forward
        from .models import ForwardDelivery, SMTPSettings
        SMTPSettings.objects.create(enabled=True, host="smtp.example.test", port=587,
                                    security="starttls", from_email="sender@example.test",
                                    recipients="reader@example.test")
        with operation("test.http", request_id="1" * 32) as origin:
            queue_forward(self.message())
        delivery = ForwardDelivery.objects.get()
        self.assertEqual(delivery.request_id, origin)
        backend = MagicMock()
        backend.return_value.__enter__.return_value.send_messages.return_value = 1
        with operation("test.worker", request_id="2" * 32) as worker, patch("inbox.forwarding.EmailBackend", backend):
            forward_pending()
            self.assertEqual(current_id(), worker)
        entries = [json.loads(line) for line in (self.data / "logs" / "requests.log").read_text().splitlines()]
        smtp = [entry for entry in entries if entry["action"] == "smtp.message.send"]
        self.assertEqual(len(smtp), 2)
        self.assertTrue(all(entry["request_id"] == origin for entry in smtp))
        self.assertNotEqual(origin, worker)
        delivery.refresh_from_db()
        self.assertIsNotNone(delivery.sent_at)

    def test_webhook_queue_resumes_originating_request_inside_worker_operation(self):
        from .models import WebhookDelivery, WebhookSettings
        from .webhooks import deliver_webhooks, queue_webhook
        WebhookSettings.objects.create(enabled=True, url="https://hook.example.test/synthetic")
        with operation("test.http", request_id="1" * 32) as origin:
            queue_webhook(self.message())
        self.assertEqual(WebhookDelivery.objects.get().request_id, origin)
        observed = []
        with operation("test.worker", request_id="2" * 32) as worker, patch("inbox.webhooks._post", side_effect=lambda *args: observed.append(current_id())):
            deliver_webhooks()
            self.assertEqual(current_id(), worker)
        self.assertEqual(observed, [origin])

    def test_balance_nonacceptance_remains_a_failed_submission(self):
        from .balance_alerts import ALERT_FAILED, _send_email
        config = {"host": "smtp.example.test", "port": 587, "security": "starttls", "username": "",
                  "password": "", "from_email": "sender@example.test"}
        with patch("inbox.balance_alerts.smtp_config", return_value=config), patch("inbox.balance_alerts.EmailBackend", MagicMock()), patch("inbox.balance_alerts.EmailMessage") as email:
            email.return_value.send.return_value = 0
            self.assertEqual(_send_email("reader@example.test", "private-balance-text"), ALERT_FAILED)
        errors = [json.loads(line) for line in (self.data / "logs" / "error.log").read_text().splitlines()]
        self.assertEqual(errors[-1]["fields"]["reason"], "not_accepted")
