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


# --- Batch 61: the plant's day, everywhere a day is taken -----------------------------------

# A bare `.date()` gives the day in the instant's OWN zone — UTC for anything from
# timezone.now(), a stored DateTimeField or a horizon bound. These receivers are already
# on the plant's clock (or a naive parse), so `.date()` is right on them:
PLANT_RECEIVERS = {'astimezone', 'localtime', 'plant_datetime', 'tenant_now', 'strptime'}

# "path:stripped line" -> why `.date()` there is the plant's day (or no day at all).
ALLOWED_DATE: dict = {
    # Naive values parsed from a file or a request: they already mean a plant day.
    "models/mes_lite.py:return dt.replace(year=year).date()": "strptime of an import cell",
    "models/mes_lite.py:return dt.date()": "strptime of an import cell",
    "serializers/csv_import.py:v = v.date()": "a parsed CSV value for a DateField",
    "serializers/csv_import.py:parsed = parsed.date()": "csv_utils.parse_date of a cell",
    "services/mes/expected_receipt_import.py:entry_date = promised.date() if hasattr(promised, \"date\") else promised":
        "csv_utils.parse_date of a cell",
    "services/mes/expected_receipt_import.py:promised_date=promised.date() if hasattr(promised, \"date\") else promised,":
        "csv_utils.parse_date of a cell",
    "services/mes/stock_import.py:return parsed.date() if hasattr(parsed, \"date\") else parsed":
        "csv_utils.parse_date of a cell",
    "services/planning/forecast.py:return month_start(parsed.date() if hasattr(parsed, 'date') else parsed) if parsed else None":
        "csv_utils.parse_date of a cell",
    "viewsets/calibration.py:data = {**data, 'calibration_date': parsed.date()}": "parse_date of an import cell",
    "viewsets/training.py:data = {**data, 'completed_date': parsed.date()}": "parse_date of an import cell",
    # Already on the plant's clock, through a variable.
    "notifications/handlers.py:due = timezone.localtime(due, plant_tz(capa.tenant)).date() if timezone.is_aware(due) else due.date()":
        "localtime(plant_tz) for an aware value; a naive one is already a day",
    "services/core/notification.py:next_date = (now + timedelta(days=days_ahead)).date()":
        "now = timezone.now().astimezone(plant_tz)",
    "services/core/notifications/schedule.py:after_local.date(), target_time, tzinfo=tz,":
        "after_local = after.astimezone(the schedule's zone)",
    "services/planning/material_load.py:if lot['promised_date'] < buckets[0].start.date():":
        "RCCP buckets are cut in the plant's zone",
    "services/planning/material_load.py:if b.start.date() <= lot['promised_date'] < b.end.date():":
        "RCCP buckets are cut in the plant's zone",
    "services/planning/material_load.py:if cover_until is not None and lot['promised_date'] > cover_until >= b.start.date():":
        "RCCP buckets are cut in the plant's zone",
    "services/planning/rccp.py:first = buckets[0].start.date()": "RCCP buckets are cut in the plant's zone",
    "services/planning/rccp.py:if due is None or due < buckets[0].start.date():": "RCCP buckets, plant zone",
    "services/planning/rccp.py:cells = unclaimed_forecast(tenant, first, add_months(buckets[-1].start.date(), 12))":
        "RCCP buckets, plant zone",
    "services/planning/rccp.py:return when.astimezone(buckets[0].start.tzinfo).date() if buckets else when.date()":
        "the bucket zone; with no buckets there is nothing to compare against",
    "services/scheduling/diagnostics.py:(lapse - timedelta(days=1)).date(), sid)":
        "lapse is plant_midnight of the day after (data.get_operator_qualification_lapses)",
    "viewsets/dashboard.py:'date': at.date().isoformat(),": "at = created_at.astimezone(plant tz)",
    # Not a plant day at all.
    "tasks.py:return (now - timedelta(hours=12)).date(), (now + timedelta(hours=14)).date()":
        "_plant_day_bounds: the widest span any plant can be on — deliberately UTC, checked per row",
    "viewsets/work_queue.py:r[\"part__work_order__expected_completion\"] or _far.date(),":
        "a far-future sort sentinel for an undated due date",
}

