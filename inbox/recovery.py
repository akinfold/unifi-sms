"""Persist recovery decisions before issuing a device restart."""

import hashlib
import uuid
from contextlib import ExitStack
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from modem.audit import digest, smtp_fields, trace
from modem.client import RESPONSE_TIMEOUT, ModemDualResponseFailure

from . import audit
from .balance_alerts import smtp_config
from .connection import get_connection
from .models import DeviceRecovery, DeviceRecoveryReport
from .trust import trust_lock

RECHECK_INTERVAL = timedelta(minutes=5)
DUAL_TIMEOUT_CHECK = "Status check: both QMI and AT did not respond before their timeouts."


def identity(config):
    from .outbound import connection_id

    raw = f"{connection_id()}:{config.host}:{config.port}:{config.username}:{config.auth_method}:{config.key_file}"
    return hashlib.sha256(raw.encode()).hexdigest()


def enabled_for(config):
    return DeviceRecovery.objects.filter(pk=1, enabled=True, connection_id=identity(config)).exists()


def get_recipient(config):
    return DeviceRecovery.objects.filter(pk=1, connection_id=identity(config)).values_list(
        "recipient", flat=True
    ).first() or ""


def configure(config, *, enabled, recipient):
    recipient = recipient.strip()
    if enabled:
        if not config.configured:
            raise ValueError("Configure and trust the device first.")
        try:
            validate_email(recipient)
        except ValidationError:
            raise ValueError("Enter a valid recovery report email address.") from None
        if smtp_config(recipient) is None:
            raise ValueError("Configure SMTP before enabling automatic recovery.")
    with trust_lock(), transaction.atomic():
        current = get_connection(_locked=True)
        if identity(current) != identity(config):
            raise ValueError("The device connection changed. Reload the page and try again.")
        state, _ = DeviceRecovery.objects.get_or_create(pk=1)
        if state.enabled == enabled and state.connection_id == identity(config) and state.recipient == recipient:
            return
        if state.incident_id:
            _entry(state, "Recovery stopped because its settings changed.")
            _report(state, "Recovery stopped by a settings change.")
        state.enabled = bool(enabled)
        state.connection_id = identity(config)
        state.recipient = recipient
        state.revision = uuid.uuid4()
        _reset(state)
        state.save()
    audit.event("access", "recovery_configured", enabled=bool(enabled))


def disable():
    """Disable recovery even when the saved device configuration cannot be read."""
    with trust_lock(), transaction.atomic():
        state = DeviceRecovery.objects.filter(pk=1).first()
        if state is not None:
            if state.incident_id:
                _entry(state, "Recovery disabled by the administrator.")
                _report(state, "Recovery stopped by the administrator.")
            _reset(state)
            state.enabled = False
            state.revision = uuid.uuid4()
            state.save()
    audit.event("access", "recovery_configured", enabled=False)


def active_for(config):
    return DeviceRecovery.objects.filter(
        pk=1, enabled=True, connection_id=identity(config)
    ).exclude(state="idle").exists()


def _entry(state, detail, now=None):
    entries = [*state.timeline, {"at": (now or timezone.now()).isoformat(), "detail": detail}]
    if len(entries) > 200:
        previous = entries[3]
        omitted = previous.get("omitted", 1) + 1
        tail = entries[-196:]
        entries = [*entries[:3], {
            "at": previous["at"], "detail": f"{omitted} earlier timeline events omitted.",
            "omitted": omitted,
        }, *tail]
    state.timeline = entries


def _report(state, result):
    if not state.incident_id or not state.recipient:
        return
    body = "\n".join([
        "Device recovery report",
        "Status probes: QMI operating mode, then AT+CMGF? over pinned SSH if QMI fails.",
        "Restart requires three consecutive QMI and AT timeouts and a fresh dual-timeout check.",
        "Restart method: /sbin/reboot over SSH. A changed boot ID confirms a restart.",
        f"Incident: {state.incident_id}",
        f"Started (UTC): {state.started_at.isoformat()}",
        f"Report time (UTC): {timezone.now().isoformat()}",
        f"Reboot attempts: {state.reboot_attempts}",
        f"Result: {result}",
        "", "Check and restart timeline (UTC):",
        *(f"{item['at']}  {item['detail']}" for item in state.timeline),
    ])
    DeviceRecoveryReport.objects.create(
        incident_id=state.incident_id, recipient=state.recipient, body=body
    )


