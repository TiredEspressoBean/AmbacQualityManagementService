"""Staging pick list — what to put at each bench before the operator gets there.

The scheduler makes time-specific promises: Teardown Bay runs WO-101 at 08:00, Test
Cell at 11:30, and every downstream time chains off those. If the material isn't at
the bench at 08:00 the promise breaks in the first hour and the rest of the plan is
wrong by lunchtime — at which point people stop trusting the board, and the solver,
the workload control and the capable-to-promise quietly become decoration.

This is the surface that makes the schedule true rather than aspirational. For a
station, over the next few hours of *scheduled* work: which jobs are coming, what
material each one consumes there, whether it's on hand, and which fixtures are needed.
A materials handler works it before the shift; the operator finds the bench ready.

Distinct from `work_order_material_requirements`, which answers "what does this JOB
need" across its whole route. This answers "what does this STATION need next", which
is a different question with a different reader — and it can only be asked at all
because the schedule knows when work arrives.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

DEFAULT_WINDOW_HOURS = 8


def staging_list(tenant, work_center_id=None, hours: int = DEFAULT_WINDOW_HOURS) -> dict:
    """Material and tooling to stage per station over the next `hours` of the plan.

    `work_center_id` narrows to one station (a handler working a single cell);
    omitted, every station with upcoming work is returned.
    """
    from Tracker.services.reman.core_steps import core_of
    from django.db.models import Sum
    from django.utils import timezone
    from Tracker.models import (
        MaterialLot, ScheduledTask, ScheduleResult,
    )
    from Tracker.services.mes.consumption import _released_bom_lines

    now = timezone.now()
    until = now + timedelta(hours=hours)

    schedule = (ScheduleResult.objects.filter(archived=False, tenant=tenant, is_active=True)
                .order_by('-created_at').first())
    if schedule is None:
        return _empty(now, until, hours, "No active schedule — solve first.")

    # tenant-safe: `schedule` is a tenant-scoped row; its tasks share its tenant.
    tasks = (ScheduledTask.objects.filter(archived=False,
                schedule=schedule, start_time__lt=until, end_time__gt=now)
             .select_related('part__part_type', 'part__work_order__related_order',
                             # A core's role, read on the same pass: it says whether the
                             # job is a rebuild and whether it may take pooled parts.
                             'part__core_role',
                             'step__work_center', 'machine')
             .order_by('start_time'))
    if work_center_id:
        tasks = tasks.filter(step__work_center_id=work_center_id)

    # The solver writes one task per PART; a handler stages per JOB at a station, so
    # collapse to (work order, step) and count the units that land there.
    jobs: dict = {}
    for t in tasks:
        if t.step is None or t.step.work_center_id is None:
            continue                      # unstationed steps aren't staged
        if t.step.is_outside_process:
            continue                      # goes to a vendor, not to a bench

        # Every task is for a part; a reman core is a part too, and its role says it is
        # a rebuild — which lines come off the unit itself, and whether pooled parts
        # may go in.
        if t.part_id is None:
            continue
        subject_core = core_of(t.part)
        wo = t.part.work_order
        part_type_id = t.part.part_type_id
        part_type_name = t.part.part_type.name if t.part.part_type else None
        if wo is None:
            continue
        key = (wo.id, t.step_id)
        job = jobs.get(key)
        if job is None:
            job = jobs[key] = {
                'work_order_id': str(wo.id), 'erp_id': wo.ERP_id,
                'part_type': part_type_name,
                'step_id': str(t.step_id), 'step_name': t.step.name,
                'work_center_id': str(t.step.work_center_id),
                'work_center': t.step.work_center.name,
                'starts_at': t.start_time, 'units': 0,
                'machine': t.machine.name if t.machine else None,
                '_part_type_id': part_type_id,
                # A rebuild supplies some of its own kit from what came out of it, so
                # the pick list has to say which lines NOT to pull.
                '_is_reman': subject_core is not None,
                # Narrower than reman: only an exchange unit may take recovered stock;
                # a repair-and-return unit keeps its own parts.
                '_takes_pool': bool(subject_core is not None
                                    and subject_core.allows_pooled_harvest),
                # Whose job it is: their own free-issue lots are stock for it.
                '_customer_id': (wo.related_order.company_id
                                 if wo.related_order_id else None),
            }
        job['units'] += 1
        job['starts_at'] = min(job['starts_at'], t.start_time)

    # On-hand per purchased subject, one query rather than one per line. Keyed by
    # `('MATERIAL'|'PART_TYPE', id)` because a lot is stock of either, and the two id
    # spaces can collide.
    def _key(row):
        return (('MATERIAL', row['material']) if row['material'] is not None
                else ('PART_TYPE', row['material_type']))

    # Recovered components live as IN_STOCK `Parts`, not `MaterialLot`s — acceptance
    # from teardown mints a Parts row. Kept OUT of `onhand` and reported only on the
    # rows it may supply: an EXCHANGE rebuild, on a line that allows recovery — a
    # repair-and-return unit keeps its own parts and is never offered the pool. Recovered stock
    # does not go into new builds (decided 2026-09-24) — a used serviceable part in a
    # unit sold as new is a suspect-unapproved-parts problem under AS9100 — and
    # consumption has no path to issue a Parts row into a new build anyway, so
    # counting it there had the sheet say "not short" for a part that could never be
    # issued.
    from Tracker.services.mes.bom import recovered_stock_by_type
    recovered: dict = {('PART_TYPE', pt): Decimal(q)
                       for pt, q in recovered_stock_by_type(tenant).items()}

    onhand: dict = {}                      # purchased lots only; see `recovered` above
    for row in (MaterialLot.objects
                # Our own stock: one pool netted across every job here, so a customer's
                # free-issue lot can't be in it (it covers only its owner's job).
                .filter(archived=False, tenant=tenant).usable(tenant).our_stock()
                .values('material', 'material_type')
                .annotate(q=Sum('quantity_remaining'))):
        if row['material'] is None and row['material_type'] is None:
            continue   # ad-hoc lot named only by material_description — not kittable
        onhand[_key(row)] = onhand.get(_key(row), Decimal('0')) + Decimal(str(row['q'] or 0))
    # A customer's free-issue stock, kept apart: it's on hand for their jobs only — and
    # for those, drawn first (consumption.choose_lots). Left out, their own job read
    # short with their kit on the shelf (inventory hunt 2026-12-08, B).
    theirs: dict = {}
    for row in (MaterialLot.objects
                .filter(archived=False, tenant=tenant).usable(tenant).customer_property()
                .values('owner', 'material', 'material_type')
                .annotate(q=Sum('quantity_remaining'))):
        if row['material'] is None and row['material_type'] is None:
            continue
        theirs[(row['owner'], _key(row))] = Decimal(str(row['q'] or 0))

    # Net out stock already pulled to a bench and not yet consumed. `quantity_remaining`
    # doesn't move until consumption, so without this a loaded cart still reads as
    # available and the same units get promised to a second job.
    #
    # Netted from the pool each picked lot belongs to — ours, or its customer's — by the
    # lots the picker recorded. Netted by item alone, a pick from a customer's lot came
    # off OUR stock (another job read short) and was still counted in theirs and given
    # back on top (their job read covered twice) (inventory round 2, 2026-12-08).
    from Tracker.models import MaterialStagingLine
    # What's left of each pick (consumption may have drawn part of it: S17), per owner
    # (None = ours). A job's own pick is given back to it below, from the pool it came
    # out of — it isn't short for what's in its own tote (S5).
    own_picks: dict = {}
    # tenant-safe: explicit tenant filter
    rows = list(MaterialStagingLine.objects.holding()   # not a closed or deleted job's (E4)
                .filter(tenant=tenant)
                .values('material', 'material_type', 'staging__work_order_id', 'staging__step_id',
                        'qty_picked', 'qty_issued', 'picked_lots'))
    lot_ids = {e['lot_id'] for r in rows for e in (r['picked_lots'] or []) if e.get('lot_id')}
    owner_of = {str(i): o for i, o in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, pk__in=lot_ids).values_list('id', 'owner_id')}
    for row in rows:
        k = _key(row)
        job = (str(row['staging__work_order_id']), str(row['staging__step_id']))
        entries = [e for e in (row['picked_lots'] or []) if e.get('lot_id')]
        if entries:
            left_by_owner: dict = {}
            for e in entries:
                left = Decimal(str(e.get('qty') or 0)) - Decimal(str(e.get('issued') or 0))
                owner = owner_of.get(str(e['lot_id']))
                left_by_owner[owner] = left_by_owner.get(owner, Decimal('0')) + max(Decimal('0'), left)
        else:
            # A pick with no lots recorded: our stock, as it was always netted.
            left_by_owner = {None: max(Decimal('0'), Decimal(str(row['qty_picked'] or 0))
                                       - Decimal(str(row['qty_issued'] or 0)))}
        mine = own_picks.setdefault((job, k), {})
        for owner, left in left_by_owner.items():
            mine[owner] = mine.get(owner, Decimal('0')) + left
            if owner is None:
                if k in onhand:
                    onhand[k] = max(Decimal('0'), onhand[k] - left)
            elif (owner, k) in theirs:
                theirs[(owner, k)] = max(Decimal('0'), theirs[(owner, k)] - left)

    bom_cache: dict = {}
    fixtures = _fixtures_by_step(tenant)
    stations: dict = defaultdict(list)
    unmapped: dict = {}
    for job in sorted(jobs.values(), key=lambda j: j['starts_at']):
        pt_id = job.pop('_part_type_id')
        is_reman = job.pop('_is_reman', False)
        takes_pool = job.pop('_takes_pool', False)
        customer_id = job.pop('_customer_id', None)
        job['materials'] = _materials_for(pt_id, job['step_id'], job['units'],
                                          onhand, bom_cache, tenant,
                                          is_reman=is_reman,
                                          recovered=recovered if takes_pool else None,
                                          work_order_id=job['work_order_id'],
                                          own_picks=own_picks, customer_id=customer_id,
                                          theirs={k: q for (o, k), q in theirs.items()
                                                  if o == customer_id})
        job['fixtures'] = sorted(fixtures.get(job['step_id'], ()))
        job['short_count'] = sum(1 for m in job['materials'] if m['short'] > 0)
        stations[(job['work_center_id'], job['work_center'])].append(job)
        # A BUY line with no consumed-at-step can't be staged anywhere: we know the
        # job needs it, not WHERE. Reporting that beats an empty bench list that
        # looks like "nothing to pick" — the same reason the solver explains an
        # infeasible run instead of showing a blank board.
        missing = _unmapped_components(pt_id, bom_cache)
        if missing and job['erp_id'] not in unmapped:
            unmapped[job['erp_id']] = {'erp_id': job['erp_id'],
                                       'part_type': job['part_type'],
                                       'components': missing}

    # Staged state for exactly the jobs on this list, in one query.
    staged = _staged_map(
        tenant, [(j['work_order_id'], j['step_id'])
                 for js in stations.values() for j in js])
    picked = _picked_map(tenant, [(j['work_order_id'], j['step_id'])
                                  for js in stations.values() for j in js])
    # Where each recorded pick's lots live, for its pick text (one query).
    from Tracker.models import MaterialLot
    picked_ids = {e.get('lot_id') for p in picked.values() for e in (p['picked_lots'] or [])
                  if e.get('lot_id')}
    place_of = {str(l.id): l.storage_location for l in MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, pk__in=picked_ids).select_related('location')} if picked_ids else {}
    from Tracker.services.mes.consumption import pick_text
    for js in stations.values():
        for j in js:
            st = staged.get((j['work_order_id'], j['step_id']), {})
            j['staged_at'] = st.get('staged_at')
            j['staged_by'] = st.get('staged_by')
            j['staging_note'] = st.get('note', '')
            # Per-material pick state, so the sheet shows what's already been
            # confirmed instead of asking again — and so a deviation stays visible
            # rather than being overwritten by the next render of the plan.
            for m in j['materials']:
                p = picked.get((j['work_order_id'], j['step_id'], m['material_id']))
                m['picked_qty'] = float(p['qty_picked']) if p else None
                m['picked_lots'] = p['picked_lots'] if p else []
                # A pick whose lots differ from the plan is the case worth seeing: the
                # named lot was empty, short, or already taken.
                m['deviated'] = bool(
                    p and {l.get('lot_id') for l in (p['picked_lots'] or [])}
                    != {l.get('lot_id') for l in m.get('lots', [])})
                # Picked: the tote's lots are what the draw takes first (choose_lots),
                # so a reprint names them, not the plan's (reports hunt 2b).
                if p and p['picked_lots']:
                    m['pick'] = pick_text([
                        {'lot_number': e.get('lot_number') or '',
                         'storage_location': place_of.get(str(e.get('lot_id')), ''),
                         'take': e.get('qty') or 0}
                        for e in p['picked_lots']])

    return {
        'from': now, 'to': until, 'window_hours': hours,
        'schedule_id': str(schedule.id), 'is_stale': bool(schedule.is_stale),
        'note': None,
        'unmapped': sorted(unmapped.values(), key=lambda u: u['erp_id']),
        'stations': [
            {'work_center_id': wc_id, 'name': name, 'jobs': jobs_,
             'short_count': sum(j['short_count'] for j in jobs_),
             'staged_count': sum(1 for j in jobs_ if j.get('staged_at'))}
            for (wc_id, name), jobs_ in sorted(stations.items(), key=lambda kv: kv[0][1])
        ],
    }


def _materials_for(part_type_id, step_id, units: int, onhand: dict,
                   bom_cache: dict, tenant, is_reman: bool = False,
                   recovered: dict | None = None, work_order_id=None,
                   own_picks: dict | None = None, customer_id=None,
                   theirs: dict | None = None) -> list:
    """BOM lines consumed at this step, scaled to the units landing here.

    Scaled to the UNITS AT THIS STATION, not the work order's quantity — a lot that
    arrives in two batches shouldn't have its whole order's material staged for the
    first one.
    """
    from Tracker.services.mes.bom import buy_line_item
    from Tracker.services.mes.consumption import _released_bom_lines, draws_from_stock, plan_lines

    out = []
    to_plan = []   # (row, item key, needed): planned together below, per item
    for line in _released_bom_lines(part_type_id, bom_cache):
        if str(line.consumed_at_step_id) != str(step_id):
            continue
        # Both BUY kinds. A purchased *part* used to be dropped here because
        # `MaterialStagingLine` was keyed to Material — procured and received, but never
        # kitted. `buy_line_item` returns None for a MAKE line (built, not picked) and
        # for a part whose type isn't marked buyable, which are the cases that should
        # still be omitted rather than shown with no pick plan.
        item = buy_line_item(line)
        if item is None:
            continue
        needed = Decimal(str(line.quantity)) * units

        # A reman job supplies recoverable components from its own teardown, and
        # `consume_for_step` skips those lines. Listing them as picks would have the
        # picker pulling a new part that is then never issued — the pick list and the
        # issue disagreeing about the same line. Shown, flagged, and not counted short.
        from_teardown = not draws_from_stock(line, is_reman=is_reman)   # the draw's own rule
        if from_teardown:
            out.append({
                'kind': item.kind,
                'material_id': str(item.id),
                'material': item.name,
                'needed': float(needed),
                'on_hand': float(onhand.get(item.key, Decimal('0'))),
                'short': 0.0,
                'optional': bool(line.is_optional),
                'from_teardown': True,
                # The recovered pool: the fallback when this unit's own part comes out
                # scrapped. These are the ONLY rows recovered stock may supply — a reman
                # job, on a line that allows recovery.
                'recovered_on_hand': float((recovered or {}).get(item.key, Decimal('0'))),
                'lots': [],
            })
            continue

        # Never recovered stock here. Reaching this branch means either a new build
        # (recovered stock does not go into new builds) or a reman line that does NOT
        # allow recovery — a contract or line override forbidding harvested parts. In
        # both, counting the pool as cover would have the sheet send a picker for a
        # part the unit may not take. On-hand here is purchased lots only.
        job = (str(work_order_id), str(step_id))
        # Ours, the customer's own free-issue stock when it's their job, and this job's
        # own tote — given back to the pools it came out of, ours and its customer's.
        tote = (own_picks or {}).get((job, item.key), {})
        have = (onhand.get(item.key, Decimal('0')) + (theirs or {}).get(item.key, Decimal('0'))
                + tote.get(None, Decimal('0'))
                + (tote.get(customer_id, Decimal('0')) if customer_id else Decimal('0')))
        row = {
            'from_teardown': False,
            'recovered_on_hand': 0.0,    # kept for a uniform row shape
            # Confirming a pick has to name the subject, not just show it. `kind` rides
            # along so the client can echo back which of the two FKs to write —
            # a Material and a PartTypes can share a uuid space.
            'kind': item.kind,
            'material_id': str(item.id),
            'material': item.name,
            'needed': float(needed),
            'on_hand': float(have),
            # An optional line isn't owed, so it's never the station's shortage: kitted
            # if there's stock, and never a reason the job reads short.
            'short': 0.0 if line.is_optional else float(max(Decimal('0'), needed - have)),
            'optional': bool(line.is_optional),
            # An optional line with a usage %: how many the job is expected to use, so the
            # sheet reads "up to N, expected M" like the WO's Materials panel rather than
            # kitting the full quantity as if every unit took one. None without a usage %.
            'expected': _expected_use(line, needed),
        }
        out.append(row)
        to_plan.append((row, item.key, needed))

    # The lots consumption WILL draw, so the picker pulls those and the traceability
    # record matches what physically went in — each item planned once across the job's
    # lines, so two lines of it don't both claim the same lot (B9).
    # Owed lines claim first, optional ones after (E2).
    plans = plan_lines([(key, needed, row['optional']) for row, key, needed in to_plan], tenant,
                       exclude_job=(work_order_id, step_id) if work_order_id else None,
                       customer_id=customer_id)
    from Tracker.services.mes.consumption import pick_text
    for (row, _key, _needed), plan in zip(to_plan, plans):
        row['lots'] = plan
        row['pick'] = pick_text(plan)   # each lot with its own location (U1)
    for row in out:
        row.setdefault('pick', '')
    return sorted(out, key=lambda m: (-m['short'], m['material']))


def _expected_use(line, needed: Decimal):
    """An optional line's expected use (its quantity x usage %), or None: a required
    line is needed in full, and an optional one with no usage % has no expectation."""
    from Tracker.services.mes.bom import planned_share
    if not line.is_optional:
        return None
    share = planned_share(line)
    return None if share is None else round(float(needed * share), 2)


def _unmapped_components(part_type_id, bom_cache: dict) -> list:
    """BUY components the BOM never says WHERE to consume.

    These can't appear on any bench list — the job needs them, but nothing records at
    which operation. Surfaced so the gap reads as a BOM to fix rather than as a
    station with nothing to pick.
    """
    from Tracker.services.mes.bom import buy_line_item
    from Tracker.services.mes.consumption import _released_bom_lines

    names = []
    for line in _released_bom_lines(part_type_id, bom_cache):
        if line.consumed_at_step_id is not None:
            continue
        item = buy_line_item(line)
        if item is not None:
            names.append(item.name)
    return sorted(names)


def _fixtures_by_step(tenant) -> dict:
    """step_id (str) -> fixture names the step needs."""
    from Tracker.models import Fixture

    by_step: dict = defaultdict(set)
    for f in Fixture.objects.filter(archived=False, tenant=tenant).prefetch_related('required_by_steps'):
        for s in f.required_by_steps.all():
            by_step[str(s.id)].add(f.name)
    return by_step


def _empty(now, until, hours, note) -> dict:
    return {'from': now, 'to': until, 'window_hours': hours, 'schedule_id': None,
            'is_stale': False, 'note': note, 'unmapped': [], 'stations': []}


def set_staged(tenant, work_order_id, step_id, staged: bool, user, note: str = ""):
    """Mark a job's material staged (or not) at one step.

    Idempotent by design — a handler double-tapping the same row, or two people
    working the same cart, must not produce a second record or move the timestamp
    on already-staged work.
    """
    from django.utils import timezone
    from Tracker.models import MaterialStaging

    row, _ = MaterialStaging.objects.get_or_create(
        tenant=tenant, work_order_id=work_order_id, step_id=step_id)
    if staged:
        # Idempotent on a current mark; a mark from a batch already drawn is restamped.
        if not _still_staged(row.staged_at, _last_drawn({row.pk}).get(row.pk)):
            row.staged_at = timezone.now()
            row.staged_by = user if getattr(user, 'is_authenticated', False) else None
    else:
        row.staged_at = None
        row.staged_by = None
    row.note = note or ""
    row.save(update_fields=['staged_at', 'staged_by', 'note', 'updated_at'])
    return row


def _staged_map(tenant, keys) -> dict:
    """(work_order_id, step_id) -> {staged_at, staged_by, note} for the jobs shown.

    One query for the whole list rather than one per job.
    """
    from Tracker.models import MaterialStaging

    if not keys:
        return {}
    wo_ids = {k[0] for k in keys}
    step_ids = {k[1] for k in keys}
    rows = list(MaterialStaging.objects
                .filter(tenant=tenant, work_order_id__in=wo_ids, step_id__in=step_ids)
                .select_related('staged_by'))
    last_drawn = _last_drawn({r.pk for r in rows})
    out = {}
    for r in rows:
        # A kit drawn since it was marked staged was that batch's: the job's next units
        # at the step need a new one, so the old mark no longer counts (reports hunt 2b).
        current = _still_staged(r.staged_at, last_drawn.get(r.pk))
        out[(str(r.work_order_id), str(r.step_id))] = {
            'staged_at': r.staged_at if current else None,
            'staged_by': (r.staged_by.get_full_name() or r.staged_by.username
                          if r.staged_by and current else None),
            'note': r.note,
        }
    return out


def _last_drawn(staging_ids) -> dict:
    """staging id -> when its kit was last drawn down (a line issued), for those drawn."""
    from django.db.models import Max
    from Tracker.models import MaterialStagingLine
    if not staging_ids:
        return {}
    return dict(MaterialStagingLine.objects  # tenant-safe: keyed to the tenant's staging rows
                .filter(staging_id__in=staging_ids, issued_at__isnull=False)
                .values('staging_id').annotate(last=Max('issued_at'))
                .values_list('staging_id', 'last'))


def _still_staged(staged_at, last_drawn) -> bool:
    """A staged mark counts until the kit it marked has been drawn."""
    return bool(staged_at and (last_drawn is None or staged_at > last_drawn))


def consolidated_pick(tenant, work_center_id=None, hours: int = DEFAULT_WINDOW_HOURS) -> dict:
    """The shelf sweep: everything to pull from stores for the next `hours`, by material.

    The companion to `staging_list`, not a rival. `staging_list` answers "what goes to
    each bench" (the put); this answers "what do I pull from the shelves" (the pull).
    Batch-picking one material for six jobs beats six trips to the same bin, and the
    literature puts the travel saving at 27-40%.

    The whole cost of batching is sortation, so every row carries its `drops` — which
    kit each portion belongs to. Without that the picker ends up holding 200 seals and
    no way to split them.

    Lots are planned ONCE against the combined total rather than per job. Per-job
    planning hands the same lot to every job that needs the material, because nothing
    reserves; planning against the total at least makes one sheet internally consistent.
    """
    data = staging_list(tenant, work_center_id, hours)
    if data.get('note'):
        return {**data, 'materials': []}

    from Tracker.services.mes.consumption import pick_text, plan_draw

    # Keyed by ('MATERIAL'|'PART_TYPE', id) rather than by NAME. The name was only ever
    # a stand-in for an id the row didn't carry — it needed a lookup back against
    # Material to re-plan, it merged two distinct subjects that happened to share a
    # name, and it had no answer at all for a purchased part. `_materials_for` now emits
    # the key, so the walk sheet groups on identity.
    # Whose job each is: a customer's free-issue lots are planned only for their own jobs
    # (consumption.choose_lots), so each subject is planned per customer.
    from Tracker.models import WorkOrder
    customer_of = {str(w): c for w, c in WorkOrder.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, id__in={j['work_order_id'] for st in data['stations'] for j in st['jobs']})
        .values_list('id', 'related_order__company_id')}
    rows: dict = {}
    for st in data['stations']:
        for job in st['jobs']:
            customer = customer_of.get(job['work_order_id'])
            for m in job['materials']:
                if m.get('from_teardown'):
                    # Supplied by the unit's own teardown; the draw never issues it
                    # (consumption.draws_from_stock), so there's nothing to pull — summed
                    # in, it was planned and pulled for nothing (reports hunt 2b, B5).
                    continue
                key = (m.get('kind', 'MATERIAL'), m['material_id'])
                row = rows.get(key)
                if row is None:
                    # Summed in Decimal: float sums printed "0.30000000000000004" (B7).
                    row = rows[key] = {
                        'material': m['material'], 'needed': Decimal('0'), 'owed': Decimal('0'),
                        'on_hand': m['on_hand'], 'drops': [],
                    }
                row['needed'] += Decimal(str(m['needed']))
                if not m.get('optional'):
                    row['owed'] += Decimal(str(m['needed']))
                elif m.get('expected') is not None:
                    row['expected_optional'] = (row.get('expected_optional', Decimal('0'))
                                                + Decimal(str(m['expected'])))
                # Each kit's share says whether it's optional and what's expected, so a
                # sheet prints "up to N, expected M" as the screen does (E3, U2).
                row['drops'].append({
                    'qty': m['needed'], 'station': st['name'], 'erp_id': job['erp_id'],
                    'step_name': job['step_name'], 'staged': bool(job.get('staged_at')),
                    'optional': bool(m.get('optional')), 'expected': m.get('expected'),
                })
                row.setdefault('jobs', set()).add((job['work_order_id'], job['step_id']))
                row.setdefault('by_customer', {}).setdefault(customer, Decimal('0'))
                row['by_customer'][customer] += Decimal(str(m['needed']))

    # Re-plan each subject's lots against the combined quantity — without holding the
    # sheet's own picks against it: what its jobs already have in their totes is theirs
    # (S5, the staging list's rule; a reprint read short for stock it had picked).
    out = []
    for key, row in rows.items():
        name = row['material']
        needed = row['needed']
        jobs = sorted(row.pop('jobs', ()))
        # A customer's jobs take their own lots first, as the draw does; whatever their
        # kit doesn't cover joins every other job's share, planned once from our stock —
        # planned per customer, our lots would be offered to each group in full.
        plan = []
        ours_needed = Decimal('0')
        for customer, share in row.pop('by_customer', {}).items():
            if customer is None:
                ours_needed += share
                continue
            own = [p for p in plan_draw(key, tenant, share, exclude_job=jobs, customer_id=customer)
                   if p['owner_id'] == str(customer)]
            plan += own
            ours_needed += share - sum((Decimal(str(p['take'])) for p in own), Decimal('0'))
        plan += plan_draw(key, tenant, ours_needed, exclude_job=jobs)
        planned = sum(Decimal(str(p['take'])) for p in plan)
        # Wholly optional when nothing in it is owed; its expected use is what's owed
        # plus each optional share's expectation (None when no optional share has one).
        optional = row['owed'] == 0
        expected_optional = row.get('expected_optional')
        out.append({
            'material': name,
            'needed': float(needed),
            'optional': optional,
            'expected': (float(row['owed'] + expected_optional)
                         if expected_optional is not None else None),
            'on_hand': row['on_hand'],
            # Short against what's owed: optional quantities are kitted when there's
            # stock, and never make the pull read short.
            'short': float(max(Decimal('0'), row['owed'] - planned)),
            'lots': plan,
            'pick': pick_text(plan),   # each lot with its own location (U1)
            # The first lot's place: what the walk is sorted by.
            'storage_location': next(
                (p['storage_location'] for p in plan if p['storage_location']), ''),
            'drops': sorted(row['drops'], key=lambda d: (d['station'], d['erp_id'])),
        })

    # Grouped by where it lives, so the sheet reads as a walk rather than a list.
    # With one storage location this degrades to a single group, which is today's
    # behaviour and costs nothing.
    out.sort(key=lambda r: (r['storage_location'], r['material']))
    return {**data, 'materials': out}


def _picked_map(tenant, keys) -> dict:
    """(work_order_id, step_id, material_id) -> the recorded pick, for the jobs shown.

    One query for the whole sheet rather than one per material.
    """
    from Tracker.models import MaterialStagingLine

    if not keys:
        return {}
    wo_ids = {k[0] for k in keys}
    step_ids = {k[1] for k in keys}
    out = {}
    # tenant-safe: explicit tenant filter
    for r in (MaterialStagingLine.objects
              .filter(archived=False, tenant=tenant, staging__work_order_id__in=wo_ids,
                      staging__step_id__in=step_ids)
              .select_related('staging')):
        out[(str(r.staging.work_order_id), str(r.staging.step_id),
             str(r.material_id if r.material_id is not None else r.material_type_id))] = {
            'qty_picked': r.qty_picked,
            'picked_lots': r.picked_lots or [],
        }
    return out


def record_pick(tenant, work_order_id, step_id, material_id, qty, lots, user,
                qty_required=None, kind='MATERIAL'):
    """Record what a picker actually pulled for one item on one job-operation.

    `kind` says which of the two subjects `material_id` names — a raw MATERIAL or a
    purchased PART_TYPE. It is not inferable from the id: a Material and a PartTypes
    can hold the same uuid, and guessing by lookup would silently write the wrong FK
    on a collision rather than failing.

    `lots` is `[{lot_id, lot_number, qty}]` — what physically went in the tote, which is
    routinely NOT what the sheet named: the printed lot is empty, short, or someone got
    there first. Recording it does two things at once.

    It reserves: until consumption draws the line down, `qty_picked` is netted out of
    on-hand everywhere, so a second sheet can't promise the same units.

    And it corrects the traceability record: `consume_for_step` reads these lots instead
    of re-deriving FEFO, so what the system says went into the unit is what did.

    Raises ValueError for a shelf-life expired lot: it is refused at staging, not left
    for consumption to skip silently (user decision 2026-11-11).
    """
    from django.utils import timezone
    from Tracker.models import MaterialLot, MaterialStaging, MaterialStagingLine
    from Tracker.services.life_tracking.shelf_life import assert_lot_usable

    lot_ids = [l.get('lot_id') for l in (lots or []) if l.get('lot_id')]
    for lot in MaterialLot.objects.filter(tenant=tenant, id__in=lot_ids):  # tenant-safe: explicit tenant filter
        assert_lot_usable(lot)

    staging, _ = MaterialStaging.objects.get_or_create(
        tenant=tenant, work_order_id=work_order_id, step_id=step_id)

    subject = ({'material_id': material_id} if kind == 'MATERIAL'
               else {'material_type_id': material_id})
    line, _ = MaterialStagingLine.objects.update_or_create(
        tenant=tenant, staging=staging, **subject,
        defaults={
            'qty_picked': Decimal(str(qty)),
            # What the picker was working to, as the sheet presented it. Without this
            # the line records what was taken but not what was asked for, so a short
            # pick and a complete one look identical — which is the one comparison the
            # line exists to make.
            'qty_required': Decimal(str(qty_required if qty_required is not None else qty)),
            'picked_lots': list(lots or []),
            'picked_by': user,
            # A re-pick after issue starts a fresh reservation rather than silently
            # topping up a line the system already believes was consumed — nothing of
            # the new pick has been drawn yet (S17's running count starts again).
            'issued_at': None,
            'qty_issued': Decimal('0'),
        })

    # Picking IS staging for this job-operation — the handler shouldn't have to say so
    # twice, and a sheet reprinted mid-shift must show the work already done.
    # A mark left from a batch already drawn doesn't cover this pick: it's restamped.
    if not _still_staged(staging.staged_at, _last_drawn({staging.pk}).get(staging.pk)):
        staging.staged_at = timezone.now()
        staging.staged_by = user
        staging.save(update_fields=['staged_at', 'staged_by'])
    return line
