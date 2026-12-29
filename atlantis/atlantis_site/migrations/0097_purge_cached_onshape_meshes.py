from django.db import migrations


def purge_cached_meshes(apps, schema_editor):
    # Onshape meshes now live in R2 (mesh_store.py), but the ones written to
    # the database cache before that stayed there for their 60-day TTL, and
    # an assembly still read a dozen of them in one query. One mesh can be
    # hundreds of megabytes, and Postgres went down again with nothing else
    # heavy running (Sentry ATLANTIS-BACKEND-Q). Deleting them costs one
    # Onshape call to mesh each tab again, and the result goes to R2. The
    # remembered failures under the same keys go too, which only means asking
    # Onshape again.
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM atlantis_cache"
            " WHERE cache_key LIKE %s OR cache_key LIKE %s",
            ["%:onshape:mesh%", "%:onshape:rollback:%"],
        )


class Migration(migrations.Migration):

    dependencies = [
        ("atlantis_site", "0096_reviewer_return_dms"),
    ]

    operations = [
        migrations.RunPython(purge_cached_meshes, migrations.RunPython.noop),
    ]
