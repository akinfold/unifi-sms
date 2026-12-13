import uuid

from django.db import models
from django.utils import timezone

from .fields import EncryptedTextField


class Installation(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    completed = models.BooleanField(default=False)


class Message(models.Model):
    source = models.CharField(max_length=64)
    sender = models.CharField(max_length=128)
    received_at = models.DateTimeField(db_index=True)
    imported_at = models.DateTimeField(auto_now_add=True)
    text = models.TextField()
    read_at = models.DateTimeField(null=True)
    is_balance_reply = models.BooleanField(default=False)
    concat_ref = models.CharField(max_length=32, null=True)
    total_parts = models.PositiveSmallIntegerField(default=1)
    saved_parts = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["-received_at", "-id"]


class Receipt(models.Model):
    fingerprint = models.CharField(max_length=64, unique=True)
    source = models.CharField(max_length=64)
    message = models.ForeignKey(
        Message, null=True, on_delete=models.SET_NULL, related_name="receipts"
    )
    pdu = models.TextField()
    part = models.PositiveSmallIntegerField(default=1)
    slot = models.PositiveIntegerField()
    saved_at = models.DateTimeField(auto_now_add=True)
    cleared_at = models.DateTimeField(null=True)


class SyncStatus(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    attempted_at = models.DateTimeField(null=True)
    succeeded_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=32, default="waiting")
    detail = models.CharField(max_length=250, default="Waiting for the first import.")


class LteSamplingState(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    connection_id = models.CharField(max_length=64, blank=True)
    attempted_at = models.DateTimeField(null=True)
    counters_at = models.DateTimeField(null=True)
    counter_source = models.CharField(max_length=64, blank=True)
    rx_counter = models.CharField(max_length=20, blank=True)
    tx_counter = models.CharField(max_length=20, blank=True)


class LteSample(models.Model):
    observed_at = models.DateTimeField(db_index=True)
    traffic_started_at = models.DateTimeField(null=True)
    rx_bytes = models.PositiveBigIntegerField(null=True)
    tx_bytes = models.PositiveBigIntegerField(null=True)
    rsrp = models.FloatField(null=True)
    rsrq = models.FloatField(null=True)
    sinr = models.FloatField(null=True)


class LteDailyTraffic(models.Model):
    date = models.DateField(primary_key=True)
    rx_bytes = models.PositiveBigIntegerField(default=0)
    tx_bytes = models.PositiveBigIntegerField(default=0)
    covered_microseconds = models.PositiveBigIntegerField(default=0)


class DeviceInfo(models.Model):
    scheduled_at = models.DateTimeField(null=True)
    request_id = models.CharField(max_length=64, blank=True, default="")
    source = models.CharField(max_length=64, primary_key=True)
    numbers = models.JSONField(default=list)
    model = models.CharField(max_length=64, blank=True)
    model_attempted_at = models.DateTimeField(null=True)
    model_error = models.BooleanField(default=False)
    requested_at = models.DateTimeField(null=True)
    attempted_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    checked_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=250, blank=True)


class DeviceSettings(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    host = models.CharField(max_length=253, blank=True)
    port = models.PositiveIntegerField(default=22)
    username = models.CharField(max_length=254, blank=True)
    auth_method = models.CharField(
        max_length=16,
        choices=[("key_file", "Key file"), ("private_key", "Private key"), ("password", "Password")],
        default="key_file",
    )
    key_file = models.CharField(max_length=1024, default="/run/secrets/lte_key")
    known_hosts = models.CharField(max_length=1024, default="/run/secrets/known_hosts")
    host_keys = models.TextField(blank=True)
    password = models.TextField(blank=True)
    private_key = models.TextField(blank=True)

    trusted_at = models.DateTimeField(null=True)
    fingerprint = models.CharField(max_length=100, blank=True)
    model = models.CharField(max_length=64, blank=True)
    name = models.CharField(max_length=128, blank=True)
    address = models.CharField(max_length=64, blank=True)
    public_key = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        from .connection import encrypt_secret, is_encrypted_secret

        for field in ("password", "private_key"):
            value = getattr(self, field)
            if value and not is_encrypted_secret(value):
                setattr(self, field, encrypt_secret(value))
        super().save(*args, **kwargs)


class DeviceSetup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.OneToOneField("auth.User", on_delete=models.CASCADE)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    host = models.CharField(max_length=253)
    port = models.PositiveIntegerField(default=22)
    username = models.CharField(max_length=128, blank=True)
    auth_method = models.CharField(max_length=16, default="password")
    key_source = models.CharField(max_length=16, default="paste")
    password = models.TextField(blank=True)
    private_key = models.TextField(blank=True)
    public_key = models.TextField(blank=True)
    probe = models.JSONField(default=dict)
    probe_id = models.UUIDField(null=True)
    checked_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField()

    def save(self, *args, **kwargs):
        from .connection import encrypt_secret, is_encrypted_secret

        for field in ("password", "private_key"):
            value = getattr(self, field)
            if value and not is_encrypted_secret(value):
                setattr(self, field, encrypt_secret(value))
        super().save(*args, **kwargs)


class AccessWindow(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    started_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)


class SMTPSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    enabled = models.BooleanField(default=False)
    host = models.CharField(max_length=253, blank=True)
    port = models.PositiveIntegerField(default=587)
    username = models.CharField(max_length=254, blank=True)
    password = EncryptedTextField(blank=True)
    security = models.CharField(
        max_length=8,
        choices=[("starttls", "STARTTLS"), ("tls", "TLS"), ("none", "None")],
        default="starttls",
    )
    from_email = models.EmailField(blank=True)
    recipients = models.TextField(blank=True)


class ForwardDelivery(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name="forwarding")
    token = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=250, blank=True)
    recipients = models.JSONField(default=list)
    delivered_to = models.JSONField(default=list)

    class Meta:
        indexes = [models.Index(fields=["sent_at", "next_attempt_at"], name="forward_due_idx")]


class IntegrationSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    rest_enabled = models.BooleanField(default=False)
    rest_send_enabled = models.BooleanField(default=False)
    rest_key_hash = models.TextField(blank=True)
    rest_key_suffix = models.CharField(max_length=4, blank=True)
    mcp_enabled = models.BooleanField(default=False)
    mcp_send_enabled = models.BooleanField(default=False)
    mcp_key_hash = models.TextField(blank=True)
    mcp_key_suffix = models.CharField(max_length=4, blank=True)


class WebhookSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    enabled = models.BooleanField(default=False)
    url = models.CharField(max_length=2048, blank=True)
    secret = models.TextField(blank=True)
    secret_header = models.CharField(max_length=128, default="X-Webhook-Secret", blank=True)

    def save(self, *args, **kwargs):
        from .connection import encrypt_secret, is_encrypted_secret

        if self.secret and not is_encrypted_secret(self.secret):
            self.secret = encrypt_secret(self.secret)
        super().save(*args, **kwargs)


class WebhookDelivery(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name="webhook")
    token = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=250, blank=True)
    payload = models.JSONField(default=dict)

    class Meta:
        indexes = [models.Index(fields=["sent_at", "next_attempt_at"], name="webhook_due_idx")]


