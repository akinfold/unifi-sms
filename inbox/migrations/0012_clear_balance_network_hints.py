from django.db import migrations


def clear_ambiguous_network_hints(apps, schema_editor):
    BalanceRun = apps.get_model("inbox", "BalanceRun")
    BalanceRun.objects.using(schema_editor.connection.alias).filter(key="setup").update(network="")


class Migration(migrations.Migration):
    dependencies = [("inbox", "0011_sim_balance")]
    operations = [migrations.RunPython(clear_ambiguous_network_hints, migrations.RunPython.noop)]
