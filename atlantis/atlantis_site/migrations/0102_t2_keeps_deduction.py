from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('atlantis_site', '0101_printables_listing'),
    ]

    operations = [
        # Existing reviews get False: their deductions keep counting the way
        # they did when they were made.
        migrations.AddField(
            model_name='t2',
            name='keeps_deduction',
            field=models.BooleanField(default=False),
        ),
    ]
