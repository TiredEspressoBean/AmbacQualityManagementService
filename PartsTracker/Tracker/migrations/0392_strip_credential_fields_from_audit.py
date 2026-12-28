"""Remove credential fields from audit entries written before they were excluded.

AUDITLOG_EXCLUDE_TRACKING_FIELDS keeps password / api_key / oauth_refresh_token /
webhook_secret / token / unsubscribe_token out of new entries, and the API masks them on
read, but older entries still held them in `changes` — and the audit list's ?search=
runs icontains over the raw `changes`, so a value could be recovered a character at a
time. Those keys are removed from `changes` and `serialized_data.fields`, and the
entry's `changes_text` cleared. Other keys and entries are untouched.

auditlog_logentry's immutability trigger (setup_audit_triggers: audit_log_immutable) is
disabled for the update and enabled again inside this migration's transaction.
"""
from django.db import migrations

KEYS = ["password", "api_key", "oauth_refresh_token", "webhook_secret", "token", "unsubscribe_token"]
TABLE = "auditlog_logentry"
TRIGGER = "audit_log_immutable"


def strip(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f'SELECT 1 FROM "{TABLE}" WHERE changes ?| %s '
                       "OR (serialized_data -> 'fields') ?| %s LIMIT 1", [KEYS, KEYS])
        if cursor.fetchone() is None:
            return
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("SELECT 1 FROM pg_trigger WHERE tgname = %s AND tgrelid = %s::regclass",
                       [TRIGGER, TABLE])
        guarded = cursor.fetchone() is not None
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" DISABLE TRIGGER {TRIGGER}')
        cursor.execute(f'UPDATE "{TABLE}" SET changes = changes - %s::text[], changes_text = \'\' '
                       "WHERE changes ?| %s", [KEYS, KEYS])
        cursor.execute(f'UPDATE "{TABLE}" SET serialized_data = jsonb_set(serialized_data, '
                       "'{fields}', (serialized_data -> 'fields') - %s::text[]) "
                       "WHERE (serialized_data -> 'fields') ?| %s", [KEYS, KEYS])
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" ENABLE TRIGGER {TRIGGER}')


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0391_username_is_email"),
        ("auditlog", "__first__"),
    ]

    operations = [
        migrations.RunPython(strip, migrations.RunPython.noop),
    ]
