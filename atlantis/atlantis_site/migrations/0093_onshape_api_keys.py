from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('atlantis_site', '0092_onshape_pool'),
    ]

    operations = [
        migrations.AddField(
            model_name='onshapeaccount',
            name='encrypted_keys',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='onshapeaccount',
            name='key_hint',
            field=models.CharField(blank=True, default='', max_length=8),
        ),
    ]
