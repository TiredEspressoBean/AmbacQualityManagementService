"""
One-off: remove the audit entries written for Celery and notification machinery.

Usage:
    python manage.py purge_system_audit_entries            # dry run: counts only
    python manage.py purge_system_audit_entries --execute  # delete
    python manage.py purge_system_audit_entries --execute --vacuum

On Railway, run it inside the backend container (`railway ssh --service Backend`), not
with `railway run`: that runs locally with prod's variables, and the backend's
DATABASE_URL is the private *.railway.internal address, unreachable from outside.

Why (user-approved 2026-12-07): every Celery task run wrote a TaskResult row and beat
rewrote its schedule rows, and with AUDITLOG_INCLUDE_ALL_MODELS each was audited: ~93%
of the prod database. Those models are now excluded from tracking (settings
AUDITLOG_EXCLUDE_TRACKING_MODELS); this removes the entries already written.

Deletes ONLY auditlog_logentry rows whose content type is one of SYSTEM_MODELS, resolved
by app_label/model (never by id). Every other audit entry is untouched.

auditlog_logentry carries an immutability trigger (setup_audit_triggers:
audit_log_immutable) that refuses DELETE. With --execute it is disabled, the rows are
deleted and it is enabled again, all in one transaction: if anything fails, the rollback
restores the trigger with everything else, so it can't be left off. The command then
checks that the trigger is enabled. Where the trigger doesn't exist, nothing is toggled.

--vacuum runs VACUUM (ANALYZE) on the table afterwards (outside the transaction): the
freed pages are reused and the planner's statistics refreshed. It returns NO disk space
to the OS, so Railway's volume metric will look the same afterwards; that isn't a failed
purge. The files only shrink with VACUUM FULL, which locks the table: run that by hand in
a quiet window if the disk space itself is wanted back.
"""
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import connection, transaction

SYSTEM_MODELS = [
    ("django_celery_results", "taskresult"),
    ("django_celery_beat", "periodictask"),
    ("django_celery_beat", "periodictasks"),
    ("Tracker", "notificationoutbox"),
]
TABLE = "auditlog_logentry"
TRIGGER = "audit_log_immutable"


def _trigger_state(cursor) -> str | None:
    """pg_trigger.tgenabled ('O' = enabled, 'D' = disabled), or None if absent."""
    cursor.execute(
        "SELECT tgenabled FROM pg_trigger WHERE tgname = %s AND tgrelid = %s::regclass",
        [TRIGGER, TABLE],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    state = row[0]
    return state.decode() if isinstance(state, bytes) else state


def system_content_types() -> list[ContentType]:
    return [
        ct for app_label, model in SYSTEM_MODELS
        for ct in ContentType.objects.filter(app_label=app_label, model=model)
    ]


def purge_system_audit_entries() -> int:
    """Delete the system models' audit entries in one transaction. Returns the count."""
    ct_ids = [ct.id for ct in system_content_types()]
    if not ct_ids:
        return 0
    with transaction.atomic(), connection.cursor() as cursor:
        # ALTER TABLE refuses while deferred constraint checks are queued in the
        # transaction ("pending trigger events"); run any now. A fresh transaction has
        # none, but a caller already inside one (a test, a shell) may.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        guarded = _trigger_state(cursor) is not None
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" DISABLE TRIGGER {TRIGGER}')
        cursor.execute(f'DELETE FROM "{TABLE}" WHERE content_type_id = ANY(%s)', [ct_ids])
        deleted = cursor.rowcount
        if guarded:
            cursor.execute(f'ALTER TABLE "{TABLE}" ENABLE TRIGGER {TRIGGER}')
    return deleted


class Command(BaseCommand):
    help = "Remove audit entries for Celery and notification machinery (dry run by default)"

    def add_arguments(self, parser):
        parser.add_argument("--execute", action="store_true",
                            help="Delete. Without it, only report the counts.")
        parser.add_argument("--vacuum", action="store_true",
                            help="Run VACUUM (ANALYZE) on the table after deleting.")

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            self.stderr.write("PostgreSQL only.")
            return

        from auditlog.models import LogEntry
        cts = system_content_types()
        total = 0
        for ct in cts:
            n = LogEntry.objects.filter(content_type=ct).count()
            total += n
            self.stdout.write(f"  {ct.app_label}.{ct.model}: {n}")
        self.stdout.write(f"  total: {total} of {LogEntry.objects.count()} audit entries")

        if not options["execute"]:
            self.stdout.write(self.style.WARNING("Dry run: nothing deleted. Re-run with --execute."))
            return

        deleted = purge_system_audit_entries()
        with connection.cursor() as cursor:
            state = _trigger_state(cursor)
        if state is not None and state != "O":
            # Can't happen (the transaction re-enables it or rolls back), but if it ever
            # did, say so loudly: the audit table would be unprotected.
            self.stderr.write(self.style.ERROR(
                f"{TRIGGER} is not enabled (state {state!r}). Re-enable it: "
                f'ALTER TABLE "{TABLE}" ENABLE TRIGGER {TRIGGER};'))
        else:
            self.stdout.write(f"  {TRIGGER}: {'enabled' if state == 'O' else 'not installed'}")
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} audit entries."))

        if options["vacuum"]:
            # VACUUM can't run inside a transaction block.
            with connection.cursor() as cursor:
                cursor.execute(f'VACUUM (ANALYZE) "{TABLE}"')
            self.stdout.write("  VACUUM (ANALYZE) done.")
