"""Who may read which audit-log entries.

`LogEntry` has no tenant and no row security of its own, so an entry is only as
private as the endpoint makes it. Two rules:

- **Row visibility follows the record.** An entry is shown only if the reader may open
  the record it is about — the same `for_user()` that decides the record's own
  visibility (tenant, order relationship, export control, classification). Without
  this, the change history of a record you cannot open was readable field by field.
- **Browsing the trail is its own permission.** Per-record history (an edit page's
  History card, a detail page's audit trail) asks for one record and needs only
  `view_logentry` plus visibility of that record. Listing the tenant's changes across
  records needs `view_auditlog` (Tenant Admin, Document Controller, QA Manager, Auditor).

Credentials are kept out of `changes` going forward (AUDITLOG_EXCLUDE_TRACKING_FIELDS);
rows written before that are not rewritten — the trail stays immutable — but their
credential values are masked on the way out.
"""
from __future__ import annotations

from functools import lru_cache

from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Q
from django.db.models.functions import Cast

BROWSE_PERM = 'view_auditlog'
MASK = '[redacted]'
TENANT_KEY = 'tenant_id'


def stamp_entry_tenant(sender, instance, **kwargs):
    """pre_save on LogEntry: stamp the tenant the change belongs to in additional_data,
    so the trail is scoped by the RECORD's tenant, not the actor's home tenant (a
    member working in two tenants put their changes in the wrong one). The record's own
    tenant (_tenant_path) — else the tenant context the write ran in (a role in B
    granted from a request in A belongs to B)."""
    if instance.pk:
        return
    data = instance.additional_data if isinstance(instance.additional_data, dict) else {}
    if data.get(TENANT_KEY):
        return
    from Tracker.utils.tenant_context import get_current_tenant_id
    tenant_id = _record_tenant_id(instance) or get_current_tenant_id()
    if tenant_id:
        instance.additional_data = {**data, TENANT_KEY: str(tenant_id)}


@lru_cache(maxsize=None)
def _tenant_path(model):
    """How a row of `model` reaches its tenant: its own tenant column, else its first
    foreign key to a tenant-scoped parent (a role's group, a process step's process, a
    chunk's document, an assignment's approval request…) — through a User only when
    nothing else leads anywhere (an invitation or reset link is about an account: its
    home organisation's). A Tenant row is its own. None only for models with no route
    (outside Tracker's records); there the write's tenant context stands — so an
    anonymous request's unchecked header never stamps a record of ours."""
    from django.contrib.auth import get_user_model
    from Tracker.models import Tenant
    if model is Tenant:
        return 'pk'
    fields = model._meta.concrete_fields
    if any(f.name == 'tenant' for f in fields):
        return 'tenant_id'
    via_user = None
    for f in fields:
        rel = f.related_model if f.is_relation else None
        if rel is None or not any(x.name == 'tenant' for x in rel._meta.concrete_fields):
            continue
        if rel is get_user_model():
            via_user = via_user or f'{f.name}__tenant_id'
            continue
        return f'{f.name}__tenant_id'
    return via_user


def _record_tenant_id(entry):
    model = entry.content_type.model_class() if entry.content_type_id else None
    if model is None:
        return None
    path = _tenant_path(model)
    if path is None:
        return None
    from django.core.exceptions import FieldError, ValidationError
    try:
        return (model._base_manager.filter(pk=entry.object_pk)  # tenant-safe: reads the record's own tenant
                .values_list(path, flat=True).first())
    except (ValueError, TypeError, ValidationError, FieldError):
        return None


def stamp_entries(entries) -> None:
    """stamp_entry_tenant for LogEntries about to be bulk_create'd (which skips pre_save):
    one query per model, not per entry."""
    from Tracker.utils.tenant_context import get_current_tenant_id
    by_model: dict = {}
    for e in entries:
        data = e.additional_data if isinstance(e.additional_data, dict) else {}
        if not data.get(TENANT_KEY):
            by_model.setdefault(e.content_type_id, []).append(e)
    context = get_current_tenant_id()
    for ct_id, group in by_model.items():
        model = ContentType.objects.get_for_id(ct_id).model_class()
        path = _tenant_path(model) if model is not None else None
        found = {}
        if path is not None:
            found = {str(pk): t for pk, t in model._base_manager.filter(  # tenant-safe: reads the records' own tenant
                pk__in=[e.object_pk for e in group]).values_list('pk', path)}
        for e in group:
            tenant_id = found.get(str(e.object_pk)) or context
            if tenant_id:
                data = e.additional_data if isinstance(e.additional_data, dict) else {}
                e.additional_data = {**data, TENANT_KEY: str(tenant_id)}


