import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("atlantis_site", "0101_printables_listing"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ShipQueueDeferral",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("queue_key", models.CharField(choices=[("t1", "T1"), ("t2", "T2")], max_length=2)),
                ("follower_ids", models.JSONField(default=list)),
                ("reason", models.CharField(max_length=240)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
                ("created_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("revoked_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("ship", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="queue_deferrals", to="atlantis_site.ship")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("ship", "queue_key"), name="ship_queue_deferral_once")]},
        ),
    ]