def _reset(state):
    state.state = "idle"
    state.failures = 0
    state.next_check_at = None
    state.incident_id = None
    state.started_at = None
    state.boot_id = ""
    state.last_reboot_at = None
    state.reboot_attempts = 0
    state.timeline = []


def _start(state, now):
    if state.incident_id is None:
        state.incident_id = uuid.UUID(hex=audit.current_id()) if audit.current_id() else uuid.uuid4()
        state.started_at = now
        state.timeline = []


def _response_failure(error):
    from paramiko.ssh_exception import NoValidConnectionsError

    # A transport failure can start checks but cannot count toward a restart.
    return isinstance(error, (TimeoutError, ConnectionError, NoValidConnectionsError))


def observe_status(config, *, healthy, error=None, automatic=True, timeout=RESPONSE_TIMEOUT):
    if healthy and active_for(config):
        with trust_lock(), transaction.atomic():
            state = DeviceRecovery.objects.filter(
                pk=1, enabled=True, connection_id=identity(config)
            ).first()
            if state and state.state != "idle":
                if state.boot_id:
                    _entry(state, "Reboot unconfirmed: a manual check recovered status before boot ID verification.")
                _entry(state, "Status check: the modem responded.")
                _complete(state, queue_refresh=False)
        return
    if not automatic:
        return
    with transaction.atomic():
        state = DeviceRecovery.objects.filter(
            pk=1, enabled=True, connection_id=identity(config), state="idle"
        ).first()
        if state is None:
            return
        if healthy or not _response_failure(error):
            return
        now = timezone.now()
        _start(state, now)
        state.failures = int(isinstance(error, ModemDualResponseFailure))
        state.state = "retrying"
        state.next_check_at = now + timedelta(seconds=timeout)
        _entry(state, "Scheduled status check: checking QMI and AT before any restart.", now)
        if state.failures:
            _entry(state, DUAL_TIMEOUT_CHECK, now)
        state.save()
        audit.event("error", "recovery_check", outcome="no_response", attempt=state.failures,
                    recovery_id=str(state.incident_id))


def _stopped(state, detail):
    _entry(state, detail)
    _report(state, detail)
    _reset(state)
    state.save()


def _check(state, config, client_factory):
    now = timezone.now()
    error = None
    try:
        with client_factory(**config.client_kwargs) as client:
            result = client.status()
        healthy = bool(result["healthy"])
        boot_id = result["boot_id"]
    except Exception as caught:
        error = caught
        healthy = False
        boot_id = getattr(caught, "boot_id", "")
    with trust_lock(), transaction.atomic():
        latest = DeviceRecovery.objects.filter(pk=state.pk, enabled=True, revision=state.revision).first()
        try:
            current = get_connection(_locked=True)
        except ValueError:
            return
        if latest is None or latest.incident_id != state.incident_id or latest.connection_id != identity(current):
            return
        restart_boot = _finish_check(latest, healthy, boot_id, error, now)
    if restart_boot:
        _restart(latest, current, client_factory, restart_boot)


def _complete(state, *, queue_refresh=True):
    with transaction.atomic():
        _report(state, "Status restored; the modem responded over QMI or AT.")
        audit.event("access", "recovery_restored", recovery_id=str(state.incident_id),
                    reboot_attempts=state.reboot_attempts)
        _reset(state)
        state.save()
        if queue_refresh:
            from .device import device_source
            from .models import DeviceInfo

            DeviceInfo.objects.filter(pk=device_source(get_connection(_locked=True))).update(
                requested_at=timezone.now(), request_id=audit.current_id() or ""
            )


