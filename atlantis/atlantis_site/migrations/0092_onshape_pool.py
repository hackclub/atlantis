from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('atlantis_site', '0091_t3_feedback'),
    ]

    operations = [
        migrations.AddField(
            model_name='onshapeaccount',
            name='allowance',
            field=models.PositiveIntegerField(default=2000),
        ),
        migrations.AddField(
            model_name='onshapeaccount',
            name='used',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='onshapeaccount',
            name='last_used_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='onshapeaccount',
            name='paused',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='onshapeaccount',
            name='limited_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
