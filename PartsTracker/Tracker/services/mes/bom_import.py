"""Importing a bill of materials from a spreadsheet.

One sheet; each row is a LINE, and the parent BOM is named on every row by its part type,
revision and BOM type. The file is the COMPLETE line list for each BOM it names
(replace, not merge), and an import only ever produces a DRAFT — releasing a BOM stays a
human approval. So, per BOM the file names:

- no BOM yet for that part type / type          → a new DRAFT with the file's lines;
- the current BOM is a DRAFT                    → its lines are replaced;
- the current BOM is RELEASED / OBSOLETE        → a new DRAFT revision (the same versioning
                                                  the Revise action uses), lines replaced;
                                                  unless the file's lines are exactly the
                                                  current lines, which changes nothing.

A BOM's lines land together or not at all: one bad line fails that BOM (every one of its
rows reports why), and the other BOMs in the file still import. Each line is validated by
the API's own BOMLineSerializer, so a file can't make a line the edit form wouldn't.
"""
from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from rest_framework import serializers

from Tracker.services.csv_utils import (
    CONFLICT_DETAIL, ImportResult, parse_boolean, rollback_conflict)

# The columns, as an export writes them and an import reads them. Aliases on the right
# are what a person (or an export's related-name column) might call the same thing.
COLUMNS = OrderedDict([
    ('part_type', ('parent', 'parent_part_type', 'bom__part_type', 'bom_part_type')),
    ('revision', ('bom__revision', 'bom_revision', 'rev')),
    ('bom_type', ('bom__bom_type',)),
    ('line_number', ('line', 'line_no')),
    ('component_type', ('component', 'component_part_type')),
    ('material', ()),
    ('quantity', ('qty',)),
    ('unit_of_measure', ('uom', 'unit')),
    ('source', ('make_or_buy',)),
    ('consumed_at_step', ('step', 'consumed_at')),
    ('find_number', ()),
    ('reference_designator', ('ref_des',)),
    ('is_optional', ('optional',)),
    ('usage_percent', ('usage', 'usage_pct')),
    ('allow_harvested', ()),
    ('notes', ()),
])

_SUFFIXES = ('__name', '_name', '__ref', '_ref', '__part_number')


def _canonical(row: dict) -> dict:
    """Map a parsed row's columns to COLUMNS, ignoring case and export suffixes."""
    alias = {}
    for name, others in COLUMNS.items():
        for a in (name, *others):
            alias[a.lower()] = name
    out = {}
    for key, value in row.items():
        k = str(key).lower()
        for sfx in _SUFFIXES:
            if k.endswith(sfx) and k[:-len(sfx)] in alias:
                k = k[:-len(sfx)]
                break
        name = alias.get(k)
        if name is not None and (out.get(name) in (None, '')):
            out[name] = value
    return out


def _blank(v) -> bool:
    return v is None or str(v).strip() == ''


def _unique(qs, field, value, what):
    matches = list(qs.filter(**{f"{field}__iexact": str(value).strip()})[:2])
    if len(matches) > 1:
        raise serializers.ValidationError({what: f"'{value}' matches more than one — use its ID."})
    return matches[0] if matches else None


def _part_type(value, what):
    from uuid import UUID
    from Tracker.models import PartTypes
    from Tracker.services.core.versioning import current_version_of
    qs = PartTypes.objects.filter(archived=False)  # tenant-safe: .objects auto-scopes to the request tenant
    current = qs.filter(is_current_version=True)
    try:
        found = current_version_of(qs.filter(id=UUID(str(value))).first())
        if found:
            return found
    except ValueError:
        pass
    # By ERP id or name — and when the text is one part's ERP id and ANOTHER part's name,
    # refused rather than guessed (ERP id first picked the wrong one).
    by_erp = _unique(current, 'ERP_id', value, what)
    by_name = _unique(current, 'name', value, what)
    if by_erp and by_name and by_erp.pk != by_name.pk:
        raise serializers.ValidationError({what: (
            f"'{value}' is one part type's ERP id and another's name — use its ERP id.")})
    if by_erp or by_name:
        return by_erp or by_name
    raise serializers.ValidationError({what: f"No part type matches '{value}'."})


def _material(value):
    from uuid import UUID
    from Tracker.models import Material
    qs = Material.objects.filter(archived=False)  # tenant-safe: .objects auto-scopes to the request tenant
    try:
        found = qs.filter(id=UUID(str(value))).first()
        if found:
            return found
    except ValueError:
        pass
    for field in ('part_number', 'name'):
        found = _unique(qs, field, value, 'material')
        if found:
            return found
    raise serializers.ValidationError({'material': f"No material matches '{value}'."})