def _finish_check(state, healthy, boot_id, error, now):
    if state.boot_id and not boot_id:
        _entry(state, "Reboot not confirmed: the device boot ID is unavailable.")
    if state.boot_id and boot_id:
        _entry(state, "Reboot confirmed: the device boot ID changed." if boot_id != state.boot_id else
               "Reboot not confirmed: the device boot ID is unchanged.")
    if error is not None:
        audit.event("error", "recovery.probe_failed", exception=error)
    if healthy:
        _entry(state, "Status check: the modem responded.")
        _complete(state)
        return
    if not isinstance(error, ModemDualResponseFailure):
        state.failures = 0
        _entry(state, "Status check blocked: both QMI and AT timeouts were not confirmed.")
        if _response_failure(error) or state.reboot_attempts or state.state == "waiting":
            _report(state, "Restart not attempted: both QMI and AT timeouts are required. The next check is in five minutes.")
            state.next_check_at = max(now, state.last_reboot_at + RECHECK_INTERVAL) if (
                state.state == "booting" and state.last_reboot_at
            ) else now + RECHECK_INTERVAL
            state.state = "waiting"
        else:
            _report(state, "Recovery cancelled: this is not a modem response failure.")
            _reset(state)
        state.save()
        audit.event("error", "recovery_check", outcome="blocked")
        return
    # Counts saved by earlier versions contain AT-only checks and cannot authorize a reboot.
    if not any(item.get("detail") == DUAL_TIMEOUT_CHECK for item in state.timeline):
        state.failures = 0
    _entry(state, DUAL_TIMEOUT_CHECK)
    if state.state == "booting":
        _report(state, "The post-reboot check failed; status has not recovered.")
        state.state = "waiting"
        state.next_check_at = max(now, state.last_reboot_at + RECHECK_INTERVAL)
        state.save()
        return
    state.failures += 1
    audit.event("error", "recovery_check", outcome="no_response", attempt=state.failures,
                recovery_id=str(state.incident_id))
    if state.failures < 3:
        state.next_check_at = timezone.now() + timedelta(seconds=RESPONSE_TIMEOUT)
        state.save()
        return
    if not boot_id:
        _entry(state, "Restart blocked: the device boot ID could not be verified.")
        _report(state, "Restart not attempted; the next check is in five minutes.")
        state.state = "waiting"
        state.next_check_at = timezone.now() + RECHECK_INTERVAL
        state.save()
        return
    # Reconnect outside the transaction, then check both interfaces again before reboot.
    state.save()
    return boot_id


def _restart(state, config, client_factory, boot_id):
    with ExitStack() as stack:
        try:
            client = stack.enter_context(client_factory(**config.client_kwargs))
        except Exception:
            with trust_lock(), transaction.atomic():
                current = _current_state(state, config)
                if current is None:
                    return
                _entry(current, "Reboot SSH connection failed; the reboot command was not issued.")
                _report(current, "Reboot not attempted; the next check is in five minutes.")
                current.failures = 0
                current.state = "waiting"
                current.next_check_at = timezone.now() + RECHECK_INTERVAL
                current.save()
            audit.event("error", "recovery_reboot", outcome="connection_failed")
            return
        with trust_lock():
            if _current_state(state, config) is None:
                return
        restart_ready = False
        try:
            result = client.status()
        except ModemDualResponseFailure as caught:
            restart_ready = caught.boot_id == boot_id
            error = ValueError("The device boot ID changed before the restart.")
            healthy, observed_boot = False, ""
        except Exception as caught:
            error, healthy, observed_boot = caught, False, getattr(caught, "boot_id", "")
        else:
            error, healthy, observed_boot = None, bool(result["healthy"]), result["boot_id"]
        with trust_lock():
            # Recheck the opt-in and connection after the fresh network probe.
            current = _current_state(state, config)
            if current is None:
                return
            if restart_ready:
                _entry(current, "Fresh restart check: both QMI and AT timed out on the same boot.")
                _command_restart(current, client, boot_id)
            else:
                _entry(current, "Restart cancelled by the fresh QMI and AT check.")
                _finish_check(current, healthy, observed_boot, error, timezone.now())


def _current_state(state, config):
    latest = DeviceRecovery.objects.filter(pk=state.pk, enabled=True, revision=state.revision).first()
    try:
        current = get_connection(_locked=True)
    except ValueError:
        return
    if (latest and latest.incident_id == state.incident_id and latest.state in ("retrying", "waiting")
            and current.configured and latest.connection_id == identity(current) == identity(config)):
        return latest


def _command_restart(state, client, boot_id):
    # Persist the intent and grace period before SSH. A crash cannot replay it immediately.
    state.boot_id = boot_id
    state.reboot_attempts += 1
    state.state = "booting"
    state.last_reboot_at = timezone.now()
    state.next_check_at = state.last_reboot_at + timedelta(minutes=2)
    _entry(state, f"Reboot attempt {state.reboot_attempts}: intent saved before the command.")
    state.save()
    audit.event("access", "recovery_reboot", outcome="attempted", attempt=state.reboot_attempts,
                recovery_id=str(state.incident_id))
    try:
        result = client.reboot(expected_boot_id=boot_id)
        _entry(state, "Reboot command accepted; awaiting a changed boot ID." if result else
               "Reboot command result is unconfirmed; awaiting a changed boot ID.")
    except Exception:
        audit.event("error", "recovery_reboot", outcome="unconfirmed",
                    recovery_id=str(state.incident_id))
        _entry(state, "Reboot command failed or its result was lost; awaiting a changed boot ID.")
    state.save()


