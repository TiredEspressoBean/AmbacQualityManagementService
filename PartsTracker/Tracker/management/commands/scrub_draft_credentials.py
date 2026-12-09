"""Remove credentials that autosave wrote into capture drafts, and the audit log's copies.

Before the DWI hunt fix of 2026-12-09 (D1) a co-sign's password, email and the finder's
own password went into StepExecution / BatchExecution.capture_draft in plain text, and
django-auditlog recorded each change of that field. This removes those keys
(operator_capture.CREDENTIAL_KEYS) from:

- every capture_draft, all tenants;
- every audit LogEntry on StepExecution / BatchExecution: its `changes` (old and new
  values of capture_draft), `changes_text` and `serialized_data`.

`--dry-run` reports counts only. No value is ever printed, in either mode.

    python manage.py scrub_draft_credentials --dry-run
    python manage.py scrub_draft_credentials
"""
from __future__ import annotations

import ast
import json

from django.core.management.base import BaseCommand
from django.db import transaction

SCRUBBED = "[credentials removed]"


def _parse(value):
    """A logged value back to JSON data: auditlog stores it as a string (JSON, or a
    Python repr). None when it can't be read."""
    if not isinstance(value, str):
        return value
    for load in (json.loads, ast.literal_eval):
        try:
            return load(value)
        except (ValueError, SyntaxError, TypeError):
            continue
    return None


def _has_credentials(value) -> bool:
    from Tracker.services.dwi.operator_capture import CREDENTIAL_KEYS
    if isinstance(value, dict):
        return any(k in CREDENTIAL_KEYS or _has_credentials(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_credentials(v) for v in value)
    return False


def _mentions_credentials(text: str) -> bool:
    from Tracker.services.dwi.operator_capture import CREDENTIAL_KEYS
    return any(k in text for k in CREDENTIAL_KEYS)


def _scrub_logged(value):
    """(scrubbed value, changed?) for one logged capture_draft value."""
    from Tracker.services.dwi.operator_capture import strip_credentials
    data = _parse(value)
    if data is None:
        # Unreadable: if it may hold a credential, the whole value goes.
        if isinstance(value, str) and _mentions_credentials(value):
            return SCRUBBED, True
        return value, False
    if not _has_credentials(data):
        return value, False
    clean = strip_credentials(data)
    return (json.dumps(clean) if isinstance(value, str) else clean), True


class Command(BaseCommand):
    help = ("Remove passwords and co-sign emails from capture drafts and their audit-log "
            "entries. --dry-run reports counts only; values are never printed.")

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Count what would change; change nothing.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        drafts = self._drafts(dry)
        entries = self._log_entries(dry)
        verb = "would be scrubbed" if dry else "scrubbed"
        self.stdout.write(f"Capture drafts {verb}: {drafts}")
        self.stdout.write(f"Audit log entries {verb}: {entries}")

    def _drafts(self, dry) -> int:
        from Tracker.models import BatchExecution, StepExecution
        from Tracker.services.dwi.operator_capture import strip_credentials
        n = 0
        for model in (StepExecution, BatchExecution):
            # Every tenant: a one-off data repair run by an operator, not a request.
            rows = (model.unscoped.exclude(capture_draft__isnull=True)  # tenant-safe: deliberate cross-tenant repair
                    .exclude(capture_draft={}).only("pk", "capture_draft"))
            for row in rows.iterator():
                if not _has_credentials(row.capture_draft):
                    continue
                n += 1
                if not dry:
                    # .update(): the repair itself isn't a change to audit — and an
                    # audit entry of it would copy the old value once more.
                    model.unscoped.filter(pk=row.pk).update(  # tenant-safe: one row by pk
                        capture_draft=strip_credentials(row.capture_draft))
        return n

    def _log_entries(self, dry) -> int:
        from auditlog.models import LogEntry
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import BatchExecution, StepExecution
        cts = [ContentType.objects.get_for_model(m) for m in (StepExecution, BatchExecution)]
        n = 0
        for entry in LogEntry.objects.filter(content_type__in=cts).iterator():
            fields = {}
            changes = entry.changes if isinstance(entry.changes, dict) else _parse(entry.changes)
            if isinstance(changes, dict) and "capture_draft" in changes:
                pair = changes["capture_draft"]
                if isinstance(pair, (list, tuple)):
                    scrubbed = [_scrub_logged(v) for v in pair]
                    if any(changed for _, changed in scrubbed):
                        fields["changes"] = {**changes,
                                             "capture_draft": [v for v, _ in scrubbed]}
            if entry.changes_text and _mentions_credentials(entry.changes_text):
                fields["changes_text"] = SCRUBBED
            data = entry.serialized_data
            if isinstance(data, dict) and _has_credentials(data):
                from Tracker.services.dwi.operator_capture import strip_credentials
                fields["serialized_data"] = strip_credentials(data)
            if not fields:
                continue
            n += 1
            if not dry:
                with transaction.atomic():
                    LogEntry.objects.filter(pk=entry.pk).update(**fields)
        return n
