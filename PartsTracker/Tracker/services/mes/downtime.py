"""Downtime event rules.

`EquipmentType.track_downtime` is the per-type opt-out: a crib of calipers or
torque wrenches is not a production resource, so a broken one is a calibration
or replacement matter, not lost machine time. Equipment with no type is
treated as tracked — nothing has opted it out.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Q


def downtime_refusal(equipment) -> str | None:
    """Why downtime cannot be recorded against `equipment`, or None if it can."""
    if equipment is None:
        return None
    equipment_type = equipment.equipment_type
    if equipment_type is None or equipment_type.track_downtime:
        return None
    return (f"{equipment.name} is a {equipment_type.name}, and that equipment type "
            f"does not track downtime.")


@dataclass(frozen=True)
class DowntimeBucket:
    key: str            # category code; equipment id, or 'wc:<id>' / '' when no machine
    label: str
    hours: float
    events: int


@dataclass(frozen=True)
class DowntimeSummary:
    start: datetime
    end: datetime
    total_hours: float
    total_events: int
    open_events: int
    by_category: tuple[DowntimeBucket, ...]    # largest first — the Pareto
    by_equipment: tuple[DowntimeBucket, ...]   # largest first


def _stops(events):
    """`events` ((began, ended, category, is_open, created) on one machine, REAL times —
    an open one ended at the window's end) merged into stops: events whose spans overlap
    are one stop, reported more than once. One ending as the next starts is two stops
    (a breakdown, then the changeover after it). Each stop is (began, ended, category,
    is_open) — its cause the first-reported event's: the earliest start, then the first
    created, over the WHOLE stop. Merged on times clipped to the window, a report that
    ended before the window opened dropped out and the cause changed with the window."""
    stops = []
    for began, ended, category, is_open, _created in sorted(events, key=lambda e: (e[0], e[4])):
        if stops and began < stops[-1][1]:
            s_lo, s_hi, s_cat, s_open = stops[-1]
            stops[-1] = (s_lo, max(s_hi, ended), s_cat, s_open or is_open)
        else:
            stops.append((began, ended, category, is_open))
    return stops


def _events_reaching(start, end):
    """Downtime events in [start, end), plus the earlier events on the same machines that
    run into them (overlapping, link by link): the whole of each stop that reaches the
    window, so its cause is the stop's first report wherever that falls."""
    from Tracker.models import DowntimeEvent
    base = (DowntimeEvent.objects  # tenant-safe: .objects auto-scopes to the current tenant
            .filter(archived=False, start_time__lt=end).select_related('equipment', 'work_center'))
    events = {e.id: e for e in base.filter(Q(end_time__isnull=True) | Q(end_time__gt=start))}
    while True:
        earliest: dict = {}
        for e in events.values():
            if e.equipment_id and (e.equipment_id not in earliest or e.start_time < earliest[e.equipment_id]):
                earliest[e.equipment_id] = e.start_time
        q = Q()
        for eq_id, t in earliest.items():
            q |= Q(equipment_id=eq_id, start_time__lt=t, end_time__gt=t)
        more = {e.id: e for e in base.filter(q).exclude(id__in=list(events))} if earliest else {}
        if not more:
            return list(events.values())
        events.update(more)


def downtime_summary(*, start: datetime, end: datetime) -> DowntimeSummary:
    """Downtime between `start` and `end`, by category and by machine, largest first.

    Each event counts only for the part of it inside the window, and an event still
    open counts up to `end` (normally now) — a machine down since Tuesday is down
    today. This is lost time, not OEE: availability needs the time the machine was
    scheduled to run, and performance and quality need run-rate and yield data this
    does not read.
    """
    from collections import defaultdict
    from Tracker.models import DowntimeEvent

    labels = dict(DowntimeEvent.DOWNTIME_CATEGORY_CHOICES)
    events = _events_reaching(start, end)

    # Merged per machine first, then attributed (one rule for hours and counts): two
    # people logging the same outage on one machine — under the same cause or two — is
    # one stop, counted once in the total, its machine and one cause. Events with no
    # machine (a work centre's, or none) aren't known to be the same stop; each stands.
    eq_label = {}
    by_machine = defaultdict(list)
    for i, e in enumerate(events):
        if e.equipment_id:
            key = str(e.equipment_id)
            eq_label[key] = e.equipment.name
            group = key
        elif e.work_center_id:
            key = f"wc:{e.work_center_id}"
            eq_label[key] = e.work_center.name
            group = f"{key}:{i}"
        else:
            key = ''
            eq_label[key] = 'No machine'
            group = f"none:{i}"
        by_machine[(key, group)].append((e.start_time, min(e.end_time or end, end), e.category,
                                         e.end_time is None, e.created_at))

    cat_hours, cat_count = defaultdict(float), defaultdict(int)
    eq_hours, eq_count = defaultdict(float), defaultdict(int)
    n, open_n = 0, 0
    for (key, _), machine_events in by_machine.items():
        for began, ended, category, is_open in _stops(machine_events):
            # Counted for the part inside the window; a stop wholly before it (the
            # earlier reports fetched for the cause) isn't this window's.
            lo, hi = max(began, start), min(ended, end)
            if hi <= lo:
                continue
            hours = (hi - lo).total_seconds() / 3600
            n += 1
            open_n += is_open
            eq_hours[key] += hours
            eq_count[key] += 1
            cat_hours[category] += hours
            cat_count[category] += 1
    total = sum(eq_hours.values())

    def buckets(hours, counts, label):
        return tuple(sorted(
            (DowntimeBucket(k, label(k), round(h, 2), counts[k]) for k, h in hours.items()),
            key=lambda b: (-b.hours, b.label)))

    return DowntimeSummary(
        start=start, end=end, total_hours=round(total, 2), total_events=n, open_events=open_n,
        by_category=buckets(cat_hours, cat_count, lambda k: labels.get(k, k)),
        by_equipment=buckets(eq_hours, eq_count, lambda k: eq_label[k]),
    )
