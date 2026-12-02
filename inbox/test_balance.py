from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, call, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from modem.balance import BalanceReplyTimeout
from modem.outbound import OutboundError, OutboundSimChanged
from modem.tests.test_pdu import make_pdu

from . import balance
from .models import BalanceMonitor, BalanceRun, Message, OutboundProfile, Receipt, SMTPSettings
from .outbound import connection_id
from .sync import sync_once
from .test_helpers import seed_connection

SIM = "a" * 64
PHONE = "+12025550123"


class BalanceTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=Path(directory)))
        seed_connection()
        self.admin = get_user_model().objects.create_user("balance-admin", is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)
        self.factory = MagicMock()
        self.modem = self.factory.return_value.__enter__.return_value
        self.modem.balance_subscriber_number.return_value = PHONE
        self.modem.balance_carrier_name.return_value = ""
        self.modem.balance_identity.return_value = (SIM, "26201")
        self.modem.request_balance.return_value = "Balance: 12.50 EUR"

    def action(self, operation, **payload):
        response = self.client.post(
            "/balance/action/", {"action": operation, **payload}, content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def reject(self, expected, operation, **payload):
        response = self.client.post(
            "/balance/action/", {"action": operation, **payload}, content_type="application/json",
        )
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()["error"]

    def status(self):
        return self.client.get("/balance/status/").json()

    def tick(self):
        balance.tick(client_factory=self.factory)

    def prepare(self):
        self.action("prepare")
        self.tick()
        self.assertEqual(self.status()["wizard"]["network"], "26201")

    def send_suggested(self):
        route = self.status()["wizard"]["routes"][0]
        self.action("test", **{key: route[key] for key in (
            "transport", "code", "destination", "text", "sender", "currency",
        )})

    def enable_direct(self, **settings):
        self.prepare()
        self.send_suggested()
        self.tick()
        self.assertFalse(self.status()["summary"]["enabled"])
        self.action("confirm")
        self.action("enable", **settings)
        self.tick()
        return self.status()["summary"]

    def import_reply(self, text, sender="2000", age=0):
        stamp = (timezone.now() - timedelta(seconds=age)).strftime("%y%m%d%H%M%S") + "00"
        pdu = make_pdu(
            text.encode("utf-16-be"), sender=sender, toa=0x81, dcs=8,
            stamp=bytes.fromhex("".join(stamp[i:i + 2][::-1] for i in range(0, len(stamp), 2))),
        )
        self.modem.list_pdus.return_value = {1: pdu}
        self.modem.read_pdu.return_value = pdu
        sync_once(client_factory=self.factory)

    def test_setup_is_admin_only_and_disabled_by_default(self):
        self.assertContains(self.client.get("/"), 'href="/balance/"')
        self.assertContains(self.client.get("/balance/"), "Set up monitoring")
        self.assertFalse(self.status()["summary"]["enabled"])
        self.assertEqual(Client().get("/balance/status/").status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        self.assertEqual(csrf.post("/balance/action/", {"action": "prepare"}).status_code, 403)
        self.tick()
        self.factory.assert_not_called()

    def test_phone_lookup_deadline_allows_manual_entry_without_a_modem_result(self):
        now = timezone.now()
        with patch("inbox.balance.timezone.now", return_value=now) as clock:
            wizard = self.action("prepare")["wizard"]
            deadline = now + timedelta(seconds=balance.SIM_LOOKUP_SECONDS)
            self.assertEqual(wizard["deadline"], deadline.isoformat())
            self.assertEqual(wizard["timeout_seconds"], balance.SIM_LOOKUP_SECONDS)

            clock.return_value = deadline
            wizard = self.status()["wizard"]
            self.assertEqual(wizard["state"], "phone")
            self.assertIsNone(wizard["deadline"])
            self.assertIn("timed out", wizard["detail"])
            self.reject(409, "test", transport="ussd", code="*123#")
            self.action("phone", subscriber_number=PHONE)
            self.tick()

        self.assertEqual(self.status()["wizard"]["subscriber_number"], PHONE)
        self.assertEqual(self.status()["wizard"]["state"], "carrier")
        self.modem.balance_subscriber_number.assert_not_called()
        self.modem.request_balance.assert_not_called()

    def test_slow_phone_lookup_cannot_replace_the_manual_entry_step(self):
        now = timezone.now()
        with patch("inbox.balance.timezone.now", return_value=now) as clock:
            self.action("prepare")

            def delayed_number():
                clock.return_value = now + timedelta(seconds=balance.SIM_LOOKUP_SECONDS + 1)
                return PHONE

            self.modem.balance_subscriber_number.side_effect = delayed_number
            self.tick()
            wizard = self.status()["wizard"]
            self.assertEqual(wizard["state"], "phone")
            self.assertEqual(wizard["subscriber_number"], "")
            self.assertIsNone(wizard["deadline"])

    def test_missing_phone_requires_admin_input_before_looking_up_the_carrier(self):
        self.modem.balance_subscriber_number.return_value = ""
        self.modem.balance_identity.side_effect = [(SIM, ""), (SIM, "23430")]
        self.action("prepare")
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["network"], wizard["routes"]), ("phone", "", []))
        self.assertEqual(self.modem.method_calls[:2], [
            call.balance_subscriber_number(), call.balance_identity(include_network=False),
        ])
        self.reject(409, "test", transport="ussd", code="*123#")
        self.reject(400, "phone", subscriber_number="2025550123")
        self.action("phone", subscriber_number=PHONE)
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["subscriber_number"], wizard["carrier"]),
                         ("carrier", PHONE, "EE · United Kingdom"))
        self.assertEqual(wizard["routes"][0]["transport"], "sms")
        self.modem.balance_identity.assert_called_with(include_network=True)
        self.modem.request_balance.assert_not_called()

    def test_setup_suggests_megafon_and_runs_only_the_requested_test(self):
        self.modem.balance_identity.return_value = (SIM, "25002")
        self.modem.request_balance.return_value = "Баланс: 12,50 руб."
        self.action("prepare")
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["carrier"]), ("carrier", "MegaFon · Russia"))
        self.assertEqual(wizard["subscriber_number"], PHONE)
        self.modem.balance_carrier_name.assert_not_called()
        self.modem.request_balance.assert_not_called()

        self.send_suggested()
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["amount"], wizard["currency"]), ("verified", "12.5", "RUB"))
        self.assertEqual(wizard["reply"], "Баланс: 12,50 руб.")
        self.assertEqual(wizard["original_reply"], "")
        self.assertEqual(self.modem.request_balance.call_args.args[0]["code"], "*100#")
        self.modem.request_balance.assert_called_once()
        self.assertFalse(self.status()["summary"]["enabled"])

    def test_setup_presents_a_readable_balance_from_a_damaged_megafon_reply(self):
        raw_reply = "????Ñ? ??????????Ñ?: 12.34 Ñ?Ñ???."
        self.modem.balance_identity.return_value = (SIM, "25002")
        self.modem.request_balance.return_value = raw_reply
        self.action("prepare")
        self.tick()
        self.send_suggested()
        self.tick()

        status = self.status()
        wizard = status["wizard"]
        self.assertEqual((wizard["state"], wizard["amount"], wizard["currency"]), ("verified", "12.34", "RUB"))
        self.assertEqual(wizard["reply"], "Баланс МегаФона: 12.34 руб.")
        self.assertEqual(wizard["original_reply"], raw_reply)
        self.assertEqual(BalanceRun.objects.get(key="setup").reply, raw_reply)
        self.assertFalse(status["summary"]["enabled"])
        self.modem.request_balance.assert_called_once()

    def test_an_unknown_network_supports_manual_setup_and_retry(self):
        self.modem.balance_carrier_name.return_value = "Example Mobile"
        for network in ("250020", ""):
            with self.subTest(network=network):
                self.modem.balance_identity.return_value = (SIM, network)
                self.modem.request_balance.side_effect = [OutboundError("Request failed."), "Баланс: 7,50 руб."]
                self.action("prepare")
                self.tick()
                wizard = self.status()["wizard"]
                self.assertEqual((wizard["state"], wizard["carrier"], wizard["routes"], wizard["can_test"]),
                                 ("carrier", "Example Mobile", [], True))
                manual = {"transport": "ussd", "code": "*123#", "currency": "RUB"}
                self.action("test", **manual)
                self.tick()
                wizard = self.status()["wizard"]
                self.assertEqual((wizard["state"], wizard["can_test"]), ("failed", True))
                self.action("test", **manual)
                self.tick()
                self.assertEqual(self.status()["wizard"]["amount"], "7.5")
                self.action("cancel")

    def test_unrecognized_direct_catalog_reply_can_be_used_without_resending(self):
        self.modem.balance_identity.return_value = (SIM, "25002")
        self.modem.request_balance.return_value = "На счёте: 12,50"
        self.action("prepare")
        self.tick()
        self.send_suggested()
        self.tick()

        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["reply"], wizard["currency"]),
                         ("manual_result", "На счёте: 12,50", "RUB"))
        result = self.action("recognize", currency="RUB", marker="На счёте:")["wizard"]
        self.assertEqual((result["state"], result["amount"]), ("verified", "12.5"))
        self.modem.request_balance.assert_called_once()

    def test_sms_matches_only_a_fresh_reply_from_the_current_sim_and_sender(self):
        self.prepare()
        self.modem.request_balance.return_value = None
        self.action("test", transport="sms", destination="2000", sender="2000", currency="EUR")
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual(wizard["state"], "waiting")
        self.assertIsNotNone(wizard["deadline"])
        self.assertEqual(self.modem.request_balance.call_args.args[0]["transport"], "sms")
        with patch("inbox.sync.queue_forward") as forward, patch("inbox.sync.queue_webhook") as webhook:
            self.import_reply("Balance: 9 EUR", sender="2001")
            self.import_reply("Balance: 8 EUR", age=120)
            self.modem.balance_identity.return_value = ("b" * 64, "26201")
            self.import_reply("Balance: 7 EUR")
            self.assertEqual(self.status()["wizard"]["state"], "waiting")
            self.modem.balance_identity.return_value = (SIM, "26201")
            self.import_reply("Balance: 6 EUR")
        self.assertEqual((forward.call_count, webhook.call_count), (3, 3))
        self.assertEqual(Message.objects.get(is_balance_reply=True).text, "Balance: 6 EUR")
        self.assertEqual(Receipt.objects.filter(cleared_at__isnull=False).count(), 4)
        self.assertFalse(self.status()["wizard"]["candidate"])
        self.reject(409, "enable")
        self.action("confirm")
        self.action("enable")
        self.tick()
        result = self.client.get("/api/status/").json()["balance"]
        self.assertEqual((result["enabled"], result["amount"], result["interval_hours"]), (True, "6", 24))

    def test_unknown_sms_sender_is_bound_only_after_confirmation(self):
        self.prepare()
        self.modem.request_balance.return_value = None
        self.action("test", transport="sms", destination="2000", currency="EUR")
        self.tick()
        with patch("inbox.sync.queue_forward") as forward, patch("inbox.sync.queue_webhook") as webhook:
            self.import_reply("An unrelated SMS", sender="2001")
            self.assertEqual(self.status()["wizard"]["state"], "waiting")
            self.import_reply("Balance: 6 EUR", sender="3000")
        self.assertEqual((forward.call_count, webhook.call_count), (2, 2))
        wizard = self.status()["wizard"]
        self.assertEqual((wizard["state"], wizard["candidate"], wizard["reply_sender"]),
                         ("verified", True, "3000"))
        self.assertFalse(Message.objects.filter(is_balance_reply=True).exists())
        self.action("confirm")
        self.assertEqual(Message.objects.get(is_balance_reply=True).sender, "3000")
        self.assertFalse(BalanceMonitor.objects.exists())
        self.action("enable")
        self.tick()
        self.assertEqual(BalanceMonitor.objects.get().profile["sender"], "3000")

    def test_ussd_starts_countdown_at_submission_and_does_not_fall_back_on_timeout(self):
        self.prepare()

        def time_out(profile, *, on_ussd_start, **kwargs):
            self.assertIsNone(self.status()["wizard"]["deadline"])
            on_ussd_start()
            wizard = self.status()["wizard"]
            self.assertEqual(wizard["state"], "requesting")
            self.assertIsNotNone(wizard["deadline"])
            raise BalanceReplyTimeout()

        self.modem.request_balance.side_effect = time_out
        self.send_suggested()
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual(wizard["state"], "failed")
        self.assertIn("before the timeout", wizard["detail"])
        self.tick()
        self.modem.request_balance.assert_called_once()

    def test_monitoring_waits_for_confirmation_and_complete_settings(self):
        self.prepare()
        self.send_suggested()
        self.tick()
        self.reject(409, "enable")
        self.action("confirm")
        self.action("review")
        self.reject(409, "enable")
        self.action("confirm")
        self.assertIn("threshold", self.reject(400, "enable", email="owner@example.invalid"))
        self.assertIn("interval", self.reject(400, "enable", interval_hours="169"))
        self.assertFalse(BalanceMonitor.objects.exists())
        self.action("enable", interval_hours="8")
        self.assertFalse(BalanceMonitor.objects.exists())
        self.tick()
        self.assertEqual(self.status()["summary"]["interval_hours"], 8)

    def test_manual_reply_can_be_recognized_with_a_literal_marker_and_currency(self):
        self.prepare()
        self.modem.request_balance.return_value = "Offer: 12.50. Remaining credit: 5.75"
        self.action("test", transport="ussd", code="*123#")
        self.tick()
        wizard = self.status()["wizard"]
        self.assertEqual(wizard["state"], "manual_result")
        self.assertIn("Remaining credit", wizard["reply"])
        result = self.action("recognize", currency="EUR", marker="Remaining credit:")["wizard"]
        self.assertEqual((result["state"], result["amount"]), ("verified", "5.75"))
        self.action("confirm")
        self.action("enable", interval_hours="4")
        self.tick()
        self.assertEqual(self.status()["summary"]["interval_hours"], 4)

    def test_timeout_and_interrupted_submission_do_not_enable_or_repeat_a_request(self):
        self.prepare()
        self.modem.request_balance.return_value = None
        self.action("test", transport="sms", destination="2000", sender="2000")
        self.tick()
        BalanceRun.objects.filter(pk="setup").update(deadline=timezone.now() - timedelta(seconds=1))
        self.tick()
        result = self.status()
        self.assertEqual(result["wizard"]["state"], "failed")
        self.assertFalse(result["summary"]["enabled"])
        self.action("test", transport="sms", destination="2000", sender="2000")
        BalanceRun.objects.filter(pk="setup").update(state="requesting")
        self.tick()
        self.assertIn("may have been submitted", self.status()["wizard"]["detail"])
        self.modem.request_balance.assert_called_once()

    def test_check_failure_keeps_last_confirmed_balance_and_sim_change_suspends_it(self):
        result = self.enable_direct()
        self.assertEqual((result["amount"], result["interval_hours"]), ("12.5", 6))
        self.modem.request_balance.side_effect = [OutboundError("Request failed."), OutboundSimChanged()]
        self.action("check")
        self.tick()
        failure = self.status()["summary"]
        self.assertEqual((failure["amount"], failure["checked_at"]), ("12.5", result["checked_at"]))
        self.assertTrue(failure["stale"])
        self.action("check")
        self.tick()
        self.assertFalse(self.status()["summary"]["enabled"])
        self.assertEqual(BalanceMonitor.objects.get().state, "suspended")

    def test_alert_channels_are_independent_and_send_once_per_low_balance_episode(self):
        SMTPSettings.objects.create(host="smtp.example.invalid", from_email="alerts@example.invalid")
        OutboundProfile.objects.create(connection_id=connection_id(), sim=SIM, profile="at_pdu")
        with patch("inbox.balance_alerts._send_email", side_effect=OSError) as email:
            self.enable_direct(threshold="12.5", phone=PHONE, email="owner@example.invalid")
            self.assertTrue(self.status()["summary"]["low"])
            self.modem.send_sms.assert_called_once()
            self.assertEqual(self.modem.send_sms.call_args.args[:2], ("at_pdu", PHONE))
            email.assert_called_once()
            self.tick()
            for response in ("Balance: 6 EUR", "Balance: 15 EUR", "Balance: 5 EUR"):
                self.modem.request_balance.return_value = response
                self.action("check")
                self.tick()
            self.assertEqual(self.modem.send_sms.call_count, 2)
            self.assertEqual(email.call_count, 2)
        self.action("disable")
        self.assertFalse(self.status()["summary"]["enabled"])
