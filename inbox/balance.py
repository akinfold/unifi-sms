import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from modem.balance import BalanceReplyTimeout
from modem.client import ModemClient
from modem.outbound import OutboundError, OutboundSimChanged, OutboundUnknown

from . import audit
from .balance_alerts import deliver_alerts, smtp_config
from .balance_profiles import (
    carrier_details, network_hint, parse_balance, readable_balance_reply, recognize_amount, test_profile,
    valid_reply_sender, validate_recognition,
)
from .connection import get_connection
from .forwarding import queue_forward
from .models import BalanceMonitor, BalanceRun, OutboundSetup
from .outbound import PHONE, active_profile, connection_id
from .sms_service import ApiError
from .trust import trust_lock
from .webhooks import queue_webhook

METHODS = {"ussd": "USSD", "sms": "SMS", "code": "Code + SMS"}
WORKING = ("detecting", "identifying", "queued", "requesting", "waiting", "activating")
SETUP_OPEN = (*WORKING, "phone", "carrier", "manual_result", "verified", "confirmed")
TESTABLE = ("carrier", "failed", "manual_result", "verified", "confirmed")
OUTBOUND_TESTING = ("queued", "sending", "waiting")
SIM_LOOKUP_SECONDS = 90
WIZARD_TTL = timedelta(minutes=30)
OVERDUE_MARGIN = timedelta(minutes=5)
MAX_REPLY = 4096
SESSION_FAILED = "Could not read the modem or SIM. Check the LTE device connection and try again."
SIM_CHANGED = "The SIM or trusted device changed. Run balance setup for the current SIM."
UNCONFIRMED = "The carrier request may have been submitted. Wait before testing this request again."


def _run(key="setup"):
    return BalanceRun.objects.filter(pk=key).first() or BalanceRun(key=key)


def _monitor():
    return BalanceMonitor.objects.filter(pk=1).first() or BalanceMonitor()


def _profile(run):
    return run.profiles[0] if run.profiles else {}


def _interval(profile, override):
    return override or (6 if profile.get("transport") == "ussd" else 24)


def _amount(value):
    return format(value.normalize(), "f") if value is not None else None


def _date(value):
    return value.isoformat() if value is not None else None


def _expire_lookup(run, now):
    if run.state != "detecting":
        return False
    if run.deadline is None:
        run.deadline = run.updated_at + timedelta(seconds=SIM_LOOKUP_SECONDS)
    if run.deadline > now:
        return False
    run.state, run.deadline = "phone", None
    run.detail = "The phone number lookup timed out. Enter the number for the SIM in your LTE device."
    return True


def summary(monitor=None, identity=None):
    monitor = _monitor() if monitor is None else monitor
    identity = connection_id() if identity is None else identity
    enabled = bool(monitor.enabled and identity and monitor.connection_id == identity)
    profile = monitor.profile
    return {
        "enabled": enabled,
        "amount": _amount(monitor.amount) if enabled else None,
        "currency": profile.get("currency", ""),
        "low": enabled and monitor.low,
        "checking": enabled and bool(monitor.next_check_at and monitor.next_check_at <= timezone.now()),
        "stale": enabled and (
            monitor.state == "error"
            or monitor.checked_at is None
            or timezone.now() > monitor.checked_at + timedelta(
                hours=_interval(profile, monitor.interval_hours)
            ) + OVERDUE_MARGIN
        ),
        "state": monitor.state,
        "detail": SIM_CHANGED if monitor.enabled and not enabled else monitor.detail,
        "checked_at": _date(monitor.checked_at) if enabled else None,
        "next_check_at": _date(monitor.next_check_at) if enabled else None,
        "method": METHODS.get(profile.get("transport"), ""),
        "profile": profile.get("label", ""),
        "interval_hours": _interval(profile, monitor.interval_hours) if profile else None,
        "settings": {
            "interval_hours": monitor.interval_hours,
            "threshold": _amount(monitor.threshold),
            "email": monitor.email,
            "phone": monitor.phone,
        },
        "alerts": monitor.alerts,
    }


