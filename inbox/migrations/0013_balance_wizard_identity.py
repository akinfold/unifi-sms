from django.db import migrations, models

from inbox.fields import EncryptedTextField


class Migration(migrations.Migration):
    dependencies = [("inbox", "0012_clear_balance_network_hints")]
    operations = [
        migrations.AddField("balancerun", "carrier_name", models.CharField(max_length=32, blank=True)),
        migrations.AddField("balancerun", "subscriber_number", EncryptedTextField(blank=True)),
        migrations.RemoveField("balancerun", "manual"),
        migrations.RemoveField("balancerun", "attempts"),
    ]
