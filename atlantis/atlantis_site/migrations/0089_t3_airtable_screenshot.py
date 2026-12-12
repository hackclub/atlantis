from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('atlantis_site', '0088_review_checkpoint_permalink'),
    ]

    operations = [
        migrations.AddField(
            model_name='t3',
            name='airtable_screenshot',
            field=models.CharField(blank=True, default='', max_length=2048),
        ),
    ]