# `.now().year` under any alias (`timezone`, `_tz`, …).
NAIVE_NOW = re.compile(r"(?<![\w.])datetime\.(?:today|now)\(\)|(?<![\w.])datetime\.datetime\.(?:today|now)\(\)"
                       r"|\.now\(\)\.year\b|(?<![\w.])date\.today\(\)\.year\b")


def _batch61_files():
    """App code, management commands included — only the seed / demo-data commands are
    left out (their sample dates are relative and don't care)."""
    root = os.path.join(os.path.dirname(__file__), '..')
    for dirpath, _, files in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, '/')
        if any(part in rel_dir.split('/') for part in ('tests', 'migrations', '__pycache__')) \
                or rel_dir.startswith('management/commands/seed') \
                or rel_dir.startswith('management/commands/demo'):
            continue
        for fn in files:
            if fn.endswith('.py'):
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, root).replace(os.sep, '/')
                if rel == 'services/core/clock.py':
                    continue   # the helpers themselves
                with open(path, encoding='utf-8') as fh:
                    yield rel, fh.read()


class PlantDayLintTests(SimpleTestCase):
    """Batch 61 (2026-12-17): the overdue scan, late-cause, the diagnostics' horizon end,
    dock days, sourcing's horizon day and every year prefix each took a UTC (or server)
    day where the plant's was meant. These rules catch the shape, not just the sites."""

    def test_no_bare_date_of_an_instant(self):
        import ast
        found = []
        for rel, text in _batch61_files():
            lines = text.splitlines()
            for n in ast.walk(ast.parse(text)):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == 'date' and not n.args and not n.keywords):
                    continue
                recv = n.func.value
                f = recv.func if isinstance(recv, ast.Call) else None
                name = (f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')) if f else ''
                if name in PLANT_RECEIVERS:
                    continue
                line = lines[n.lineno - 1].strip()
                if f"{rel}:{line}" in ALLOWED_DATE:
                    continue
                found.append(f"{rel}:{n.lineno}: {line}")
        self.assertFalse(found, (
            "`.date()` of an instant is its own zone's day — UTC for a stored or now-based "
            "datetime. Use clock.plant_date(moment, tenant) / horizon.start_day, or add the "
            "line to ALLOWED_DATE with why:\n  " + "\n  ".join(found)))

    def test_no_naive_now_today_or_utc_year(self):
        found = []
        for rel, text in _batch61_files():
            for n, line in enumerate(text.splitlines(), start=1):
                code = line.split('#', 1)[0]
                if NAIVE_NOW.search(code) and f"{rel}:{line.strip()}" not in ALLOWED:
                    found.append(f"{rel}:{n}: {line.strip()}")
        self.assertFalse(found, (
            "The server's now/today or UTC's year. Use clock.tenant_now / tenant_today / "
            "plant_year(tenant):\n  " + "\n  ".join(found)))

    def test_no_date_field_compared_with_now(self):
        """A DateField lookup against `timezone.now()` (or a `now`) is cast to a day in
        the server's zone. Compare with tenant_today(tenant) instead."""
        from django.apps import apps
        from django.db import models
        stamp, day = set(), set()
        for m in apps.get_app_config('Tracker').get_models():
            for f in m._meta.concrete_fields:
                (stamp if isinstance(f, models.DateTimeField)
                 else day if isinstance(f, models.DateField) else set()).add(f.name)
        days_only = sorted(day - stamp, key=len, reverse=True)
        pattern = re.compile(r"(?<![\w])(?:\w+__)?(?:" + "|".join(map(re.escape, days_only)) + r")"
                             r"__(?:lt|lte|gt|gte)\s*=\s*(?:timezone\.now\(\)|now\b)")
        found = []
        for rel, text in _batch61_files():
            for n, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line.split('#', 1)[0]):
                    found.append(f"{rel}:{n}: {line.strip()}")
        self.assertFalse(found, (
            "A DateField compared with an instant — the server's day. Compare with "
            "clock.tenant_today(tenant):\n  " + "\n  ".join(found)))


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
