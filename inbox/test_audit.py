"""Synthetic audit checks; all files and secret material stay in temporary data."""

import io
import json
import logging
import multiprocessing
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from inbox import audit


def _writer(data_dir, count):
    from django.conf import settings
    settings.DATA_DIR = Path(data_dir)
    with open(os.devnull, "w") as sink, patch.object(sys, "__stderr__", sink):
        for _ in range(count):
            audit.event("access", "test.concurrent", count=1)


class AuditTests(SimpleTestCase):
    def setUp(self):
        token = audit._current.set("")
        self.addCleanup(audit._current.reset, token)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(self.temporary.name)
        self.settings = override_settings(DATA_DIR=self.data)
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.output = io.StringIO()
        self.console = patch.object(sys, "__stderr__", self.output)
        self.console.__enter__()
        self.addCleanup(self.console.__exit__, None, None, None)

    def entries(self, stream="access"):
        return audit.read_entries(stream, limit=1000)["entries"]

    def test_command_diagnostics_do_not_echo_private_arguments_or_settings(self):
        marker = "SYNTHETIC-PRIVATE-VALUE"
        environment = dict(os.environ, DATA_DIR=str(self.data))
        for args, extra in (
            ([marker], {}),
            (["check", "--" + marker], {}),
            (["runworker", "--" + marker], {}),
            (["test", "--" + marker], {}),
            (["changepassword", marker], {}),
            (["check"], {"TRUSTED_PROXY_CIDRS": marker}),
        ):
            with self.subTest(command=args[0]):
                result = subprocess.run(
                    [sys.executable, "manage.py", *args], env={**environment, **extra},
                    cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True, timeout=30,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(marker, result.stderr + result.stdout)
                records = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
                root = next(row["request_id"] for row in records if row["action"] == "cli.command.start")
                self.assertTrue(any(row["stream"] == "error" and row["request_id"] == root for row in records))
        for stream in audit.STREAMS:
            self.assertNotIn(marker.encode(), audit.snapshot(stream))

    def test_command_output_remains_a_single_json_document(self):
        result = subprocess.run(
            [sys.executable, "-c", "from inbox.audit import event; "
             "event('requests', 'test.delivery'); print('{\"sent\": true}')"],
            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "DATA_DIR": str(self.data)},
            text=True, capture_output=True, timeout=30, check=True,
        )
        self.assertEqual(json.loads(result.stdout), {"sent": True})
        self.assertEqual(json.loads(result.stderr), self.entries("requests")[0])

    def test_nested_ids_and_trusted_job_override(self):
        self.assertEqual(audit.current_id(), "")
        with audit.operation("test.root") as root:
            with audit.operation("test.nested") as nested:
                self.assertEqual(root, nested)
            with audit.operation("test.job", request_id="a" * 32) as job:
                self.assertEqual(job, "a" * 32)
            self.assertEqual(audit.current_id(), root)
        self.assertEqual(audit.current_id(), "")
        self.assertTrue(all(entry["timestamp"].endswith("Z") for entry in self.entries()))

    def test_private_values_and_exception_messages_never_appear(self):
        secret = "SYNTHETIC-PRIVATE-STRING-73"
        try:
            raise ValueError(secret)
        except ValueError as exc:
            audit.event("error", "test.failure", exception=exc, password=secret,
                        message=secret, nested={"phone": secret}, count=2)
        text = audit.snapshot("error").decode() + self.output.getvalue()
        self.assertNotIn(secret, text)
        entry = self.entries("error")[0]
        self.assertEqual(entry["fields"]["count"], 2)
        self.assertEqual(entry["fields"]["exception"][0]["type"], "ValueError")
        self.assertTrue(entry["fields"]["exception"][0]["frames"])
        self.assertEqual(audit.digest(secret), audit.digest(secret))

    def test_pagination_tail_has_no_gaps_across_segments(self):
        with patch.object(audit, "SEGMENT_BYTES", 1024):
            for i in range(18):
                audit.event("access", "test.page", count=i)
            first = audit.read_entries("access", limit=3)
            self.assertEqual([x["fields"]["count"] for x in first["entries"]], [17, 16, 15])
            older = audit.read_entries("access", before=first["next_before"], limit=3)
            self.assertEqual([x["fields"]["count"] for x in older["entries"]], [14, 13, 12])
            cursor = self.entries()[-1]["event_id"]
            seen = []
            while True:
                page = audit.read_entries("access", after=cursor, limit=3)
                seen.extend(x["fields"]["count"] for x in reversed(page["entries"]))
                cursor = page["next_after"]
                if not page["has_more"]:
                    break
            self.assertEqual(seen, list(range(1, 18)))

    def test_size_cap_and_timestamp_retention(self):
        with patch.object(audit, "MAX_STREAM_BYTES", 4096), patch.object(audit, "SEGMENT_BYTES", 1024):
            for i in range(50):
                audit.event("access", "test.bound", count=i)
            files = list((self.data / "logs").glob("access*.log"))
            self.assertLessEqual(sum(path.stat().st_size for path in files), 4096)
            self.assertEqual(self.entries()[0]["fields"]["count"], 49)
        old = datetime.now(timezone.utc) - timedelta(days=7, seconds=1)
        recent = datetime.now(timezone.utc) - timedelta(days=7) + timedelta(seconds=60)
        records = []
        for index, timestamp in enumerate((old, recent)):
            records.append({"timestamp": timestamp.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                            "event_id": f"{index:032x}", "request_id": "a" * 32, "action": "test.retention", "fields": {}})
        for path in (self.data / "logs").glob("access*.log"):
            path.unlink()
        (self.data / "logs/access.log").write_text("".join(json.dumps(x) + "\n" for x in records))
        audit.sweep()
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.entries()[0]["event_id"], f"{1:032x}")

    def test_symlink_failure_preserves_service_and_console(self):
        victim = self.data / "victim"
        victim.write_text("unchanged")
        (self.data / "logs").mkdir()
        (self.data / "logs/access.log").symlink_to(victim)
        audit.event("access", "test.blocked", password="hidden")
        self.assertEqual(victim.read_text(), "unchanged")
        self.assertIn("test.blocked", self.output.getvalue())
        self.assertNotIn("hidden", self.output.getvalue())

    def test_snapshot_does_not_hold_writer_lock_and_propagates_target_errors(self):
        audit.event("access", "test.snapshot")
        class Sink:
            def write(inner, chunk):
                # The writer uses the same process lock and must remain usable here.
                audit.event("requests", "test.concurrent_snapshot")
                raise OSError("synthetic target failure")
        with self.assertRaises(OSError):
            audit.copy_snapshot("access", Sink())

    def test_multiprocess_records_are_complete_and_unique(self):
        processes = [multiprocessing.get_context("fork").Process(target=_writer, args=(self.data, 20)) for _ in range(3)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
            self.assertEqual(process.exitcode, 0)
        records = self.entries()
        self.assertEqual(len(records), 60)
        self.assertEqual(len({entry["event_id"] for entry in records}), 60)

    def test_logging_records_have_safe_stack_and_no_raw_message(self):
        logger = logging.getLogger("synthetic.audit.test")
        logger.addHandler(audit.AuditHandler())
        try:
            try:
                raise ValueError("synthetic-secret-error")
            except ValueError:
                logger.exception("synthetic-secret-log")
        finally:
            logger.handlers.clear()
        text = audit.snapshot("error").decode() + self.output.getvalue()
        self.assertNotIn("synthetic-secret-error", text)
        self.assertNotIn("synthetic-secret-log", text)
        self.assertIn("ValueError", text)

    def test_http_json_preserves_body_and_ignores_client_request_id(self):
        body = json.dumps({"password": "synthetic-password", "text": "synthetic-sms", "limit": 10,
                           "SYNTHETIC-PRIVATE-KEY": "private-value"}).encode()
        request = RequestFactory().post("/missing/?page=2&name=private-user", data=body,
                                       content_type="application/json", HTTP_X_REQUEST_ID="a" * 32)
        def view(req):
            self.assertEqual(req.body, body)
            return HttpResponse(status=404)
        response = audit.AuditMiddleware(view)(request)
        self.assertNotEqual(response["X-Request-ID"], "a" * 32)
        text = audit.snapshot("access").decode() + audit.snapshot("error").decode()
        for secret in ("synthetic-password", "synthetic-sms", "SYNTHETIC-PRIVATE-KEY", "private-value", "private-user"):
            self.assertNotIn(secret, text)
        entry = self.entries()[0]
        self.assertEqual(entry["fields"]["parameters"]["json"]["limit"], 10)
        self.assertEqual(request.body, body)
        self.assertEqual(self.entries("error")[0]["fields"]["status_code"], 404)

    def test_batch_keeps_all_archive_ids_and_masks_numeric_secrets(self):
        payload = {"ids": list(range(1, 101)), "code": 8675309, "rest_key": "55443322",
                   "auth_method": "private_key", "subscriber_number": "4412345678"}
        request = RequestFactory().post("/api/delete/", data=payload, content_type="application/json")

        def view(req):
            self.assertEqual(json.loads(req.body), payload)
            return HttpResponse()

        audit.AuditMiddleware(view)(request)
        data = self.entries()[0]["fields"]["parameters"]["json"]
        self.assertEqual(data["ids"], payload["ids"])
        self.assertEqual(data["auth_method"], "private_key")
        for field in ("code", "rest_key", "subscriber_number"):
            self.assertEqual(data[field], audit.digest(payload[field]))
            self.assertNotIn(str(payload[field]), self.output.getvalue())

    def test_form_and_upload_are_not_consumed_by_middleware(self):
        request = RequestFactory().post("/form/", {"password": "synthetic-form-secret", "page": "3"})
        def view(req):
            self.assertEqual(req.POST["password"], "synthetic-form-secret")
            return HttpResponse()
        audit.AuditMiddleware(view)(request)
        self.assertNotIn("synthetic-form-secret", audit.snapshot("access").decode())
        self.assertEqual(self.entries()[0]["fields"]["parameters"]["form"]["page"], ["3"])

    def test_streaming_failure_is_correlated(self):
        def broken():
            yield b"synthetic-response-secret"
            raise ValueError("synthetic-stream-secret")
        response = audit.AuditMiddleware(lambda req: StreamingHttpResponse(broken()))(RequestFactory().get("/stream/"))
        with self.assertRaises(ValueError):
            list(response.streaming_content)
        entry = self.entries("error")[0]
        self.assertEqual(entry["request_id"], response["X-Request-ID"])
        self.assertNotIn("synthetic-stream-secret", audit.snapshot("error").decode())
        self.assertNotIn("synthetic-response-secret", audit.snapshot("access").decode())

    def test_mcp_keeps_known_structure_and_hides_forged_names_and_headers(self):
        payload = {"jsonrpc": "2.0", "id": "synthetic-client-secret", "method": "tools/call",
                   "params": {"name": "create_sms", "arguments": {"text": "synthetic-sms", "read": True,
                   "received_at": "2026-12-13T00:00:00Z"}}}
        request = RequestFactory().post("/mcp/", data=json.dumps(payload), content_type="application/json",
                                       HTTP_SYNTHETIC_SECRET_HEADER="synthetic-header-value",
                                       HTTP_AUTHORIZATION="Bearer synthetic-bearer-secret")
        def view(req):
            json.loads(req.body)
            return HttpResponse()
        audit.AuditMiddleware(view)(request)
        params = self.entries()[0]["fields"]["parameters"]
        self.assertEqual(params["json"]["jsonrpc"], "2.0")
        self.assertEqual(params["json"]["method"], "tools/call")
        self.assertEqual(params["json"]["params"]["name"], "create_sms")
        self.assertTrue(params["json"]["params"]["arguments"]["read"])
        self.assertEqual(params["headers"]["authorization"], "<omitted>")
        text = audit.snapshot("access").decode()
        for secret in ("synthetic-client-secret", "synthetic-sms", "synthetic-header-value", "synthetic-bearer-secret", "synthetic_secret_header"):
            self.assertNotIn(secret, text)

    def test_tail_skips_closed_segments(self):
        with patch.object(audit, "SEGMENT_BYTES", 1024):
            for i in range(45):
                audit.event("access", "test.efficient", count=i)
            newest = audit.read_entries("access", limit=1)["next_after"]
            with patch.object(audit, "_contents", wraps=audit._contents) as reads:
                empty = audit.read_entries("access", after=newest)
            self.assertEqual(empty["entries"], [])
            self.assertLessEqual(reads.call_count, 1)

    def test_http_size_limit_and_csrf_body_behavior_remain_intact(self):
        from django.core.exceptions import RequestDataTooBig
        request = RequestFactory().post("/json/", data=b"x" * 1024, content_type="application/json")
        def view(req):
            with self.assertRaises(RequestDataTooBig):
                req.body
            return HttpResponse(status=413)
        with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=16):
            response = audit.AuditMiddleware(view)(request)
        self.assertEqual(response.status_code, 413)
        self.assertFalse(request._read_started)

    def test_operation_does_not_replace_original_failure_on_reserved_fields(self):
        with self.assertRaisesRegex(ValueError, "original"):
            with audit.operation("test.reserved", outcome="start", duration_ms=0, exception=None):
                raise ValueError("original")
        self.assertEqual(self.entries()[0]["fields"]["outcome"], "failed")

    def test_http_failure_when_log_directory_is_a_symlink_is_still_available(self):
        target = self.data / "target"
        target.mkdir()
        (self.data / "logs").symlink_to(target, target_is_directory=True)
        request = RequestFactory().get("/healthz/")
        response = audit.AuditMiddleware(lambda req: HttpResponse("ok"))(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(target.iterdir()), [])
        self.assertIn("http.request", self.output.getvalue())

    def test_standalone_logging_does_not_require_django(self):
        import builtins
        original = builtins.__import__
        def without_django(name, *args, **kwargs):
            if name == "django.conf":
                raise ImportError("synthetic standalone environment")
            return original(name, *args, **kwargs)
        with patch.dict(os.environ, {"DATA_DIR": str(self.data)}), patch("builtins.__import__", side_effect=without_django):
            fingerprint = audit.digest("synthetic-standalone-secret")
            audit.event("requests", "standalone.test", endpoint_id=fingerprint)
            self.assertTrue(fingerprint.startswith("hmac-sha256:"))
            self.assertEqual(len(audit.read_entries("requests")["entries"]), 1)
