import uuid

import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inbox", "0014_lte_statistics")]

    operations = [
        migrations.AddField(
            model_name="deviceinfo",
            name="scheduled_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.CreateModel(
            name="DeviceRecovery",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ("enabled", models.BooleanField(default=False)),
                ("connection_id", models.CharField(blank=True, max_length=64)),
                ("revision", models.UUIDField(default=uuid.uuid4, editable=False)),
                ("recipient", models.EmailField(blank=True, max_length=254)),
                ("state", models.CharField(default="idle", max_length=16)),
                ("failures", models.PositiveIntegerField(default=0)),
                ("next_check_at", models.DateTimeField(null=True)),
                ("incident_id", models.UUIDField(null=True)),
                ("started_at", models.DateTimeField(null=True)),
                ("boot_id", models.CharField(blank=True, max_length=36)),
                ("last_reboot_at", models.DateTimeField(null=True)),
                ("reboot_attempts", models.PositiveIntegerField(default=0)),
                ("timeline", models.JSONField(default=list)),
            ],
        ),
        migrations.CreateModel(
            name="DeviceRecoveryReport",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("token", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("incident_id", models.UUIDField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("recipient", models.EmailField(max_length=254)),
                ("body", models.TextField()),
                ("sent_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_error", models.CharField(blank=True, max_length=250)),
            ],
        ),
    ]