def _line_values(row: dict) -> dict:
    """The BOMLine field values a row asks for (references resolved, types read)."""
    from Tracker.services.step_refs import resolve_step_ref
    vals: dict = {}
    if not _blank(row.get('component_type')):
        vals['component_type'] = _part_type(row['component_type'], 'component_type')
    if not _blank(row.get('material')):
        vals['material'] = _material(row['material'])
    if _blank(row.get('quantity')):
        raise serializers.ValidationError({'quantity': "Every line needs a quantity."})
    from Tracker.services.csv_utils import parse_finite_decimal
    try:
        vals['quantity'] = parse_finite_decimal(row['quantity'], "Quantity")
    except ValueError as e:
        raise serializers.ValidationError({'quantity': str(e)})
    for f in ('unit_of_measure', 'find_number', 'reference_designator', 'notes'):
        if not _blank(row.get(f)):
            vals[f] = str(row[f]).strip()
    # The effective source — blank is the model's BUY — goes through BOMLineSerializer's
    # validation like a typed one: a blank on a part we don't buy is refused there, not
    # silently made BUY.
    vals['source'] = str(row['source']).strip().upper() if not _blank(row.get('source')) else 'BUY'
    if not _blank(row.get('consumed_at_step')):
        vals['consumed_at_step'] = resolve_step_ref(row['consumed_at_step'], 'consumed_at_step')
    if not _blank(row.get('is_optional')):
        vals['is_optional'] = bool(parse_boolean(row['is_optional']))
    if not _blank(row.get('allow_harvested')):
        vals['allow_harvested'] = parse_boolean(row['allow_harvested'])
    if not _blank(row.get('usage_percent')):
        raw_pct = str(row['usage_percent']).strip()
        try:
            pct = Decimal(raw_pct.rstrip('%'))
            if not pct.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            raise serializers.ValidationError(
                {'usage_percent': f"'{row['usage_percent']}' isn't a percentage."})
        # A cell formatted as a percentage arrives as its fraction (25% → 0.25), which
        # read as 0.25% and planned draws 100× too low. Under 1 needs its % sign.
        if Decimal(0) < pct < Decimal(1) and not raw_pct.endswith('%'):
            raise serializers.ValidationError({'usage_percent': (
                f"'{raw_pct}' — did you mean {(pct * 100).normalize():f}%? Write a usage under 1% with its "
                "% sign (e.g. 0.5%).")})
        if not Decimal(0) <= pct <= Decimal(100):
            raise serializers.ValidationError({'usage_percent': "Usage % is 0 to 100."})
        if not vals.get('is_optional'):
            raise serializers.ValidationError(
                {'usage_percent': "A usage % is for an optional line."})
        vals['usage_percent'] = pct
    if not _blank(row.get('line_number')):
        from Tracker.services.csv_utils import parse_integer
        number = parse_integer(row['line_number'])   # the one whole-number parser
        if number is None:
            raise serializers.ValidationError(
                {'line_number': f"'{row['line_number']}' isn't a line number."})
        vals['line_number'] = number
    return vals


_COMPARED = ('component_type_id', 'material_id', 'quantity', 'unit_of_measure', 'source',
             'consumed_at_step_id', 'find_number', 'reference_designator', 'is_optional',
             'usage_percent', 'allow_harvested', 'notes', 'line_number')


def _signature(lines) -> list:
    """A BOM's lines as comparable tuples (order-independent)."""
    out = []
    for ln in lines:
        get = (lambda f: ln.get(f)) if isinstance(ln, dict) else (lambda f: getattr(ln, f))
        out.append(tuple(str(get(f)) if get(f) is not None else '' for f in _COMPARED))
    return sorted(out)


def _as_compared(vals: dict, line_number: int) -> dict:
    """A row's values in the shape `_signature` compares (model defaults filled in)."""
    return {
        'component_type_id': getattr(vals.get('component_type'), 'id', None),
        'material_id': getattr(vals.get('material'), 'id', None),
        'quantity': vals['quantity'].quantize(Decimal('0.0001')),
        'unit_of_measure': vals.get('unit_of_measure', 'EA'),
        'source': vals.get('source', 'BUY'),
        'consumed_at_step_id': getattr(vals.get('consumed_at_step'), 'id', None),
        'find_number': vals.get('find_number', ''),
        'reference_designator': vals.get('reference_designator', ''),
        'is_optional': vals.get('is_optional', False),
        'usage_percent': (vals['usage_percent'].quantize(Decimal('0.01'))
                          if vals.get('usage_percent') is not None else None),
        'allow_harvested': vals.get('allow_harvested'),
        'notes': vals.get('notes', ''),
        'line_number': line_number,
    }


