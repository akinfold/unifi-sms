from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inbox", "0013_balance_wizard_identity")]

    operations = [
        migrations.CreateModel(
            name="LteSamplingState",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ("connection_id", models.CharField(blank=True, max_length=64)),
                ("attempted_at", models.DateTimeField(null=True)),
                ("counters_at", models.DateTimeField(null=True)),
                ("counter_source", models.CharField(blank=True, max_length=64)),
                ("rx_counter", models.CharField(blank=True, max_length=20)),
                ("tx_counter", models.CharField(blank=True, max_length=20)),
            ],
        ),
        migrations.CreateModel(
            name="LteSample",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("observed_at", models.DateTimeField(db_index=True)),
                ("traffic_started_at", models.DateTimeField(null=True)),
                ("rx_bytes", models.PositiveBigIntegerField(null=True)),
                ("tx_bytes", models.PositiveBigIntegerField(null=True)),
                ("rsrp", models.FloatField(null=True)),
                ("rsrq", models.FloatField(null=True)),
                ("sinr", models.FloatField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="LteDailyTraffic",
            fields=[
                ("date", models.DateField(primary_key=True, serialize=False)),
                ("rx_bytes", models.PositiveBigIntegerField(default=0)),
                ("tx_bytes", models.PositiveBigIntegerField(default=0)),
                ("covered_microseconds", models.PositiveBigIntegerField(default=0)),
            ],
        ),
    ]