def tenant_entries_q(tenant) -> Q:
    """Entries belonging to `tenant`: stamped with it, or — written before the stamp —
    made by an actor homed there."""
    return (Q(**{f'additional_data__{TENANT_KEY}': str(tenant.id)})
            | (Q(**{f'additional_data__{TENANT_KEY}__isnull': True}) & Q(actor__tenant=tenant)))


def credential_fields() -> frozenset[str]:
    from django.conf import settings
    return frozenset(getattr(settings, 'AUDITLOG_EXCLUDE_TRACKING_FIELDS', ()))


def mask_changes(changes):
    """`changes` with any credential field's values replaced, for display."""
    if not isinstance(changes, dict):
        return changes
    hidden = credential_fields()
    return {k: ([MASK, MASK] if k in hidden else v) for k, v in changes.items()}


def can_browse(user) -> bool:
    return user.is_superuser or user.has_tenant_perm(BROWSE_PERM)


def _sees_whole_table(model, user) -> bool:
    """True when `for_user` would return every tenant row of `model` — so a content-type
    match suffices and no per-row subquery is needed."""
    name = model._meta.model_name
    if name in ('documents', 'docchunk'):          # classification filter
        return False
    if hasattr(model, 'itar_controlled') or hasattr(model, 'eccn'):  # export control
        return False
    if user.is_staff:
        return True
    return (user.has_tenant_perm(f'view_{name}')
            and user.has_tenant_perm('full_tenant_access'))


def _rule_for(ct: ContentType, user) -> Q | None:
    """The Q admitting `ct`'s entries the user may see, or None for none of them."""
    model = ct.model_class()
    if model is None:
        return None
    manager = getattr(model, 'objects', None)
    if manager is None or not hasattr(manager, 'for_user'):
        # Not a SecureModel: no row security, so the model-level view perm decides.
        perm = f'view_{model._meta.model_name}'
        return Q(content_type=ct) if user.has_tenant_perm(perm) else None
    if _sees_whole_table(model, user):
        return Q(content_type=ct)
    visible = (manager.for_user(user, include_archived=True)
               .annotate(_pk_text=Cast('pk', CharField())).values('_pk_text'))
    return Q(content_type=ct, object_pk__in=visible)


def visible_entries(qs, user, *, content_type_id=None):
    """Narrow a tenant-scoped LogEntry queryset to the entries `user` may read."""
    if user.is_superuser:
        return qs
    if content_type_id:
        ct_ids = [content_type_id]
    else:
        ct_ids = list(qs.order_by().values_list('content_type_id', flat=True).distinct())
    rule = Q(pk__in=[])
    for ct in ContentType.objects.filter(pk__in=ct_ids):
        q = _rule_for(ct, user)
        if q is not None:
            rule |= q
    return qs.filter(rule)


def can_open_record(content_type_id, object_id, user) -> bool:
    """True when `user` may open the record `(content_type_id, object_id)` — the rule a
    per-record history (audit entries, correction reasons) is read under."""
    if user.is_superuser:
        return True
    ct = ContentType.objects.filter(pk=content_type_id).first()
    q = _rule_for(ct, user) if ct else None
    if q is None:
        return False
    model = ct.model_class()
    manager = getattr(model, 'objects', None)
    if manager is None or not hasattr(manager, 'for_user'):
        return True
    from django.core.exceptions import ValidationError
    try:
        if _sees_whole_table(model, user):
            return manager.filter(pk=object_id).exists() if hasattr(manager, 'filter') else True
        return manager.for_user(user, include_archived=True).filter(pk=object_id).exists()
    except (ValueError, TypeError, ValidationError):
        return False   # an id of the wrong form names no record


def system_entries_visible(content_type_id, object_id, user) -> bool:
    """True when a record's entries with NO actor (a Celery task, a beat job, a
    management command, an import — any change made outside a request) may be shown to
    `user` on that record's history.

    The browse list scopes entries by the actor's tenant, so actor-less entries are
    invisible there: nothing on the entry says whose record it is. On ONE record they
    are: the record is a tenant-scoped (SecureModel) row the user can open, which
    `can_open_record` checks through the tenant-scoped manager. A model with no row
    security proves nothing about the tenant, so its system entries stay hidden."""
    if not content_type_id or not object_id:
        return False
    ct = ContentType.objects.filter(pk=content_type_id).first()
    model = ct.model_class() if ct else None
    if model is None or not hasattr(getattr(model, 'objects', None), 'for_user'):
        return False
    return can_open_record(content_type_id, object_id, user)