def import_bom_rows(rows, *, tenant, user, context=None) -> dict:
    """Import BOM lines from parsed spreadsheet rows. Returns the import response shape
    the import dialog reads (summary + per-row results)."""
    from Tracker.models import BOM, BOMLine
    from Tracker.serializers.mes_standard import BOMLineSerializer
    from Tracker.services.mes.bom import create_new_bom_version

    bom_types = {code for code, _ in BOM._meta.get_field('bom_type').choices}
    result = ImportResult()
    # One BOM per part type + BOM type: its rows may give the revision once or on every
    # row, but not two different ones.
    groups: "OrderedDict[tuple, list]" = OrderedDict()
    for i, raw in enumerate(rows, start=1):
        row = _canonical(raw)
        if all(_blank(v) for v in row.values()):
            continue
        if _blank(row.get('part_type')):
            result.add_error(i, {'part_type': "Every row names its BOM's part type."})
            continue
        bom_type = str(row.get('bom_type') or 'ASSEMBLY').strip().upper()
        if bom_type not in bom_types:
            result.add_error(i, {'bom_type': (f"'{row.get('bom_type')}' isn't a BOM type — "
                                              f"use {', '.join(sorted(bom_types))}.")})
            continue
        # Grouped by the part type it RESOLVES to, not its text: "PUMP-100" and "Pump"
        # are one BOM (as text, the second group replaced the first's lines).
        try:
            parent_id = _part_type(row['part_type'], 'part_type').id
        except serializers.ValidationError as e:
            result.add_error(i, e.detail)
            continue
        groups.setdefault((parent_id, bom_type), []).append((i, row))

    for (_, bom_type), members in groups.items():
        row_numbers = [i for i, _ in members]
        revisions = {str(r.get('revision')).strip() for _, r in members if not _blank(r.get('revision'))}
        if len(revisions) > 1:
            for i in row_numbers:
                result.add_error(i, {'revision': (
                    f"This BOM's rows give different revisions ({', '.join(sorted(revisions))}); "
                    "give one.")})
            continue
        revision = next(iter(revisions), '')
        sid = transaction.savepoint()
        try:
            parent = _part_type(members[0][1]['part_type'], 'part_type')
            line_vals = []
            for n, (i, row) in enumerate(members, start=1):
                try:
                    vals = _line_values(row)
                except serializers.ValidationError as e:
                    raise _RowError(i, e.detail)
                vals.setdefault('line_number', n)
                line_vals.append((i, vals))

            current = (BOM.objects.active_current().filter(  # tenant-safe: .objects auto-scopes to the request tenant
                part_type=parent, bom_type=bom_type)
                .order_by('-version').first())
            wanted = _signature(_as_compared(v, v['line_number']) for _, v in line_vals)
            # The same lines and revision as the BOM in place — a draft included — is
            # unchanged: nothing rewritten, nothing versioned.
            if current is not None and _signature(current.lines.filter(archived=False)) == wanted \
                    and (not revision or revision == current.revision):
                transaction.savepoint_commit(sid)
                for i in row_numbers:
                    result.add_unchanged(i, current.id, [
                        f"No change: the same lines as {parent.name} rev "
                        f"{current.revision} ({current.status.lower()})."])
                continue
            # Replacing an existing draft's lines needs the change permission, as editing
            # it does; a new draft (a first BOM, or a revision of a released one) is an add.
            if current is not None and current.status == 'DRAFT' and user is not None \
                    and not user.has_tenant_perm('change_bom', tenant):
                raise serializers.ValidationError(
                    {'bom': f"{parent.name} has a draft BOM; replacing it needs permission to change BOMs."})
            if current is not None and current.status != 'DRAFT':
                updates = {'revision': revision} if revision else {}
                draft = create_new_bom_version(
                    current, user=user, change_description="Imported from a spreadsheet",
                    **updates)
                created_bom = False
            elif current is not None:
                draft = current
                if revision and revision != draft.revision:
                    draft.revision = revision
                    draft.save(update_fields=['revision', 'updated_at'])
                created_bom = False
            else:
                draft = BOM.objects.create(tenant=tenant, part_type=parent, bom_type=bom_type,
                                           revision=revision or 'A', status='DRAFT')
                created_bom = True

            # Replace: the file is the complete line list for this BOM.
            draft.lines.filter(archived=False).delete()  # soft delete (SecureModel)
            for i, vals in line_vals:
                data = {k: (v.pk if hasattr(v, 'pk') else v) for k, v in vals.items()}
                data['bom'] = draft.pk
                ser = BOMLineSerializer(data=data, context=context or {})
                if not ser.is_valid():
                    raise _RowError(i, ser.errors)
                BOMLine.objects.create(tenant=tenant, bom=draft, **vals)
            transaction.savepoint_commit(sid)
            for i in row_numbers:
                (result.add_created if created_bom else result.add_updated)(
                    i, draft.id, [f"{parent.name} rev {draft.revision}: draft with "
                                  f"{len(line_vals)} line(s) — release it to put it in force."])
        except _RowError as e:
            transaction.savepoint_rollback(sid)
            for i in row_numbers:
                result.add_error(i, e.detail if i == e.row else {
                    'bom': f"Not imported: row {e.row} of this BOM has an error."})
        except (serializers.ValidationError, ValueError) as e:
            transaction.savepoint_rollback(sid)
            detail = getattr(e, 'detail', None) or str(e)
            for i in row_numbers:
                result.add_error(i, detail)
        except IntegrityError:
            rollback_conflict(sid)
            for i in row_numbers:
                result.add_error(i, CONFLICT_DETAIL)
    return result.to_response()


class _RowError(Exception):
    def __init__(self, row, detail):
        super().__init__(str(detail))
        self.row, self.detail = row, detail