def status():
    identity = connection_id()
    monitor = _monitor()
    setup = _run()
    if not identity or setup.connection_id != identity:
        setup = BalanceRun(key="setup")
    now = timezone.now()
    _expire_lookup(setup, now)
    profile = _profile(setup)
    reply = readable_balance_reply(setup.reply, profile) if setup.reply else ""
    carrier, routes = carrier_details(setup.network)
    outbound = active_profile(identity)
    return {
        "summary": summary(monitor, identity),
        "wizard": {
            "state": setup.state,
            "detail": setup.detail,
            "network": setup.network,
            "subscriber_number": setup.subscriber_number,
            "carrier": carrier or setup.carrier_name,
            "routes": routes,
            "can_test": bool(setup.sim and setup.subscriber_number and now - setup.updated_at <= WIZARD_TTL),
            "request": profile,
            "deadline": _date(setup.deadline),
            "timeout_seconds": SIM_LOOKUP_SECONDS if setup.state == "detecting" else profile.get("timeout"),
            "reply": reply,
            "original_reply": setup.reply if reply != setup.reply else "",
            "reply_sender": setup.reply_message.sender if setup.reply_message_id else "",
            "candidate": bool(setup.reply_message_id and not profile.get("sender")),
            "amount": _amount(setup.amount),
            "currency": profile.get("currency", ""),
            "default_interval_hours": _interval(profile, None) if profile else None,
        },
        "dependencies": {
            "smtp": smtp_config(monitor.email or "balance@example.test") is not None,
            "sms": bool(outbound and outbound.sim == (setup.sim or monitor.sim)),
        },
    }


def _form(payload, identity, sim):
    if set(payload) - {"interval_hours", "threshold", "email", "phone"}:
        raise ApiError("The request contains unsupported settings.")
    raw = payload.get("interval_hours")
    interval = None
    if raw not in (None, ""):
        if type(raw) not in (int, str) or not re.fullmatch(r"[0-9]{1,3}", str(raw)):
            raise ApiError("Enter a check interval from 1 to 168 hours.")
        interval = int(raw)
        if not 1 <= interval <= 168:
            raise ApiError("Enter a check interval from 1 to 168 hours.")
    raw = payload.get("threshold")
    threshold = None
    if raw not in (None, ""):
        if not isinstance(raw, (str, int, float)) or not re.fullmatch(
            r"[0-9]{1,12}(?:\.[0-9]{1,4})?", str(raw)
        ):
            raise ApiError("Enter a valid threshold with up to four decimal places.")
        try:
            threshold = _amount(Decimal(str(raw)))
        except InvalidOperation:
            raise ApiError("Enter a valid threshold.") from None
    email, phone = payload.get("email") or "", payload.get("phone") or ""
    if not isinstance(email, str) or not isinstance(phone, str):
        raise ApiError("Enter valid notification recipients.")
    email, phone = email.strip(), phone.strip()
    if (email or phone) and threshold is None:
        raise ApiError("Set a balance threshold to receive alerts.")
    if email:
        try:
            validate_email(email)
        except ValidationError:
            raise ApiError("Enter a valid alert email address.") from None
        if len(email) > 254 or smtp_config(email) is None:
            raise ApiError("Configure an SMTP server in Email forwarding before enabling email alerts.")
    if phone:
        if not PHONE.fullmatch(phone):
            raise ApiError("Enter an international phone number starting with +.")
        profile = active_profile(identity)
        if not profile or profile.sim != sim:
            raise ApiError("Complete Send SMS setup for this SIM before enabling SMS alerts.")
    return {"interval_hours": interval, "threshold": threshold, "email": email, "phone": phone}


def _discard_reply(run):
    if run.reply_message_id:
        message = run.reply_message
        if message and not message.is_balance_reply and _profile(run).get("sender"):
            queue_forward(message)
            queue_webhook(message)
        run.reply_message = None
    run.reply = ""


def _reset(run, state="idle", detail=""):
    _discard_reply(run)
    return BalanceRun(key=run.key, state=state, detail=detail, request_id=audit.current_id())


def _require_active(monitor, identity):
    if not monitor.enabled or monitor.connection_id != identity:
        raise ApiError("Enable monitoring for the current SIM first.", 409)


