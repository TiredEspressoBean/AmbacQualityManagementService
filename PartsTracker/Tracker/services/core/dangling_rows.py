"""Rows that point at a deleted row.

The demo wipe (seed_demo) deletes with FK enforcement off, so nothing applies the
foreign keys' on_delete for it: it does that here. A table without a tenant column
(StepExecutionEquipment, a child of tenant data) is swept across the table — a row
whose parent is gone is dead whichever tenant it belonged to.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.apps import apps
from django.db import connection, models as djm, transaction

APPS = ('Tracker', 'integrations')


def has_tenant(model) -> bool:
    return any(f.name == 'tenant' for f in model._meta.local_fields)


def untenanted_models(exclude=()) -> list:
    """The apps' concrete tables with no tenant column, but for `exclude` (object names)."""
    return [m for m in apps.get_models()
            if m._meta.app_label in APPS and m._meta.managed and not m._meta.proxy
            and not has_tenant(m) and m._meta.object_name not in exclude]


@dataclass(frozen=True)
class DanglingRef:
    """One foreign key's rows whose target is gone: deleted (CASCADE, or the column is
    required) or the column nulled."""
    table: str
    column: str
    where: str
    params: tuple
    delete: bool
    label: str

    def fix_sql(self) -> str:
        if self.delete:
            return f'DELETE FROM "{self.table}" WHERE {self.where}'
        return f'UPDATE "{self.table}" SET "{self.column}" = NULL WHERE {self.where}'

    def count_sql(self) -> str:
        return f'SELECT count(*) FROM "{self.table}" WHERE {self.where}'


def dangling_refs(model, *, tenant_id=None) -> list[DanglingRef]:
    """A DanglingRef per foreign key on `model` (its tenant FK aside); limited to
    `tenant_id`'s rows when given."""
    table = model._meta.db_table
    out = []
    for f in model._meta.local_fields:
        if not (f.is_relation and f.concrete) or f.name == 'tenant':
            continue
        target = f.related_model._meta.db_table
        target_col = f.target_field.column
        # The outer column is qualified: a self-FK's subquery has the same columns.
        where = (f'"{table}"."{f.column}" IS NOT NULL AND NOT EXISTS '
                 f'(SELECT 1 FROM "{target}" x WHERE x."{target_col}" = "{table}"."{f.column}")')
        params: tuple = ()
        if tenant_id is not None:
            where = f'"{table}".tenant_id = %s AND {where}'
            params = (tenant_id,)
        delete = f.remote_field.on_delete is djm.CASCADE or not f.null
        out.append(DanglingRef(
            table=table, column=f.column, where=where, params=params, delete=delete,
            label=(f'{model._meta.object_name} orphaned by {f.name}' if delete
                   else f'{model._meta.object_name}.{f.name} references')))
    return out


def count_dangling(models) -> dict[str, int]:
    """Label → rows dangling now, for each of `models`' foreign keys (nonzero only)."""
    counts = {}
    with connection.cursor() as cur:
        for m in models:
            for ref in dangling_refs(m):
                cur.execute(ref.count_sql(), list(ref.params))
                n = cur.fetchone()[0]
                if n:
                    counts[ref.label] = n
    return counts


def count_archived_current() -> dict[str, int]:
    """Model → archived rows still marked current (nonzero only), across tenants. Such a
    row holds the one-current-per-revision slot, so the next create of that revision
    fails. Counted only: which version should be current is a person's call, not a sweep's."""
    from Tracker.models import BOM, Documents, Processes
    counts = {}
    for model in (BOM, Processes, Documents):
        # tenant-safe: cross-tenant on purpose, an operator's count over the whole database
        n = model.all_tenants.filter(archived=True, is_current_version=True).count()
        if n:
            counts[model.__name__] = n
    return counts


def fix_dangling(refs_for, run=None) -> int:
    """Apply every ref `refs_for()` returns until none changes a row (a deleted row can
    orphan the rows under it). `run(sql, params, label) -> rowcount` executes one; the
    default runs it in its own savepoint. Returns the rows changed."""
    if run is None:
        def run(sql, params, label):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(sql, params)
                return cur.rowcount
    total = 0
    while True:
        changed = sum(run(ref.fix_sql(), list(ref.params), ref.label) or 0 for ref in refs_for())
        total += changed
        if not changed:
            return total