class OutboundSetup(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    run = models.UUIDField(default=uuid.uuid4, editable=False)
    connection_id = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=16, default="idle")
    detail = models.CharField(max_length=250, blank=True)
    sim = models.CharField(max_length=64, blank=True)
    detected_number = models.CharField(max_length=16, blank=True)
    phone = models.CharField(max_length=16, blank=True)
    profiles = models.JSONField(default=list)
    attempts = models.JSONField(default=list)
    deadline = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)


class OutboundProfile(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    connection_id = models.CharField(max_length=64)
    sim = models.CharField(max_length=64)
    profile = models.CharField(max_length=32)


class OutboundMessage(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.CharField(max_length=128)
    request_key = models.CharField(max_length=128)
    recipient = models.CharField(max_length=16)
    text = EncryptedTextField(blank=True)
    text_digest = models.CharField(max_length=64)
    profile_revision = models.UUIDField()
    status = models.CharField(max_length=16, default="queued")
    detail = models.CharField(max_length=250, blank=True)
    modem_ref = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "request_key"], name="outbound_request_unique")]
        indexes = [models.Index(fields=["status", "created_at"], name="outbound_queue_idx")]


class BalanceMonitor(models.Model):
    alert_request_id = models.CharField(max_length=64, blank=True, default="")
    request_id = models.CharField(max_length=64, blank=True, default="")
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    enabled = models.BooleanField(default=False)
    connection_id = models.CharField(max_length=64, blank=True)
    sim = models.CharField(max_length=64, blank=True)
    profile = models.JSONField(default=dict)
    interval_hours = models.PositiveSmallIntegerField(null=True)
    threshold = models.DecimalField(max_digits=16, decimal_places=4, null=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=16, blank=True)
    amount = models.DecimalField(max_digits=16, decimal_places=4, null=True)
    checked_at = models.DateTimeField(null=True)
    next_check_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, default="idle")
    detail = models.CharField(max_length=250, blank=True)
    low = models.BooleanField(default=False)
    alerts = models.JSONField(default=dict)


class BalanceRun(models.Model):
    request_id = models.CharField(max_length=64, blank=True, default="")
    key = models.CharField(max_length=8, primary_key=True)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    connection_id = models.CharField(max_length=64, blank=True)
    sim = models.CharField(max_length=64, blank=True)
    network = models.CharField(max_length=6, blank=True)
    carrier_name = models.CharField(max_length=32, blank=True)
    subscriber_number = EncryptedTextField(blank=True)
    state = models.CharField(max_length=16, default="idle")
    detail = models.CharField(max_length=250, blank=True)
    profiles = models.JSONField(default=list)
    started_at = models.DateTimeField(null=True)
    deadline = models.DateTimeField(null=True)
    reply = EncryptedTextField(blank=True)
    reply_message = models.ForeignKey(Message, null=True, on_delete=models.SET_NULL)
    amount = models.DecimalField(max_digits=16, decimal_places=4, null=True)
    checked_at = models.DateTimeField(null=True)
    settings = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)


from .recovery_models import DeviceRecovery, DeviceRecoveryReport  # noqa: E402, F401
