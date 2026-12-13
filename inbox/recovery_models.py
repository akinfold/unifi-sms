import uuid

from django.db import models
from django.utils import timezone


class DeviceRecovery(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    enabled = models.BooleanField(default=False)
    connection_id = models.CharField(max_length=64, blank=True)
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    recipient = models.EmailField(blank=True)
    state = models.CharField(max_length=16, default="idle")
    failures = models.PositiveIntegerField(default=0)
    next_check_at = models.DateTimeField(null=True)
    incident_id = models.UUIDField(null=True)
    started_at = models.DateTimeField(null=True)
    boot_id = models.CharField(max_length=36, blank=True)
    last_reboot_at = models.DateTimeField(null=True)
    reboot_attempts = models.PositiveIntegerField(default=0)
    timeline = models.JSONField(default=list)


class DeviceRecoveryReport(models.Model):
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    incident_id = models.UUIDField()
    created_at = models.DateTimeField(default=timezone.now)
    recipient = models.EmailField()
    body = models.TextField()
    sent_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=250, blank=True)
