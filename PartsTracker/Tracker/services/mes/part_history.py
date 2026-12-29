"""One serial's history: the audit trail of the part and of every record about it.

django-auditlog already records every change to every model (AUDITLOG_INCLUDE_ALL_MODELS),
but a LogEntry names one object, so the part's own page showed only the part row's changes
— a step moving, a status flipping — and none of the step executions, measurements,
quality reports, dispositions or material draws that are the part's actual history.

This gathers them on read: the part (across its versions), every Tracker row with a
foreign key to it, and every row hanging off its step executions, then returns their log
entries as one timeline. Nothing is stored or cascaded — the audit log stays the single
source, so there is never a second copy to disagree with it.

Foreign-key values inside `changes` are resolved to the related record's name, so a step
move reads "Assembly → Nitride Coating" rather than two UUIDs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from Tracker.services.core.audit_display import actor_name, display_changes, resolve_fk_names

# Rows hanging off a part's step executions (one hop further than "points at the part").
_VIA_STEP_EXECUTION = True

# Foreign keys that point at a unit from another record's history: a work order closed
# by the unit whose ending finished it is the work order's history, not the serial's
# (its whole audit log landed in one unit's history).
_ANOTHER_RECORDS_HISTORY = {('WorkOrder', 'auto_closed_by')}


@dataclass(frozen=True)
class HistoryChange:
    field: str
    old: str | None
    new: str | None


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    timestamp: datetime
    action: str                      # created / updated / deleted / accessed
    actor_id: int | None
    actor_name: str                  # "" when the change was made by the system
    record_type: str                 # e.g. "step execution", "quality report"
    record_id: str
    record: str                      # the record's name as logged
    changes: tuple[HistoryChange, ...]


_ACTIONS = {0: 'created', 1: 'updated', 2: 'deleted', 3: 'accessed'}




def _related_objects(part) -> list[tuple[type, list[str]]]:
    """(model, [pk, ...]) for the part's versions and every Tracker row about it."""
    from django.apps import apps
    from Tracker.models import Parts, StepExecution

    from Tracker.models import BatchExecution, QualityReports

    part_ids = [p.pk for p in part.get_version_history()] if hasattr(part, 'get_version_history') else [part.pk]
    found: list[tuple[type, list[str]]] = [(Parts, [str(pk) for pk in part_ids])]
    tracker_models = list(apps.get_app_config('Tracker').get_models())

    def rows(model, field, ids):
        # The base manager with the part's tenant: a model's `objects` can hide rows the
        # history is about — StepExecutionMeasurement / MeasurementResult read current
        # readings only, so a superseded reading's entries (the wrong value first
        # recorded) vanished.
        qs = model._base_manager.filter(**{f'{field}_id__in': ids})  # tenant-safe: tenant filter below
        if any(f.name == 'tenant' for f in model._meta.concrete_fields):
            qs = qs.filter(tenant_id=part.tenant_id)
        return list(qs.values_list('pk', flat=True))

    def linked_to(target, ids, *, skip=(), only=None):
        """Every row of a Tracker model with a foreign key (many-to-one OR one-to-one —
        a core, a return, a harvested component point at their part one-to-one) to
        `target` rows `ids`; of the `only` models when given."""
        out: dict = {}
        for model in (only if only is not None else tracker_models):
            for f in model._meta.get_fields():
                if not (f.concrete and f.related_model is target
                        and (getattr(f, 'many_to_one', False) or getattr(f, 'one_to_one', False))):
                    continue
                if model is target and f.name in ('previous_version',) + tuple(skip):
                    continue
                if (model.__name__, f.name) in _ANOTHER_RECORDS_HISTORY:
                    continue
                pks = rows(model, f.name, ids)
                if pks:
                    out.setdefault(model, []).extend(pks)
        return out

    direct = linked_to(Parts, part_ids)
    for model, pks in direct.items():
        found.append((model, [str(pk) for pk in pks]))

    # One hop further for the rows about a part's visits and its quality reports (the
    # inspection measurements are the report's, not the part's).
    hops = []
    if _VIA_STEP_EXECUTION and direct.get(StepExecution):
        hops.append((StepExecution, direct[StepExecution], None))
    if direct.get(QualityReports):
        # The inspection's own rows only. Sampling and gate counters also point at a
        # report (the one that triggered or switched them), but they're the work order's,
        # moved by other units' passes — not this serial's history.
        from Tracker.models import (
            MeasurementResult, QualityReportDefect, QualityReportEquipment, QualityReportPersonnel)
        hops.append((QualityReports, direct[QualityReports],
                     (MeasurementResult, QualityReportDefect, QualityReportEquipment, QualityReportPersonnel)))
    for target, ids, only in hops:
        for model, pks in linked_to(target, ids, only=only).items():
            if model is not target:
                found.append((model, [str(pk) for pk in pks]))

    # The loads it was in (a many-to-many membership).
    batch_ids = list(BatchExecution._base_manager.filter(  # tenant-safe: explicit tenant filter
        parts__in=part_ids, tenant_id=part.tenant_id).values_list('pk', flat=True).distinct())
    if batch_ids:
        found.append((BatchExecution, [str(pk) for pk in batch_ids]))
    return found


def _entries_queryset(part):
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q
    from auditlog.models import LogEntry

    q = Q()
    for model, pks in _related_objects(part):
        q |= Q(content_type=ContentType.objects.get_for_model(model, for_concrete_model=False),
               object_pk__in=pks)
    # tenant-safe: every object_pk was reached through tenant-scoped managers from the part.
    return (LogEntry.objects.filter(q).exclude(action=3)  # reads aren't history
            .select_related('content_type', 'actor').order_by('-timestamp', '-id'))


def part_history(part, *, limit: int = 50, offset: int = 0) -> tuple[int, list[HistoryEntry]]:
    """(total, page) of the serial's history, newest first."""
    qs = _entries_queryset(part)
    total = qs.count()
    page = list(qs[offset:offset + limit])
    names = resolve_fk_names(page)

    out = []
    for e in page:
        model = e.content_type.model_class()
        changes = tuple(HistoryChange(field=c.field, old=c.old, new=c.new)
                        for c in display_changes(e, names))
        out.append(HistoryEntry(
            id=e.pk,
            timestamp=e.timestamp,
            action=_ACTIONS.get(e.action, 'changed'),
            actor_id=e.actor_id,
            actor_name=actor_name(e.actor),
            record_type=(model._meta.verbose_name if model else e.content_type.model),
            record_id=e.object_pk,
            record=e.object_repr,
            changes=changes,
        ))
    return total, out
