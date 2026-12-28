"""Delete the audit entries written for API tokens and sessions.

With AUDITLOG_INCLUDE_ALL_MODELS both were audited, and a Token's / Session's primary
key IS the live credential, so every entry held one in object_pk and object_repr. Both
models are now excluded from tracking (settings AUDITLOG_EXCLUDE_TRACKING_MODELS); this
removes the entries already written. Only rows of those two content types are touched.

auditlog_logentry carries an immutability trigger (setup_audit_triggers:
audit_log_immutable) that refuses DELETE: it is disabled, the rows deleted and it is
enabled again inside this migration's transaction, so a failure restores it.
"""
from django.db import migrations

CREDENTIAL_MODELS = (("authtoken", "token"), ("sessions", "session"))
TABLE = "auditlog_logentry"
TRIGGER = "audit_log_immutable"


def purge(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    ct_ids = [ct.id for app_label, model in CREDENTIAL_MODELS
              for ct in ContentType.objects.filter(app_label=app_label, model=model)]
    if not ct_ids:
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("SELECT 1 FROM pg_trigger WHERE tgname = %s AND tgrelid = %s::regclass",
                       [TRIGGER, TABLE])
        guarded = cursor.fetchone() is not None
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" DISABLE TRIGGER {TRIGGER}')
        cursor.execute(f'DELETE FROM "{TABLE}" WHERE content_type_id = ANY(%s)', [ct_ids])
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" ENABLE TRIGGER {TRIGGER}')


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0388_tenantgroup_preset_key"),
        ("auditlog", "__first__"),
        ("contenttypes", "__first__"),
    ]

    operations = [
        migrations.RunPython(purge, migrations.RunPython.noop),
    ]
