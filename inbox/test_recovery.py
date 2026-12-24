import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone
from modem.client import ATRejected, ModemDualResponseFailure, ModemResponseFailure
from modem.qmi import ProtocolError, Rejected, ResponseTimeout
from modem.recovery import DeviceRecoveryClient

from . import audit, recovery
from .connection import get_connection
from .device import refresh_phone, request_phone_refresh
from .models import DeviceInfo, DeviceRecovery, DeviceRecoveryReport
from .test_helpers import seed_connection

BOOT_A = "11111111-1111-4111-8111-111111111111"
BOOT_B = "22222222-2222-4222-8222-222222222222"


class RecoveryTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        override = override_settings(DATA_DIR=Path(temp.name))
        override.enable()
        self.addCleanup(override.disable)
        seed_connection()
        self.config = get_connection()
        self.smtp = patch("inbox.recovery.smtp_config", return_value={
            "host": "smtp.example.invalid", "port": 587, "username": "sender",
            "password": "synthetic", "security": "starttls", "from_email": "sms@example.invalid",
        })
        self.smtp.start()
        self.addCleanup(self.smtp.stop)
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.__exit__.return_value = False
        self.client.status.side_effect = ModemDualResponseFailure(boot_id=BOOT_A)
        self.client.reboot.return_value = True
        self.factory = MagicMock(return_value=self.client)

    def enable(self):
        recovery.configure(self.config, enabled=True, recipient="owner@example.invalid")

    def fail_first(self):
        recovery.observe_status(self.config, healthy=False, error=ModemDualResponseFailure())

    def due(self):
        DeviceRecovery.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
        recovery.tick(self.config, client_factory=self.factory)

    def test_default_is_disabled_and_no_device_operation_runs(self):
        self.fail_first()
        recovery.tick(self.config, client_factory=self.factory)
        self.factory.assert_not_called()
        self.assertFalse(recovery.enabled_for(self.config))

    def test_three_failures_count_first_then_restart_only_when_due(self):
        self.enable()
        self.fail_first()
        state = DeviceRecovery.objects.get()
        self.assertEqual(state.failures, 1)
        self.assertGreater(state.next_check_at, timezone.now())
        recovery.tick(self.config, client_factory=self.factory)
        self.factory.assert_not_called()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().failures, 2)
        self.due()
        self.client.reboot.assert_called_once_with(expected_boot_id=BOOT_A)
        state.refresh_from_db()
        self.assertEqual(state.reboot_attempts, 1)
        self.assertEqual(state.failures, 3)
        self.assertEqual(sum(event["detail"] == recovery.DUAL_TIMEOUT_CHECK for event in state.timeline), 3)
        self.assertEqual(self.client.status.call_count, 3)
        self.assertGreater(state.next_check_at, timezone.now() + timedelta(seconds=110))
        self.assertEqual(DeviceRecoveryReport.objects.count(), 0)
        recovery.tick(self.config, client_factory=self.factory)
        self.client.reboot.assert_called_once()

    def test_repeated_failure_restarts_every_five_minutes_then_reports_success(self):
        self.enable()
        self.fail_first()
        self.due()
        self.due()
        self.due()
        self.assertEqual(self.client.reboot.call_count, 1)
        self.assertIn("post-reboot check failed", DeviceRecoveryReport.objects.get().body)
        self.due()
        self.assertEqual(self.client.reboot.call_count, 2)
        self.client.status.side_effect = None
        self.client.status.return_value = {"healthy": True, "boot_id": BOOT_B}
        self.due()
        state = DeviceRecovery.objects.get()
        self.assertEqual(state.state, "idle")
        reports = list(DeviceRecoveryReport.objects.order_by("id"))
        self.assertEqual(len(reports), 2)
        for report in reports:
            for marker in ("SSH", "AT+CMGF?", "/sbin/reboot", "Reboot attempt 1", "Scheduled status check"):
                self.assertIn(marker, report.body)
        self.assertIn("Reboot confirmed", reports[-1].body)
        self.assertIn("Status restored", reports[-1].body)
        self.assertIn("Reboot attempts: 2", reports[-1].body)
        self.assertIn("Scheduled status check", reports[-1].body)

    def test_second_check_success_reports_without_restart(self):
        self.enable()
        self.fail_first()
        self.client.status.side_effect = None
        self.client.status.return_value = {"healthy": True, "boot_id": BOOT_A}
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().state, "idle")
        self.assertIn("Reboot attempts: 0", DeviceRecoveryReport.objects.get().body)

    def test_manual_empty_and_connection_errors_do_not_start_recovery(self):
        self.enable()
        for error in (PermissionError(), ValueError(), RuntimeError()):
            recovery.observe_status(self.config, healthy=False, error=error)
        recovery.observe_status(self.config, healthy=True)
        recovery.observe_status(self.config, healthy=False, error=ModemResponseFailure(), automatic=False)
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.client.phone_numbers.return_value = []
        self.client.device_model.return_value = "U-LTE-Pro-EU"
        refresh_phone(self.factory, self.config)
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.assertEqual(DeviceInfo.objects.get().numbers, [])

    def test_reopening_inbox_does_not_postpone_hourly_check_or_reset_incident(self):
        self.enable()
        self.client.device_model.return_value = "U-LTE-Pro-EU"
        self.client.phone_numbers.return_value = []
        refresh_phone(self.factory, self.config)
        DeviceInfo.objects.update(scheduled_at=timezone.now() - timedelta(hours=2))
        self.client.phone_numbers.side_effect = ModemResponseFailure()
        request_phone_refresh()
        refresh_phone(self.factory, self.config)
        self.assertFalse(recovery.active_for(self.config))
        with audit.operation("test.hourly", request_id="4" * 32):
            refresh_phone(self.factory, self.config)
        state = DeviceRecovery.objects.get()
        self.assertEqual(state.incident_id.hex, "4" * 32)
        self.enable()
        self.assertEqual(DeviceRecovery.objects.get().incident_id, state.incident_id)
        self.assertFalse(DeviceRecoveryReport.objects.exists())

    def test_scheduled_timeout_starts_recovery_but_manual_timeout_does_not(self):
        self.enable()
        self.client.phone_numbers.side_effect = ModemResponseFailure()
        self.client.device_model.return_value = "U-LTE-Pro-EU"
        refresh_phone(self.factory, self.config)
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        attempts = self.client.phone_numbers.call_count
        refresh_phone(self.factory, self.config)
        self.assertEqual(self.client.phone_numbers.call_count, attempts)
        request_phone_refresh()
        refresh_phone(self.factory, self.config)
        self.assertEqual(self.client.phone_numbers.call_count, attempts + 1)
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)

    def test_disable_and_connection_change_cancel_delayed_restart(self):
        self.enable()
        self.fail_first()
        recovery.configure(self.config, enabled=False, recipient="owner@example.invalid")
        self.due()
        self.factory.assert_not_called()
        self.assertFalse(DeviceRecovery.objects.get().enabled)
        self.assertEqual(DeviceRecoveryReport.objects.count(), 1)
        self.enable()
        self.fail_first()
        seed_connection("changed.example.invalid")
        self.due()
        self.factory.assert_not_called()
        self.assertFalse(DeviceRecovery.objects.get().enabled)
        self.assertIn("connection changed", DeviceRecoveryReport.objects.last().body)

    def test_crash_after_intent_waits_then_checks_before_restarting(self):
        self.enable()
        self.fail_first()
        DeviceRecovery.objects.update(state="booting", failures=3, boot_id=BOOT_A,
                                      reboot_attempts=1, last_reboot_at=timezone.now(),
                                      next_check_at=timezone.now() + timedelta(minutes=5))
        recovery.tick(self.config, client_factory=self.factory)
        self.factory.assert_not_called()
        self.client.status.side_effect = None
        self.client.status.return_value = {"healthy": True, "boot_id": BOOT_B}
        self.due()
        self.client.reboot.assert_not_called()
        self.assertIn("Reboot confirmed", DeviceRecoveryReport.objects.get().body)

    def test_unconfirmed_reboot_keeps_grace_and_reports_attempt(self):
        self.enable()
        self.fail_first()
        self.due()
        self.client.reboot.side_effect = TimeoutError("private output")
        self.due()
        self.assertEqual(DeviceRecovery.objects.get().reboot_attempts, 1)
        self.assertFalse(DeviceRecoveryReport.objects.exists())
        recovery.tick(self.config, client_factory=self.factory)
        self.client.reboot.assert_called_once()
        self.due()
        report = DeviceRecoveryReport.objects.get()
        self.assertIn("result was lost", report.body)
        self.assertNotIn("private output", report.body)
        recovery.tick(self.config, client_factory=self.factory)
        self.client.reboot.assert_called_once()

    def test_transport_failure_cannot_trigger_restart(self):
        self.enable()
        self.fail_first()
        self.client.status.side_effect = PermissionError("private")
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().state, "idle")
        self.assertIn("not a modem response failure", DeviceRecoveryReport.objects.get().body)

    def test_missing_boot_id_prevents_restart(self):
        self.enable()
        self.fail_first()
        self.client.status.side_effect = ModemDualResponseFailure()
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertIn("boot ID could not be verified", DeviceRecoveryReport.objects.get().body)

    def test_generic_initial_timeout_does_not_count_as_dual_failure(self):
        self.enable()
        recovery.observe_status(self.config, healthy=False, error=ModemResponseFailure())
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().failures, 2)
        self.due()
        self.client.reboot.assert_called_once_with(expected_boot_id=BOOT_A)

    def test_nondual_timeouts_clear_previous_failure_count(self):
        self.enable()
        self.fail_first()
        self.due()
        self.client.status.side_effect = TimeoutError()
        self.due()
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.due()
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.client.status.side_effect = ModemDualResponseFailure(boot_id=BOOT_A)
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.due()
        self.client.reboot.assert_called_once()

    def test_legacy_at_only_failure_count_requires_three_new_dual_checks(self):
        self.enable()
        self.fail_first()
        DeviceRecovery.objects.update(failures=7, timeline=[{"at": timezone.now().isoformat(),
                                                          "detail": "Legacy AT-only failure."}])
        self.due()
        self.assertEqual(DeviceRecovery.objects.get().failures, 1)
        self.due()
        self.client.reboot.assert_not_called()
        self.due()
        self.client.reboot.assert_called_once()

    def test_fresh_response_prevents_restart_after_three_dual_failures(self):
        self.enable()
        self.fail_first()
        self.client.status.side_effect = [
            ModemDualResponseFailure(boot_id=BOOT_A),
            ModemDualResponseFailure(boot_id=BOOT_A),
            {"healthy": True, "boot_id": BOOT_A},
        ]
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().state, "idle")
        self.assertIn("Restart cancelled", DeviceRecoveryReport.objects.get().body)

    def test_fresh_rejection_or_transport_error_prevents_restart(self):
        self.enable()
        for error in (Rejected(1), PermissionError(), TimeoutError(),
                      ModemResponseFailure(boot_id=BOOT_A),
                      ModemDualResponseFailure(boot_id=BOOT_B), ModemDualResponseFailure()):
            with self.subTest(error=type(error).__name__, boot_id=getattr(error, "boot_id", "")):
                self.fail_first()
                self.client.status.side_effect = [
                    ModemDualResponseFailure(boot_id=BOOT_A),
                    ModemDualResponseFailure(boot_id=BOOT_A), error,
                ]
                self.due()
                self.due()
                self.client.reboot.assert_not_called()
                state = DeviceRecovery.objects.get()
                self.assertEqual(state.failures, 0)
                recovery.disable()
                self.enable()

    def test_disable_during_fresh_probe_prevents_restart(self):
        self.enable()
        self.fail_first()
        count = 0

        def probe():
            nonlocal count
            count += 1
            if count == 3:
                recovery.disable()
            raise ModemDualResponseFailure(boot_id=BOOT_A)

        self.client.status.side_effect = probe
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertFalse(DeviceRecovery.objects.get().enabled)

    def test_fresh_ssh_connection_failure_discards_previous_failure_count(self):
        self.enable()
        self.fail_first()
        self.due()
        self.factory.side_effect = [self.client, TimeoutError()]
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)
        self.factory.side_effect = None
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.due()
        self.client.reboot.assert_called_once()

    def test_configuration_requires_valid_recipient_and_smtp(self):
        with self.assertRaises(ValueError):
            recovery.configure(self.config, enabled=True, recipient="invalid")
        with patch("inbox.recovery.smtp_config", return_value=None), self.assertRaises(ValueError):
            self.enable()
        self.assertFalse(DeviceRecovery.objects.exists())

    def test_smtp_failure_is_durable_and_retry_uses_stable_message_id(self):
        DeviceRecoveryReport.objects.create(
            incident_id=uuid.uuid4(), recipient="owner@example.invalid", body="Synthetic recovery report"
        )
        with patch("inbox.recovery.EmailBackend") as backend, patch("inbox.recovery.EmailMessage") as email:
            backend.return_value.__enter__.return_value = MagicMock()
            email.return_value.send.side_effect = TimeoutError("private SMTP detail")
            recovery.deliver_reports()
            report = DeviceRecoveryReport.objects.get()
            self.assertIsNone(report.sent_at)
            self.assertEqual(report.attempts, 1)
            self.assertGreater(report.next_attempt_at, timezone.now())
            first_id = email.call_args.kwargs["headers"]["Message-ID"]
            recovery.deliver_reports()
            self.assertEqual(email.return_value.send.call_count, 1)
            DeviceRecoveryReport.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))
            email.return_value.send.side_effect = None
            email.return_value.send.return_value = 1
            recovery.deliver_reports()
            self.assertEqual(email.call_args.kwargs["headers"]["Message-ID"], first_id)
        report.refresh_from_db()
        self.assertIsNotNone(report.sent_at)
        self.assertEqual(report.attempts, 2)
        self.assertEqual(report.last_error, "")
        records = [event for stream in ("requests", "error") for event in audit.read_entries(stream)["entries"]
                   if event["action"] in ("device_recovery_report", "smtp.device_recovery_report")]
        self.assertGreaterEqual(len(records), 6)
        self.assertEqual({event["request_id"] for event in records}, {report.incident_id.hex})

    def test_manual_success_stops_active_recovery_without_restart(self):
        self.enable()
        self.fail_first()
        self.client.phone_numbers.return_value = []
        self.client.device_model.return_value = "U-LTE-Pro-EU"
        request_phone_refresh()
        refresh_phone(self.factory, self.config)
        self.due()
        self.client.reboot.assert_not_called()
        self.assertEqual(DeviceRecovery.objects.get().state, "idle")
        self.assertIn("Status restored", DeviceRecoveryReport.objects.get().body)

    def test_disable_during_probe_prevents_later_restart(self):
        self.enable()
        self.fail_first()
        self.due()

        def disable_during_probe():
            recovery.disable()
            raise ModemDualResponseFailure(boot_id=BOOT_A)

        self.client.status.side_effect = disable_during_probe
        self.due()
        self.client.reboot.assert_not_called()
        self.assertFalse(DeviceRecovery.objects.get().enabled)
        self.assertEqual(recovery.get_recipient(self.config), "owner@example.invalid")

    def test_no_ssh_response_is_reported_without_unverified_restart(self):
        self.enable()
        recovery.observe_status(self.config, healthy=False, error=TimeoutError())
        self.client.status.side_effect = TimeoutError()
        self.due()
        self.due()
        self.client.reboot.assert_not_called()
        self.assertIn("Restart not attempted", DeviceRecoveryReport.objects.last().body)
        self.assertEqual(DeviceRecovery.objects.get().failures, 0)

    def test_timeline_is_bounded_and_sent_reports_expire_without_losing_pending_mail(self):
        self.enable()
        state = DeviceRecovery.objects.get()
        for number in range(500):
            recovery._entry(state, f"Synthetic event {number}")
        self.assertLessEqual(len(state.timeline), 200)
        self.assertEqual(state.timeline[0]["detail"], "Synthetic event 0")
        self.assertIn("omitted", state.timeline[3]["detail"])
        self.assertEqual(state.timeline[-1]["detail"], "Synthetic event 499")
        sent = DeviceRecoveryReport.objects.create(
            incident_id=uuid.uuid4(), recipient="owner@example.invalid", body="Sent report",
            sent_at=timezone.now() - timedelta(days=8),
        )
        pending = DeviceRecoveryReport.objects.create(
            incident_id=uuid.uuid4(), recipient="owner@example.invalid", body="Pending report",
            created_at=timezone.now() - timedelta(days=8),
            next_attempt_at=timezone.now() + timedelta(days=1),
        )
        recovery.deliver_reports()
        self.assertFalse(DeviceRecoveryReport.objects.filter(pk=sent.pk).exists())
        self.assertTrue(DeviceRecoveryReport.objects.filter(pk=pending.pk).exists())