def _require_available(identity):
    if not identity:
        raise ApiError("Connect a trusted LTE device first.", 409)
    if OutboundSetup.objects.filter(
        pk=1, connection_id=identity, state__in=OUTBOUND_TESTING
    ).exists():
        raise ApiError("Wait for the SMS sending test to finish.", 409)


def _start_setup(setup, profile):
    run = _reset(setup, "queued", "Waiting for the modem to become available.")
    run.connection_id, run.sim, run.network = setup.connection_id, setup.sim, setup.network
    run.carrier_name, run.subscriber_number = setup.carrier_name, setup.subscriber_number
    run.profiles = [profile]
    run.save()


@transaction.atomic
def action(name, payload):
    identity = connection_id()
    setup = _run()
    monitor = _monitor()
    now = timezone.now()
    if setup.connection_id == identity:
        _expire_lookup(setup, now)
    if name == "prepare":
        _require_available(identity)
        if _run("check").state in WORKING:
            raise ApiError("Wait for the current balance check to finish.", 409)
        if setup.connection_id != identity or setup.state not in WORKING:
            setup = _reset(setup, "detecting", "Reading the phone number from the SIM.")
            setup.connection_id = identity
            setup.deadline = now + timedelta(seconds=SIM_LOOKUP_SECONDS)
            setup.save()
    elif name == "cancel":
        _reset(setup).save()
    elif name == "disable":
        monitor.enabled = monitor.low = False
        monitor.revision = uuid.uuid4()
        monitor.state, monitor.detail, monitor.next_check_at, monitor.alerts = "idle", "", None, {}
        monitor.save()
        _reset(setup).save()
        _reset(_run("check")).save()
    elif name in ("settings", "check"):
        _require_active(monitor, identity)
        if name == "check":
            _require_available(identity)
            if setup.state in SETUP_OPEN or _run("check").state in WORKING:
                raise ApiError("Wait for the current balance test or check to finish.", 409)
            if monitor.next_check_at and monitor.next_check_at <= timezone.now():
                return status()
            monitor.next_check_at = timezone.now()
            monitor.request_id = audit.current_id()
            monitor.save(update_fields=["next_check_at", "request_id"])
        else:
            cleaned = _form(payload, identity, monitor.sim)
            for channel, field in (("email", "email"), ("sms", "phone")):
                if cleaned[field] != getattr(monitor, field):
                    monitor.alerts.pop(channel, None)
            previous_interval = monitor.interval_hours
            for field, value in cleaned.items():
                setattr(monitor, field, value)
            if monitor.threshold is None or (
                monitor.amount is not None and monitor.amount > Decimal(monitor.threshold)
            ):
                monitor.low, monitor.alerts = False, {}
            if previous_interval != monitor.interval_hours and monitor.checked_at:
                monitor.next_check_at = monitor.checked_at + timedelta(
                    hours=_interval(monitor.profile, monitor.interval_hours)
                )
            monitor.save()
    else:
        entering_number = name == "phone" and setup.state == "phone"
        if not identity or setup.connection_id != identity or not (setup.sim or entering_number):
            raise ApiError("Start balance setup for the current SIM.", 409)
        if now - setup.updated_at > WIZARD_TTL:
            raise ApiError("This setup expired. Start again to verify the SIM.", 409)
        try:
            if name == "phone" and setup.state == "phone":
                phone = payload.get("subscriber_number")
                if not isinstance(phone, str) or not PHONE.fullmatch(phone.strip()):
                    raise ApiError("Enter the SIM phone number in international format, starting with +.")
                setup.request_id = audit.current_id()
                setup.subscriber_number = phone.strip()
                setup.state, setup.detail = "identifying", "Identifying the SIM’s home carrier."
                setup.save()
            elif not setup.subscriber_number:
                raise ApiError("Enter the SIM phone number before testing a balance request.", 409)
            elif name == "test" and setup.state in TESTABLE:
                _require_available(identity)
                if _run("check").state in WORKING:
                    raise ApiError("Wait for the current balance check to finish.", 409)
                _start_setup(setup, test_profile(payload, setup.network, setup.carrier_name))
            elif name == "recognize" and setup.state in ("manual_result", "verified"):
                profile = {**_profile(setup), **validate_recognition(payload)}
                amount = parse_balance(setup.reply, profile)
                if amount is None:
                    raise ApiError("Could not identify one balance amount. Check the currency and text before it.")
                setup.profiles = [profile]
                _verified(setup, amount, setup.reply, setup.checked_at)
                setup.save()
            elif name == "confirm" and setup.state == "verified" and setup.amount is not None:
                profile = _profile(setup)
                if profile["transport"] != "ussd" and not profile["sender"]:
                    message = setup.reply_message
                    if not message or not valid_reply_sender(message.sender):
                        raise ApiError("Test the request again with the exact sender of the carrier’s SMS.")
                    setup.profiles = [{**profile, "sender": message.sender}]
                    _mark_reply(message)
                setup.state, setup.detail = "confirmed", ""
                setup.save()
            elif name == "review" and setup.state == "confirmed":
                setup.state = "verified"
                setup.save(update_fields=["state", "updated_at"])
            elif name == "enable" and setup.state == "confirmed":
                setup.request_id = audit.current_id()
                setup.settings = _form(payload, identity, setup.sim)
                setup.state, setup.detail = "activating", "Verifying the SIM before enabling monitoring."
                setup.save()
            else:
                raise ApiError("Balance setup moved to another step. Refresh its status.", 409)
        except ValueError as exc:
            raise ApiError(str(exc)) from None
    return status()


