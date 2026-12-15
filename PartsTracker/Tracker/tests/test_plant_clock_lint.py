"""No new "today" on the wrong clock.

`timezone.now().date()` is the UTC day and `date.today()` the server's; a plant works on
`Tenant.default_timezone`. Every evening in a zone behind UTC they disagree — lots dated
tomorrow, certificates expired hours early, CAPAs overdue at 7 pm. Use
`Tracker.services.core.clock.tenant_today(tenant)` (or `tenant_now`).

This fails on any such call outside tests, migrations and the seed / demo-data commands
(whose relative sample dates don't care). A site that genuinely means the UTC or server
day goes in ALLOWED, with the reason.
"""
import os
import re

from django.test import SimpleTestCase

PATTERN = re.compile(r'timezone\.now\(\)\.date\(\)|(?<![\w.])date\.today\(\)|datetime\.date\.today\(\)'
                     r'|timezone\.localdate\(\)'
                     # Now printed with a date format: UTC's wall clock, so an evening note
                     # in New York was dated tomorrow (quality round 3, 5).
                     r'|timezone\.now\(\)\.strftime\(|\{timezone\.now\(\):')

# "path/relative/to/Tracker.py:<text of the line, stripped>" -> why it's allowed.
ALLOWED: dict = {
    # Upload paths: the date only names the storage folder a file lands in — nobody
    # reads it as a date and no rule compares it.
    "models/core.py:today = date.today().isoformat()": "upload folder name",
    "models/qms.py:today = date.today().isoformat()": "upload folder name",
    # An hourly de-duplication key: any one clock does, nobody reads it as a date.
    "services/mes/andon.py:hour = timezone.now().strftime('%Y%m%d%H')": "dedup key",
    "services/mes/andon.py:hour = hour or timezone.now().strftime('%Y%m%d%H')": "dedup key",
}


class PlantClockLintTests(SimpleTestCase):
    def test_no_utc_or_server_day_outside_tests_and_seeds(self):
        root = os.path.join(os.path.dirname(__file__), '..')
        found = []
        for dirpath, _, files in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            if any(part in rel_dir.split(os.sep) for part in ('tests', 'migrations', '__pycache__')) \
                    or rel_dir.startswith(os.path.join('management', 'commands')):
                continue
            for fn in files:
                if not fn.endswith('.py'):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, root).replace(os.sep, '/')
                if rel == 'services/core/clock.py':
                    continue  # the helper, whose docstring names what it replaces
                with open(path, encoding='utf-8') as fh:
                    for n, line in enumerate(fh, start=1):
                        code = line.split('#', 1)[0]
                        if PATTERN.search(code) and f"{rel}:{line.strip()}" not in ALLOWED:
                            found.append(f"{rel}:{n}: {line.strip()}")
        self.assertFalse(found, (
            "Today on the UTC / server clock. Use Tracker.services.core.clock."
            "tenant_today(tenant) — the plant's day — or add the line to ALLOWED with why:\n  "
            + "\n  ".join(found)))

    def test_no_date_made_aware_in_the_server_zone(self):
        """`make_aware(datetime.combine(d, ...))` with no zone puts the date's midnight in
        the server zone (UTC): 19:00 the evening before in New York. The scheduling
        hunt of 2026-12-07 found seven of them (due dates, releases, calibration,
        deviations, cert lapses, receipts) and two more outside it (training-override
        report, inspection-inbox age). Pass the plant's zone (`plant_tz`). No exceptions."""
        found = []
        for rel, text in _source_files():
            for m in COMBINE_PATTERN.finditer(text):
                if not _has_second_argument(text, m.start() + len('make_aware(')):
                    n = text.count('\n', 0, m.start()) + 1
                    found.append(f"{rel}:{n}: {text.splitlines()[n - 1].strip()}")
        self.assertFalse(found, (
            "A date made aware in the server zone. Pass the plant's zone — "
            "timezone.make_aware(datetime.combine(d, t), plant_tz(tenant)):\n  "
            + "\n  ".join(found)))


    def test_no_utc_date_of_a_stored_instant(self):
        """`.date()` on a stored datetime (`start_time`, `end_time`, `…_at`) is UTC's
        date: a task starting at 20:30 in New York read as the next day, so its material
        was needed a day late (inventory hunt 2026-12-08, P), and an evening finish on the
        due date read as late. Use `clock.plant_date(moment, tenant)`."""
        found = []
        for rel, text in _source_files():
            for n, line in enumerate(text.splitlines(), start=1):
                code = line.split('#', 1)[0]
                if INSTANT_DATE.search(code) and f"{rel}:{line.strip()}" not in ALLOWED_INSTANT:
                    found.append(f"{rel}:{n}: {line.strip()}")
        self.assertFalse(found, (
            "UTC's date of a stored instant. Use Tracker.services.core.clock.plant_date("
            "moment, tenant), or add the line to ALLOWED_INSTANT with why:\n  "
            + "\n  ".join(found)))


