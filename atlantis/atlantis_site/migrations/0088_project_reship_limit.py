from django.db import migrations, models


def exempt_already_shipped(apps, schema_editor):
    """The limit is for projects shipped from here on: one that has already
    shipped keeps reshipping as it could before."""
    Project = apps.get_model("atlantis_site", "Project")
    Project.objects.filter(ships__isnull=False).update(reship_limited=False)


class Migration(migrations.Migration):

    dependencies = [
        ('atlantis_site', '0087_t1_t2_feedback_max_length'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='reship_limited',
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name='project',
            name='extra_reships',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunPython(exempt_already_shipped, migrations.RunPython.noop),
    ]