def _set_state(run, state, detail):
    run.state, run.detail = state, detail


def _verified(run, amount, reply, checked_at):
    _set_state(run, "verified", "Received a balance amount.")
    run.amount, run.reply, run.checked_at, run.deadline = amount, reply, checked_at, None
    if run.reply_message_id and _profile(run).get("sender"):
        _mark_reply(run.reply_message)


def _mark_reply(message):
    message.is_balance_reply = True
    message.save(update_fields=["is_balance_reply"])


def _store_result(monitor, amount, checked_at, request_id):
    monitor.amount, monitor.checked_at = amount, checked_at
    monitor.state, monitor.detail = "ok", ""
    monitor.next_check_at = checked_at + timedelta(
        hours=_interval(monitor.profile, monitor.interval_hours)
    )
    low = monitor.threshold is not None and amount <= Decimal(monitor.threshold)
    if low and not monitor.low:
        monitor.alert_request_id = request_id
        monitor.alerts = {
            channel: "pending"
            for channel, recipient in (("email", monitor.email), ("sms", monitor.phone))
            if recipient
        }
    elif not low:
        monitor.alerts = {}
    monitor.low = low
    monitor.save()


def _store_failure(monitor, detail):
    monitor.state, monitor.detail = "error", detail
    monitor.next_check_at = timezone.now() + timedelta(
        hours=_interval(monitor.profile, monitor.interval_hours)
    )
    monitor.save(update_fields=["state", "detail", "next_check_at"])


def _fail(run, detail, *, suspend=False):
    audit.event("error", "balance.failed", phase=run.state, reason_id=audit.digest(detail))
    run.state, run.detail, run.deadline = "failed", detail, None
    if suspend and run.key == "setup":
        run.sim = run.subscriber_number = ""

    run.save()
    if run.key == "check":
        monitor = _monitor()
        if monitor.enabled and monitor.revision == run.revision:
            if suspend:
                monitor.enabled, monitor.low, monitor.alerts = False, False, {}
                monitor.state, monitor.detail, monitor.next_check_at = "suspended", detail, None
                monitor.save()
            else:
                _store_failure(monitor, detail)


def _receive(run, reply, checked_at, message=None):
    profile = _profile(run)
    amount, currency = recognize_amount(reply, profile)
    if amount is not None:
        if not profile["currency"]:
            run.profiles = [{**profile, "currency": currency}]
        run.reply_message = message
        _verified(run, amount, reply[:MAX_REPLY], checked_at)
        if run.key == "check":
            _store_result(_monitor(), amount, checked_at, run.request_id)
            run.reply, run.reply_message = "", None
        run.save()
        return True
    if run.key == "setup" and len(reply) <= MAX_REPLY and (message is None or profile["sender"]):
        _set_state(run, "manual_result", "Received a reply. The balance could not be identified automatically.")
        run.reply, run.reply_message = reply[:MAX_REPLY], message
        run.checked_at, run.deadline = checked_at, None
        run.save()
        return True
    if message is None:
        _fail(run, "The response did not contain one recognizable balance amount.")
    return False


