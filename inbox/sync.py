import fcntl
import hashlib
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from modem.client import ModemClient
from modem.pdu import decode_pdu
from . import audit, balance, lte_statistics, recovery
from .connection import get_connection
from .models import DeviceSettings, Message, Receipt, SyncStatus
from .outbound import connection_id, match_setup_receipt
from .device import refresh_phone
from .views import initialized
from .forwarding import queue_forward
from .webhooks import queue_webhook
from .trust import trust_lock


def fingerprint(source, pdu):
    return hashlib.sha256((source + ":" + pdu.upper()).encode("ascii")).hexdigest()


@contextmanager
def importer_lock():
    with (settings.DATA_DIR / "importer.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def archive(source, slot, pdu, *, device_identity="", sim_identity="", peer_source=None):
    digest = fingerprint(source, pdu)
    # A durable transaction must finish before any modem deletion can start.
    with transaction.atomic(durable=True):
        receipt = Receipt.objects.filter(fingerprint=digest).first()
        if receipt:
            receipt.cleared_at = None
            receipt.slot = slot
            receipt.save(update_fields=["cleared_at", "slot"])
            return receipt
        # Identical copies share one message and delivery, but each store needs
        # its own cleanup receipt. Preserve empty receipts after archive deletion.
        if peer_source is not None:
            peer = Receipt.objects.filter(fingerprint=fingerprint(peer_source, pdu)).first()
            if peer:
                return Receipt.objects.create(
                    source=source, slot=slot, fingerprint=digest, message_id=peer.message_id,
                    part=peer.part, pdu=peer.pdu if peer.message_id is not None else "",
                )
        decoded = decode_pdu(pdu)
        message = None
        if decoded.concat_ref is not None:
            candidates = Message.objects.filter(
                source__in=(source, peer_source),
                sender=decoded.sender,
                concat_ref=decoded.concat_ref,
                total_parts=decoded.total,
                received_at__gte=decoded.received_at - timedelta(hours=24),
                received_at__lte=decoded.received_at + timedelta(hours=24),
            ).order_by("-received_at")
            for candidate in candidates:
                if (
                    candidate.saved_parts < candidate.total_parts
                    and not candidate.receipts.filter(part=decoded.part).exists()
                ):
                    if message is not None:
                        raise ValueError("Multiple incomplete messages match this SMS segment")
                    message = candidate
        if message is None:
            message = Message.objects.create(
                source=source,
                sender=decoded.sender,
                received_at=decoded.received_at,
                text="",
                concat_ref=decoded.concat_ref,
                total_parts=decoded.total,
                saved_parts=0,
            )
        receipt = Receipt.objects.create(
            fingerprint=digest,
            source=source,
            message=message,
            pdu=pdu.upper(),
            part=decoded.part,
            slot=slot,
        )
        parts = {r.part: decode_pdu(r.pdu).text for r in message.receipts.all()}
        message.saved_parts = len(parts)
        message.text = "".join(
            parts.get(i, f"[Missing part {i}]") for i in range(1, message.total_parts + 1)
        )
        message.received_at = min(message.received_at, decoded.received_at)
        message.read_at = None
        message.save()
        setup_probe = device_identity and match_setup_receipt(device_identity, decoded)
        balance_reply = not setup_probe and balance.match_reply(device_identity, sim_identity, message)
        if not setup_probe and not balance_reply:
            queue_forward(message)
            queue_webhook(message)
        return receipt


def recovery_once():
    with importer_lock() as acquired:
        if acquired and initialized():
            recovery.tick()


def refresh_phone_once(client_factory=ModemClient):
    if not initialized():
        return
    with importer_lock() as acquired:
        if acquired:
            try:
                config = get_connection()
            except ValueError as exc:
                audit.event("error", "device.invalid_settings", exception=exc)
                return
            if config.configured:
                refresh_phone(client_factory, config)


def _import_storage(client, store, name, sources, device_identity):
    source = sources[name]
    peer_source = sources["ME" if name == "SM" else "SM"]
    pdus = store.list_pdus()
    sim_identity = ""
    if pdus and device_identity and balance.waiting_for_reply(device_identity):
        try:
            sim_identity, _ = client.balance_identity(include_network=False)
        except Exception as exc:
            audit.event("error", "import.sim_identity_failed", exception=exc)
    remaining = Counter(fingerprint(source, pdu) for pdu in pdus.values())
    Receipt.objects.filter(source=source, cleared_at__isnull=True).exclude(
        fingerprint__in=list(remaining)
    ).update(cleared_at=timezone.now())
    rejected = 0
    for slot, pdu in pdus.items():
        try:
            receipt = archive(
                source, slot, pdu, device_identity=device_identity,
                sim_identity=sim_identity, peer_source=peer_source,
            )
        except ValueError as exc:
            audit.event("error", "import.decode_failed", storage=name, slot=slot, exception=exc)
            rejected += 1
            continue
        if store.read_pdu(slot) != pdu:
            audit.event("error", "import.slot_changed", storage=name, slot=slot)
            rejected += 1
            continue
        store.delete(slot)
        remaining[receipt.fingerprint] -= 1
        if not remaining[receipt.fingerprint]:
            Receipt.objects.filter(pk=receipt.pk).update(cleared_at=timezone.now())
    return rejected


def _import_messages(client, config, device_identity):
    # Keep both legacy source IDs so existing receipts and partial messages still match.
    sources = {
        name: hashlib.sha256(f"{config.host}:{config.port}:{config.device}:{name}".encode()).hexdigest()
        for name in ("SM", "ME")
    }
    rejected = 0
    failed = []
    for name in sources:
        try:
            store = client if name == config.storage else client.sms_storage(name)
            rejected += _import_storage(client, store, name, sources, device_identity)
        except DatabaseError:
            raise
        except Exception as exc:
            audit.event("error", "import.storage_failed", storage=name, exception=exc)
            failed.append("SIM" if name == "SM" else "modem memory")
    return rejected, failed


def _sample_statistics(client, device_identity):
    try:
        lte_statistics.sample_if_due(client, device_identity)
    except Exception as exc:
        audit.event("error", "statistics.sample_failed", exception=exc)


def sync_once(client_factory=ModemClient):
    with importer_lock() as acquired:
        if not acquired:
            return
        state, _ = SyncStatus.objects.get_or_create(pk=1)
        trusted = DeviceSettings.objects.filter(pk=1, trusted_at__isnull=False)
        if state.attempted_at:
            trusted = trusted.filter(trusted_at__gt=state.attempted_at)
        trigger = trusted.values_list("request_id", flat=True).first()
        with audit.operation("sms.import", request_id=trigger):
            _sync_locked(state, client_factory)


def _sync_locked(state, client_factory):
    try:
        with trust_lock():
            state.attempted_at = timezone.now()
            config = get_connection(_locked=True)
            device_identity = connection_id()
    except ValueError as exc:
        audit.event("error", "import.invalid_settings", exception=exc)
        state.state = "error"
        state.detail = "Device connection settings are invalid."
        state.save()
        return
    if not initialized() or not config.configured:
        state.state = "waiting"
        state.detail = (
            "Configure the LTE SSH connection."
            if initialized()
            else "Complete administrator setup."
        )
        state.save()
        return
    state.state, state.detail = "syncing", "Reading the modem."
    state.save()
    try:
        with client_factory(**config.client_kwargs) as client:
            try:
                rejected, failed = _import_messages(client, config, device_identity)
            finally:
                _sample_statistics(client, device_identity)
        if failed:
            state.state = "error"
            state.detail = f"Import failed for {' and '.join(failed)}. The next scan will retry pending slots."
            state.save()
            return
        state.state = "warning" if rejected else "ok"
        state.detail = (
            f"{rejected} slot(s) retained because decoding or verification failed."
            if rejected
            else "Import complete. Archived slots have been cleared."
        )
        state.succeeded_at = timezone.now()
    except Exception as exc:
        audit.event("error", "import.failed", exception=exc)
        # Transport exceptions can contain modem output or credentials.
        state.state, state.detail = (
            "error",
            "Import failed. Check SSH access, host keys, modem availability, and disk space. Saved messages will be retried.",
        )
    state.save()