class DateAutoNowLintTests(SimpleTestCase):
    def test_no_date_field_stamped_on_the_server_clock(self):
        """`DateField(auto_now_add=True)` / `auto_now=True` stamps `date.today()` — the
        server's (UTC) day: a CAPA raised in a New York evening was initiated tomorrow
        (reports hunt 2a, O2). Set the date from `tenant_today(tenant)` in save() (an
        auto-fill) instead. A DateTimeField's auto_now is an instant and is fine."""
        found = []
        for rel, text in _source_files():
            for m in DATE_AUTO_NOW.finditer(text):
                n = text.count('\n', 0, m.start()) + 1
                found.append(f"{rel}:{n}: {text.splitlines()[n - 1].strip()}")
        self.assertFalse(found, (
            "A DateField stamped on the server's day. Set it from clock.tenant_today(tenant) "
            "in save():\n  " + "\n  ".join(found)))


# `DateField(` exactly — not DateTimeField — with auto_now or auto_now_add anywhere in
# its arguments.
DATE_AUTO_NOW = re.compile(r"(?<![\w.])(?:models\.)?DateField\([^)]*\bauto_now(?:_add)?\s*=\s*True")
INSTANT_DATE = re.compile(r"(?:_time|_at)(?:'\])?\.date\(\)")
ALLOWED_INSTANT: dict = {}


class PrintedInstantLintTests(SimpleTestCase):
    def test_no_stored_datetime_printed_on_the_utc_clock(self):
        """`strftime`, an f-string format or `isoformat()[:n]` on a stored datetime
        prints UTC's wall clock — an evening in New York shows tomorrow's date, or a time
        hours out. Wrap it first: `clock.plant_datetime(moment, tenant)`, or
        `timezone.localtime(moment)` where the plant's zone is current (a request,
        tenant_context, report building). The field names come from the models'
        DateTimeFields; a name that is a DateField on another model is skipped (it can't
        be told apart by name), and those sites were checked by hand (2026-12-08)."""
        from django.apps import apps
        from django.db import models
        stamp, day = set(), set()
        for m in apps.get_app_config('Tracker').get_models():
            for f in m._meta.concrete_fields:
                (stamp if isinstance(f, models.DateTimeField)
                 else day if isinstance(f, models.DateField) else set()).add(f.name)
        names = sorted(stamp - day, key=len, reverse=True)
        # `.month` / `.day` read off one too: the traveler's 'M/D' did exactly that and
        # printed tomorrow for an evening sign-off (reports hunt 2026-12-09, T1).
        printed = re.compile(r"(?:\.|\[')(?:" + "|".join(map(re.escape, names)) + r")(?:'\])?"
                             r"(?:\.strftime\(|\.isoformat\(\)\[|:%|\.month\b|\.day\b)")
        found = []
        for rel, text in _source_files():
            for n, line in enumerate(text.splitlines(), start=1):
                code = line.split('#', 1)[0]
                if printed.search(code) and f"{rel}:{line.strip()}" not in ALLOWED_PRINTED:
                    found.append(f"{rel}:{n}: {line.strip()}")
        self.assertFalse(found, (
            "A stored datetime printed on the UTC clock. Wrap it: clock.plant_datetime(moment, "
            "tenant) or timezone.localtime(moment) — or add the line to ALLOWED_PRINTED with "
            "why:\n  " + "\n  ".join(found)))


ALLOWED_PRINTED: dict = {}


# The call may span lines; its arguments are read, not the line it starts on.
# Any spelling of combine — `timezone.datetime.combine` slipped past a narrower pattern
# (the CAPA reminder deadline, found 2026-12-08).
COMBINE_PATTERN = re.compile(r'make_aware\(\s*(?:\w+\.)*combine\(')


def _has_second_argument(text: str, i: int) -> bool:
    """Whether the call whose arguments start at `text[i]` has a top-level comma — a
    zone after the datetime."""
    depth = 1
    while i < len(text) and depth:
        ch = text[i]
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        elif ch == ',' and depth == 1:
            return True
        i += 1
    return False


def _source_files():
    """(rel_path, text) for application code — not tests, migrations or management
    commands."""
    root = os.path.join(os.path.dirname(__file__), '..')
    for dirpath, _, files in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if any(part in rel_dir.split(os.sep) for part in ('tests', 'migrations', '__pycache__')) \
                or rel_dir.startswith(os.path.join('management', 'commands')):
            continue
        for fn in files:
            if not fn.endswith('.py'):
                continue
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, root).replace(os.sep, '/')
            with open(path, encoding='utf-8') as fh:
                yield rel, fh.read()