def waiting_for_reply(identity=None):
    runs = BalanceRun.objects.filter(state="waiting", deadline__gte=timezone.now())
    if identity is not None:
        runs = runs.filter(connection_id=identity)
    return runs.exists()


def match_reply(identity, sim, message):
    """Associate a complete, fresh SMS only with a matching request on the current SIM."""
    if not identity or not sim or message.saved_parts != message.total_parts:
        return False
    run = BalanceRun.objects.filter(
        connection_id=identity, sim=sim, state="waiting", deadline__gte=timezone.now()
    ).first()
    now = timezone.now()
    if not run or not run.started_at or not (
        run.started_at.replace(microsecond=0) <= message.received_at <= now + timedelta(seconds=30)
    ):
        return False
    sender = _profile(run).get("sender", "")
    if sender:
        return sender.casefold() == message.sender.casefold() and _receive(run, message.text, now, message)
    if run.key == "setup" and valid_reply_sender(message.sender):
        _receive(run, message.text, now, message)
    # Keep forwarding enabled until the administrator confirms a previously unknown sender.
    return False


def _begin_check(monitor, identity, now):
    if not monitor.enabled or not monitor.next_check_at or monitor.next_check_at > now:
        return
    run = BalanceRun(
        request_id=monitor.request_id or uuid.uuid4().hex,
        key="check", revision=monitor.revision, state="queued", connection_id=identity,
        sim=monitor.sim, profiles=[monitor.profile],
    )
    if monitor.request_id:
        monitor.request_id = ""
        monitor.save(update_fields=["request_id"])
    run.save()
    return run


def _activate(run, monitor):
    if (not monitor.enabled or monitor.sim != run.sim
            or monitor.profile.get("currency") != _profile(run)["currency"]):
        monitor.low, monitor.alerts = False, {}
    for channel, field in (("email", "email"), ("sms", "phone")):
        if run.settings[field] != getattr(monitor, field):
            monitor.alerts.pop(channel, None)
    monitor.enabled, monitor.connection_id, monitor.sim = True, run.connection_id, run.sim
    monitor.profile, monitor.revision = _profile(run), uuid.uuid4()
    for field, value in run.settings.items():
        setattr(monitor, field, value)
    _store_result(monitor, run.amount, run.checked_at, run.request_id)
    _reset(run).save()


def _probe(run, config, client_factory):
    original_state = run.state
    request_revision = run.revision
    number, network, carrier_name = run.subscriber_number, "", ""
    activation = original_state == "activating"
    try:
        with client_factory(**config.client_kwargs) as client:
            if original_state == "detecting":
                number = client.balance_subscriber_number()
            has_number = isinstance(number, str) and bool(PHONE.fullmatch(number))
            sim, network = client.balance_identity(include_network=has_number and not activation)
            if sim and has_number and not activation and not carrier_details(network)[0]:
                carrier_name = client.balance_carrier_name()
                carrier_name = carrier_name if isinstance(carrier_name, str) else ""
    except Exception:
        sim = ""
    with transaction.atomic():
        run = _run(run.key)
        if run.revision != request_revision or run.state != original_state:
            return
        if _expire_lookup(run, timezone.now()):
            run.save()
        elif not sim:
            _fail(run, SESSION_FAILED)
        elif run.sim and run.sim != sim:
            _fail(run, SIM_CHANGED, suspend=True)
        elif activation:
            _activate(run, _monitor())
        else:
            run.sim, run.network, run.carrier_name = sim, network_hint(network), carrier_name
            run.subscriber_number = number if has_number else ""
            run.state = "carrier" if has_number else "phone"
            run.deadline = None
            run.detail = ""
            run.save()


