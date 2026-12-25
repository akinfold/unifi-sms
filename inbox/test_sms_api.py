import json
import re
from datetime import datetime, timezone as datetime_timezone
from pathlib import Path

from django.contrib.auth.hashers import make_password
from django.test import Client, TestCase, override_settings
from django.urls import path

from . import api_views, mcp_views
from .models import ForwardDelivery, IntegrationSettings, Message, Receipt

urlpatterns = [
    path("mcp/", mcp_views.endpoint),
    path("api/v1/messages/", api_views.messages),
    path("api/v1/messages/<int:pk>/", api_views.message),
]


@override_settings(ROOT_URLCONF=__name__, ALLOWED_HOSTS=["testserver"])
class SmsRestApiTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.key = "rest-test-key-value"
        IntegrationSettings.objects.create(
            pk=1,
            rest_enabled=True,
            rest_key_hash=make_password(self.key),
            rest_key_suffix=self.key[-4:],
            mcp_enabled=True,
            mcp_key_hash=make_password("different-mcp-key"),
            mcp_key_suffix="key",
        )
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {self.key}"}
        self.data = {
            "sender": "+15551234567",
            "text": "Test message",
            "received_at": "2026-10-24T12:30:00+03:00",
            "read": False,
        }

    def test_auth_disabled_invalid_and_separate_keys(self):
        IntegrationSettings.objects.filter(pk=1).update(rest_enabled=False)
        self.assertEqual(self.client.get("/api/v1/messages/").status_code, 404)
        self.assertEqual(self.client.options("/api/v1/messages/").status_code, 404)
        IntegrationSettings.objects.filter(pk=1).update(rest_enabled=True)
        denied = self.client.get("/api/v1/messages/")
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied["WWW-Authenticate"], 'Bearer realm="sms-archive"')
        self.assertEqual(self.client.options("/api/v1/messages/", **self.headers).status_code, 405)
        self.assertEqual(self.client.get("/api/v1/messages/", HTTP_AUTHORIZATION="Bearer different-mcp-key").status_code, 401)

    def test_create_list_detail_update_and_delete(self):
        created = self.client.post("/api/v1/messages/", json.dumps(self.data), content_type="application/json", **self.headers)
        self.assertEqual(created.status_code, 201)
        payload = created.json()
        self.assertEqual(payload["source"], "api")
        self.assertEqual(payload["text"], self.data["text"])
        self.assertFalse(payload["pending_cleanup"])
        self.assertFalse(ForwardDelivery.objects.exists())
        listing = self.client.get("/api/v1/messages/?page_size=1&read=false", **self.headers)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["count"], 1)
        detail = self.client.get(f"/api/v1/messages/{payload['id']}/", **self.headers)
        self.assertEqual(detail.json()["sender"], self.data["sender"])
        patched = self.client.patch(f"/api/v1/messages/{payload['id']}/", json.dumps({"read": True}), content_type="application/json", **self.headers)
        self.assertTrue(patched.json()["read"])
        deleted = self.client.delete(f"/api/v1/messages/{payload['id']}/", **self.headers)
        self.assertEqual(deleted.status_code, 204)

    def test_validation_and_page_bounds(self):
        bad = {**self.data, "source": "other"}
        self.assertEqual(self.client.post("/api/v1/messages/", json.dumps(bad), content_type="application/json", **self.headers).status_code, 400)
        naive = {**self.data, "received_at": "2026-10-24T12:30:00"}
        self.assertEqual(self.client.post("/api/v1/messages/", json.dumps(naive), content_type="application/json", **self.headers).status_code, 400)
        impossible = {**self.data, "received_at": "2026-02-30T12:00:00Z"}
        self.assertEqual(self.client.post("/api/v1/messages/", json.dumps(impossible), content_type="application/json", **self.headers).status_code, 400)
        for timestamp in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.subTest(timestamp=timestamp):
                data = {**self.data, "received_at": timestamp}
                self.assertEqual(self.client.post("/api/v1/messages/", json.dumps(data), content_type="application/json", **self.headers).status_code, 400)
        self.assertEqual(self.client.get("/api/v1/messages/?page_size=101", **self.headers).status_code, 400)
        self.assertEqual(self.client.get("/api/v1/messages/?page_size=1&page=2", **self.headers).status_code, 400)

    def test_deeply_nested_json_returns_safe_client_error(self):
        body = b"{" * 2000 + b"0" + b"}" * 2000
        response = self.client.post("/api/v1/messages/", body, content_type="application/json", **self.headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "Request body must contain valid JSON."})

    def test_delete_and_content_mutation_preserve_pending_cleanup(self):
        message = Message.objects.create(source="modem", sender="+15550000000", text="Original", received_at=datetime(2026, 10, 24, tzinfo=datetime_timezone.utc))
        receipt = Receipt.objects.create(fingerprint="a" * 64, source="modem", message=message, pdu="0011", slot=1)
        path = f"/api/v1/messages/{message.pk}/"
        self.assertEqual(self.client.delete(path, **self.headers).status_code, 409)
        changed = self.client.patch(path, json.dumps({"text": "changed"}), content_type="application/json", **self.headers)
        self.assertEqual(changed.status_code, 409)
        read = self.client.patch(path, json.dumps({"read": True}), content_type="application/json", **self.headers)
        self.assertEqual(read.status_code, 200)
        receipt.cleared_at = datetime(2026, 10, 24, tzinfo=datetime_timezone.utc)
        receipt.save(update_fields=["cleared_at"])
        self.assertEqual(self.client.delete(path, **self.headers).status_code, 204)
        receipt.refresh_from_db()
        self.assertEqual(receipt.pdu, "")
        self.assertEqual(receipt.fingerprint, "a" * 64)

    def test_incomplete_message_content_cannot_change_but_read_can(self):
        message = Message.objects.create(
            source="modem",
            sender="+15550000000",
            text="Partial [Missing part 2]",
            received_at=datetime(2026, 10, 24, tzinfo=datetime_timezone.utc),
            total_parts=2,
            saved_parts=1,
        )
        path = f"/api/v1/messages/{message.pk}/"
        changed = self.client.patch(path, json.dumps({"sender": "replacement"}), content_type="application/json", **self.headers)
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(self.client.patch(path, json.dumps({"read": True}), content_type="application/json", **self.headers).status_code, 200)

    def test_documented_archive_records_match_rest_responses(self):
        guide = (Path(__file__).resolve().parents[1] / "docs/integrations.md").read_text()
        section = guide.split("### Archive record fields\n", 1)[1].split("\n### ", 1)[0]
        examples = re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)
        self.assertEqual(len(examples), 2)
        for index, (source, text, parts) in enumerate((
            ("api", "Example message", 1),
            ("example-storage-id", "Example [Missing part 2]", 2),
        )):
            with self.subTest(source=source):
                received = datetime(2026, 1, 1, 12, index, tzinfo=datetime_timezone.utc)
                message = Message.objects.create(
                    pk=42 + index, source=source, sender="Example sender", text=text,
                    received_at=received, saved_parts=1, total_parts=parts,
                )
                Message.objects.filter(pk=message.pk).update(imported_at=received.replace(second=5))
                response = self.client.get(f"/api/v1/messages/{message.pk}/", **self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), json.loads(examples[index]))

    def test_rest_and_mcp_expose_partial_and_complete_records_without_marking_read(self):
        message = Message.objects.create(
            source="synthetic-storage", sender="Example sender", text="Example [Missing part 2]",
            received_at=datetime(2026, 10, 24, tzinfo=datetime_timezone.utc), total_parts=2, saved_parts=1,
        )
        Receipt.objects.create(
            fingerprint="c" * 64, source=message.source, message=message, pdu="0011", slot=1,
            cleared_at=datetime(2026, 10, 24, tzinfo=datetime_timezone.utc),
        )
        for complete in (False, True):
            with self.subTest(complete=complete):
                if complete:
                    Message.objects.filter(pk=message.pk).update(text="Example message", saved_parts=2)
                rest = self.client.get(f"/api/v1/messages/{message.pk}/", **self.headers)
                listing = self.client.get("/api/v1/messages/", **self.headers)
                self.assertEqual(rest.status_code, 200)
                self.assertEqual(listing.json()["messages"], [rest.json()])
                for name, arguments in (("get_sms", {"id": message.pk}), ("list_sms", {})):
                    mcp = self.client.post("/mcp/", {
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }, content_type="application/json", HTTP_AUTHORIZATION="Bearer different-mcp-key")
                    self.assertEqual(mcp.status_code, 200)
                    result = mcp.json()["result"]
                    self.assertFalse(result["isError"])
                    record = result["structuredContent"] if name == "get_sms" else result["structuredContent"]["messages"][0]
                    self.assertEqual(record, rest.json())
                payload = rest.json()
                self.assertEqual(payload["saved_parts"], 2 if complete else 1)
                self.assertEqual(payload["total_parts"], 2)
                self.assertEqual(payload["text"], "Example message" if complete else "Example [Missing part 2]")
                self.assertFalse(payload["pending_cleanup"])
                self.assertFalse(payload["read"])
                message.refresh_from_db()
                self.assertIsNone(message.read_at)

    def test_response_does_not_expose_receipt_or_device_secrets(self):
        message = Message.objects.create(source="modem", sender="+15550000000", text="Body", received_at=datetime(2026, 10, 24, tzinfo=datetime_timezone.utc))
        Receipt.objects.create(fingerprint="b" * 64, source="modem", message=message, pdu="PRIVATE-PDU", slot=2)
        response = self.client.get(f"/api/v1/messages/{message.pk}/", **self.headers)
        encoded = response.content.decode()
        self.assertNotIn("PRIVATE-PDU", encoded)
        self.assertNotIn("fingerprint", encoded)
        self.assertNotIn("password", encoded)