class RecoveryTransportTests(TestCase):
    def make_client(self):
        client = DeviceRecoveryClient(
            host="device.example.invalid", port=22, username="sms", key_filename="/synthetic/key",
            known_hosts="/synthetic/known_hosts",
        )
        client._ssh = MagicMock()
        client._probe_qmi = MagicMock(side_effect=ResponseTimeout())
        return client

    def test_reboot_checks_model_and_boot_id_in_single_command(self):
        client = self.make_client()
        with patch("modem.recovery.read_command", return_value=b"") as read:
            self.assertTrue(client.reboot(expected_boot_id=BOOT_A))
        command = read.call_args.args[1]
        self.assertIn("/etc/board.info", command)
        self.assertIn("U-LTE-Pro-EU", command)
        self.assertIn("/proc/sys/kernel/random/boot_id", command)
        self.assertIn(BOOT_A, command)
        self.assertTrue(command.endswith("&& /sbin/reboot"))
        self.assertNotIn("\n", command)

    def test_reboot_rejects_shell_input_in_boot_id(self):
        with self.assertRaises(ValueError), patch("modem.recovery.read_command") as read:
            self.make_client().reboot(expected_boot_id="$(bad)")
        read.assert_not_called()

    def test_unsupported_model_cannot_probe_or_restart(self):
        client = self.make_client()
        with patch.object(client, "device_model", return_value="Other-Model"), \
                patch("modem.recovery.read_command") as read, self.assertRaises(ValueError):
            client.status()
        read.assert_not_called()

    def test_at_timeout_preserves_verified_boot_id(self):
        client = self.make_client()
        with patch.object(client, "boot_identity", return_value=BOOT_A), \
                patch.object(client, "_read_line", return_value="__UNIFI_SMS_READY__"), \
                patch.object(client, "_request", side_effect=ModemResponseFailure()), \
                self.assertRaises(ModemDualResponseFailure) as result:
            client.status()
        self.assertEqual(result.exception.boot_id, BOOT_A)

    def test_valid_status_requires_a_real_at_response(self):
        client = self.make_client()
        with patch.object(client, "boot_identity", return_value=BOOT_A), \
                patch.object(client, "_read_line", return_value="__UNIFI_SMS_READY__"), \
                patch.object(client, "_request", return_value=["+CMGF: 0"]) as request:
            self.assertEqual(client.status(), {"healthy": True, "boot_id": BOOT_A})
        request.assert_called_once_with("+CMGF?")

    def test_qmi_success_does_not_open_at_port(self):
        client = self.make_client()
        client._probe_qmi.side_effect = None
        with patch.object(client, "boot_identity", return_value=BOOT_A), \
                patch.object(client, "_open_port") as open_port:
            self.assertEqual(client.status(), {"healthy": True, "boot_id": BOOT_A})
        open_port.assert_not_called()

    def test_qmi_error_and_valid_at_response_prevent_restart(self):
        for error in (ResponseTimeout(), Rejected(1), ProtocolError(), TimeoutError(), PermissionError()):
            with self.subTest(error=type(error).__name__):
                client = self.make_client()
                client._probe_qmi.side_effect = error
                with patch.object(client, "boot_identity", return_value=BOOT_A), \
                        patch.object(client, "_open_port"), \
                        patch.object(client, "_request", return_value=["+CMGF: 1"]):
                    self.assertEqual(client.status(), {"healthy": True, "boot_id": BOOT_A})

    def test_only_confirmed_qmi_status_timeout_qualifies_as_dual_timeout(self):
        for error in (Rejected(1), ProtocolError(), TimeoutError(), PermissionError()):
            with self.subTest(error=type(error).__name__):
                client = self.make_client()
                client._probe_qmi.side_effect = error
                with patch.object(client, "boot_identity", return_value=BOOT_A), \
                        patch.object(client, "_open_port"), \
                        patch.object(client, "_request", side_effect=ModemResponseFailure()), \
                        self.assertRaises(type(error)) as result:
                    client.status()
                self.assertNotIsInstance(result.exception, ModemDualResponseFailure)

    def test_at_setup_failure_cannot_count_as_dual_timeout(self):
        client = self.make_client()
        with patch.object(client, "boot_identity", return_value=BOOT_A), \
                patch.object(client, "_open_port", side_effect=TimeoutError()), \
                patch.object(client, "_request") as request, self.assertRaises(TimeoutError) as result:
            client.status()
        request.assert_not_called()
        self.assertNotIsInstance(result.exception, ModemDualResponseFailure)

    def test_partial_or_rejected_at_response_cannot_count_as_dual_timeout(self):
        partial = ModemResponseFailure()
        partial.unanswered = False
        for error in (partial, ATRejected("ERROR"), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                client = self.make_client()
                with patch.object(client, "boot_identity", return_value=BOOT_A), \
                        patch.object(client, "_open_port"), \
                        patch.object(client, "_request", side_effect=error), \
                        self.assertRaises(Exception) as result:
                    client.status()
                self.assertNotIsInstance(result.exception, ModemDualResponseFailure)

    def test_malformed_at_response_does_not_confirm_recovery(self):
        client = self.make_client()
        with patch.object(client, "boot_identity", return_value=BOOT_A), \
                patch.object(client, "_read_line", return_value="__UNIFI_SMS_READY__"), \
                patch.object(client, "_request", return_value=[]), self.assertRaises(RuntimeError):
            client.status()