def _request(run, config, client_factory):
    with transaction.atomic():
        queued = _run(run.key)
        if queued.revision != run.revision or queued.state != "queued":
            return
        run = queued
        profile = _profile(run)
        run.state, run.detail = "requesting", "Opening a modem session."
        run.save()
    current_request = BalanceRun.objects.filter(pk=run.key, revision=run.revision, state="requesting")

    def start_ussd():
        now = timezone.now()
        return current_request.update(
            started_at=now, deadline=now + timedelta(seconds=profile["timeout"]),
            detail="Sending the USSD request and waiting for the carrier to reply.",
        )

    result, error, suspend = None, "", False
    try:
        with client_factory(**config.client_kwargs) as client:
            if not current_request.update(started_at=timezone.now(), detail="Sending the balance request."):
                return
            outbound = active_profile(run.connection_id)
            result = client.request_balance(
                profile, expected_sim=run.sim,
                sms_profile=outbound.profile if outbound and outbound.sim == run.sim else None,
                on_ussd_start=start_ussd,
            )
    except BalanceReplyTimeout:
        error = "No USSD reply arrived before the timeout."
    except OutboundSimChanged:
        error, suspend = SIM_CHANGED, True
    except OutboundUnknown:
        error = UNCONFIRMED
    except (OutboundError, ValueError) as exc:
        error = str(exc)[:250]
    except Exception:
        error = SESSION_FAILED
    with transaction.atomic():
        current = _run(run.key)
        if current.revision != run.revision or current.state != "requesting":
            return
        if error:
            _fail(current, error, suspend=suspend)
        elif result is None and profile["transport"] == "ussd":
            _fail(current, "The carrier returned no USSD reply.")
        elif result is None:
            _set_state(current, "waiting", "Request submitted. Waiting for the carrier SMS.")
            current.deadline = timezone.now() + timedelta(seconds=profile["timeout"])
            current.save()
        else:
            _receive(current, result, timezone.now())


@transaction.atomic
def _next_run(identity):
    now = timezone.now()
    monitor = _monitor()
    setup, check = _run(), _run("check")
    if monitor.enabled and monitor.connection_id != identity:
        monitor.enabled, monitor.low, monitor.alerts = False, False, {}
        monitor.state, monitor.detail, monitor.next_check_at = "suspended", SIM_CHANGED, None
        monitor.save()
    for run in (setup, check):
        if run.state == "idle":
            continue
        if run.connection_id != identity or (run.key == "check" and (
            not monitor.enabled or run.revision != monitor.revision
        )):
            _reset(run).save()
            continue
        if run.key == "setup" and not run.subscriber_number and run.state not in ("detecting", "phone", "failed"):
            _reset(run, "failed", "Start setup again to identify the SIM phone number.").save()
            continue
        if run.state == "requesting":
            with audit.operation("balance.interrupted", request_id=run.request_id):
                _fail(run, UNCONFIRMED)
            continue
        if run.state == "waiting":
            if run.deadline > now:
                return
            with audit.operation("balance.timeout", request_id=run.request_id):
                _fail(run, "No matching balance SMS arrived before the timeout.")
        if run.key == "setup" and now - run.updated_at > WIZARD_TTL:
            _reset(run, "failed", "Setup expired. Run setup again to check the current SIM.").save()
            continue
        if _expire_lookup(run, now):
            run.save()
        if run.state in ("detecting", "identifying", "activating", "queued"):
            return run
        if run.key == "setup" and run.state in SETUP_OPEN:
            return
    return _begin_check(monitor, identity, now)


def tick(client_factory=ModemClient):
    from .sync import importer_lock

    if not BalanceMonitor.objects.filter(enabled=True).exists() and not BalanceRun.objects.exclude(
        state__in=("idle", "failed")
    ).exists():
        return
    with importer_lock() as acquired:
        if not acquired:
            return
        with trust_lock():
            identity = connection_id()
            if OutboundSetup.objects.filter(pk=1, connection_id=identity, state__in=OUTBOUND_TESTING).exists():
                return
            run = _next_run(identity)
            try:
                config = get_connection(_locked=True)
            except ValueError:
                config = None
            if run:
                with audit.operation("balance.run", request_id=run.request_id, phase=run.state):
                    if not config or not config.configured:
                        with transaction.atomic():
                            current = _run(run.key)
                            if current.revision == run.revision and current.state == run.state:
                                _fail(current, SESSION_FAILED)
                    elif run.state in ("detecting", "identifying", "activating"):
                        _probe(run, config, client_factory)
                    else:
                        _request(run, config, client_factory)
            if not waiting_for_reply(identity):
                deliver_alerts(identity, config, client_factory)
