from django.db import migrations, models


def unknown_history_volume(apps, schema_editor):
    """The AFX history has no volumes, but importing the bundled history stored them as 0 (= no trades).

    Make them unknown again, as a direct AFX download stores them, so liquidity is judged on real volumes only.
    """
    PriceBar = apps.get_model("market", "PriceBar")
    PriceBar.objects.filter(source="afx-hist", volume=0).update(volume=None)


class Migration(migrations.Migration):

    dependencies = [
        ("market", "0003_macro_points"),
    ]

    operations = [
        migrations.AddField(
            model_name="pricebar",
            name="high",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="pricebar",
            name="low",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.RunPython(unknown_history_volume, migrations.RunPython.noop),
    ]