def _tick(config=None, *, client_factory=None):
    """Run one due action while the caller holds the importer lock."""
    if client_factory is None:
        from modem.recovery import DeviceRecoveryClient

        client_factory = DeviceRecoveryClient
    with trust_lock(), transaction.atomic():
        try:
            current = get_connection(_locked=True)
        except ValueError:
            state = DeviceRecovery.objects.filter(pk=1, enabled=True).first()
            if state:
                if state.incident_id:
                    _stopped(state, "Recovery cancelled: device connection settings are invalid.")
                state.enabled = False
                state.save(update_fields=["enabled"])
            return
        state = DeviceRecovery.objects.filter(pk=1, enabled=True).first()
        if state is None:
            return
        if not current.configured or state.connection_id != identity(current):
            if state.incident_id:
                _stopped(state, "Recovery cancelled: the device connection changed.")
            state.enabled = False
            state.save(update_fields=["enabled"])
            return
        if config is not None and identity(config) != identity(current):
            return
        if state.state == "idle" or state.next_check_at is None or state.next_check_at > timezone.now():
            return
    _check(state, current, client_factory)


def tick(config=None, *, client_factory=None):
    state = DeviceRecovery.objects.filter(pk=1, enabled=True).first()
    if state is None:
        return
    if state.state == "idle":
        # Revoke the opt-in when an administrator replaces the trusted connection.
        if config is None:
            try:
                config = get_connection()
            except ValueError:
                pass
        if config is not None and config.configured and identity(config) == state.connection_id:
            return
    elif state.next_check_at and state.next_check_at > timezone.now():
        return
    with audit.operation("device.recovery_tick", request_id=state.incident_id.hex if state.incident_id else None):
        return _tick(config, client_factory=client_factory)


def reports_due():
    return DeviceRecoveryReport.objects.filter(
        sent_at__isnull=True, next_attempt_at__lte=timezone.now()
    ).exists()


def purge_reports():
    DeviceRecoveryReport.objects.filter(sent_at__lt=timezone.now() - timedelta(days=7)).delete()


def deliver_reports(*, stop=None):
    """Retry durable reports with a stable Message-ID after an SMTP interruption."""
    from .forwarding import forwarding_lock

    with forwarding_lock() as acquired:
        if not acquired:
            return
        purge_reports()
        reports = list(DeviceRecoveryReport.objects.filter(
            sent_at__isnull=True, next_attempt_at__lte=timezone.now()
        ).order_by("id")[:10])
        for report in reports:
            if stop is not None and stop.is_set():
                break
            report.attempts += 1
            report.next_attempt_at = timezone.now() + timedelta(
                seconds=min(3600, 60 * 2 ** min(report.attempts - 1, 6))
            )
            report.save(update_fields=["attempts", "next_attempt_at"])
            with audit.operation("email.recovery_report", request_id=report.incident_id.hex):
                try:
                    _send_report(report)
                except Exception as exc:
                    report.last_error = "SMTP delivery failed. A retry is scheduled."
                    report.save(update_fields=["last_error"])
                    audit.event("error", "device_recovery_report", outcome="failed", report_id=report.pk,
                                exception=exc)
                    continue
                report.sent_at = timezone.now()
                report.last_error = ""
                report.save(update_fields=["sent_at", "last_error"])
                audit.event("requests", "device_recovery_report", outcome="accepted", report_id=report.pk)


def _send_report(report):
    config = smtp_config(report.recipient)
    if config is None:
        raise ValueError("SMTP unavailable")
    with trace("smtp.device_recovery_report", body_id=digest(report.body), **smtp_fields(
        config, purpose="device_recovery", recipients=report.recipient
    )), EmailBackend(
        host=config["host"], port=config["port"], username=config["username"],
        password=config["password"], use_tls=config["security"] == "starttls",
        use_ssl=config["security"] == "tls", timeout=10, fail_silently=False,
    ) as connection:
        count = EmailMessage(
            subject="UniFi SMS: device recovery report", body=report.body,
            from_email=config["from_email"], to=[report.recipient], connection=connection,
            headers={"Message-ID": f"<{report.token}@unifi-sms.local>"},
        ).send()
        if count != 1:
            raise ValueError("SMTP did not accept the report")
